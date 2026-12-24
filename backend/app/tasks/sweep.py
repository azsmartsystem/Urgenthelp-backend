"""Idempotent DB-driven periodic sweep for booking lifecycle safeguards.

Run on a 5-minute schedule via systemd timer or cron:
    uv run python -m app.tasks.sweep

Handles four restart-safe transitions using ``FOR UPDATE SKIP LOCKED``:
1. Auto-settle ``awaiting_confirmation`` bookings past 12h (default) and trigger 90/10 payout.
2. Expire unpaid ``accepted`` bookings past 30m (default) so helper slots are not held hostage.
3. Nudge helpers on paid ``accepted`` bookings that have not gone ``en_route`` past +20m.
4. Nudge helpers and flag ops on ``in_progress`` bookings running past ``duration_hours + 2h``.
"""

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import structlog
from sqlalchemy import exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import Settings, get_settings
from app.core.logging import configure_logging
from app.db.redis import close_redis, get_redis_client
from app.db.session import AsyncSessionLocal, close_db
from app.modules.bookings.model import Booking
from app.modules.bookings.service import ensure_utc
from app.modules.helpers.model import HelperProfile
from app.modules.notifications.service import NotificationService, get_notification_service
from app.modules.payments.gateway import get_payment_gateway
from app.modules.payments.model import Payment
from app.modules.payments.service import PaymentService

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class SweepSummary:
    """Counts of bookings and payouts processed in a single periodic sweep tick."""

    auto_settled: int
    unpaid_expired: int
    stale_accepted_nudged: int
    stale_in_progress_nudged: int
    ran_at: datetime
    compensations_released: int = 0


class BookingSweepService:
    """Idempotent PostgreSQL-backed periodic safeguards for booking escrow and staleness."""

    def __init__(
        self,
        db: AsyncSession,
        *,
        payment_service: PaymentService | None = None,
        notification_service: NotificationService | None = None,
        auto_settle_hours: int = 12,
        unpaid_expiry_minutes: int = 30,
        stale_accepted_nudge_minutes: int = 20,
        stale_in_progress_extra_hours: float = 2.0,
    ) -> None:
        self._db = db
        self._payment_service = payment_service
        self._notification_service = notification_service
        self._auto_settle_hours = auto_settle_hours
        self._unpaid_expiry_minutes = unpaid_expiry_minutes
        self._stale_accepted_nudge_minutes = stale_accepted_nudge_minutes
        self._stale_in_progress_extra_hours = stale_in_progress_extra_hours

    async def auto_settle_awaiting_confirmation(self, now_utc: datetime) -> int:
        """Auto-confirm awaiting_confirmation bookings older than auto_settle_hours."""
        cutoff = now_utc - timedelta(hours=self._auto_settle_hours)
        res = await self._db.execute(
            select(Booking)
            .options(selectinload(Booking.category))
            .where(
                Booking.status == "awaiting_confirmation",
                Booking.helper_completed_at.is_not(None),
                Booking.helper_completed_at <= cutoff,
            )
            .with_for_update(skip_locked=True)
        )
        bookings = list(res.scalars().all())
        settled = 0

        for booking in bookings:
            paid_res = await self._db.execute(
                select(Payment.id).where(
                    Payment.booking_id == booking.id,
                    Payment.status == "paid",
                )
            )
            if paid_res.scalar_one_or_none() is None:
                logger.error(
                    "sweep_auto_settle_skipped_unpaid",
                    booking_id=str(booking.id),
                )
                continue

            booking.status = "completed"
            booking.completed_at = now_utc
            booking.auto_confirmed = True

            if booking.helper_id is not None:
                profile_res = await self._db.execute(
                    select(HelperProfile).where(HelperProfile.user_id == booking.helper_id)
                )
                profile = profile_res.scalar_one_or_none()
                if profile is not None:
                    profile.completed_jobs_count += 1

            await self._db.commit()

            payout_amount_ngn: float | None = None
            if self._payment_service is not None:
                payout_res = await self._payment_service.trigger_booking_payout(booking)
                raw_amt: object = getattr(payout_res, "amount_ngn", None)
                if (
                    isinstance(raw_amt, (int, float))
                    and not isinstance(raw_amt, bool)
                    and raw_amt > 0
                ):
                    payout_amount_ngn = float(raw_amt)

            if self._notification_service is not None:
                category_name = booking.category.name if booking.category is not None else "service"
                if booking.helper_id is not None:
                    helper_body = (
                        f"Your {category_name} job was automatically confirmed after "
                        f"{self._auto_settle_hours} hours. Your NGN {payout_amount_ngn:,.2f} "
                        "payout (after 10% platform fee) has been initiated."
                        if payout_amount_ngn is not None
                        else (
                            f"Your {category_name} job was automatically confirmed after "
                            f"{self._auto_settle_hours} hours. Your 90% payout has been initiated."
                        )
                    )
                    try:
                        await self._notification_service.notify_user(
                            user_id=booking.helper_id,
                            event_type="payout.released",
                            title="Job Auto-Confirmed & Payout Released",
                            body=helper_body,
                            data={
                                "event": "payout.released",
                                "booking_id": str(booking.id),
                                "auto_confirmed": "true",
                            },
                            commit=True,
                        )
                    except Exception as exc:
                        logger.warning(
                            "sweep_auto_settle_helper_notify_failed",
                            booking_id=str(booking.id),
                            error=str(exc),
                        )
                try:
                    await self._notification_service.notify_user(
                        user_id=booking.customer_id,
                        event_type="booking.completed",
                        title="Booking Auto-Confirmed",
                        body=(
                            f"Your {category_name} booking was automatically confirmed after "
                            f"{self._auto_settle_hours} hours and payment was released to your "
                            "helper."
                        ),
                        data={
                            "event": "booking.completed",
                            "booking_id": str(booking.id),
                            "auto_confirmed": "true",
                        },
                        commit=True,
                    )
                except Exception as exc:
                    logger.warning(
                        "sweep_auto_settle_customer_notify_failed",
                        booking_id=str(booking.id),
                        error=str(exc),
                    )

            logger.info(
                "sweep_booking_auto_settled",
                booking_id=str(booking.id),
                helper_id=str(booking.helper_id),
            )
            settled += 1

        return settled

    async def expire_unpaid_accepted_bookings(self, now_utc: datetime) -> int:
        """Cancel accepted bookings whose escrow payment was not funded within the expiry window."""
        cutoff = now_utc - timedelta(minutes=self._unpaid_expiry_minutes)
        has_paid_payment = exists(
            select(Payment.id).where(
                Payment.booking_id == Booking.id,
                Payment.status == "paid",
            )
        )
        res = await self._db.execute(
            select(Booking)
            .options(selectinload(Booking.category), selectinload(Booking.offers))
            .where(
                Booking.status == "accepted",
                func.coalesce(Booking.accepted_at, Booking.updated_at) <= cutoff,
                ~has_paid_payment,
            )
            .with_for_update(skip_locked=True)
        )
        bookings = list(res.scalars().all())
        expired = 0

        for booking in bookings:
            previous_helper_id = booking.helper_id
            booking.status = "cancelled"
            booking.cancellation_reason = (
                f"Unpaid booking expired after {self._unpaid_expiry_minutes} minutes."
            )
            for offer in booking.offers:
                if offer.status in ("pending", "countered"):
                    offer.status = "expired"
                    offer.responded_at = now_utc

            await self._db.commit()

            if self._notification_service is not None:
                category_name = booking.category.name if booking.category is not None else "service"
                for recipient_id, body in (
                    (
                        booking.customer_id,
                        f"Your {category_name} booking was cancelled because escrow payment was "
                        f"not completed within {self._unpaid_expiry_minutes} minutes.",
                    ),
                    (
                        previous_helper_id,
                        f"The {category_name} booking was cancelled because the customer did not "
                        "fund escrow in time. Your slot is open again.",
                    ),
                ):
                    if recipient_id is None:
                        continue
                    try:
                        await self._notification_service.notify_user(
                            user_id=recipient_id,
                            event_type="booking.cancelled",
                            title="Unpaid Booking Expired",
                            body=body,
                            data={
                                "event": "booking.cancelled",
                                "booking_id": str(booking.id),
                                "reason": "unpaid_expired",
                            },
                            commit=True,
                        )
                    except Exception as exc:
                        logger.warning(
                            "sweep_unpaid_expiry_notify_failed",
                            booking_id=str(booking.id),
                            recipient_id=str(recipient_id),
                            error=str(exc),
                        )

            logger.info(
                "sweep_unpaid_booking_expired",
                booking_id=str(booking.id),
                helper_id=str(previous_helper_id),
            )
            expired += 1

        return expired

    async def nudge_stale_accepted_bookings(self, now_utc: datetime) -> int:
        """Send a one-time nudge to helpers who have not gone en_route on paid accepted bookings."""
        res = await self._db.execute(
            select(Booking, Payment.paid_at)
            .options(selectinload(Booking.category))
            .join(
                Payment,
                (Payment.booking_id == Booking.id) & (Payment.status == "paid"),
            )
            .where(
                Booking.status == "accepted",
                Booking.helper_id.is_not(None),
                Booking.stale_accepted_nudge_sent_at.is_(None),
            )
            .with_for_update(of=Booking, skip_locked=True)
        )
        rows = list(res.all())
        nudged = 0
        threshold_delta = timedelta(minutes=self._stale_accepted_nudge_minutes)

        for booking, paid_at in rows:
            paid_utc = ensure_utc(paid_at) if paid_at is not None else None
            if booking.scheduled_at is not None:
                anchor = ensure_utc(booking.scheduled_at)
                if paid_utc is not None and paid_utc > anchor:
                    anchor = paid_utc
            else:
                anchor = paid_utc or ensure_utc(booking.accepted_at or booking.created_at)

            if now_utc < anchor + threshold_delta:
                continue

            booking.stale_accepted_nudge_sent_at = now_utc
            await self._db.commit()

            if self._notification_service is not None and booking.helper_id is not None:
                category_name = booking.category.name if booking.category is not None else "service"
                try:
                    await self._notification_service.notify_user(
                        user_id=booking.helper_id,
                        event_type="booking.stale_nudge",
                        title="Customer Is Waiting — Head Over Soon",
                        body=(
                            f"Your paid {category_name} booking is waiting. Tap 'Navigate there' "
                            "soon to avoid a penalty-free customer rematch."
                        ),
                        data={
                            "event": "booking.stale_nudge",
                            "booking_id": str(booking.id),
                            "kind": "stale_accepted",
                        },
                        commit=True,
                    )
                except Exception as exc:
                    logger.warning(
                        "sweep_stale_accepted_notify_failed",
                        booking_id=str(booking.id),
                        error=str(exc),
                    )

            logger.warning(
                "booking_stale_accepted_nudged",
                booking_id=str(booking.id),
                helper_id=str(booking.helper_id),
            )
            nudged += 1

        return nudged

    async def nudge_stale_in_progress_bookings(self, now_utc: datetime) -> int:
        """Send a one-time reminder & ops flag for in_progress jobs running past duration + 2h."""
        res = await self._db.execute(
            select(Booking)
            .options(selectinload(Booking.category))
            .where(
                Booking.status == "in_progress",
                Booking.helper_id.is_not(None),
                Booking.stale_in_progress_nudge_sent_at.is_(None),
            )
            .with_for_update(skip_locked=True)
        )
        bookings = list(res.scalars().all())
        nudged = 0

        for booking in bookings:
            start_anchor = ensure_utc(booking.started_at or booking.updated_at)
            threshold = start_anchor + timedelta(
                hours=booking.duration_hours + self._stale_in_progress_extra_hours
            )
            if now_utc < threshold:
                continue

            booking.stale_in_progress_nudge_sent_at = now_utc
            await self._db.commit()

            if self._notification_service is not None and booking.helper_id is not None:
                category_name = booking.category.name if booking.category is not None else "service"
                try:
                    await self._notification_service.notify_user(
                        user_id=booking.helper_id,
                        event_type="booking.stale_nudge",
                        title="Still Working On This Job?",
                        body=(
                            f"Your {category_name} booking is past its estimated duration. "
                            "Tap 'Mark job as done' once finished so the customer can release "
                            "your payout."
                        ),
                        data={
                            "event": "booking.stale_nudge",
                            "booking_id": str(booking.id),
                            "kind": "stale_in_progress",
                        },
                        commit=True,
                    )
                except Exception as exc:
                    logger.warning(
                        "sweep_stale_in_progress_notify_failed",
                        booking_id=str(booking.id),
                        error=str(exc),
                    )

            logger.warning(
                "booking_stale_in_progress_flagged",
                booking_id=str(booking.id),
                helper_id=str(booking.helper_id),
                duration_hours=booking.duration_hours,
            )
            nudged += 1

        return nudged

    async def release_due_compensations(self, now_utc: datetime) -> int:
        """Dispatch en-route cancellation compensation payouts whose cooling-off window elapsed."""
        if self._payment_service is None:
            return 0
        return await self._payment_service.release_due_compensation_payouts(now_utc=now_utc)

    async def run_all(self, *, now_utc: datetime | None = None) -> SweepSummary:
        """Execute all five booking/payout safeguard sweeps and return a structured summary."""
        current = ensure_utc(now_utc) if now_utc is not None else datetime.now(UTC)
        auto_settled = await self.auto_settle_awaiting_confirmation(current)
        unpaid_expired = await self.expire_unpaid_accepted_bookings(current)
        stale_accepted_nudged = await self.nudge_stale_accepted_bookings(current)
        stale_in_progress_nudged = await self.nudge_stale_in_progress_bookings(current)
        compensations_released = await self.release_due_compensations(current)
        summary = SweepSummary(
            auto_settled=auto_settled,
            unpaid_expired=unpaid_expired,
            stale_accepted_nudged=stale_accepted_nudged,
            stale_in_progress_nudged=stale_in_progress_nudged,
            compensations_released=compensations_released,
            ran_at=current,
        )
        logger.info(
            "booking_sweep_completed",
            auto_settled=summary.auto_settled,
            unpaid_expired=summary.unpaid_expired,
            stale_accepted_nudged=summary.stale_accepted_nudged,
            stale_in_progress_nudged=summary.stale_in_progress_nudged,
            compensations_released=summary.compensations_released,
        )
        return summary


async def run_sweep_once(settings: Settings | None = None) -> SweepSummary:
    """Standalone async entrypoint for CLI / cron / systemd timer execution."""
    cfg = settings or get_settings()
    configure_logging()
    redis_client = await get_redis_client(cfg)
    try:
        async with AsyncSessionLocal() as db:
            notification_service = get_notification_service(db=db, settings=cfg)
            payment_service = PaymentService(
                db=db,
                gateway=get_payment_gateway(cfg),
                paystack_secret_key=cfg.PAYSTACK_SECRET_KEY,
                paystack_webhook_secret=cfg.PAYSTACK_WEBHOOK_SECRET,
                commission_rate=cfg.COMMISSION_RATE,
                redis=redis_client,
                banks_cache_ttl_seconds=cfg.PAYSTACK_BANKS_CACHE_TTL_SECONDS,
                notification_service=notification_service,
                mock_transfers=cfg.PAYSTACK_MOCK_TRANSFERS,
                compensation_delay_hours=cfg.EN_ROUTE_COMPENSATION_DELAY_HOURS,
                compensation_monthly_cap=cfg.EN_ROUTE_COMPENSATION_MONTHLY_CAP,
            )
            sweep = BookingSweepService(
                db=db,
                payment_service=payment_service,
                notification_service=notification_service,
                auto_settle_hours=cfg.BOOKING_AUTO_SETTLE_HOURS,
                unpaid_expiry_minutes=cfg.BOOKING_UNPAID_EXPIRY_MINUTES,
                stale_accepted_nudge_minutes=cfg.BOOKING_STALE_ACCEPTED_NUDGE_MINUTES,
                stale_in_progress_extra_hours=cfg.BOOKING_STALE_IN_PROGRESS_EXTRA_HOURS,
            )
            return await sweep.run_all()
    finally:
        await redis_client.aclose()
        await close_db()
        await close_redis()


def main() -> None:
    """CLI entrypoint: ``uv run python -m app.tasks.sweep``."""
    asyncio.run(run_sweep_once())


if __name__ == "__main__":
    main()
