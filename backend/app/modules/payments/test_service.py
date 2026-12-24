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
    GatewayVerifyResult,
    MockPaymentGateway,
    PaystackGateway,
    calculate_customer_checkout_amounts,
    is_paystack_webhook_event,
    paystack_checkout_fee_kobo,
    verify_paystack_signature,
    verify_paystack_v2_signature,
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
    assert res.access_code is not None and res.access_code.startswith("acc_")

    admin = _make_user(role="admin")
    db_admin = AsyncMock()
    db_admin.execute = AsyncMock(return_value=_scalar_result(admin))
    svc_admin = PaymentService(
        db=db_admin, gateway=MockPaymentGateway(), paystack_secret_key="sk_test_123"
    )
    with pytest.raises(ForbiddenError):
        await svc_admin.initiate_booking_payment(admin.id, booking.id)


def test_verify_paystack_v2_signature_valid_rotation_and_replay_rejection() -> None:
    secret = "whsec_test_secret_123"
    payload = b'{"event":"charge.success","data":{"reference":"UH-123"}}'
    ts = 1_760_000_000
    digest = hmac.new(
        secret.encode("utf-8"),
        f"{ts}.".encode() + payload,
        hashlib.sha512,
    ).hexdigest()

    valid_header = f"t={ts},v1=whk_c0a6dcde:{digest}"
    assert verify_paystack_v2_signature(payload, valid_header, secret, now=float(ts + 10)) is True

    # Multiple v1 signatures during secret rotation — second matches
    rotated_header = f"t={ts},v1=whk_old:0000deadbeef,v1=whk_new:{digest}"
    assert verify_paystack_v2_signature(payload, rotated_header, secret, now=float(ts + 10)) is True

    # Replay attack (> 300s old)
    assert verify_paystack_v2_signature(payload, valid_header, secret, now=float(ts + 301)) is False

    # Tampered payload or wrong secret
    assert (
        verify_paystack_v2_signature(b'{"event":"tampered"}', valid_header, secret, now=float(ts))
        is False
    )
    assert (
        verify_paystack_v2_signature(payload, valid_header, "whsec_wrong", now=float(ts)) is False
    )
    assert verify_paystack_v2_signature(payload, "malformed", secret, now=float(ts)) is False


@pytest.mark.asyncio
async def test_webhook_accepts_v2_signature_and_ping_with_restricted_api_key() -> None:
    webhook_secret = "whsec_live_rotation_key"
    ping_body = b'{"event":"ping"}'
    ts = int(datetime.now(UTC).timestamp())
    digest = hmac.new(
        webhook_secret.encode("utf-8"),
        f"{ts}.".encode() + ping_body,
        hashlib.sha512,
    ).hexdigest()
    v2_header = f"t={ts},v1=whk_c0a6dcde:{digest}"

    svc = PaymentService(
        db=AsyncMock(),
        gateway=MockPaymentGateway(),
        paystack_secret_key="rk_test_restricted_only",
        paystack_webhook_secret=webhook_secret,
    )

    ack = await svc.handle_paystack_webhook(
        ping_body,
        signature="legacy-from-sk-that-does-not-match-rk",
        v2_signature=v2_header,
    )
    assert ack.received is True
    assert ack.event == "ping"
    assert ack.handled is False

    with pytest.raises(InvalidWebhookSignatureError):
        await svc.handle_paystack_webhook(
            ping_body,
            signature="",
            v2_signature=f"t={ts},v1=whk_c0a6dcde:badhash",
        )


@pytest.mark.asyncio
async def test_list_banks_uses_redis_cache_and_falls_back_on_redis_error() -> None:
    gw = MockPaymentGateway()
    gw_spy = AsyncMock(wraps=gw.list_banks)
    gw.list_banks = gw_spy  # type: ignore[method-assign]  # spy on mock gateway method

    redis = AsyncMock()
    redis.get = AsyncMock(return_value=None)
    redis.set = AsyncMock(return_value=True)

    svc = PaymentService(
        db=AsyncMock(),
        gateway=gw,
        paystack_secret_key="sk_test_123",
        redis=redis,
        banks_cache_ttl_seconds=86_400,
    )

    # First call: cache miss -> calls gateway & populates Redis
    first = await svc.list_banks()
    assert len(first) == 8
    assert gw_spy.await_count == 1
    redis.set.assert_awaited_once()
    assert redis.set.await_args is not None
    cached_payload = redis.set.await_args.args[1]

    # Second call: cache hit -> does not call gateway again
    redis.get = AsyncMock(return_value=cached_payload)
    second = await svc.list_banks()
    assert second == first
    assert gw_spy.await_count == 1

    # Redis failure -> degrades gracefully to gateway
    redis.get = AsyncMock(side_effect=RuntimeError("redis down"))
    redis.set = AsyncMock(side_effect=RuntimeError("redis down"))
    third = await svc.list_banks()
    assert len(third) == 8
    assert gw_spy.await_count == 2


@pytest.mark.asyncio
async def test_get_booking_payment_summary_reconciles_pending_via_verify() -> None:
    now = datetime.now(UTC)
    customer = _make_user(role="customer")
    helper = _make_user(role="helper")
    booking = _make_booking(
        customer_id=customer.id,
        helper_id=helper.id,
        status="in_progress",
        agreed_price=7000.0,
    )
    payment = Payment(
        id=uuid.uuid4(),
        booking_id=booking.id,
        customer_id=customer.id,
        reference="UH-9247d14b-feaa8c7709",
        provider="paystack",
        currency="NGN",
        amount_kobo=700_000,
        customer_fee_kobo=20_813,
        total_charged_kobo=720_813,
        platform_commission_kobo=70_000,
        helper_payout_kobo=630_000,
        status="pending",
        authorization_url="https://checkout.paystack.com/lzrgtr7koped1ee",
        created_at=now,
        updated_at=now,
    )

    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[
            _scalar_result(customer),
            _scalar_result(booking),
            _scalar_result(payment),
            _scalar_result(None),
        ]
    )
    gw = MockPaymentGateway(
        verified_results={
            payment.reference: GatewayVerifyResult(
                reference=payment.reference,
                status="success",
                amount_kobo=720_813,
                gateway_reference="99887766",
            )
        }
    )

    svc = PaymentService(db=db, gateway=gw, paystack_secret_key="rk_test_123")
    summary = await svc.get_booking_payment_summary(booking.id, customer.id)

    assert summary.payment.status == "paid"
    assert summary.payment.gateway_reference == "99887766"
    assert summary.payment.paid_at is not None
    db.commit.assert_awaited_once()

    # Underpaid verification must NOT flip status to paid
    underpaid_payment = Payment(
        id=uuid.uuid4(),
        booking_id=booking.id,
        customer_id=customer.id,
        reference="UH-underpaid-1",
        provider="paystack",
        currency="NGN",
        amount_kobo=700_000,
        customer_fee_kobo=20_813,
        total_charged_kobo=720_813,
        platform_commission_kobo=70_000,
        helper_payout_kobo=630_000,
        status="pending",
        authorization_url="https://checkout.paystack.com/underpaid",
        created_at=now,
        updated_at=now,
    )
    db_under = AsyncMock()
    db_under.execute = AsyncMock(
        side_effect=[
            _scalar_result(customer),
            _scalar_result(booking),
            _scalar_result(underpaid_payment),
            _scalar_result(None),
        ]
    )
    gw_under = MockPaymentGateway(
        verified_results={
            underpaid_payment.reference: GatewayVerifyResult(
                reference=underpaid_payment.reference,
                status="success",
                amount_kobo=500_000,
                gateway_reference="111",
            )
        }
    )
    svc_under = PaymentService(db=db_under, gateway=gw_under, paystack_secret_key="rk_test_123")
    res_under = await svc_under.get_booking_payment_summary(booking.id, customer.id)
    assert res_under.payment.status == "pending"
    db_under.commit.assert_not_awaited()

    # Rapid second verify within 10s window is skipped by Redis NX throttle
    throttle_redis = AsyncMock()
    throttle_redis.set = AsyncMock(side_effect=[True, None])
    gw_throttle = MockPaymentGateway()
    gw_throttle_spy = AsyncMock(wraps=gw_throttle.verify_transaction)
    gw_throttle.verify_transaction = gw_throttle_spy  # type: ignore[method-assign]  # spy on mock

    db_throttle = AsyncMock()
    db_throttle.execute = AsyncMock(
        side_effect=[
            _scalar_result(customer),
            _scalar_result(booking),
            _scalar_result(underpaid_payment),
            _scalar_result(None),
            _scalar_result(customer),
            _scalar_result(booking),
            _scalar_result(underpaid_payment),
            _scalar_result(None),
        ]
    )
    svc_throttle = PaymentService(
        db=db_throttle,
        gateway=gw_throttle,
        paystack_secret_key="rk_test_123",
        redis=throttle_redis,
    )
    await svc_throttle.get_booking_payment_summary(booking.id, customer.id)
    await svc_throttle.get_booking_payment_summary(booking.id, customer.id)
    assert gw_throttle_spy.await_count == 1


@pytest.mark.asyncio
async def test_paystack_gateway_surfaces_error_message_without_data_key() -> None:
    def _handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "status": False,
                "message": "You cannot initiate third party payouts as a starter business",
            },
        )

    transport = httpx.MockTransport(_handler)
    async with httpx.AsyncClient(transport=transport) as client:
        gw = PaystackGateway(secret_key="rk_test_123", client=client)
        with pytest.raises(ExternalServiceError) as exc_info:
            await gw.initiate_transfer(
                amount_kobo=100_000,
                recipient_code="RCP_123",
                reference="UHP-test-1",
                reason="Test payout",
            )
    assert "starter business" in exc_info.value.detail


def test_settings_rejects_paystack_mock_transfers_in_production() -> None:
    from app.core.config import Settings
    from pydantic import AnyHttpUrl, PostgresDsn, RedisDsn, ValidationError

    base_db = PostgresDsn("postgresql+asyncpg://user:pass@localhost:5432/uh")
    base_redis = RedisDsn("redis://localhost:6379/0")
    secret = "x" * 40
    private_osrm = AnyHttpUrl("https://osrm.internal.example")

    # Non-production environments allow PAYSTACK_MOCK_TRANSFERS=True
    dev_settings = Settings(
        _env_file=None,
        ENVIRONMENT="development",
        DATABASE_URL=base_db,
        REDIS_URL=base_redis,
        JWT_ACCESS_SECRET=secret,
        JWT_REFRESH_SECRET=secret,
        PAYMENT_PROVIDER="paystack",
        PAYSTACK_SECRET_KEY="sk_test_123",
        PAYSTACK_MOCK_TRANSFERS=True,
        FIREBASE_CREDENTIALS_JSON='{"type":"service_account"}',
        SMS_PROVIDER="mock",
    )
    assert dev_settings.PAYSTACK_MOCK_TRANSFERS is True

    staging_settings = Settings(
        _env_file=None,
        ENVIRONMENT="staging",
        DATABASE_URL=base_db,
        REDIS_URL=base_redis,
        JWT_ACCESS_SECRET=secret,
        JWT_REFRESH_SECRET=secret,
        PAYMENT_PROVIDER="paystack",
        PAYSTACK_SECRET_KEY="sk_test_123",
        PAYSTACK_MOCK_TRANSFERS=True,
        FIREBASE_CREDENTIALS_JSON='{"type":"service_account"}',
        SMS_PROVIDER="mock",
        OSRM_BASE_URL=private_osrm,
    )
    assert staging_settings.PAYSTACK_MOCK_TRANSFERS is True

    # Production strictly blocks PAYSTACK_MOCK_TRANSFERS=True
    with pytest.raises(ValidationError, match="PAYSTACK_MOCK_TRANSFERS"):
        Settings(
            _env_file=None,
            ENVIRONMENT="production",
            DATABASE_URL=base_db,
            REDIS_URL=base_redis,
            JWT_ACCESS_SECRET=secret,
            JWT_REFRESH_SECRET=secret,
            PAYMENT_PROVIDER="paystack",
            PAYSTACK_SECRET_KEY="sk_live_123",
            PAYSTACK_MOCK_TRANSFERS=True,
            SMS_PROVIDER="termii",
            TERMII_API_KEY="termii-key",
            TERMII_SENDER_ID="UrgentHelp",
            EMAIL_PROVIDER_API_KEY="re_123",
            EMAIL_FROM_ADDRESS="noreply@urgenthelp.ng",
            PUSH_PROVIDER="fcm",
            FIREBASE_CREDENTIALS_JSON='{"type":"service_account"}',
            STORAGE_PROVIDER="s3",
            AWS_S3_BUCKET="uh-bucket",
            AWS_ACCESS_KEY_ID="AKIA123",
            AWS_SECRET_ACCESS_KEY="secret123",
            CORS_ORIGINS=["https://urgenthelp.ng"],
            OSRM_BASE_URL=private_osrm,
        )


@pytest.mark.asyncio
async def test_trigger_booking_payout_with_mock_transfers_settles_without_gateway() -> None:
    now = datetime.now(UTC)
    customer = _make_user(role="customer")
    helper = _make_user(role="helper")
    booking = Booking(
        id=uuid.uuid4(),
        customer_id=customer.id,
        helper_id=helper.id,
        category_id=uuid.uuid4(),
        status="completed",
        urgency="standard",
        duration_hours=2.0,
        matching_mode="auto",
        address="Lekki Phase 1",
        latitude=6.44,
        longitude=3.47,
        agreed_price=10_000.0,
        created_at=now,
        updated_at=now,
    )
    payment = Payment(
        id=uuid.uuid4(),
        booking_id=booking.id,
        customer_id=customer.id,
        reference="UH-mock-tx-1",
        provider="paystack",
        currency="NGN",
        amount_kobo=1_000_000,
        customer_fee_kobo=25_000,
        total_charged_kobo=1_025_000,
        platform_commission_kobo=100_000,
        helper_payout_kobo=900_000,
        status="paid",
        created_at=now,
        updated_at=now,
    )
    profile = HelperProfile(
        id=uuid.uuid4(),
        user_id=helper.id,
        paystack_recipient_code="RCP_helper_1",
    )

    def _hydrate(obj: Payout) -> None:
        obj.id = uuid.uuid4()
        obj.created_at = now
        obj.updated_at = now

    db = AsyncMock()
    db.add = MagicMock(side_effect=_hydrate)
    db.execute = AsyncMock(
        side_effect=[
            _scalar_result(None),  # no existing payout
            _scalar_result(payment),
            _scalar_result(profile),
        ]
    )
    gw = MockPaymentGateway()
    gw_spy = AsyncMock(wraps=gw.initiate_transfer)
    gw.initiate_transfer = gw_spy  # type: ignore[method-assign]  # spy on mock

    svc = PaymentService(
        db=db,
        gateway=gw,
        paystack_secret_key="sk_test_123",
        mock_transfers=True,
    )
    payout_res = await svc.trigger_booking_payout(booking)

    assert payout_res.status == "success"
    assert payout_res.transfer_code is not None
    assert payout_res.transfer_code.startswith("TRF_mock_")
    assert payout_res.settled_at is not None
    assert payout_res.failure_reason is None
    assert payout_res.amount_kobo == 900_000
    gw_spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_retry_failed_payout_refreshes_recipient_and_notifies_helper() -> None:
    now = datetime.now(UTC)
    helper_id = uuid.uuid4()
    booking_id = uuid.uuid4()
    old_ref = "UHP-old-ref-111"
    failed_payout = Payout(
        id=uuid.uuid4(),
        payment_id=uuid.uuid4(),
        booking_id=booking_id,
        helper_id=helper_id,
        recipient_code="RCP_old",
        amount_kobo=1_800_000,
        transfer_reference=old_ref,
        transfer_code=None,
        status="failed",
        failure_reason="[EXTERNAL_SERVICE_ERROR] starter business",
        settled_at=None,
        created_at=now,
        updated_at=now,
    )
    updated_profile = HelperProfile(
        id=uuid.uuid4(),
        user_id=helper_id,
        paystack_recipient_code="RCP_updated_new",
    )

    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[
            _scalar_result(failed_payout),
            _scalar_result(updated_profile),
        ]
    )
    notif_mock = AsyncMock()
    svc = PaymentService(
        db=db,
        gateway=MockPaymentGateway(),
        paystack_secret_key="sk_test_123",
        notification_service=notif_mock,
        mock_transfers=True,
    )

    retried = await svc.retry_failed_payout(failed_payout.id)
    assert retried.status == "success"
    assert retried.transfer_reference != old_ref
    assert failed_payout.recipient_code == "RCP_updated_new"
    assert retried.failure_reason is None
    assert retried.settled_at is not None
    notif_mock.notify_user.assert_awaited_once()
    call_kwargs = notif_mock.notify_user.call_args.kwargs
    assert call_kwargs["event_type"] == "payout.released"
    assert call_kwargs["user_id"] == helper_id

    # Non-failed payout cannot be retried -> BookingStateError
    db_state = AsyncMock()
    db_state.execute = AsyncMock(return_value=_scalar_result(failed_payout))
    svc_state = PaymentService(
        db=db_state,
        gateway=MockPaymentGateway(),
        paystack_secret_key="sk_test_123",
    )
    with pytest.raises(BookingStateError):
        await svc_state.retry_failed_payout(failed_payout.id)

    # Missing payout -> PaymentNotFoundError
    db_missing = AsyncMock()
    db_missing.execute = AsyncMock(return_value=_scalar_result(None))
    svc_missing = PaymentService(
        db=db_missing,
        gateway=MockPaymentGateway(),
        paystack_secret_key="sk_test_123",
    )
    with pytest.raises(PaymentNotFoundError):
        await svc_missing.retry_failed_payout(uuid.uuid4())


@pytest.mark.asyncio
async def test_sync_payout_status_reconciles_success_failed_and_pending() -> None:
    from app.modules.payments.gateway import GatewayTransferVerifyResult

    now = datetime.now(UTC)
    helper_id = uuid.uuid4()
    booking_id = uuid.uuid4()

    # 1. Mock transfers mode settles stuck processing payout -> success + notifies helper
    stuck_mock = Payout(
        id=uuid.uuid4(),
        payment_id=uuid.uuid4(),
        booking_id=booking_id,
        helper_id=helper_id,
        recipient_code="RCP_1",
        amount_kobo=1_440_000,
        transfer_reference="UHP-stuck-1",
        transfer_code="TRF_mock_old",
        status="processing",
        failure_reason=None,
        settled_at=None,
        created_at=now,
        updated_at=now,
    )
    db_mock = AsyncMock()
    db_mock.execute = AsyncMock(return_value=_scalar_result(stuck_mock))
    notif_mock = AsyncMock()
    svc_mock = PaymentService(
        db=db_mock,
        gateway=MockPaymentGateway(),
        paystack_secret_key="sk_test_123",
        notification_service=notif_mock,
        mock_transfers=True,
    )
    synced_ok = await svc_mock.sync_payout_status(stuck_mock.id)
    assert synced_ok.status == "success"
    assert synced_ok.settled_at is not None
    notif_mock.notify_user.assert_awaited_once()

    # 2. Gateway reports reversed/failed -> flips processing -> failed with reason (unlocks retry)
    stuck_fail = Payout(
        id=uuid.uuid4(),
        payment_id=uuid.uuid4(),
        booking_id=uuid.uuid4(),
        helper_id=helper_id,
        recipient_code="RCP_1",
        amount_kobo=900_000,
        transfer_reference="UHP-stuck-2",
        transfer_code="TRF_real_2",
        status="processing",
        failure_reason=None,
        settled_at=None,
        created_at=now,
        updated_at=now,
    )
    db_fail = AsyncMock()
    db_fail.execute = AsyncMock(return_value=_scalar_result(stuck_fail))
    gw_fail = MockPaymentGateway(
        verified_transfers={
            "UHP-stuck-2": GatewayTransferVerifyResult(
                reference="UHP-stuck-2",
                status="reversed",
                transfer_code="TRF_real_2",
                failure_reason="NIP bank reversal",
            )
        }
    )
    svc_fail = PaymentService(
        db=db_fail,
        gateway=gw_fail,
        paystack_secret_key="sk_test_123",
    )
    synced_fail = await svc_fail.sync_payout_status(stuck_fail.id)
    assert synced_fail.status == "failed"
    assert synced_fail.failure_reason == "NIP bank reversal"

    # 3. Gateway still pending -> stays processing
    stuck_pending = Payout(
        id=uuid.uuid4(),
        payment_id=uuid.uuid4(),
        booking_id=uuid.uuid4(),
        helper_id=helper_id,
        recipient_code="RCP_1",
        amount_kobo=900_000,
        transfer_reference="UHP-stuck-3",
        transfer_code="TRF_real_3",
        status="processing",
        failure_reason=None,
        settled_at=None,
        created_at=now,
        updated_at=now,
    )
    db_pend = AsyncMock()
    db_pend.execute = AsyncMock(return_value=_scalar_result(stuck_pending))
    gw_pend = MockPaymentGateway(
        verified_transfers={
            "UHP-stuck-3": GatewayTransferVerifyResult(
                reference="UHP-stuck-3",
                status="pending",
                transfer_code="TRF_real_3",
            )
        }
    )
    svc_pend = PaymentService(
        db=db_pend,
        gateway=gw_pend,
        paystack_secret_key="sk_test_123",
    )
    synced_pend = await svc_pend.sync_payout_status(stuck_pending.id)
    assert synced_pend.status == "processing"

    # 4. Already settled payout cannot be synced -> BookingStateError
    db_done = AsyncMock()
    db_done.execute = AsyncMock(return_value=_scalar_result(stuck_mock))
    svc_done = PaymentService(
        db=db_done,
        gateway=MockPaymentGateway(),
        paystack_secret_key="sk_test_123",
    )
    with pytest.raises(BookingStateError):
        await svc_done.sync_payout_status(stuck_mock.id)

    # 5. Missing payout -> PaymentNotFoundError
    db_missing = AsyncMock()
    db_missing.execute = AsyncMock(return_value=_scalar_result(None))
    svc_missing = PaymentService(
        db=db_missing,
        gateway=MockPaymentGateway(),
        paystack_secret_key="sk_test_123",
    )
    with pytest.raises(PaymentNotFoundError):
        await svc_missing.sync_payout_status(uuid.uuid4())


@pytest.mark.asyncio
async def test_settle_en_route_cancellation_queues_compensation_and_enforces_cap() -> None:
    from datetime import timedelta

    customer = _make_user(role="customer")
    helper = _make_user(role="helper")
    profile = HelperProfile(
        id=uuid.uuid4(),
        user_id=helper.id,
        paystack_recipient_code="RCP_comp_1",
    )
    booking = _make_booking(
        customer_id=customer.id,
        helper_id=helper.id,
        status="cancelled",
        agreed_price=15_000.0,
    )
    now = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)

    def _assign_pk(obj: object) -> None:
        if isinstance(obj, Payout):
            obj.id = obj.id or uuid.uuid4()
            obj.created_at = obj.created_at or now
            obj.updated_at = obj.updated_at or now

    # 1. Under monthly cap (0 recent compensations) -> auto-release scheduled in 2h
    payment1 = Payment(
        id=uuid.uuid4(),
        booking_id=booking.id,
        customer_id=customer.id,
        reference="UH-comp-1",
        provider="paystack",
        currency="NGN",
        amount_kobo=1_500_000,
        customer_fee_kobo=32_995,
        total_charged_kobo=1_532_995,
        platform_commission_kobo=150_000,
        helper_payout_kobo=1_350_000,
        status="paid",
        paid_at=now - timedelta(minutes=15),
        created_at=now - timedelta(minutes=15),
        updated_at=now - timedelta(minutes=15),
    )
    gw1 = MockPaymentGateway()
    db1 = AsyncMock()
    db1.add = MagicMock(side_effect=_assign_pk)
    db1.execute = AsyncMock(
        side_effect=[
            _scalar_result(payment1),  # paid payment
            _scalar_result(None),  # no existing payout
            _scalar_result(profile),  # helper profile
            _scalar_result(0),  # recent compensation count
        ]
    )
    svc1 = PaymentService(
        db=db1,
        gateway=gw1,
        paystack_secret_key="sk_test_123",
        compensation_delay_hours=2,
        compensation_monthly_cap=2,
    )
    settled1 = await svc1.settle_en_route_cancellation(
        booking,
        refund_kobo=1_050_000,
        helper_compensation_kobo=300_000,
        platform_fee_kobo=150_000,
        now_utc=now,
    )
    assert settled1 is not None
    pay_detail1, payout1 = settled1
    assert pay_detail1.status == "partially_refunded"
    assert pay_detail1.refunded_amount_kobo == 1_050_000
    assert pay_detail1.cancellation_fee_kobo == 450_000
    assert pay_detail1.platform_commission_kobo == 150_000
    assert pay_detail1.helper_payout_kobo == 300_000
    assert gw1.refunds == [{"transaction_reference": "UH-comp-1", "amount_kobo": 1_050_000}]
    assert payout1 is not None
    assert payout1.payout_type == "cancellation_compensation"
    assert payout1.status == "pending"
    assert payout1.amount_kobo == 300_000
    assert payout1.requires_review is False
    assert payout1.scheduled_release_at == now + timedelta(hours=2)

    # 2. At monthly cap (2 recent compensations) -> customer refunded, helper held for review
    payment2 = Payment(
        id=uuid.uuid4(),
        booking_id=booking.id,
        customer_id=customer.id,
        reference="UH-comp-2",
        provider="paystack",
        currency="NGN",
        amount_kobo=1_500_000,
        customer_fee_kobo=32_995,
        total_charged_kobo=1_532_995,
        platform_commission_kobo=150_000,
        helper_payout_kobo=1_350_000,
        status="paid",
        paid_at=now - timedelta(minutes=15),
        created_at=now - timedelta(minutes=15),
        updated_at=now - timedelta(minutes=15),
    )
    gw2 = MockPaymentGateway()
    db2 = AsyncMock()
    db2.add = MagicMock(side_effect=_assign_pk)
    db2.execute = AsyncMock(
        side_effect=[
            _scalar_result(payment2),
            _scalar_result(None),
            _scalar_result(profile),
            _scalar_result(2),  # cap hit!
        ]
    )
    svc2 = PaymentService(
        db=db2,
        gateway=gw2,
        paystack_secret_key="sk_test_123",
        compensation_delay_hours=2,
        compensation_monthly_cap=2,
    )
    settled2 = await svc2.settle_en_route_cancellation(
        booking,
        refund_kobo=1_050_000,
        helper_compensation_kobo=300_000,
        platform_fee_kobo=150_000,
        now_utc=now,
    )
    assert settled2 is not None
    _, payout2 = settled2
    assert payout2 is not None
    assert payout2.requires_review is True
    assert gw2.refunds == [{"transaction_reference": "UH-comp-2", "amount_kobo": 1_050_000}]

    # 3. Webhook refund.processed preserves partially_refunded status
    db_wh = AsyncMock()
    db_wh.execute = AsyncMock(return_value=_scalar_result(payment1))
    svc_wh = PaymentService(db=db_wh, gateway=MockPaymentGateway(), paystack_secret_key="sk_test")
    handled = await svc_wh._handle_refund_processed({"transaction_reference": "UH-comp-1"})
    assert handled is True
    assert payment1.status == "partially_refunded"


@pytest.mark.asyncio
async def test_release_due_compensation_payouts_dispatches_and_notifies() -> None:
    from datetime import timedelta

    helper = _make_user(role="helper")
    profile = HelperProfile(
        id=uuid.uuid4(),
        user_id=helper.id,
        paystack_recipient_code="RCP_updated",
    )
    now = datetime(2026, 12, 23, 15, 0, tzinfo=UTC)
    due_payout = Payout(
        id=uuid.uuid4(),
        payment_id=uuid.uuid4(),
        booking_id=uuid.uuid4(),
        helper_id=helper.id,
        payout_type="cancellation_compensation",
        recipient_code="RCP_old",
        amount_kobo=300_000,
        transfer_reference="UHC-due-1",
        status="pending",
        scheduled_release_at=now - timedelta(minutes=5),
        requires_review=False,
        created_at=now - timedelta(hours=2),
        updated_at=now - timedelta(hours=2),
    )

    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[
            _scalars_result([due_payout]),
            _scalar_result(profile),
        ]
    )
    notif = AsyncMock()
    svc = PaymentService(
        db=db,
        gateway=MockPaymentGateway(),
        paystack_secret_key="sk_test_123",
        notification_service=notif,
        mock_transfers=True,
    )
    released = await svc.release_due_compensation_payouts(now_utc=now)
    assert released == 1
    assert due_payout.recipient_code == "RCP_updated"
    assert due_payout.status == "success"
    assert due_payout.settled_at is not None
    notif.notify_user.assert_awaited_once()
    assert notif.notify_user.await_args is not None
    assert notif.notify_user.await_args.kwargs["title"] == "Compensation Paid!"
    assert "3,000.00" in notif.notify_user.await_args.kwargs["body"]


@pytest.mark.asyncio
async def test_initiate_booking_payment_reuses_fresh_pending_checkout_and_skips_stale() -> None:
    from datetime import timedelta

    customer = _make_user(role="customer")
    helper = _make_user(role="helper")
    booking = _make_booking(customer_id=customer.id, helper_id=helper.id, status="accepted")
    now = datetime.now(UTC)

    fresh_pending = Payment(
        id=uuid.uuid4(),
        booking_id=booking.id,
        customer_id=customer.id,
        reference="UH-fresh-pending",
        provider="paystack",
        currency="NGN",
        amount_kobo=800_000,
        customer_fee_kobo=22_335,
        total_charged_kobo=822_335,
        platform_commission_kobo=80_000,
        helper_payout_kobo=720_000,
        status="pending",
        authorization_url="https://checkout.paystack.com/acc_fresh_123",
        created_at=now - timedelta(minutes=3),
    )
    stale_pending = Payment(
        id=uuid.uuid4(),
        booking_id=booking.id,
        customer_id=customer.id,
        reference="UH-stale-pending",
        provider="paystack",
        currency="NGN",
        amount_kobo=800_000,
        customer_fee_kobo=22_335,
        total_charged_kobo=822_335,
        platform_commission_kobo=80_000,
        helper_payout_kobo=720_000,
        status="pending",
        authorization_url="https://checkout.paystack.com/acc_stale_456",
        created_at=now - timedelta(minutes=30),
    )

    def _assign_pk(obj: object) -> None:
        if isinstance(obj, Payment):
            obj.id = uuid.uuid4()

    db = AsyncMock()
    db.add = MagicMock(side_effect=_assign_pk)
    db.execute = AsyncMock(
        side_effect=[
            # 1. Fresh pending -> reused without calling gateway
            _scalar_result(customer),
            _scalar_result(booking),
            _scalar_result(fresh_pending),
            # 2. Stale pending -> mints a new checkout reference
            _scalar_result(customer),
            _scalar_result(booking),
            _scalar_result(stale_pending),
        ]
    )
    gw = MockPaymentGateway()
    svc = PaymentService(db=db, gateway=gw, paystack_secret_key="sk_test_123")

    reused = await svc.initiate_booking_payment(customer.id, booking.id)
    assert reused.payment_id == fresh_pending.id
    assert reused.reference == "UH-fresh-pending"
    assert reused.access_code == "acc_fresh_123"
    assert len(gw.initialized) == 0

    minted = await svc.initiate_booking_payment(customer.id, booking.id)
    assert minted.reference != stale_pending.reference
    assert len(gw.initialized) == 1


@pytest.mark.asyncio
async def test_webhook_and_verify_auto_refund_duplicate_paid_charge_on_unique_violation() -> None:
    from app.modules.payments.gateway import GatewayVerifyResult
    from sqlalchemy.exc import IntegrityError

    booking_id = uuid.uuid4()
    customer_id = uuid.uuid4()
    dup_payment_webhook = Payment(
        id=uuid.uuid4(),
        booking_id=booking_id,
        customer_id=customer_id,
        reference="UH-dup-webhook-ref",
        provider="paystack",
        currency="NGN",
        amount_kobo=800_000,
        customer_fee_kobo=22_335,
        total_charged_kobo=822_335,
        platform_commission_kobo=80_000,
        helper_payout_kobo=720_000,
        status="pending",
        authorization_url="https://checkout.paystack.com/acc_dup_1",
    )

    unique_err = IntegrityError(
        "UPDATE payments SET status='paid'",
        {},
        Exception('duplicate key value violates unique constraint "uq_payments_paid_booking"'),
    )

    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[
            _scalar_result(dup_payment_webhook),  # _handle_charge_success lock
            _scalar_result(dup_payment_webhook),  # _handle_duplicate_paid_charge re-fetch
        ]
    )
    db.commit = AsyncMock(side_effect=[unique_err, None])

    gw = MockPaymentGateway()
    notif = AsyncMock()
    svc = PaymentService(
        db=db,
        gateway=gw,
        paystack_secret_key="sk_test_123",
        notification_service=notif,
    )

    handled = await svc._handle_charge_success(
        {"reference": dup_payment_webhook.reference, "amount": 822_335, "id": 999001}
    )
    assert handled is True
    assert dup_payment_webhook.status == "refunded"
    assert dup_payment_webhook.refunded_amount_kobo == 822_335
    assert dup_payment_webhook.refunded_at is not None
    assert gw.refunds == [{"transaction_reference": "UH-dup-webhook-ref", "amount_kobo": 822_335}]
    notif.notify_user.assert_not_awaited()

    # Now verify _reconcile_pending_payment handles IntegrityError + failed auto-refund safely
    dup_payment_verify = Payment(
        id=uuid.uuid4(),
        booking_id=booking_id,
        customer_id=customer_id,
        reference="UH-dup-verify-ref",
        provider="paystack",
        currency="NGN",
        amount_kobo=800_000,
        customer_fee_kobo=22_335,
        total_charged_kobo=822_335,
        platform_commission_kobo=80_000,
        helper_payout_kobo=720_000,
        status="pending",
        authorization_url="https://checkout.paystack.com/acc_dup_2",
    )
    from app.modules.payments.gateway import GatewayRefundResult

    class _FailingRefundGateway(MockPaymentGateway):
        async def refund_transaction(
            self,
            *,
            transaction_reference: str,
            amount_kobo: int | None = None,
        ) -> GatewayRefundResult:
            raise RuntimeError("Paystack refund 503")

    failing_gw = _FailingRefundGateway()
    failing_gw.verified_results["UH-dup-verify-ref"] = GatewayVerifyResult(
        reference="UH-dup-verify-ref",
        status="success",
        amount_kobo=822_335,
        gateway_reference="999002",
    )

    db2 = AsyncMock()
    db2.execute = AsyncMock(side_effect=[_scalar_result(dup_payment_verify)])
    db2.commit = AsyncMock(side_effect=[unique_err, None])

    svc2 = PaymentService(
        db=db2,
        gateway=failing_gw,
        paystack_secret_key="sk_test_123",
        notification_service=notif,
    )
    await svc2._reconcile_pending_payment(dup_payment_verify)
    assert dup_payment_verify.status == "failed"
    assert dup_payment_verify.gateway_reference == "999002"
    notif.notify_user.assert_not_awaited()
