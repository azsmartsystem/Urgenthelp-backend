"""Unit tests for payment gateway math, Paystack adapter, and PaymentService."""

import hashlib
import hmac
import json
import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from app.core.exceptions import (
    BankAccountVerificationError,
    BookingStateError,
    ExternalServiceError,
    ForbiddenError,
    InvalidWebhookSignatureError,
    PaymentAlreadyCompletedError,
    PaymentFailedError,
    PaymentNotFoundError,
)
from app.modules.bookings.model import Booking
from app.modules.helpers.model import HelperProfile
from app.modules.payments.gateway import (
    MockPaymentGateway,
    PaystackGateway,
    calculate_customer_checkout_amounts,
    is_paystack_webhook_event,
    paystack_checkout_fee_kobo,
    verify_paystack_signature,
)
from app.modules.payments.model import Payment, Payout
from app.modules.payments.schemas import SetHelperBankAccountRequest
from app.modules.payments.service import PaymentService
from app.modules.users.model import User


def _scalar_result(value: object) -> MagicMock:
    res = MagicMock()
    res.scalar_one_or_none.return_value = value
    res.scalar_one.return_value = value
    return res


def _scalars_result(values: list[object]) -> MagicMock:
    scalars = MagicMock()
    scalars.all.return_value = values
    res = MagicMock()
    res.scalars.return_value = scalars
    return res


def _make_user(*, role: str = "customer", email: str | None = "ada@example.com") -> User:
    now = datetime.now(UTC)
    return User(
        id=uuid.uuid4(),
        phone="2348012345678",
        email=email,
        full_name="Adaeze Obi",
        hashed_password="hash",
        role=role,
        is_active=True,
        is_id_verified=True,
        is_phone_verified=True,
        trust_score=80.0,
        created_at=now,
        updated_at=now,
    )


def _make_booking(
    *,
    customer_id: uuid.UUID,
    helper_id: uuid.UUID | None,
    status: str = "in_progress",
    agreed_price: float | None = 8000.0,
) -> Booking:
    now = datetime.now(UTC)
    return Booking(
        id=uuid.uuid4(),
        customer_id=customer_id,
        helper_id=helper_id,
        category_id=uuid.uuid4(),
        status=status,
        urgency="standard",
        duration_hours=1.0,
        matching_mode="auto",
        address="Lekki Phase 1, Lagos",
        latitude=6.45,
        longitude=3.47,
        recommended_price=8000.0,
        agreed_price=agreed_price,
        created_at=now,
        updated_at=now,
    )


# ─── Fee Math & Signature Unit Tests ──────────────────────────────────────────


def test_paystack_fee_gross_up_all_tiers() -> None:
    # Tier 1: Under ₦2,500 (₦100 flat fee waived)
    low = calculate_customer_checkout_amounts(100_000, commission_rate=0.10)  # ₦1,000
    assert low.total_charged_kobo < 250_000
    assert low.total_charged_kobo - paystack_checkout_fee_kobo(low.total_charged_kobo) >= 100_000
    assert low.platform_commission_kobo == 10_000
    assert low.helper_payout_kobo == 90_000

    # Tier 2: Standard 1.5% + ₦100 (e.g. ₦8,000 = 800,000 kobo)
    mid = calculate_customer_checkout_amounts(800_000, commission_rate=0.10)
    assert mid.total_charged_kobo - paystack_checkout_fee_kobo(mid.total_charged_kobo) >= 800_000
    assert mid.customer_fee_kobo == mid.total_charged_kobo - 800_000
    assert mid.platform_commission_kobo == 80_000
    assert mid.helper_payout_kobo == 720_000

    # Tier 3: Fee capped at ₦2,000 (200,000 kobo) for large bookings (₦500,000)
    high = calculate_customer_checkout_amounts(50_000_000, commission_rate=0.10)
    assert high.customer_fee_kobo == 200_000
    assert high.total_charged_kobo == 50_200_000


def test_webhook_signature_and_typeguard() -> None:
    secret = "sk_test_super_secret"
    payload = b'{"event":"charge.success","data":{"reference":"UH-123"}}'
    sig = hmac.new(secret.encode("utf-8"), payload, hashlib.sha512).hexdigest()

    assert verify_paystack_signature(payload, sig, secret) is True
    assert verify_paystack_signature(payload, "bad-sig", secret) is False
    assert verify_paystack_signature(payload, "", secret) is False

    assert is_paystack_webhook_event(json.loads(payload)) is True
    assert is_paystack_webhook_event({"event": "", "data": {}}) is False
    assert is_paystack_webhook_event({"event": "charge.success"}) is False


# ─── PaystackGateway Adapter Tests ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_paystack_gateway_httpx_adapter_and_error_mapping() -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/bank":
            return httpx.Response(
                200,
                json={"status": True, "message": "ok", "data": [{"name": "GTBank", "code": "058"}]},
            )
        if request.url.path == "/bank/resolve":
            return httpx.Response(400, json={"status": False, "message": "Invalid account"})
        if request.url.path == "/transaction/initialize":
            return httpx.Response(
                200,
                json={
                    "status": True,
                    "message": "ok",
                    "data": {
                        "authorization_url": "https://checkout.paystack.com/abc",
                        "access_code": "acc_123",
                        "reference": "UH-ref",
                    },
                },
            )
        return httpx.Response(500, json={"status": False, "message": "Server error"})

    transport = httpx.MockTransport(_handler)
    async with httpx.AsyncClient(transport=transport) as client:
        gw = PaystackGateway(secret_key="sk_test_123", client=client)

        banks = await gw.list_banks()
        assert len(banks) == 1
        assert banks[0].code == "058"

        init_res = await gw.initialize_transaction(
            email="ada@example.com",
            amount_kobo=822_335,
            reference="UH-ref",
            metadata={},
        )
        assert init_res.authorization_url == "https://checkout.paystack.com/abc"

        with pytest.raises(BankAccountVerificationError):
            await gw.resolve_bank_account("0000000000", "058")

        with pytest.raises(ExternalServiceError):
            await gw.initiate_transfer(
                amount_kobo=720_000,
                recipient_code="RCP_123",
                reference="UHP-123",
                reason="test",
            )


# ─── PaymentService Tests ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_helper_bank_account_verification_and_get() -> None:
    helper = _make_user(role="helper")
    profile = HelperProfile(id=uuid.uuid4(), user_id=helper.id)

    db = AsyncMock()
    db.add = MagicMock()
    db.execute = AsyncMock(
        side_effect=[
            _scalar_result(helper),
            _scalar_result(profile),
            _scalar_result(helper),
            _scalar_result(profile),
        ]
    )
    svc = PaymentService(db=db, gateway=MockPaymentGateway(), paystack_secret_key="sk_test_123")

    res = await svc.set_helper_bank_account(
        helper.id,
        SetHelperBankAccountRequest(
            bank_code="058",
            bank_name="Guaranty Trust Bank",
            account_number="0123456789",
        ),
    )
    assert res.is_verified is True
    assert res.account_number_last4 == "6789"
    assert profile.paystack_recipient_code == "RCP_mock_058_6789"

    fetched = await svc.get_helper_bank_account(helper.id)
    assert fetched.is_verified is True
    assert fetched.bank_code == "058"


@pytest.mark.asyncio
async def test_initiate_booking_payment_and_guards() -> None:
    customer = _make_user(role="customer")
    stranger = _make_user(role="customer")
    helper = _make_user(role="helper")
    booking = _make_booking(customer_id=customer.id, helper_id=helper.id, status="in_progress")
    requested_booking = _make_booking(customer_id=customer.id, helper_id=None, status="requested")

    def _assign_pk(obj: object) -> None:
        if isinstance(obj, Payment):
            obj.id = uuid.uuid4()

    db = AsyncMock()
    db.add = MagicMock(side_effect=_assign_pk)
    db.execute = AsyncMock(
        side_effect=[
            # 1. Success in in_progress
            _scalar_result(customer),
            _scalar_result(booking),
            _scalar_result(None),
            # 2. Wrong customer -> ForbiddenError
            _scalar_result(stranger),
            _scalar_result(booking),
            # 3. Wrong state (requested) -> BookingStateError
            _scalar_result(customer),
            _scalar_result(requested_booking),
            # 4. Already paid -> PaymentAlreadyCompletedError
            _scalar_result(customer),
            _scalar_result(booking),
            _scalar_result(
                Payment(
                    id=uuid.uuid4(),
                    booking_id=booking.id,
                    customer_id=customer.id,
                    reference="UH-paid",
                    amount_kobo=800_000,
                    customer_fee_kobo=22_335,
                    total_charged_kobo=822_335,
                    platform_commission_kobo=80_000,
                    helper_payout_kobo=720_000,
                    status="paid",
                )
            ),
        ]
    )
    gw = MockPaymentGateway()
    svc = PaymentService(db=db, gateway=gw, paystack_secret_key="sk_test_123")

    init_res = await svc.initiate_booking_payment(customer.id, booking.id)
    assert init_res.amount_kobo == 800_000
    assert init_res.customer_fee_kobo > 0
    assert init_res.total_charged_kobo == init_res.amount_kobo + init_res.customer_fee_kobo
    assert len(gw.initialized) == 1

    with pytest.raises(ForbiddenError):
        await svc.initiate_booking_payment(stranger.id, booking.id)

    with pytest.raises(BookingStateError):
        await svc.initiate_booking_payment(customer.id, requested_booking.id)

    with pytest.raises(PaymentAlreadyCompletedError):
        await svc.initiate_booking_payment(customer.id, booking.id)


@pytest.mark.asyncio
async def test_webhook_charge_transfer_refund_and_payout_failure_capture() -> None:
    secret = "sk_test_webhook_secret"
    customer = _make_user(role="customer")
    helper = _make_user(role="helper")
    booking = _make_booking(customer_id=customer.id, helper_id=helper.id, status="completed")
    now = datetime.now(UTC)
    payment = Payment(
        id=uuid.uuid4(),
        booking_id=booking.id,
        customer_id=customer.id,
        reference="UH-hook-ref",
        provider="paystack",
        currency="NGN",
        amount_kobo=800_000,
        customer_fee_kobo=22_335,
        total_charged_kobo=822_335,
        platform_commission_kobo=80_000,
        helper_payout_kobo=720_000,
        status="pending",
        created_at=now,
        updated_at=now,
    )
    payout = Payout(
        id=uuid.uuid4(),
        payment_id=payment.id,
        booking_id=booking.id,
        helper_id=helper.id,
        recipient_code="RCP_mock_058_6789",
        amount_kobo=720_000,
        transfer_reference="UHP-hook-ref",
        status="processing",
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )

    def _sign(obj: dict[str, object]) -> tuple[bytes, str]:
        raw = json.dumps(obj).encode("utf-8")
        sig = hmac.new(secret.encode("utf-8"), raw, hashlib.sha512).hexdigest()
        return raw, sig

    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[
            _scalar_result(payment),
            _scalar_result(payment),  # idempotent duplicate charge.success
            _scalar_result(payout),
        ]
    )
    gw = MockPaymentGateway()
    svc = PaymentService(db=db, gateway=gw, paystack_secret_key=secret)

    # Invalid signature -> 401
    with pytest.raises(InvalidWebhookSignatureError):
        await svc.handle_paystack_webhook(b"{}", "wrong")

    # charge.success
    body1, sig1 = _sign(
        {
            "event": "charge.success",
            "data": {"id": 555, "reference": "UH-hook-ref", "amount": 822_335},
        }
    )
    ack1 = await svc.handle_paystack_webhook(body1, sig1)
    assert ack1.handled is True
    assert payment.status == "paid"

    # Duplicate charge.success is idempotent
    ack_dup = await svc.handle_paystack_webhook(body1, sig1)
    assert ack_dup.handled is True

    # transfer.success settles payout
    body2, sig2 = _sign({"event": "transfer.success", "data": {"reference": "UHP-hook-ref"}})
    ack2 = await svc.handle_paystack_webhook(body2, sig2)
    assert ack2.handled is True
    assert payout.status == "success"
    assert payout.settled_at is not None

    # Failing gateway transfer records failed status without throwing
    def _assign_payout_pk(obj: object) -> None:
        if isinstance(obj, Payout):
            obj.id = uuid.uuid4()
            obj.created_at = datetime.now(UTC)
            obj.updated_at = datetime.now(UTC)

    profile = HelperProfile(
        id=uuid.uuid4(),
        user_id=helper.id,
        paystack_recipient_code="RCP_mock_058_6789",
    )
    db_fail = AsyncMock()
    db_fail.add = MagicMock(side_effect=_assign_payout_pk)
    db_fail.execute = AsyncMock(
        side_effect=[
            _scalar_result(None),
            _scalar_result(payment),
            _scalar_result(profile),
        ]
    )
    failing_svc = PaymentService(
        db=db_fail,
        gateway=MockPaymentGateway(fail_transfers=True),
        paystack_secret_key=secret,
    )
    failed_payout = await failing_svc.trigger_booking_payout(booking)
    assert failed_payout.status == "failed"
    assert "Simulated transfer failure" in (failed_payout.failure_reason or "")

    # Auto-refund on paid payment + get_booking_payment_summary not found
    db_refund = AsyncMock()
    db_refund.execute = AsyncMock(
        side_effect=[
            _scalar_result(payment),
            _scalar_result(customer),
            _scalar_result(booking),
            _scalar_result(None),
        ]
    )
    refund_svc = PaymentService(db=db_refund, gateway=gw, paystack_secret_key=secret)
    refunded = await refund_svc.refund_booking_payment_if_paid(booking.id)
    assert refunded is not None
    assert refunded.status == "refunded"
    assert len(gw.refunds) == 1

    with pytest.raises(PaymentNotFoundError):
        await refund_svc.get_booking_payment_summary(booking.id, customer.id)


@pytest.mark.asyncio
async def test_list_helper_payouts() -> None:
    helper = _make_user(role="helper")
    now = datetime.now(UTC)
    payout = Payout(
        id=uuid.uuid4(),
        payment_id=uuid.uuid4(),
        booking_id=uuid.uuid4(),
        helper_id=helper.id,
        recipient_code="RCP_mock_058_6789",
        amount_kobo=720_000,
        transfer_reference="UHP-123",
        status="success",
        settled_at=now,
        created_at=now,
        updated_at=now,
    )
    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[
            _scalar_result(helper),
            _scalar_result(1),
            _scalars_result([payout]),
        ]
    )
    svc = PaymentService(db=db, gateway=MockPaymentGateway(), paystack_secret_key="sk_test_123")
    res = await svc.list_helper_payouts(helper.id)
    assert res.total == 1
    assert res.items[0].amount_ngn == 7200.0


def test_unused_payment_failed_error_import_sanity() -> None:
    err = PaymentFailedError()
    assert err.status_code == 402


def test_payment_provider_toggle_and_settings_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.config import Settings, get_settings
    from app.modules.payments.gateway import get_payment_gateway
    from pydantic import ValidationError

    base = get_settings()

    mock_cfg = base.model_copy(
        update={
            "ENVIRONMENT": "development",
            "PAYMENT_PROVIDER": "mock",
            "PAYSTACK_SECRET_KEY": "sk_test_real_key_123",
        }
    )
    assert isinstance(get_payment_gateway(mock_cfg), MockPaymentGateway)

    live_dev_cfg = base.model_copy(
        update={
            "ENVIRONMENT": "development",
            "PAYMENT_PROVIDER": "paystack",
            "PAYSTACK_SECRET_KEY": "sk_test_real_key_123",
        }
    )
    assert isinstance(get_payment_gateway(live_dev_cfg), PaystackGateway)

    monkeypatch.setenv("PAYMENT_PROVIDER", "paystack")
    monkeypatch.setenv("PAYSTACK_SECRET_KEY", "sk_test_CHANGE_ME")
    with pytest.raises(ValidationError, match="PAYSTACK_SECRET_KEY"):
        Settings()


@pytest.mark.asyncio
async def test_dual_role_customer_with_helper_profile_can_access_bank_account() -> None:
    dual_user = _make_user(role="customer")
    profile = HelperProfile(
        id=uuid.uuid4(),
        user_id=dual_user.id,
        bank_code="058",
        bank_name="GTBank",
        account_number_last4="6789",
        account_name="Adaeze Obi",
        paystack_recipient_code="RCP_dual_058",
    )

    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[
            _scalar_result(dual_user),
            _scalar_result(profile.id),
            _scalar_result(profile),
        ]
    )
    svc = PaymentService(db=db, gateway=MockPaymentGateway(), paystack_secret_key="sk_test_123")
    res = await svc.get_helper_bank_account(dual_user.id)
    assert res.is_verified is True
    assert res.account_number_last4 == "6789"


@pytest.mark.asyncio
async def test_helper_role_can_initiate_booking_payment_and_admin_forbidden() -> None:
    helper_customer = _make_user(role="helper")
    assigned_helper = _make_user(role="helper")
    booking = _make_booking(
        customer_id=helper_customer.id,
        helper_id=assigned_helper.id,
        status="accepted",
        agreed_price=8000.0,
    )

    db = AsyncMock()
    db.add = MagicMock()
    db.execute = AsyncMock(
        side_effect=[
            _scalar_result(helper_customer),
            _scalar_result(booking),
            _scalar_result(None),
        ]
    )

    def _assign_id(obj: object) -> None:
        if isinstance(obj, Payment):
            obj.id = uuid.uuid4()

    db.refresh = AsyncMock(side_effect=_assign_id)
    svc = PaymentService(db=db, gateway=MockPaymentGateway(), paystack_secret_key="sk_test_123")
    res = await svc.initiate_booking_payment(helper_customer.id, booking.id)
    assert res.booking_id == booking.id
    assert res.status == "pending"

    admin = _make_user(role="admin")
    db_admin = AsyncMock()
    db_admin.execute = AsyncMock(return_value=_scalar_result(admin))
    svc_admin = PaymentService(
        db=db_admin, gateway=MockPaymentGateway(), paystack_secret_key="sk_test_123"
    )
    with pytest.raises(ForbiddenError):
        await svc_admin.initiate_booking_payment(admin.id, booking.id)
