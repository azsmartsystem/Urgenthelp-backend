"""Payments module service — per-booking checkout, webhook processing, payouts, and refunds.

No HTTP awareness here. Receives typed inputs, returns typed outputs.
"""

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import cast
from urllib.parse import urlparse

import redis.asyncio as aioredis
import structlog
from app.core.exceptions import (
    BookingNotFoundError,
    BookingStateError,
    ForbiddenError,
    HelperPayoutAccountRequiredError,
    InactiveUserError,
    InvalidWebhookSignatureError,
    PaymentAlreadyCompletedError,
    PaymentFailedError,
    PaymentNotFoundError,
    PaymentRequiredError,
    UserNotFoundError,
)
from app.modules.bookings.model import Booking
from app.modules.helpers.model import HelperProfile
from app.modules.notifications.service import NotificationService
from app.modules.payments.gateway import (
    MockPaymentGateway,
    PaymentGateway,
    calculate_customer_checkout_amounts,
    is_paystack_webhook_event,
    verify_paystack_signature,
    verify_paystack_v2_signature,
)
from app.modules.payments.model import Payment, Payout
from app.modules.payments.schemas import (
    BankResponse,
    BookingPaymentSummaryResponse,
    HelperBankAccountResponse,
    InitiatePaymentResponse,
    PaginatedPayoutsResponse,
    PaymentDetailResponse,
    PaymentProvider,
    PaymentStatus,
    PayoutResponse,
    PayoutStatus,
    PayoutType,
    SetHelperBankAccountRequest,
    WebhookAckResponse,
)
from app.modules.users.model import User
from sqlalchemy import case, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

logger = structlog.get_logger(__name__)

_PAYABLE_BOOKING_STATUSES: frozenset[str] = frozenset({"accepted", "en_route", "in_progress"})
_BANKS_CACHE_KEY = "paystack:banks:ngn"
_VERIFY_THROTTLE_PREFIX = "paystack:verify:throttle:"
_VERIFY_THROTTLE_SECONDS = 10
_PENDING_PAYMENT_REUSE_TTL = timedelta(minutes=15)
_WEBHOOK_PING_EVENTS: frozenset[str] = frozenset({"ping", "webhook.ping", "webhook.test"})


def _extract_paystack_access_code(authorization_url: str) -> str:
    """Extract Paystack checkout access_code from https://checkout.paystack.com/<code>."""
    parsed = urlparse(authorization_url)
    host = (parsed.hostname or "").lower()
    segments = [seg for seg in parsed.path.split("/") if seg]
    if host.endswith("paystack.com") and len(segments) == 1 and segments[0] != "mock":
        return segments[0]
    return ""


def _is_unique_paid_booking_violation(exc: IntegrityError) -> bool:
    """Return True if an IntegrityError originated from uq_payments_paid_booking."""
    msg = str(exc.orig or exc).lower()
    return "uq_payments_paid_booking" in msg or (
        "unique" in msg and "payments" in msg and "booking_id" in msg
    )


class PaymentService:
    """Encapsulates direct per-booking escrow payments, Paystack webhooks, and helper payouts."""

    def __init__(
        self,
        db: AsyncSession,
        gateway: PaymentGateway,
        *,
        paystack_secret_key: str,
        paystack_webhook_secret: str | None = None,
        commission_rate: float = 0.10,
        redis: aioredis.Redis | None = None,
        banks_cache_ttl_seconds: int = 86_400,
        notification_service: NotificationService | None = None,
        mock_transfers: bool = False,
        compensation_delay_hours: int = 2,
        compensation_monthly_cap: int = 2,
    ) -> None:
        self._db = db
        self._gateway = gateway
        self._paystack_secret_key = paystack_secret_key
        self._paystack_webhook_secret = paystack_webhook_secret
        self._commission_rate = commission_rate
        self._redis = redis
        self._banks_cache_ttl_seconds = banks_cache_ttl_seconds
        self._notification_service = notification_service
        self._mock_transfers = mock_transfers
        self._compensation_delay_hours = compensation_delay_hours
        self._compensation_monthly_cap = compensation_monthly_cap

    async def _notify_payment_received(self, payment: Payment) -> None:
        if self._notification_service is None:
            return
        service_ngn = round(payment.amount_kobo / 100.0, 2)
        fee_ngn = round(payment.customer_fee_kobo / 100.0, 2)
        total_ngn = round(payment.total_charged_kobo / 100.0, 2)
        helper_payout_ngn = round(payment.helper_payout_kobo / 100.0, 2)
        payload_data = {
            "event": "payment.received",
            "booking_id": str(payment.booking_id),
            "payment_id": str(payment.id),
        }
        try:
            customer_body = (
                f"Your payment of NGN {total_ngn:,.2f} "
                f"(NGN {service_ngn:,.2f} service + NGN {fee_ngn:,.2f} checkout fee) "
                "is confirmed in escrow."
                if fee_ngn > 0
                else f"Your payment of NGN {total_ngn:,.2f} has been confirmed in escrow."
            )
            await self._notification_service.notify_user(
                user_id=payment.customer_id,
                event_type="payment.received",
                title="Payment Received",
                body=customer_body,
                data=payload_data,
                commit=True,
            )
        except Exception as exc:
            logger.warning(
                "payment_received_customer_notification_failed",
                payment_id=str(payment.id),
                error=str(exc),
            )

        try:
            booking = await self._db.get(Booking, payment.booking_id)
            if booking is not None and booking.helper_id is not None:
                await self._notification_service.notify_user(
                    user_id=booking.helper_id,
                    event_type="payment.received",
                    title="Escrow Funded — Ready to Go!",
                    body=(
                        f"Customer funded NGN {service_ngn:,.2f} in escrow. "
                        f"Your payout on completion will be NGN {helper_payout_ngn:,.2f} "
                        "(after 10% platform fee). You can head over to the job now."
                    ),
                    data=payload_data,
                    commit=True,
                )
        except Exception as exc:
            logger.warning(
                "payment_received_helper_notification_failed",
                payment_id=str(payment.id),
                error=str(exc),
            )

    # ─── Helpers ──────────────────────────────────────────────────────────────

    async def _get_active_user(
        self,
        user_id: uuid.UUID,
        *,
        required_role: str | None = None,
    ) -> User:
        result = await self._db.execute(select(User).where(User.id == user_id))
        user = result.scalar_one_or_none()
        if user is None:
            raise UserNotFoundError(context={"user_id": str(user_id)})
        if not user.is_active:
            raise InactiveUserError(context={"user_id": str(user_id)})
        if required_role == "customer":
            if user.role == "admin":
                raise ForbiddenError(
                    detail="Only customer accounts can perform this action.",
                    context={"user_id": str(user_id), "role": user.role},
                )
        elif required_role == "helper":
            if user.role == "admin":
                raise ForbiddenError(
                    detail="Only helper accounts can perform this action.",
                    context={"user_id": str(user_id), "role": user.role},
                )
            if user.role != "helper":
                profile_res = await self._db.execute(
                    select(HelperProfile.id).where(HelperProfile.user_id == user.id)
                )
                profile_id: object = profile_res.scalar_one_or_none()
                if not isinstance(profile_id, uuid.UUID):
                    raise ForbiddenError(
                        detail="Only helper accounts can perform this action.",
                        context={"user_id": str(user_id), "role": user.role},
                    )
        elif required_role is not None and user.role != required_role:
            raise ForbiddenError(
                detail=f"Only {required_role} accounts can perform this action.",
                context={"user_id": str(user_id), "role": user.role},
            )
        return user

    @staticmethod
    def _to_payment_detail(payment: Payment) -> PaymentDetailResponse:
        return PaymentDetailResponse(
            id=payment.id,
            booking_id=payment.booking_id,
            customer_id=payment.customer_id,
            reference=payment.reference,
            provider=cast(PaymentProvider, payment.provider),
            currency=payment.currency,
            status=cast(PaymentStatus, payment.status),
            amount_kobo=payment.amount_kobo,
            customer_fee_kobo=payment.customer_fee_kobo,
            total_charged_kobo=payment.total_charged_kobo,
            platform_commission_kobo=payment.platform_commission_kobo,
            helper_payout_kobo=payment.helper_payout_kobo,
            refunded_amount_kobo=int(payment.refunded_amount_kobo or 0),
            cancellation_fee_kobo=int(payment.cancellation_fee_kobo or 0),
            authorization_url=payment.authorization_url,
            gateway_reference=payment.gateway_reference,
            paid_at=payment.paid_at,
            refunded_at=payment.refunded_at,
            created_at=payment.created_at,
            updated_at=payment.updated_at,
        )

    @staticmethod
    def _to_payout_response(payout: Payout) -> PayoutResponse:
        raw_type = payout.payout_type or "job_settlement"
        return PayoutResponse(
            id=payout.id,
            payment_id=payout.payment_id,
            booking_id=payout.booking_id,
            helper_id=payout.helper_id,
            payout_type=cast(PayoutType, raw_type),
            amount_kobo=payout.amount_kobo,
            amount_ngn=round(payout.amount_kobo / 100.0, 2),
            transfer_reference=payout.transfer_reference,
            transfer_code=payout.transfer_code,
            status=cast(PayoutStatus, payout.status),
            scheduled_release_at=payout.scheduled_release_at,
            requires_review=bool(payout.requires_review),
            failure_reason=payout.failure_reason,
            settled_at=payout.settled_at,
            created_at=payout.created_at,
            updated_at=payout.updated_at,
        )

    # ─── Bank Accounts ────────────────────────────────────────────────────────

    async def list_banks(self) -> list[BankResponse]:
        """List supported Nigerian banks, cached in Redis when available."""
        if self._redis is not None:
            try:
                cached = await self._redis.get(_BANKS_CACHE_KEY)
                if isinstance(cached, str) and cached:
                    raw_items: object = json.loads(cached)
                    if isinstance(raw_items, list):
                        parsed_banks = [
                            BankResponse.model_validate(item)
                            for item in raw_items
                            if isinstance(item, dict)
                        ]
                        if parsed_banks:
                            return parsed_banks
            except Exception as exc:
                logger.warning("banks_cache_read_failed", error=str(exc))

        banks = await self._gateway.list_banks()
        responses = [BankResponse(name=b.name, code=b.code, slug=b.slug) for b in banks]

        if self._redis is not None and responses:
            try:
                serialized = json.dumps([item.model_dump() for item in responses])
                await self._redis.set(
                    _BANKS_CACHE_KEY,
                    serialized,
                    ex=self._banks_cache_ttl_seconds,
                )
            except Exception as exc:
                logger.warning("banks_cache_write_failed", error=str(exc))

        return responses

    async def set_helper_bank_account(
        self,
        helper_id: uuid.UUID,
        payload: SetHelperBankAccountRequest,
    ) -> HelperBankAccountResponse:
        """Verify a helper's Nigerian NUBAN bank account and register a transfer recipient."""
        await self._get_active_user(helper_id, required_role="helper")
        resolved = await self._gateway.resolve_bank_account(
            account_number=payload.account_number,
            bank_code=payload.bank_code,
        )
        recipient_code = await self._gateway.create_transfer_recipient(
            name=resolved.account_name,
            account_number=resolved.account_number,
            bank_code=payload.bank_code,
        )

        res = await self._db.execute(
            select(HelperProfile).where(HelperProfile.user_id == helper_id)
        )
        profile = res.scalar_one_or_none()
        if profile is None:
            profile = HelperProfile(user_id=helper_id)
            self._db.add(profile)

        profile.bank_code = payload.bank_code
        profile.bank_name = payload.bank_name
        profile.account_number_last4 = resolved.account_number[-4:]
        profile.account_name = resolved.account_name
        profile.paystack_recipient_code = recipient_code

        await self._db.commit()
        await self._db.refresh(profile)

        logger.info(
            "helper_bank_account_verified",
            helper_id=str(helper_id),
            bank_code=payload.bank_code,
            account_last4=profile.account_number_last4,
        )
        return HelperBankAccountResponse(
            is_verified=True,
            bank_code=profile.bank_code,
            bank_name=profile.bank_name,
            account_number_last4=profile.account_number_last4,
            account_name=profile.account_name,
        )

    async def get_helper_bank_account(self, helper_id: uuid.UUID) -> HelperBankAccountResponse:
        """Return the helper's masked payout bank account verification status."""
        await self._get_active_user(helper_id, required_role="helper")
        res = await self._db.execute(
            select(HelperProfile).where(HelperProfile.user_id == helper_id)
        )
        profile = res.scalar_one_or_none()
        if profile is None or not profile.paystack_recipient_code:
            return HelperBankAccountResponse(is_verified=False)

        return HelperBankAccountResponse(
            is_verified=True,
            bank_code=profile.bank_code,
            bank_name=profile.bank_name,
            account_number_last4=profile.account_number_last4,
            account_name=profile.account_name,
        )

    # ─── Checkout Initiation ──────────────────────────────────────────────────

    async def initiate_booking_payment(
        self,
        customer_id: uuid.UUID,
        booking_id: uuid.UUID,
    ) -> InitiatePaymentResponse:
        """Initialize Paystack checkout for a booking in accepted, en_route, or in_progress."""
        customer = await self._get_active_user(customer_id, required_role="customer")
        booking_res = await self._db.execute(
            select(Booking).where(Booking.id == booking_id).with_for_update()
        )
        booking = booking_res.scalar_one_or_none()
        if booking is None:
            raise BookingNotFoundError(context={"booking_id": str(booking_id)})
        if booking.customer_id != customer_id:
            raise ForbiddenError(
                detail="Only the booking customer can initiate payment.",
                context={"booking_id": str(booking_id), "user_id": str(customer_id)},
            )
        if booking.status not in _PAYABLE_BOOKING_STATUSES:
            raise BookingStateError(
                detail=(
                    "Payment can only be initiated while booking is 'accepted', "
                    f"'en_route', or 'in_progress' (current: '{booking.status}')."
                ),
                context={"booking_id": str(booking_id), "current": booking.status},
            )

        existing_res = await self._db.execute(
            select(Payment)
            .where(
                Payment.booking_id == booking_id,
                Payment.status.in_(("paid", "pending")),
            )
            .order_by(
                case((Payment.status == "paid", 0), else_=1),
                Payment.created_at.desc(),
                Payment.id.desc(),
            )
            .limit(1)
        )
        existing_payment = existing_res.scalar_one_or_none()
        if existing_payment is not None and existing_payment.status == "paid":
            raise PaymentAlreadyCompletedError(context={"booking_id": str(booking_id)})

        agreed_ngn = (
            booking.agreed_price if booking.agreed_price is not None else booking.recommended_price
        )
        if agreed_ngn is None or agreed_ngn <= 0:
            raise PaymentFailedError(
                detail="Booking does not have a valid agreed price for payment.",
                context={"booking_id": str(booking_id)},
            )

        agreed_kobo = round(agreed_ngn * 100)
        amounts = calculate_customer_checkout_amounts(
            agreed_kobo,
            commission_rate=self._commission_rate,
        )

        # Reuse a fresh, matching pending checkout session to prevent multi-tab duplicate charges.
        if (
            existing_payment is not None
            and existing_payment.status == "pending"
            and existing_payment.amount_kobo == amounts.agreed_amount_kobo
            and existing_payment.authorization_url
            and (
                "/mock/" not in existing_payment.authorization_url
                or isinstance(self._gateway, MockPaymentGateway)
            )
        ):
            raw_created: object = existing_payment.created_at
            if isinstance(raw_created, datetime):
                created_utc = (
                    raw_created
                    if raw_created.tzinfo is not None
                    else raw_created.replace(tzinfo=UTC)
                )
                if datetime.now(UTC) - created_utc <= _PENDING_PAYMENT_REUSE_TTL:
                    logger.info(
                        "booking_payment_reused_pending",
                        payment_id=str(existing_payment.id),
                        booking_id=str(booking.id),
                        reference=existing_payment.reference,
                    )
                    return InitiatePaymentResponse(
                        payment_id=existing_payment.id,
                        booking_id=existing_payment.booking_id,
                        reference=existing_payment.reference,
                        provider=cast(PaymentProvider, existing_payment.provider),
                        currency=existing_payment.currency,
                        status=cast(PaymentStatus, existing_payment.status),
                        authorization_url=existing_payment.authorization_url,
                        access_code=_extract_paystack_access_code(
                            existing_payment.authorization_url
                        ),
                        amount_kobo=existing_payment.amount_kobo,
                        customer_fee_kobo=existing_payment.customer_fee_kobo,
                        total_charged_kobo=existing_payment.total_charged_kobo,
                        amount_ngn=round(existing_payment.amount_kobo / 100.0, 2),
                        customer_fee_ngn=round(existing_payment.customer_fee_kobo / 100.0, 2),
                        total_charged_ngn=round(existing_payment.total_charged_kobo / 100.0, 2),
                    )
        reference = f"UH-{booking.id.hex[:8]}-{uuid.uuid4().hex[:10]}"
        payer_email = customer.email or f"{customer.phone}@urgenthelp.local"

        init_result = await self._gateway.initialize_transaction(
            email=payer_email,
            amount_kobo=amounts.total_charged_kobo,
            reference=reference,
            metadata={
                "booking_id": str(booking.id),
                "customer_id": str(customer.id),
            },
        )

        payment = Payment(
            booking_id=booking.id,
            customer_id=customer.id,
            reference=init_result.reference,
            provider="paystack",
            currency="NGN",
            amount_kobo=amounts.agreed_amount_kobo,
            customer_fee_kobo=amounts.customer_fee_kobo,
            total_charged_kobo=amounts.total_charged_kobo,
            platform_commission_kobo=amounts.platform_commission_kobo,
            helper_payout_kobo=amounts.helper_payout_kobo,
            status="pending",
            authorization_url=init_result.authorization_url,
        )
        self._db.add(payment)
        await self._db.commit()
        await self._db.refresh(payment)

        logger.info(
            "booking_payment_initiated",
            payment_id=str(payment.id),
            booking_id=str(booking.id),
            reference=payment.reference,
            total_charged_kobo=payment.total_charged_kobo,
        )
        return InitiatePaymentResponse(
            payment_id=payment.id,
            booking_id=payment.booking_id,
            reference=payment.reference,
            provider=cast(PaymentProvider, payment.provider),
            currency=payment.currency,
            status=cast(PaymentStatus, payment.status),
            authorization_url=payment.authorization_url or init_result.authorization_url,
            access_code=init_result.access_code,
            amount_kobo=payment.amount_kobo,
            customer_fee_kobo=payment.customer_fee_kobo,
            total_charged_kobo=payment.total_charged_kobo,
            amount_ngn=round(payment.amount_kobo / 100.0, 2),
            customer_fee_ngn=round(payment.customer_fee_kobo / 100.0, 2),
            total_charged_ngn=round(payment.total_charged_kobo / 100.0, 2),
        )

    # ─── Webhook Handling ─────────────────────────────────────────────────────

    async def handle_paystack_webhook(
        self,
        raw_body: bytes,
        signature: str,
        *,
        v2_signature: str = "",
    ) -> WebhookAckResponse:
        """Verify Paystack HMAC-SHA512 signature (v2 or legacy) and process events."""
        if self._paystack_webhook_secret and v2_signature:
            is_valid = verify_paystack_v2_signature(
                raw_body,
                v2_signature,
                self._paystack_webhook_secret,
            )
        else:
            is_valid = verify_paystack_signature(raw_body, signature, self._paystack_secret_key)

        if not is_valid:
            logger.warning("paystack_webhook_invalid_signature")
            raise InvalidWebhookSignatureError()

        try:
            parsed: object = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise PaymentFailedError(detail="Malformed webhook payload.") from exc

        if (
            isinstance(parsed, dict)
            and isinstance(parsed.get("event"), str)
            and parsed["event"] in _WEBHOOK_PING_EVENTS
        ):
            logger.info("paystack_webhook_ping_received", webhook_event=parsed["event"])
            return WebhookAckResponse(received=True, event=parsed["event"], handled=False)

        if not is_paystack_webhook_event(parsed):
            raise PaymentFailedError(detail="Unexpected Paystack webhook shape.")

        event_name = parsed["event"]
        data = parsed["data"]
        handled = False

        if event_name == "charge.success":
            handled = await self._handle_charge_success(data)
        elif event_name == "transfer.success":
            handled = await self._handle_transfer_outcome(data, target_status="success")
        elif event_name in {"transfer.failed", "transfer.reversed"}:
            handled = await self._handle_transfer_outcome(
                data,
                target_status="failed",
                fallback_reason=event_name,
            )
        elif event_name == "refund.processed":
            handled = await self._handle_refund_processed(data)
        else:
            logger.info("paystack_webhook_ignored", event=event_name)

        return WebhookAckResponse(received=True, event=event_name, handled=handled)

    async def _handle_charge_success(self, data: dict[str, object]) -> bool:
        ref = data.get("reference")
        if not isinstance(ref, str) or not ref:
            return False

        res = await self._db.execute(
            select(Payment).where(Payment.reference == ref).with_for_update()
        )
        payment = res.scalar_one_or_none()
        if payment is None:
            logger.warning("paystack_charge_payment_not_found", reference=ref)
            return False
        if payment.status == "paid":
            return True

        paid_amount = data.get("amount")
        if isinstance(paid_amount, int) and paid_amount < payment.total_charged_kobo:
            logger.error(
                "paystack_charge_underpaid",
                reference=ref,
                expected_kobo=payment.total_charged_kobo,
                received_kobo=paid_amount,
            )
            raise PaymentFailedError(detail="Paid amount is less than expected total.")

        gateway_id = data.get("id")
        resolved_gateway_ref = str(gateway_id) if gateway_id is not None else ref
        payment.status = "paid"
        payment.paid_at = datetime.now(UTC)
        payment.gateway_reference = resolved_gateway_ref
        try:
            await self._db.commit()
        except IntegrityError as exc:
            if not _is_unique_paid_booking_violation(exc):
                await self._db.rollback()
                raise
            await self._handle_duplicate_paid_charge(
                payment_id=payment.id,
                booking_id=payment.booking_id,
                reference=payment.reference,
                total_charged_kobo=payment.total_charged_kobo,
                gateway_reference=resolved_gateway_ref,
                source="webhook",
            )
            return True

        await self._notify_payment_received(payment)

        logger.info(
            "paystack_charge_confirmed",
            payment_id=str(payment.id),
            booking_id=str(payment.booking_id),
            reference=ref,
        )
        return True

    async def _handle_duplicate_paid_charge(
        self,
        *,
        payment_id: uuid.UUID,
        booking_id: uuid.UUID,
        reference: str,
        total_charged_kobo: int,
        gateway_reference: str,
        source: str,
    ) -> None:
        """Auto-refund a duplicate gateway charge blocked by uq_payments_paid_booking."""
        await self._db.rollback()
        logger.warning(
            "paystack_duplicate_charge_detected",
            payment_id=str(payment_id),
            booking_id=str(booking_id),
            reference=reference,
            total_charged_kobo=total_charged_kobo,
            source=source,
        )

        refund_succeeded = False
        try:
            await self._gateway.refund_transaction(
                transaction_reference=reference,
                amount_kobo=total_charged_kobo,
            )
            refund_succeeded = True
        except Exception as exc:
            logger.error(
                "paystack_duplicate_charge_auto_refund_failed",
                payment_id=str(payment_id),
                booking_id=str(booking_id),
                reference=reference,
                total_charged_kobo=total_charged_kobo,
                manual_refund_required=True,
                error=str(exc),
            )

        res = await self._db.execute(
            select(Payment).where(Payment.id == payment_id).with_for_update()
        )
        dup_payment = res.scalar_one_or_none()
        if dup_payment is None:
            return

        now = datetime.now(UTC)
        dup_payment.gateway_reference = gateway_reference
        if refund_succeeded:
            dup_payment.status = "refunded"
            dup_payment.refunded_amount_kobo = total_charged_kobo
            dup_payment.refunded_at = now
        else:
            dup_payment.status = "failed"
        await self._db.commit()
        if refund_succeeded:
            logger.info(
                "paystack_duplicate_charge_auto_refunded",
                payment_id=str(payment_id),
                booking_id=str(booking_id),
                reference=reference,
                refunded_amount_kobo=total_charged_kobo,
                source=source,
            )

    async def _handle_transfer_outcome(
        self,
        data: dict[str, object],
        *,
        target_status: str,
        fallback_reason: str | None = None,
    ) -> bool:
        ref = data.get("reference")
        if not isinstance(ref, str) or not ref:
            return False

        res = await self._db.execute(
            select(Payout).where(Payout.transfer_reference == ref).with_for_update()
        )
        payout = res.scalar_one_or_none()
        if payout is None:
            logger.warning("paystack_transfer_payout_not_found", reference=ref)
            return False
        if payout.status == target_status:
            return True

        payout.status = target_status
        if target_status == "success":
            payout.settled_at = datetime.now(UTC)
            payout.failure_reason = None
        else:
            reason_val = data.get("reason")
            payout.failure_reason = (
                str(reason_val) if isinstance(reason_val, str) and reason_val else fallback_reason
            )
        await self._db.commit()

        logger.info(
            "paystack_transfer_updated",
            payout_id=str(payout.id),
            booking_id=str(payout.booking_id),
            status=target_status,
        )
        return True

    async def _handle_refund_processed(self, data: dict[str, object]) -> bool:
        ref = data.get("transaction_reference") or data.get("reference")
        if not isinstance(ref, str) or not ref:
            return False

        res = await self._db.execute(
            select(Payment).where(Payment.reference == ref).with_for_update()
        )
        payment = res.scalar_one_or_none()
        if payment is None:
            return False
        if payment.status == "refunded":
            return True
        if (
            payment.status == "partially_refunded"
            and int(payment.refunded_amount_kobo or 0) < payment.amount_kobo
        ):
            if payment.refunded_at is None:
                payment.refunded_at = datetime.now(UTC)
                await self._db.commit()
            logger.info(
                "paystack_partial_refund_confirmed",
                payment_id=str(payment.id),
                reference=ref,
                refunded_amount_kobo=int(payment.refunded_amount_kobo or 0),
            )
            return True

        payment.status = "refunded"
        payment.refunded_amount_kobo = payment.amount_kobo
        payment.refunded_at = datetime.now(UTC)
        await self._db.commit()
        logger.info("paystack_refund_confirmed", payment_id=str(payment.id), reference=ref)
        return True

    # ─── Payout & Refund Orchestration (called by BookingService) ─────────────

    async def _dispatch_payout_transfer(self, payout: Payout) -> Payout:
        """Send an outbound Paystack transfer (or simulate instant settlement in non-prod mock)."""
        if self._mock_transfers:
            payout.status = "success"
            payout.transfer_code = f"TRF_mock_{uuid.uuid4().hex[:10]}"
            payout.failure_reason = None
            payout.settled_at = datetime.now(UTC)
            await self._db.commit()
            await self._db.refresh(payout)
            logger.info(
                "booking_payout_mock_settled",
                payout_id=str(payout.id),
                booking_id=str(payout.booking_id),
                helper_id=str(payout.helper_id),
                amount_kobo=payout.amount_kobo,
            )
            return payout

        try:
            transfer_res = await self._gateway.initiate_transfer(
                amount_kobo=payout.amount_kobo,
                recipient_code=payout.recipient_code,
                reference=payout.transfer_reference,
                reason=f"UrgentHelp payout for booking {payout.booking_id}",
            )
            payout.status = "processing"
            payout.transfer_code = transfer_res.transfer_code
            payout.failure_reason = None
            await self._db.commit()
            await self._db.refresh(payout)
            logger.info(
                "booking_payout_initiated",
                payout_id=str(payout.id),
                booking_id=str(payout.booking_id),
                helper_id=str(payout.helper_id),
                amount_kobo=payout.amount_kobo,
            )
        except Exception as exc:
            payout.status = "failed"
            payout.failure_reason = str(exc)
            await self._db.commit()
            await self._db.refresh(payout)
            logger.error(
                "booking_payout_transfer_failed",
                payout_id=str(payout.id),
                booking_id=str(payout.booking_id),
                error=str(exc),
            )
        return payout

    async def trigger_booking_payout(self, booking: Booking) -> PayoutResponse:
        """Trigger the 90% Paystack transfer to the helper's verified bank on completion."""
        existing_res = await self._db.execute(select(Payout).where(Payout.booking_id == booking.id))
        existing = existing_res.scalar_one_or_none()
        if existing is not None:
            return self._to_payout_response(existing)

        payment_res = await self._db.execute(
            select(Payment).where(Payment.booking_id == booking.id, Payment.status == "paid")
        )
        payment = payment_res.scalar_one_or_none()
        if payment is None:
            raise PaymentRequiredError(context={"booking_id": str(booking.id)})

        if booking.helper_id is None:
            raise HelperPayoutAccountRequiredError(context={"booking_id": str(booking.id)})

        profile_res = await self._db.execute(
            select(HelperProfile).where(HelperProfile.user_id == booking.helper_id)
        )
        profile = profile_res.scalar_one_or_none()
        if profile is None or not profile.paystack_recipient_code:
            raise HelperPayoutAccountRequiredError(context={"helper_id": str(booking.helper_id)})

        transfer_ref = f"UHP-{booking.id.hex[:8]}-{uuid.uuid4().hex[:10]}"
        payout = Payout(
            payment_id=payment.id,
            booking_id=booking.id,
            helper_id=booking.helper_id,
            payout_type="job_settlement",
            recipient_code=profile.paystack_recipient_code,
            amount_kobo=payment.helper_payout_kobo,
            transfer_reference=transfer_ref,
            status="pending",
            scheduled_release_at=None,
            requires_review=False,
        )
        self._db.add(payout)
        await self._db.commit()
        await self._db.refresh(payout)

        payout = await self._dispatch_payout_transfer(payout)
        return self._to_payout_response(payout)

    async def retry_failed_payout(self, payout_id: uuid.UUID) -> PayoutResponse:
        """Retry a failed helper payout with a fresh transfer reference and latest bank details."""
        res = await self._db.execute(select(Payout).where(Payout.id == payout_id).with_for_update())
        payout = res.scalar_one_or_none()
        if payout is None:
            raise PaymentNotFoundError(
                detail="Payout record not found.",
                context={"payout_id": str(payout_id)},
            )
        if payout.status != "failed":
            raise BookingStateError(
                detail=f"Only failed payouts can be retried (current: '{payout.status}').",
                context={"payout_id": str(payout_id), "status": payout.status},
            )

        profile_res = await self._db.execute(
            select(HelperProfile).where(HelperProfile.user_id == payout.helper_id)
        )
        profile = profile_res.scalar_one_or_none()
        if profile is not None and profile.paystack_recipient_code:
            payout.recipient_code = profile.paystack_recipient_code

        payout.transfer_reference = f"UHP-{payout.booking_id.hex[:8]}-{uuid.uuid4().hex[:10]}"
        payout.transfer_code = None
        payout.failure_reason = None
        payout.status = "pending"
        await self._db.commit()
        await self._db.refresh(payout)

        payout = await self._dispatch_payout_transfer(payout)
        if payout.status in ("processing", "success") and self._notification_service is not None:
            amount_ngn = round(payout.amount_kobo / 100.0, 2)
            try:
                await self._notification_service.notify_user(
                    user_id=payout.helper_id,
                    event_type="payout.released",
                    title="Payout Sent!" if payout.status == "success" else "Payout Initiated",
                    body=(
                        f"Your payout of NGN {amount_ngn:,.2f} has been "
                        + (
                            "settled to your bank account."
                            if payout.status == "success"
                            else "re-initiated to your bank account."
                        )
                    ),
                    data={
                        "event": "payout.released",
                        "booking_id": str(payout.booking_id),
                        "payout_id": str(payout.id),
                    },
                    commit=True,
                )
            except Exception as exc:
                logger.warning(
                    "payout_retry_notification_failed",
                    payout_id=str(payout.id),
                    error=str(exc),
                )
        return self._to_payout_response(payout)

    async def sync_payout_status(self, payout_id: uuid.UUID) -> PayoutResponse:
        """Reconcile a pending/processing payout against the gateway without double-paying."""
        res = await self._db.execute(select(Payout).where(Payout.id == payout_id).with_for_update())
        payout = res.scalar_one_or_none()
        if payout is None:
            raise PaymentNotFoundError(
                detail="Payout record not found.",
                context={"payout_id": str(payout_id)},
            )
        if payout.status not in ("pending", "processing"):
            raise BookingStateError(
                detail=(
                    "Only pending or processing payouts can be synced "
                    f"(current: '{payout.status}')."
                ),
                context={"payout_id": str(payout_id), "status": payout.status},
            )

        previous_status = payout.status
        if self._mock_transfers:
            payout.transfer_code = payout.transfer_code or f"TRF_mock_{uuid.uuid4().hex[:10]}"
            payout.status = "success"
            payout.failure_reason = None
            payout.settled_at = datetime.now(UTC)
        else:
            verified = await self._gateway.verify_transfer(payout.transfer_reference)
            if verified.transfer_code:
                payout.transfer_code = verified.transfer_code
            gw_status = verified.status.lower()
            if gw_status == "success":
                payout.status = "success"
                payout.failure_reason = None
                payout.settled_at = datetime.now(UTC)
            elif gw_status in ("failed", "reversed", "abandoned"):
                payout.status = "failed"
                payout.failure_reason = (
                    verified.failure_reason or f"Transfer {gw_status} at payment gateway."
                )
            else:
                payout.status = "processing"

        await self._db.commit()
        await self._db.refresh(payout)

        logger.info(
            "booking_payout_status_synced",
            payout_id=str(payout.id),
            booking_id=str(payout.booking_id),
            previous_status=previous_status,
            new_status=payout.status,
            transfer_reference=payout.transfer_reference,
            mocked=self._mock_transfers,
        )

        if payout.status == "success" and self._notification_service is not None:
            amount_ngn = round(payout.amount_kobo / 100.0, 2)
            try:
                await self._notification_service.notify_user(
                    user_id=payout.helper_id,
                    event_type="payout.released",
                    title="Payout Sent!",
                    body=(
                        f"Your payout of NGN {amount_ngn:,.2f} has been "
                        "settled to your bank account."
                    ),
                    data={
                        "event": "payout.released",
                        "booking_id": str(payout.booking_id),
                        "payout_id": str(payout.id),
                    },
                    commit=True,
                )
            except Exception as exc:
                logger.warning(
                    "payout_sync_notification_failed",
                    payout_id=str(payout.id),
                    error=str(exc),
                )

        return self._to_payout_response(payout)

    async def refund_booking_payment_if_paid(
        self,
        booking_id: uuid.UUID,
    ) -> PaymentDetailResponse | None:
        """Auto-refund a paid booking upon cancellation before completion."""
        res = await self._db.execute(
            select(Payment)
            .where(Payment.booking_id == booking_id, Payment.status == "paid")
            .with_for_update()
        )
        payment = res.scalar_one_or_none()
        if payment is None:
            return None

        await self._gateway.refund_transaction(
            transaction_reference=payment.reference,
            amount_kobo=payment.amount_kobo,
        )
        payment.status = "refunded"
        payment.refunded_amount_kobo = payment.amount_kobo
        payment.cancellation_fee_kobo = 0
        payment.refunded_at = datetime.now(UTC)
        await self._db.commit()
        await self._db.refresh(payment)

        logger.info(
            "booking_payment_refunded",
            payment_id=str(payment.id),
            booking_id=str(booking_id),
            amount_kobo=payment.amount_kobo,
        )
        return self._to_payment_detail(payment)

    async def settle_en_route_cancellation(
        self,
        booking: Booking,
        *,
        refund_kobo: int,
        helper_compensation_kobo: int,
        platform_fee_kobo: int,
        now_utc: datetime | None = None,
    ) -> tuple[PaymentDetailResponse, PayoutResponse | None] | None:
        """Issue swift 70% customer refund and queue 20% helper compensation for DB sweep.

        Enforces the anti-gaming monthly auto-payout cap: once a helper reaches
        ``compensation_monthly_cap`` compensations in a rolling 30-day window,
        additional compensations are flagged ``requires_review=True`` so the sweep
        holds them for admin verification while the customer still gets their refund.
        """
        res = await self._db.execute(
            select(Payment)
            .where(Payment.booking_id == booking.id, Payment.status == "paid")
            .with_for_update()
        )
        payment = res.scalar_one_or_none()
        if payment is None:
            return None

        current = now_utc or datetime.now(UTC)
        total_fee_kobo = helper_compensation_kobo + platform_fee_kobo
        if refund_kobo + total_fee_kobo != payment.amount_kobo:
            refund_kobo = max(0, payment.amount_kobo - total_fee_kobo)

        if refund_kobo > 0:
            await self._gateway.refund_transaction(
                transaction_reference=payment.reference,
                amount_kobo=refund_kobo,
            )

        payment.status = "partially_refunded"
        payment.refunded_amount_kobo = refund_kobo
        payment.cancellation_fee_kobo = total_fee_kobo
        payment.platform_commission_kobo = platform_fee_kobo
        payment.helper_payout_kobo = helper_compensation_kobo
        payment.refunded_at = current

        payout_resp: PayoutResponse | None = None
        if helper_compensation_kobo > 0 and booking.helper_id is not None:
            existing_res = await self._db.execute(
                select(Payout).where(Payout.booking_id == booking.id)
            )
            existing = existing_res.scalar_one_or_none()
            if existing is not None:
                payout_resp = self._to_payout_response(existing)
            else:
                profile_res = await self._db.execute(
                    select(HelperProfile).where(HelperProfile.user_id == booking.helper_id)
                )
                profile = profile_res.scalar_one_or_none()
                recipient_code = (
                    profile.paystack_recipient_code
                    if profile is not None and profile.paystack_recipient_code
                    else None
                )
                if recipient_code is not None:
                    cap_cutoff = current - timedelta(days=30)
                    cap_res = await self._db.execute(
                        select(func.count(Payout.id)).where(
                            Payout.helper_id == booking.helper_id,
                            Payout.payout_type == "cancellation_compensation",
                            Payout.status != "failed",
                            Payout.created_at >= cap_cutoff,
                        )
                    )
                    recent_comp_count = int(cap_res.scalar_one() or 0)
                    requires_review = recent_comp_count >= self._compensation_monthly_cap

                    scheduled_at = current + timedelta(hours=self._compensation_delay_hours)
                    transfer_ref = f"UHC-{booking.id.hex[:8]}-{uuid.uuid4().hex[:10]}"
                    payout = Payout(
                        payment_id=payment.id,
                        booking_id=booking.id,
                        helper_id=booking.helper_id,
                        payout_type="cancellation_compensation",
                        recipient_code=recipient_code,
                        amount_kobo=helper_compensation_kobo,
                        transfer_reference=transfer_ref,
                        status="pending",
                        scheduled_release_at=scheduled_at,
                        requires_review=requires_review,
                    )
                    self._db.add(payout)
                    await self._db.commit()
                    await self._db.refresh(payment)
                    await self._db.refresh(payout)
                    payout_resp = self._to_payout_response(payout)

                    if requires_review:
                        logger.warning(
                            "helper_compensation_cap_exceeded",
                            booking_id=str(booking.id),
                            helper_id=str(booking.helper_id),
                            payout_id=str(payout.id),
                            recent_comp_count=recent_comp_count,
                            monthly_cap=self._compensation_monthly_cap,
                        )
                else:
                    await self._db.commit()
                    await self._db.refresh(payment)
                    logger.warning(
                        "en_route_compensation_skipped_no_recipient",
                        booking_id=str(booking.id),
                        helper_id=str(booking.helper_id),
                    )
        else:
            await self._db.commit()
            await self._db.refresh(payment)

        logger.info(
            "en_route_cancellation_settled",
            payment_id=str(payment.id),
            booking_id=str(booking.id),
            refund_kobo=refund_kobo,
            helper_compensation_kobo=helper_compensation_kobo,
            platform_fee_kobo=platform_fee_kobo,
            payout_queued=payout_resp is not None,
            requires_review=payout_resp.requires_review if payout_resp is not None else False,
        )
        return self._to_payment_detail(payment), payout_resp

    async def release_due_compensation_payouts(
        self,
        *,
        now_utc: datetime | None = None,
    ) -> int:
        """Dispatch scheduled en-route compensation payouts whose cooling-off window elapsed."""
        current = now_utc or datetime.now(UTC)
        res = await self._db.execute(
            select(Payout)
            .where(
                Payout.payout_type == "cancellation_compensation",
                Payout.status == "pending",
                Payout.requires_review.is_(False),
                Payout.scheduled_release_at.is_not(None),
                Payout.scheduled_release_at <= current,
            )
            .with_for_update(skip_locked=True)
        )
        due_payouts = list(res.scalars().all())
        released = 0

        for payout in due_payouts:
            profile_res = await self._db.execute(
                select(HelperProfile).where(HelperProfile.user_id == payout.helper_id)
            )
            profile = profile_res.scalar_one_or_none()
            if profile is not None and profile.paystack_recipient_code:
                payout.recipient_code = profile.paystack_recipient_code

            dispatched = await self._dispatch_payout_transfer(payout)
            if (
                dispatched.status in ("processing", "success")
                and self._notification_service is not None
            ):
                amount_ngn = round(dispatched.amount_kobo / 100.0, 2)
                try:
                    await self._notification_service.notify_user(
                        user_id=dispatched.helper_id,
                        event_type="payout.released",
                        title=(
                            "Compensation Paid!"
                            if dispatched.status == "success"
                            else "Compensation Initiated"
                        ),
                        body=(
                            f"Your travel compensation of NGN {amount_ngn:,.2f} has been "
                            + (
                                "settled to your bank account."
                                if dispatched.status == "success"
                                else "initiated to your bank account."
                            )
                        ),
                        data={
                            "event": "payout.released",
                            "booking_id": str(dispatched.booking_id),
                            "payout_id": str(dispatched.id),
                            "payout_type": "cancellation_compensation",
                        },
                        commit=True,
                    )
                except Exception as exc:
                    logger.warning(
                        "compensation_release_notification_failed",
                        payout_id=str(dispatched.id),
                        error=str(exc),
                    )
            released += 1

        return released

    # ─── Read / History ───────────────────────────────────────────────────────

    async def _reconcile_pending_payment(self, payment: Payment) -> None:
        """Actively verify a pending Paystack payment via /transaction/verify/{ref}."""
        if payment.status != "pending" or payment.provider != "paystack":
            return
        if payment.authorization_url and "/mock/" in payment.authorization_url:
            return

        if self._redis is not None:
            throttle_key = f"{_VERIFY_THROTTLE_PREFIX}{payment.reference}"
            try:
                acquired = await self._redis.set(
                    throttle_key,
                    "1",
                    nx=True,
                    ex=_VERIFY_THROTTLE_SECONDS,
                )
                if not acquired:
                    return
            except Exception as exc:
                logger.warning("paystack_verify_throttle_failed", error=str(exc))

        try:
            verified = await self._gateway.verify_transaction(payment.reference)
        except Exception as exc:
            logger.warning(
                "paystack_verify_reconcile_failed",
                payment_id=str(payment.id),
                reference=payment.reference,
                error=str(exc),
            )
            return

        if verified.status == "success":
            if verified.amount_kobo < payment.total_charged_kobo:
                logger.error(
                    "paystack_verify_underpaid",
                    reference=payment.reference,
                    expected_kobo=payment.total_charged_kobo,
                    received_kobo=verified.amount_kobo,
                )
                return
            resolved_gateway_ref = verified.gateway_reference or payment.reference
            payment.status = "paid"
            payment.paid_at = datetime.now(UTC)
            payment.gateway_reference = resolved_gateway_ref
            try:
                await self._db.commit()
            except IntegrityError as exc:
                if not _is_unique_paid_booking_violation(exc):
                    await self._db.rollback()
                    raise
                await self._handle_duplicate_paid_charge(
                    payment_id=payment.id,
                    booking_id=payment.booking_id,
                    reference=payment.reference,
                    total_charged_kobo=payment.total_charged_kobo,
                    gateway_reference=resolved_gateway_ref,
                    source="verify",
                )
                return
            await self._db.refresh(payment)
            await self._notify_payment_received(payment)
            logger.info(
                "paystack_charge_confirmed_via_verify",
                payment_id=str(payment.id),
                booking_id=str(payment.booking_id),
                reference=payment.reference,
            )
        elif verified.status in {"failed", "reversed"}:
            payment.status = "failed"
            await self._db.commit()
            await self._db.refresh(payment)
            logger.warning(
                "paystack_charge_failed_via_verify",
                payment_id=str(payment.id),
                booking_id=str(payment.booking_id),
                reference=payment.reference,
                gateway_status=verified.status,
            )

    async def get_booking_payment_summary(
        self,
        booking_id: uuid.UUID,
        actor_id: uuid.UUID,
    ) -> BookingPaymentSummaryResponse:
        """Return payment and payout state for a booking (customer, helper, or admin)."""
        actor = await self._get_active_user(actor_id)
        booking_res = await self._db.execute(select(Booking).where(Booking.id == booking_id))
        booking = booking_res.scalar_one_or_none()
        if booking is None:
            raise BookingNotFoundError(context={"booking_id": str(booking_id)})

        if actor.role != "admin" and actor_id not in {booking.customer_id, booking.helper_id}:
            raise ForbiddenError(
                detail="You do not have access to this booking's payment details.",
                context={"booking_id": str(booking_id), "user_id": str(actor_id)},
            )

        payment_res = await self._db.execute(
            select(Payment)
            .where(Payment.booking_id == booking_id)
            .order_by(Payment.created_at.desc(), Payment.id.desc())
            .limit(1)
        )
        payment = payment_res.scalar_one_or_none()
        if payment is None:
            raise PaymentNotFoundError(context={"booking_id": str(booking_id)})

        await self._reconcile_pending_payment(payment)

        payout_res = await self._db.execute(select(Payout).where(Payout.booking_id == booking_id))
        payout = payout_res.scalar_one_or_none()

        return BookingPaymentSummaryResponse(
            payment=self._to_payment_detail(payment),
            payout=self._to_payout_response(payout) if payout is not None else None,
        )

    async def list_helper_payouts(
        self,
        helper_id: uuid.UUID,
        *,
        page: int = 1,
        page_size: int = 20,
    ) -> PaginatedPayoutsResponse:
        """List a helper's payout history ordered newest first."""
        await self._get_active_user(helper_id, required_role="helper")

        total_res = await self._db.execute(
            select(func.count(Payout.id)).where(Payout.helper_id == helper_id)
        )
        total = int(total_res.scalar_one())

        offset = (page - 1) * page_size
        rows_res = await self._db.execute(
            select(Payout)
            .where(Payout.helper_id == helper_id)
            .order_by(Payout.created_at.desc(), Payout.id.desc())
            .offset(offset)
            .limit(page_size)
        )
        payouts = list(rows_res.scalars().all())
        return PaginatedPayoutsResponse(
            items=[self._to_payout_response(p) for p in payouts],
            total=total,
            page=page,
            page_size=page_size,
        )
