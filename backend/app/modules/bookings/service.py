"""Booking service — lifecycle, pricing, dual-mode matching, and state machine."""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import cast

import structlog
from app.core.exceptions import (
    BookingAlreadyAcceptedError,
    BookingNotFoundError,
    BookingOfferNotFoundError,
    BookingPriceLockedError,
    BookingStateError,
    CategoryNotFoundError,
    DisputeAlreadyExistsError,
    DisputeNotFoundError,
    ForbiddenError,
    HelperBusyError,
    HelperNotFoundError,
    HelperPayoutAccountRequiredError,
    InactiveUserError,
    NoAvailableHelpersError,
    NoShowGraceNotElapsedError,
    PaymentRequiredError,
    PriceOutOfRangeError,
    StorageError,
    UserNotFoundError,
)
from app.core.geo import bounding_box, haversine_km
from app.core.storage import AsyncReadableFile, StorageBackend, validate_image_upload
from app.engines.matching import HelperCandidate, JobRequest, rank_helpers, score_helper
from app.engines.pricing import PricingRequest, recommend_price
from app.modules.bookings.model import Booking, BookingDispute, BookingOffer
from app.modules.bookings.schemas import (
    BookingDisputeResponse,
    BookingOfferSummary,
    BookingResponse,
    BookingSortBy,
    BookingStatus,
    BookingUrgency,
    CancellationPreviewResponse,
    CancelPolicyReason,
    CounterOfferRequest,
    CreateBookingRequest,
    CreateBookingResponse,
    DisputeStatus,
    EstimateBookingPriceRequest,
    EstimateBookingPriceResponse,
    MatchBookingResponse,
    MatchCandidateSchema,
    MatchingMode,
    OfferStatus,
    OpenDisputeRequest,
    PaginatedBookingsResponse,
    PriceRangeSchema,
    SortOrder,
)
from app.modules.categories.model import ServiceCategory
from app.modules.helpers.model import HelperCategory, HelperProfile
from app.modules.notifications.push import PushProvider
from app.modules.notifications.service import NotificationService
from app.modules.payments.model import Payment
from app.modules.payments.service import PaymentService
from app.modules.tracking.service import TrackingLifecycleHook
from app.modules.users.model import User
from sqlalchemy import ColumnElement, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

logger = structlog.get_logger(__name__)

AUTO_MATCH_TOP_N = 3
MANUAL_MATCH_TOP_N = 10
MAX_MATCH_SEARCH_RADIUS_KM = 50.0
DEFAULT_AVG_RESPONSE_MINUTES = 15.0
DEFAULT_CONFLICT_BUFFER_MINUTES = 30
DEFAULT_NO_SHOW_GRACE_MINUTES = 30
DEFAULT_EN_ROUTE_CANCEL_HELPER_RATE = 0.20
DEFAULT_EN_ROUTE_CANCEL_PLATFORM_RATE = 0.10
DEFAULT_EN_ROUTE_CANCEL_GRACE_MINUTES = 3
DEFAULT_EN_ROUTE_CANCEL_ETA_BUFFER_MINUTES = 15
DEFAULT_EN_ROUTE_CANCEL_FALLBACK_ETA_MINUTES = 40
MAX_DISPUTE_EVIDENCE_PHOTOS = 4
MAX_DISPUTE_PHOTO_BYTES = 5 * 1024 * 1024  # 5 MiB
DEFAULT_PRESIGNED_URL_TTL_SECONDS = 900


def ensure_utc(dt: datetime) -> datetime:
    """Normalize aware datetimes to UTC and tag naive datetimes as UTC."""
    if dt.tzinfo is None or dt.utcoffset() is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def booking_time_window(
    *,
    scheduled_at: datetime | None,
    created_at: datetime | None,
    duration_hours: float,
    now: datetime,
    status: str | None = None,
) -> tuple[datetime, datetime]:
    """Return the UTC [start, end] window for a booking, clamping overrunning in-flight jobs."""
    base_start = scheduled_at if scheduled_at is not None else (created_at or now)
    start = ensure_utc(base_start)
    end = start + timedelta(hours=duration_hours)
    now_utc = ensure_utc(now)
    if status in Booking.IN_FLIGHT_HELPER_STATUSES and end < now_utc:
        end = now_utc
    return start, end


def windows_overlap(
    start_a: datetime,
    end_a: datetime,
    start_b: datetime,
    end_b: datetime,
    *,
    buffer_minutes: int,
) -> bool:
    """Return True if two [start, end] windows overlap when padded by buffer_minutes."""
    buf = timedelta(minutes=buffer_minutes)
    return start_a < (end_b + buf) and start_b < (end_a + buf)


@dataclass(frozen=True, slots=True)
class EnRouteCancellationEvaluation:
    """Pure, deterministic evaluation of en-route cancellation fees and anti-gaming windows."""

    fee_applies: bool
    policy_reason: CancelPolicyReason
    agreed_amount_kobo: int
    refund_kobo: int
    cancellation_fee_kobo: int
    helper_compensation_kobo: int
    platform_fee_kobo: int
    grace_ends_at: datetime | None
    free_cancel_at: datetime | None
    message: str


def evaluate_en_route_cancellation(
    *,
    booking_status: str,
    actor_is_customer: bool,
    agreed_amount_kobo: int,
    en_route_at: datetime | None,
    en_route_eta_seconds: float | None,
    now_utc: datetime,
    helper_rate: float = DEFAULT_EN_ROUTE_CANCEL_HELPER_RATE,
    platform_rate: float = DEFAULT_EN_ROUTE_CANCEL_PLATFORM_RATE,
    grace_minutes: int = DEFAULT_EN_ROUTE_CANCEL_GRACE_MINUTES,
    eta_buffer_minutes: int = DEFAULT_EN_ROUTE_CANCEL_ETA_BUFFER_MINUTES,
    fallback_eta_minutes: int = DEFAULT_EN_ROUTE_CANCEL_FALLBACK_ETA_MINUTES,
) -> EnRouteCancellationEvaluation:
    """Evaluate whether a cancellation triggers the 70/20/10 en-route fee split.

    Anti-gaming triad rules (pure & side-effect-free):
    1. Only customer-initiated cancellations of paid ``en_route`` bookings can incur a fee.
    2. First ``grace_minutes`` (default 3m) after ``en_route_at`` are free (100% refund).
    3. Past ``en_route_eta_seconds + eta_buffer_minutes`` (default ETA + 15m, or 40m fallback),
       cancellation flips back to free (100% refund, ₦0 to helper) so stalling earns nothing.
    """
    amount = max(0, agreed_amount_kobo)
    current = ensure_utc(now_utc)

    if booking_status != "en_route":
        return EnRouteCancellationEvaluation(
            fee_applies=False,
            policy_reason="not_en_route",
            agreed_amount_kobo=amount,
            refund_kobo=amount,
            cancellation_fee_kobo=0,
            helper_compensation_kobo=0,
            platform_fee_kobo=0,
            grace_ends_at=None,
            free_cancel_at=None,
            message="Free cancellation — full refund applies before your helper is on the way.",
        )

    if not actor_is_customer:
        return EnRouteCancellationEvaluation(
            fee_applies=False,
            policy_reason="helper_cancelled",
            agreed_amount_kobo=amount,
            refund_kobo=amount,
            cancellation_fee_kobo=0,
            helper_compensation_kobo=0,
            platform_fee_kobo=0,
            grace_ends_at=None,
            free_cancel_at=None,
            message="Helper cancellation — customer receives a full 100% refund.",
        )

    if amount <= 0:
        return EnRouteCancellationEvaluation(
            fee_applies=False,
            policy_reason="unpaid",
            agreed_amount_kobo=0,
            refund_kobo=0,
            cancellation_fee_kobo=0,
            helper_compensation_kobo=0,
            platform_fee_kobo=0,
            grace_ends_at=None,
            free_cancel_at=None,
            message="No paid escrow found — cancellation has no charge.",
        )

    started_en_route = ensure_utc(en_route_at) if en_route_at is not None else current
    grace_seconds = max(0, grace_minutes) * 60.0
    if en_route_eta_seconds is not None and en_route_eta_seconds > 0:
        eta_deadline_seconds = en_route_eta_seconds + max(0, eta_buffer_minutes) * 60.0
    else:
        eta_deadline_seconds = max(1, fallback_eta_minutes) * 60.0

    grace_ends_at = started_en_route + timedelta(seconds=grace_seconds)
    free_cancel_at = started_en_route + timedelta(seconds=eta_deadline_seconds)
    elapsed_seconds = max(0.0, (current - started_en_route).total_seconds())

    if elapsed_seconds <= grace_seconds:
        return EnRouteCancellationEvaluation(
            fee_applies=False,
            policy_reason="within_grace_window",
            agreed_amount_kobo=amount,
            refund_kobo=amount,
            cancellation_fee_kobo=0,
            helper_compensation_kobo=0,
            platform_fee_kobo=0,
            grace_ends_at=grace_ends_at,
            free_cancel_at=free_cancel_at,
            message=(
                f"Free cancellation — you are within the {grace_minutes}-minute grace window "
                "and will receive a 100% refund."
            ),
        )

    if elapsed_seconds > eta_deadline_seconds:
        return EnRouteCancellationEvaluation(
            fee_applies=False,
            policy_reason="eta_breached",
            agreed_amount_kobo=amount,
            refund_kobo=amount,
            cancellation_fee_kobo=0,
            helper_compensation_kobo=0,
            platform_fee_kobo=0,
            grace_ends_at=grace_ends_at,
            free_cancel_at=free_cancel_at,
            message=(
                "Free cancellation — your helper is past the expected arrival window, "
                "so you will receive a 100% refund."
            ),
        )

    helper_comp_kobo = round(amount * helper_rate)
    platform_fee_kobo = round(amount * platform_rate)
    total_fee_kobo = min(amount, helper_comp_kobo + platform_fee_kobo)
    refund_kobo = amount - total_fee_kobo
    fee_pct = round((helper_rate + platform_rate) * 100)
    helper_pct = round(helper_rate * 100)
    platform_pct = round(platform_rate * 100)
    refund_pct = max(0, 100 - fee_pct)

    return EnRouteCancellationEvaluation(
        fee_applies=True,
        policy_reason="en_route_cancellation_fee",
        agreed_amount_kobo=amount,
        refund_kobo=refund_kobo,
        cancellation_fee_kobo=total_fee_kobo,
        helper_compensation_kobo=helper_comp_kobo,
        platform_fee_kobo=platform_fee_kobo,
        grace_ends_at=grace_ends_at,
        free_cancel_at=free_cancel_at,
        message=(
            f"Your helper is already on the way. Cancelling now incurs a {fee_pct}% fee "
            f"({helper_pct}% helper compensation, {platform_pct}% platform fee). "
            f"You will be refunded {refund_pct}% immediately."
        ),
    )


class BookingService:
    """Business logic for booking creation, matching, and state transitions."""

    def __init__(
        self,
        db: AsyncSession,
        push_provider: PushProvider,
        conflict_buffer_minutes: int = DEFAULT_CONFLICT_BUFFER_MINUTES,
        payment_service: PaymentService | None = None,
        tracking_lifecycle: TrackingLifecycleHook | None = None,
        notification_service: NotificationService | None = None,
        storage_backend: StorageBackend | None = None,
        no_show_grace_minutes: int = DEFAULT_NO_SHOW_GRACE_MINUTES,
        presigned_url_expire_seconds: int = DEFAULT_PRESIGNED_URL_TTL_SECONDS,
        en_route_cancel_helper_rate: float = DEFAULT_EN_ROUTE_CANCEL_HELPER_RATE,
        en_route_cancel_platform_rate: float = DEFAULT_EN_ROUTE_CANCEL_PLATFORM_RATE,
        en_route_cancel_grace_minutes: int = DEFAULT_EN_ROUTE_CANCEL_GRACE_MINUTES,
        en_route_cancel_eta_buffer_minutes: int = DEFAULT_EN_ROUTE_CANCEL_ETA_BUFFER_MINUTES,
        en_route_cancel_fallback_eta_minutes: int = DEFAULT_EN_ROUTE_CANCEL_FALLBACK_ETA_MINUTES,
    ) -> None:
        self._db = db
        self._push = push_provider
        self._conflict_buffer_minutes = conflict_buffer_minutes
        self._payment_service = payment_service
        self._tracking_lifecycle = tracking_lifecycle
        self._notification_service = notification_service
        self._storage = storage_backend
        self._no_show_grace_minutes = no_show_grace_minutes
        self._presigned_url_expire_seconds = presigned_url_expire_seconds
        self._en_route_cancel_helper_rate = en_route_cancel_helper_rate
        self._en_route_cancel_platform_rate = en_route_cancel_platform_rate
        self._en_route_cancel_grace_minutes = en_route_cancel_grace_minutes
        self._en_route_cancel_eta_buffer_minutes = en_route_cancel_eta_buffer_minutes
        self._en_route_cancel_fallback_eta_minutes = en_route_cancel_fallback_eta_minutes

    # ─── Helpers ──────────────────────────────────────────────────────────────

    async def _get_user(
        self,
        user_id: uuid.UUID,
        *,
        required_role: str | None = None,
    ) -> User:
        result = await self._db.execute(select(User).where(User.id == user_id))
        user = result.scalar_one_or_none()
        if user is None:
            raise UserNotFoundError(context={"user_id": str(user_id)})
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

    async def _get_active_user(
        self,
        user_id: uuid.UUID,
        *,
        required_role: str | None = None,
    ) -> User:
        user = await self._get_user(user_id, required_role=required_role)
        if not user.is_active:
            raise InactiveUserError(context={"user_id": str(user_id)})
        return user

    async def _get_booking(
        self,
        booking_id: uuid.UUID,
        *,
        for_update: bool = False,
    ) -> Booking:
        stmt = (
            select(Booking)
            .options(selectinload(Booking.category), selectinload(Booking.offers))
            .where(Booking.id == booking_id)
        )
        if for_update:
            stmt = stmt.with_for_update()
        result = await self._db.execute(stmt)
        booking = result.scalar_one_or_none()
        if booking is None:
            raise BookingNotFoundError(context={"booking_id": str(booking_id)})
        return booking

    async def _get_busy_helper_ids(
        self,
        helper_ids: list[uuid.UUID],
        *,
        target_booking: Booking,
    ) -> set[uuid.UUID]:
        if not helper_ids:
            return set()
        result = await self._db.execute(
            select(Booking).where(
                Booking.helper_id.in_(helper_ids),
                Booking.status.in_(Booking.ACTIVE_HELPER_STATUSES),
                Booking.id != target_booking.id,
            )
        )
        now = datetime.now(UTC)
        target_start, target_end = booking_time_window(
            scheduled_at=target_booking.scheduled_at,
            created_at=target_booking.created_at,
            duration_hours=target_booking.duration_hours,
            now=now,
            status=target_booking.status,
        )
        busy_ids: set[uuid.UUID] = set()
        for active_booking in result.scalars().all():
            if active_booking.helper_id is None:
                continue
            active_start, active_end = booking_time_window(
                scheduled_at=active_booking.scheduled_at,
                created_at=active_booking.created_at,
                duration_hours=active_booking.duration_hours,
                now=now,
                status=active_booking.status,
            )
            if windows_overlap(
                target_start,
                target_end,
                active_start,
                active_end,
                buffer_minutes=self._conflict_buffer_minutes,
            ):
                busy_ids.add(active_booking.helper_id)
        return busy_ids

    @staticmethod
    def _to_offer_summary(offer: BookingOffer) -> BookingOfferSummary:
        return BookingOfferSummary(
            id=offer.id,
            helper_id=offer.helper_id,
            match_score=round(offer.match_score, 4),
            rank=offer.rank,
            status=cast(OfferStatus, offer.status),
            proposed_price=offer.proposed_price,
            responded_at=offer.responded_at,
        )

    @classmethod
    def _to_booking_response(cls, booking: Booking) -> BookingResponse:
        offers = [
            cls._to_offer_summary(o)
            for o in sorted(booking.offers, key=lambda item: (item.rank, str(item.id)))
        ]
        category_name = booking.category.name
        category_slug = booking.category.slug
        return BookingResponse(
            id=booking.id,
            customer_id=booking.customer_id,
            helper_id=booking.helper_id,
            category_id=booking.category_id,
            category_name=category_name,
            category_slug=category_slug,
            status=cast(BookingStatus, booking.status),
            urgency=cast(BookingUrgency, booking.urgency),
            duration_hours=booking.duration_hours,
            scheduled_at=booking.scheduled_at,
            matching_mode=cast(MatchingMode, booking.matching_mode),
            address=booking.address,
            latitude=booking.latitude,
            longitude=booking.longitude,
            notes=booking.notes,
            min_price=booking.min_price,
            recommended_price=booking.recommended_price,
            max_price=booking.max_price,
            customer_offer_price=booking.customer_offer_price,
            agreed_price=booking.agreed_price,
            cancellation_reason=booking.cancellation_reason,
            cancelled_by=booking.cancelled_by,
            accepted_at=booking.accepted_at,
            en_route_at=booking.en_route_at,
            en_route_eta_seconds=getattr(booking, "en_route_eta_seconds", None),
            started_at=booking.started_at,
            helper_completed_at=booking.helper_completed_at,
            completed_at=booking.completed_at,
            auto_confirmed=bool(booking.auto_confirmed),
            offers=offers,
            created_at=booking.created_at,
            updated_at=booking.updated_at,
        )

    async def _to_dispute_response(self, dispute: BookingDispute) -> BookingDisputeResponse:
        photo_urls: list[str] = []
        if self._storage is not None:
            for key in dispute.evidence_photo_keys:
                try:
                    url = await self._storage.get_presigned_url(
                        key,
                        expires_in=self._presigned_url_expire_seconds,
                    )
                    photo_urls.append(url)
                except Exception as exc:
                    logger.warning(
                        "dispute_evidence_presign_failed",
                        dispute_id=str(dispute.id),
                        key=key,
                        error=str(exc),
                    )
        return BookingDisputeResponse(
            id=dispute.id,
            booking_id=dispute.booking_id,
            opened_by=dispute.opened_by,
            reason=dispute.reason,
            details=dispute.details,
            evidence_photo_urls=photo_urls,
            status=cast(DisputeStatus, dispute.status),
            resolved_by=dispute.resolved_by,
            resolution_notes=dispute.resolution_notes,
            resolved_at=dispute.resolved_at,
            created_at=dispute.created_at,
            updated_at=dispute.updated_at,
        )

    async def _dispatch_user_notification(
        self,
        *,
        user_id: uuid.UUID,
        event_type: str,
        title: str,
        body: str,
        data: dict[str, str],
        legacy_token: str | None = None,
    ) -> None:
        if self._notification_service is not None:
            await self._notification_service.notify_user(
                user_id=user_id,
                event_type=event_type,
                title=title,
                body=body,
                data=data,
                commit=True,
            )
            return
        if legacy_token is not None:
            await self._push.send_push(
                token=legacy_token,
                title=title,
                body=body,
                data=data,
            )

    async def _notify_helper_offer(self, booking: Booking, helper_id: uuid.UUID) -> None:
        category_label = booking.category.name
        try:
            await self._dispatch_user_notification(
                user_id=helper_id,
                event_type="booking.offer",
                title="New UrgentHelp Job Offer",
                body=f"New {booking.urgency} {category_label} request near {booking.address}.",
                data={
                    "event": "booking.offer",
                    "booking_id": str(booking.id),
                    "urgency": booking.urgency,
                },
                legacy_token=f"helper:{helper_id}",
            )
        except Exception as exc:
            logger.warning(
                "booking_offer_push_failed",
                booking_id=str(booking.id),
                helper_id=str(helper_id),
                error=str(exc),
            )

    async def _notify_customer_booking_matched(
        self,
        booking: Booking,
        notified_count: int,
    ) -> None:
        if self._notification_service is None:
            return
        category_label = booking.category.name
        try:
            await self._notification_service.notify_user(
                user_id=booking.customer_id,
                event_type="booking.matched",
                title="Helpers Matched",
                body=(
                    f"We sent your {category_label} request to {notified_count} nearby "
                    f"helper{'s' if notified_count != 1 else ''}."
                ),
                data={
                    "event": "booking.matched",
                    "booking_id": str(booking.id),
                    "notified_count": str(notified_count),
                },
                commit=True,
            )
        except Exception as exc:
            logger.warning(
                "booking_matched_notification_failed",
                booking_id=str(booking.id),
                customer_id=str(booking.customer_id),
                error=str(exc),
            )

    async def _notify_customer_booking_accepted(
        self,
        booking: Booking,
        helper_id: uuid.UUID,
    ) -> None:
        if self._notification_service is None:
            return
        category_label = booking.category.name
        try:
            await self._notification_service.notify_user(
                user_id=booking.customer_id,
                event_type="booking.accepted",
                title="Helper Accepted Your Booking",
                body=f"A helper accepted your {category_label} request near {booking.address}.",
                data={
                    "event": "booking.accepted",
                    "booking_id": str(booking.id),
                    "helper_id": str(helper_id),
                },
                commit=True,
            )
        except Exception as exc:
            logger.warning(
                "booking_accepted_notification_failed",
                booking_id=str(booking.id),
                customer_id=str(booking.customer_id),
                error=str(exc),
            )

    async def _notify_customer_booking_completed(self, booking: Booking) -> None:
        if self._notification_service is None:
            return
        category_label = booking.category.name
        try:
            await self._notification_service.notify_user(
                user_id=booking.customer_id,
                event_type="booking.completed",
                title="Booking Completed",
                body=(
                    f"Your {category_label} booking is complete. "
                    "Please rate your helper within 14 days."
                ),
                data={
                    "event": "booking.completed",
                    "booking_id": str(booking.id),
                },
                commit=True,
            )
        except Exception as exc:
            logger.warning(
                "booking_completed_notification_failed",
                booking_id=str(booking.id),
                customer_id=str(booking.customer_id),
                error=str(exc),
            )

    async def _notify_customer_status_event(
        self,
        booking: Booking,
        *,
        event_type: str,
        title: str,
        body: str,
    ) -> None:
        if self._notification_service is None:
            return
        try:
            await self._notification_service.notify_user(
                user_id=booking.customer_id,
                event_type=event_type,
                title=title,
                body=body,
                data={
                    "event": event_type,
                    "booking_id": str(booking.id),
                },
                commit=True,
            )
        except Exception as exc:
            logger.warning(
                "booking_customer_notification_failed",
                booking_id=str(booking.id),
                event_type=event_type,
                error=str(exc),
            )

    async def _notify_user_event(
        self,
        *,
        user_id: uuid.UUID,
        booking_id: uuid.UUID,
        event_type: str,
        title: str,
        body: str,
    ) -> None:
        if self._notification_service is None:
            return
        try:
            await self._notification_service.notify_user(
                user_id=user_id,
                event_type=event_type,
                title=title,
                body=body,
                data={
                    "event": event_type,
                    "booking_id": str(booking_id),
                },
                commit=True,
            )
        except Exception as exc:
            logger.warning(
                "booking_user_notification_failed",
                booking_id=str(booking_id),
                user_id=str(user_id),
                event_type=event_type,
                error=str(exc),
            )

    async def _notify_helper_rescheduled(self, booking: Booking, helper_id: uuid.UUID) -> None:
        category_label = booking.category.name
        try:
            await self._dispatch_user_notification(
                user_id=helper_id,
                event_type="booking.offer",
                title="Booking Rescheduled by Customer",
                body=(
                    f"The {category_label} booking near {booking.address} "
                    "was rescheduled and released."
                ),
                data={
                    "event": "booking.rescheduled",
                    "booking_id": str(booking.id),
                },
                legacy_token=f"helper:{helper_id}",
            )
        except Exception as exc:
            logger.warning(
                "booking_reschedule_push_failed",
                booking_id=str(booking.id),
                helper_id=str(helper_id),
                error=str(exc),
            )

    async def _notify_customer_counter_offer(
        self,
        booking: Booking,
        helper_id: uuid.UUID,
        proposed_price: float,
    ) -> None:
        category_label = booking.category.name
        try:
            await self._dispatch_user_notification(
                user_id=booking.customer_id,
                event_type="booking.counter_offer",
                title="New Price Counter-Offer",
                body=(
                    f"A helper proposed NGN {proposed_price:,.0f} for your "
                    f"{category_label} request."
                ),
                data={
                    "event": "booking.counter_offer",
                    "booking_id": str(booking.id),
                    "helper_id": str(helper_id),
                    "proposed_price": str(proposed_price),
                },
                legacy_token=f"customer:{booking.customer_id}",
            )
        except Exception as exc:
            logger.warning(
                "booking_counter_offer_push_failed",
                booking_id=str(booking.id),
                customer_id=str(booking.customer_id),
                error=str(exc),
            )

    async def _notify_helper_counter_offer_accepted(
        self,
        booking: Booking,
        helper_id: uuid.UUID,
        agreed_price: float,
    ) -> None:
        category_label = booking.category.name
        try:
            await self._dispatch_user_notification(
                user_id=helper_id,
                event_type="booking.accepted",
                title="Counter-Offer Accepted",
                body=(
                    f"Customer accepted your NGN {agreed_price:,.0f} offer for the "
                    f"{category_label} job near {booking.address}."
                ),
                data={
                    "event": "booking.counter_offer_accepted",
                    "booking_id": str(booking.id),
                    "agreed_price": str(agreed_price),
                },
                legacy_token=f"helper:{helper_id}",
            )
        except Exception as exc:
            logger.warning(
                "booking_counter_offer_accepted_push_failed",
                booking_id=str(booking.id),
                helper_id=str(helper_id),
                error=str(exc),
            )

    @staticmethod
    def _assert_price_within_bounds(price: float, recommended_price: float) -> None:
        lower = round(recommended_price * 0.70, 2)
        upper = round(recommended_price * 1.30, 2)
        if not (lower <= price <= upper):
            raise PriceOutOfRangeError(
                context={
                    "proposed_price": price,
                    "recommended_price": recommended_price,
                    "min_allowed": lower,
                    "max_allowed": upper,
                }
            )

    @staticmethod
    def _assert_transition(booking: Booking, target_status: str) -> None:
        if not booking.can_transition_to(target_status):
            raise BookingStateError(
                detail=f"Cannot transition booking from '{booking.status}' to '{target_status}'.",
                context={
                    "booking_id": str(booking.id),
                    "current": booking.status,
                    "attempted": target_status,
                },
            )

    # ─── Estimate & Create ────────────────────────────────────────────────────

    async def estimate_booking_price(
        self,
        customer_id: uuid.UUID,
        payload: EstimateBookingPriceRequest,
    ) -> EstimateBookingPriceResponse:
        """Estimate fair pricing and ±30% offer bounds without persisting a booking."""
        await self._get_active_user(customer_id, required_role="customer")

        cat_result = await self._db.execute(
            select(ServiceCategory).where(
                ServiceCategory.id == payload.category_id,
                ServiceCategory.is_active.is_(True),
            )
        )
        category = cat_result.scalar_one_or_none()
        if category is None:
            raise CategoryNotFoundError(context={"category_id": str(payload.category_id)})

        price = recommend_price(
            PricingRequest(
                category=category.slug,
                distance_km=0.0,
                urgency=payload.urgency,
                requested_at=payload.scheduled_at or datetime.now(UTC),
                duration_hours=payload.duration_hours,
                base_price_override=category.base_price_ngn,
            )
        )

        return EstimateBookingPriceResponse(
            price_range=PriceRangeSchema(
                minimum=price.minimum,
                recommended=price.recommended,
                maximum=price.maximum,
                currency=price.currency,
                confidence=price.confidence,
            ),
            offer_min=round(price.recommended * 0.70, 2),
            offer_max=round(price.recommended * 1.30, 2),
        )

    async def create_booking(
        self,
        customer_id: uuid.UUID,
        payload: CreateBookingRequest,
    ) -> CreateBookingResponse:
        """Create a booking in 'requested' status and return recommended pricing."""
        await self._get_active_user(customer_id, required_role="customer")

        cat_result = await self._db.execute(
            select(ServiceCategory).where(
                ServiceCategory.id == payload.category_id,
                ServiceCategory.is_active.is_(True),
            )
        )
        category = cat_result.scalar_one_or_none()
        if category is None:
            raise CategoryNotFoundError(context={"category_id": str(payload.category_id)})

        price = recommend_price(
            PricingRequest(
                category=category.slug,
                distance_km=0.0,
                urgency=payload.urgency,
                requested_at=payload.scheduled_at or datetime.now(UTC),
                duration_hours=payload.duration_hours,
                base_price_override=category.base_price_ngn,
            )
        )

        if payload.customer_offer_price is not None:
            self._assert_price_within_bounds(payload.customer_offer_price, price.recommended)

        booking = Booking(
            customer_id=customer_id,
            category_id=category.id,
            status="requested",
            urgency=payload.urgency,
            duration_hours=payload.duration_hours,
            scheduled_at=payload.scheduled_at,
            matching_mode=payload.matching_mode,
            address=payload.address,
            latitude=payload.latitude,
            longitude=payload.longitude,
            notes=payload.notes,
            min_price=price.minimum,
            recommended_price=price.recommended,
            max_price=price.maximum,
            customer_offer_price=payload.customer_offer_price,
        )
        booking.category = category
        booking.offers = []

        self._db.add(booking)
        await self._db.commit()
        await self._db.refresh(booking)

        logger.info(
            "booking_created",
            booking_id=str(booking.id),
            customer_id=str(customer_id),
            category_slug=category.slug,
            matching_mode=booking.matching_mode,
            recommended_price=price.recommended,
        )

        base = self._to_booking_response(booking)
        return CreateBookingResponse(
            **base.model_dump(),
            price_range=PriceRangeSchema(
                minimum=price.minimum,
                recommended=price.recommended,
                maximum=price.maximum,
                currency=price.currency,
                confidence=price.confidence,
            ),
        )

    # ─── Match & Manual Selection ─────────────────────────────────────────────

    async def match_helpers(
        self,
        booking_id: uuid.UUID,
        customer_id: uuid.UUID,
        *,
        include_busy: bool = False,
    ) -> MatchBookingResponse:
        """Rank nearby helpers and dispatch offers (auto) or return candidates (manual)."""
        await self._get_active_user(customer_id, required_role="customer")
        booking = await self._get_booking(booking_id)

        if booking.customer_id != customer_id:
            raise ForbiddenError(
                detail="Only the booking owner can match helpers.",
                context={"booking_id": str(booking_id), "user_id": str(customer_id)},
            )
        if booking.status != "requested":
            raise BookingStateError(
                detail=(
                    f"Matching is only allowed in 'requested' status (current: '{booking.status}')."
                ),
                context={"booking_id": str(booking_id), "current": booking.status},
            )

        min_lat, max_lat, min_lon, max_lon = bounding_box(
            booking.latitude, booking.longitude, MAX_MATCH_SEARCH_RADIUS_KM
        )
        stmt = (
            select(HelperProfile, User)
            .join(User, HelperProfile.user_id == User.id)
            .join(HelperCategory, HelperCategory.helper_profile_id == HelperProfile.id)
            .options(selectinload(HelperProfile.categories))
            .where(
                User.role != "admin",
                User.id != booking.customer_id,
                User.is_active.is_(True),
                User.latitude.is_not(None),
                User.longitude.is_not(None),
                User.latitude >= min_lat,
                User.latitude <= max_lat,
                User.longitude >= min_lon,
                User.longitude <= max_lon,
                HelperProfile.is_available.is_(True),
                HelperCategory.category_id == booking.category_id,
            )
        )
        rows = (await self._db.execute(stmt)).all()

        excluded_ids = {o.helper_id for o in booking.offers if o.status in ("declined", "no_show")}
        candidate_user_ids = [user.id for _, user in rows]
        busy_ids = await self._get_busy_helper_ids(candidate_user_ids, target_booking=booking)

        category_slug = booking.category.slug
        job = JobRequest(
            latitude=booking.latitude,
            longitude=booking.longitude,
            category=category_slug,
        )

        available_engine_inputs: list[HelperCandidate] = []
        row_by_helper_id: dict[str, tuple[HelperProfile, User, float]] = {}
        busy_candidates: list[MatchCandidateSchema] = []

        for profile, user in rows:
            if user.id == booking.customer_id:
                continue
            if user.latitude is None or user.longitude is None:
                continue
            if user.id in excluded_ids:
                continue
            dist = haversine_km(booking.latitude, booking.longitude, user.latitude, user.longitude)
            if dist > profile.service_radius_km:
                continue

            if user.id in busy_ids:
                if include_busy and booking.matching_mode == "manual":
                    busy_candidates.append(
                        MatchCandidateSchema(
                            helper_id=user.id,
                            full_name=user.full_name,
                            profile_photo_url=user.profile_photo_url,
                            is_id_verified=user.is_id_verified,
                            avg_rating=profile.avg_rating,
                            trust_score=user.trust_score,
                            completed_jobs_count=profile.completed_jobs_count,
                            nearest_landmark=profile.nearest_landmark,
                            distance_km=round(dist, 2),
                            match_score=0.0,
                            is_busy=True,
                        )
                    )
                continue

            skills = [cat.slug for cat in profile.categories] or [category_slug]
            available_engine_inputs.append(
                HelperCandidate(
                    helper_id=str(user.id),
                    latitude=user.latitude,
                    longitude=user.longitude,
                    avg_rating=profile.avg_rating,
                    trust_score=user.trust_score,
                    skills=skills,
                    avg_response_minutes=DEFAULT_AVG_RESPONSE_MINUTES,
                    service_radius_km=profile.service_radius_km,
                )
            )
            row_by_helper_id[str(user.id)] = (profile, user, dist)

        top_n = AUTO_MATCH_TOP_N if booking.matching_mode == "auto" else MANUAL_MATCH_TOP_N
        ranked = rank_helpers(available_engine_inputs, job, top_n=top_n)

        if not ranked:
            logger.warning(
                "no_helpers_available",
                booking_id=str(booking.id),
                category_slug=category_slug,
                busy_excluded=len(busy_ids),
            )
            raise NoAvailableHelpersError(
                context={"booking_id": str(booking.id), "category": category_slug}
            )

        candidates: list[MatchCandidateSchema] = []
        for item in ranked:
            profile, user, dist = row_by_helper_id[item.helper_id]
            candidates.append(
                MatchCandidateSchema(
                    helper_id=user.id,
                    full_name=user.full_name,
                    profile_photo_url=user.profile_photo_url,
                    is_id_verified=user.is_id_verified,
                    avg_rating=profile.avg_rating,
                    trust_score=user.trust_score,
                    completed_jobs_count=profile.completed_jobs_count,
                    nearest_landmark=profile.nearest_landmark,
                    distance_km=round(dist, 2),
                    match_score=round(item.score, 4),
                    is_busy=False,
                )
            )

        if booking.matching_mode == "manual":
            busy_candidates.sort(key=lambda c: c.distance_km)
            candidates.extend(busy_candidates)
            return MatchBookingResponse(
                booking_id=booking.id,
                status=cast(BookingStatus, booking.status),
                matching_mode="manual",
                notified_count=0,
                candidates=candidates,
                offers=[self._to_offer_summary(o) for o in booking.offers],
            )

        # Auto mode: persist top-3 offers, transition requested -> matched, notify top-3
        self._assert_transition(booking, "matched")
        existing_offers_by_helper = {o.helper_id: o for o in booking.offers}
        created_or_updated: list[BookingOffer] = []

        for idx, ranked_item in enumerate(ranked, start=1):
            helper_uuid = uuid.UUID(ranked_item.helper_id)
            existing = existing_offers_by_helper.get(helper_uuid)
            if existing is not None:
                existing.match_score = ranked_item.score
                existing.rank = idx
                existing.status = "pending"
                existing.proposed_price = None
                existing.responded_at = None
                created_or_updated.append(existing)
            else:
                offer = BookingOffer(
                    booking_id=booking.id,
                    helper_id=helper_uuid,
                    match_score=ranked_item.score,
                    rank=idx,
                    status="pending",
                )
                self._db.add(offer)
                booking.offers.append(offer)
                created_or_updated.append(offer)

        booking.status = "matched"
        await self._db.commit()
        await self._db.refresh(booking)

        for offer in created_or_updated:
            await self._notify_helper_offer(booking, offer.helper_id)
        await self._notify_customer_booking_matched(booking, len(created_or_updated))

        logger.info(
            "booking_matched",
            booking_id=str(booking.id),
            matching_mode="auto",
            notified_count=len(created_or_updated),
            top_score=round(ranked[0].score, 3),
        )

        return MatchBookingResponse(
            booking_id=booking.id,
            status=cast(BookingStatus, booking.status),
            matching_mode="auto",
            notified_count=len(created_or_updated),
            candidates=candidates,
            offers=[self._to_offer_summary(o) for o in created_or_updated],
        )

    async def select_helper(
        self,
        booking_id: uuid.UUID,
        customer_id: uuid.UUID,
        helper_id: uuid.UUID,
    ) -> BookingResponse:
        """Manually select a single available helper and dispatch a targeted offer."""
        await self._get_active_user(customer_id, required_role="customer")
        booking = await self._get_booking(booking_id)

        if booking.customer_id != customer_id:
            raise ForbiddenError(
                detail="Only the booking owner can select a helper.",
                context={"booking_id": str(booking_id), "user_id": str(customer_id)},
            )
        if helper_id == customer_id:
            raise ForbiddenError(
                detail="You cannot book yourself as a helper.",
                context={"booking_id": str(booking_id), "user_id": str(customer_id)},
            )
        self._assert_transition(booking, "matched")

        stmt = (
            select(HelperProfile, User)
            .join(User, HelperProfile.user_id == User.id)
            .join(HelperCategory, HelperCategory.helper_profile_id == HelperProfile.id)
            .options(selectinload(HelperProfile.categories))
            .where(
                User.id == helper_id,
                User.role != "admin",
                User.is_active.is_(True),
                HelperProfile.is_available.is_(True),
                HelperCategory.category_id == booking.category_id,
            )
        )
        row = (await self._db.execute(stmt)).first()
        if row is None:
            raise HelperNotFoundError(
                detail="Selected helper is unavailable or does not offer this service category.",
                context={"helper_id": str(helper_id), "category_id": str(booking.category_id)},
            )

        profile, helper_user = row
        if helper_user.latitude is None or helper_user.longitude is None:
            raise HelperNotFoundError(
                detail="Selected helper has no location configured.",
                context={"helper_id": str(helper_id)},
            )

        busy_ids = await self._get_busy_helper_ids([helper_id], target_booking=booking)
        if helper_id in busy_ids:
            raise HelperBusyError(context={"helper_id": str(helper_id)})

        dist = haversine_km(
            booking.latitude, booking.longitude, helper_user.latitude, helper_user.longitude
        )
        if dist > profile.service_radius_km:
            raise NoAvailableHelpersError(
                detail="Selected helper is outside their service radius for this booking.",
                context={"helper_id": str(helper_id), "distance_km": round(dist, 2)},
            )

        category_slug = booking.category.slug
        skills = [cat.slug for cat in profile.categories] or [category_slug]
        match_score = score_helper(
            HelperCandidate(
                helper_id=str(helper_user.id),
                latitude=helper_user.latitude,
                longitude=helper_user.longitude,
                avg_rating=profile.avg_rating,
                trust_score=helper_user.trust_score,
                skills=skills,
                avg_response_minutes=DEFAULT_AVG_RESPONSE_MINUTES,
                service_radius_km=profile.service_radius_km,
            ),
            JobRequest(
                latitude=booking.latitude,
                longitude=booking.longitude,
                category=category_slug,
            ),
        )

        existing = next((o for o in booking.offers if o.helper_id == helper_id), None)
        if existing is not None and existing.status == "no_show":
            raise BookingStateError(
                detail=(
                    "This helper was marked as a no-show for this booking and cannot be "
                    "re-selected."
                ),
                context={"booking_id": str(booking_id), "helper_id": str(helper_id)},
            )
        if existing is not None:
            existing.match_score = match_score
            existing.rank = 1
            existing.status = "pending"
            existing.proposed_price = None
            existing.responded_at = None
        else:
            offer = BookingOffer(
                booking_id=booking.id,
                helper_id=helper_id,
                match_score=match_score,
                rank=1,
                status="pending",
            )
            self._db.add(offer)
            booking.offers.append(offer)

        booking.status = "matched"
        await self._db.commit()
        await self._db.refresh(booking)

        await self._notify_helper_offer(booking, helper_id)

        logger.info(
            "booking_helper_selected",
            booking_id=str(booking.id),
            helper_id=str(helper_id),
            match_score=round(match_score, 3),
        )
        return self._to_booking_response(booking)

    # ─── State Transitions ────────────────────────────────────────────────────

    async def accept_booking(
        self,
        booking_id: uuid.UUID,
        helper_id: uuid.UUID,
    ) -> BookingResponse:
        """Accept a pending offer (matched -> accepted), locking the booking row."""
        await self._get_active_user(helper_id, required_role="helper")
        booking = await self._get_booking(booking_id, for_update=True)

        if booking.customer_id == helper_id:
            raise ForbiddenError(
                detail="You cannot accept your own booking.",
                context={"booking_id": str(booking_id), "helper_id": str(helper_id)},
            )

        if booking.status == "accepted":
            raise BookingAlreadyAcceptedError(context={"booking_id": str(booking_id)})
        self._assert_transition(booking, "accepted")

        offer = next(
            (o for o in booking.offers if o.helper_id == helper_id and o.status == "pending"),
            None,
        )
        if offer is None:
            raise BookingOfferNotFoundError(
                context={"booking_id": str(booking_id), "helper_id": str(helper_id)}
            )

        # Serialize concurrent accepts for the same helper and enforce verified bank account.
        profile_res = await self._db.execute(
            select(HelperProfile).where(HelperProfile.user_id == helper_id).with_for_update()
        )
        profile = profile_res.scalar_one_or_none()
        if profile is None or not profile.paystack_recipient_code:
            raise HelperPayoutAccountRequiredError(context={"helper_id": str(helper_id)})
        busy_ids = await self._get_busy_helper_ids([helper_id], target_booking=booking)
        if helper_id in busy_ids:
            raise HelperBusyError(context={"helper_id": str(helper_id)})

        now = datetime.now(UTC)
        booking.status = "accepted"
        booking.helper_id = helper_id
        booking.accepted_at = now
        booking.stale_accepted_nudge_sent_at = None
        if booking.agreed_price is None:
            booking.agreed_price = (
                booking.customer_offer_price
                if booking.customer_offer_price is not None
                else booking.recommended_price
            )

        offer.status = "accepted"
        offer.proposed_price = booking.agreed_price
        offer.responded_at = now
        for other in booking.offers:
            if other.helper_id != helper_id and other.status in ("pending", "countered"):
                other.status = "superseded"
                other.responded_at = now

        try:
            await self._db.commit()
        except IntegrityError as exc:
            await self._db.rollback()
            raise HelperBusyError(
                context={"helper_id": str(helper_id), "booking_id": str(booking_id)}
            ) from exc

        await self._db.refresh(booking)
        await self._notify_customer_booking_accepted(booking, helper_id)
        logger.info(
            "booking_accepted",
            booking_id=str(booking.id),
            helper_id=str(helper_id),
        )
        return self._to_booking_response(booking)

    async def counter_offer(
        self,
        booking_id: uuid.UUID,
        helper_id: uuid.UUID,
        payload: CounterOfferRequest,
    ) -> BookingResponse:
        """Submit a 1-round helper counter-offer within ±30% of recommended_price."""
        await self._get_active_user(helper_id, required_role="helper")
        booking = await self._get_booking(booking_id, for_update=True)

        if booking.customer_id == helper_id:
            raise ForbiddenError(
                detail="You cannot counter-offer on your own booking.",
                context={"booking_id": str(booking_id), "helper_id": str(helper_id)},
            )

        if booking.status != "matched":
            raise BookingStateError(
                detail=(
                    "Counter-offers can only be submitted while booking is 'matched' "
                    f"(current: '{booking.status}')."
                ),
                context={"booking_id": str(booking_id), "current": booking.status},
            )

        target_offer = next(
            (o for o in booking.offers if o.helper_id == helper_id and o.status == "pending"),
            None,
        )
        if target_offer is None:
            existing_offer = next((o for o in booking.offers if o.helper_id == helper_id), None)
            if existing_offer is not None and existing_offer.status == "countered":
                raise BookingStateError(
                    detail="You have already submitted a counter-offer for this booking.",
                    context={"booking_id": str(booking_id), "helper_id": str(helper_id)},
                )
            raise BookingOfferNotFoundError(
                context={"booking_id": str(booking_id), "helper_id": str(helper_id)}
            )

        # Enforce the same verified payout bank account gate as accept_booking.
        profile_res = await self._db.execute(
            select(HelperProfile).where(HelperProfile.user_id == helper_id).with_for_update()
        )
        profile = profile_res.scalar_one_or_none()
        if profile is None or not profile.paystack_recipient_code:
            raise HelperPayoutAccountRequiredError(context={"helper_id": str(helper_id)})

        if booking.recommended_price is None:
            raise BookingStateError(
                detail="Cannot submit a counter-offer without a recommended price.",
                context={"booking_id": str(booking_id)},
            )
        paid_res = await self._db.execute(
            select(Payment.id).where(Payment.booking_id == booking.id, Payment.status == "paid")
        )
        if paid_res.scalar_one_or_none() is not None:
            raise BookingPriceLockedError(context={"booking_id": str(booking_id)})
        self._assert_price_within_bounds(payload.proposed_price, booking.recommended_price)

        target_offer.status = "countered"
        target_offer.proposed_price = payload.proposed_price
        target_offer.responded_at = datetime.now(UTC)

        await self._db.commit()
        await self._db.refresh(booking)

        await self._notify_customer_counter_offer(booking, helper_id, payload.proposed_price)

        logger.info(
            "booking_counter_offer_submitted",
            booking_id=str(booking.id),
            helper_id=str(helper_id),
            offer_id=str(target_offer.id),
            proposed_price=payload.proposed_price,
        )
        return self._to_booking_response(booking)

    async def accept_counter_offer(
        self,
        booking_id: uuid.UUID,
        offer_id: uuid.UUID,
        customer_id: uuid.UUID,
    ) -> BookingResponse:
        """Accept a helper's counter-offer, locking agreed_price and superseding other offers."""
        await self._get_active_user(customer_id, required_role="customer")
        booking = await self._get_booking(booking_id, for_update=True)

        if booking.customer_id != customer_id:
            raise ForbiddenError(
                detail="Only the booking owner can accept a counter-offer.",
                context={"booking_id": str(booking_id), "user_id": str(customer_id)},
            )
        if booking.status != "matched":
            raise BookingStateError(
                detail=(
                    "Counter-offers can only be accepted while booking is 'matched' "
                    f"(current: '{booking.status}')."
                ),
                context={"booking_id": str(booking_id), "current": booking.status},
            )

        offer = next((o for o in booking.offers if o.id == offer_id), None)
        if offer is None:
            raise BookingOfferNotFoundError(
                detail="Booking offer not found.",
                context={"booking_id": str(booking_id), "offer_id": str(offer_id)},
            )
        if offer.status != "countered" or offer.proposed_price is None:
            raise BookingStateError(
                detail="Only countered offers with a proposed price can be accepted.",
                context={
                    "booking_id": str(booking_id),
                    "offer_id": str(offer_id),
                    "offer_status": offer.status,
                },
            )

        # Serialize concurrent accepts for the helper and verify no overlapping active booking.
        profile_res = await self._db.execute(
            select(HelperProfile).where(HelperProfile.user_id == offer.helper_id).with_for_update()
        )
        _ = profile_res.scalar_one_or_none()
        busy_ids = await self._get_busy_helper_ids([offer.helper_id], target_booking=booking)
        if offer.helper_id in busy_ids:
            raise HelperBusyError(context={"helper_id": str(offer.helper_id)})

        now = datetime.now(UTC)
        agreed_price = offer.proposed_price
        booking.helper_id = offer.helper_id
        booking.status = "accepted"
        booking.agreed_price = agreed_price
        booking.accepted_at = now
        booking.stale_accepted_nudge_sent_at = None

        offer.status = "accepted"
        offer.responded_at = now
        for other in booking.offers:
            if other.id != offer.id and other.status in ("pending", "countered"):
                other.status = "superseded"
                other.responded_at = now

        try:
            await self._db.commit()
        except IntegrityError as exc:
            await self._db.rollback()
            raise HelperBusyError(
                context={"helper_id": str(offer.helper_id), "booking_id": str(booking_id)}
            ) from exc

        await self._db.refresh(booking)
        await self._notify_helper_counter_offer_accepted(booking, offer.helper_id, agreed_price)

        logger.info(
            "booking_counter_offer_accepted",
            booking_id=str(booking.id),
            offer_id=str(offer.id),
            helper_id=str(offer.helper_id),
            agreed_price=agreed_price,
        )
        return self._to_booking_response(booking)

    async def decline_counter_offer(
        self,
        booking_id: uuid.UUID,
        offer_id: uuid.UUID,
        customer_id: uuid.UUID,
    ) -> BookingResponse:
        """Decline a helper's counter-offer; reverts to requested if no active offers remain."""
        await self._get_active_user(customer_id, required_role="customer")
        booking = await self._get_booking(booking_id, for_update=True)

        if booking.customer_id != customer_id:
            raise ForbiddenError(
                detail="Only the booking owner can decline a counter-offer.",
                context={"booking_id": str(booking_id), "user_id": str(customer_id)},
            )
        if booking.status != "matched":
            raise BookingStateError(
                detail=(
                    "Counter-offers can only be declined while booking is 'matched' "
                    f"(current: '{booking.status}')."
                ),
                context={"booking_id": str(booking_id), "current": booking.status},
            )

        offer = next((o for o in booking.offers if o.id == offer_id), None)
        if offer is None:
            raise BookingOfferNotFoundError(
                detail="Booking offer not found.",
                context={"booking_id": str(booking_id), "offer_id": str(offer_id)},
            )
        if offer.status != "countered":
            raise BookingStateError(
                detail="Only countered offers can be declined by the customer.",
                context={
                    "booking_id": str(booking_id),
                    "offer_id": str(offer_id),
                    "offer_status": offer.status,
                },
            )

        offer.status = "declined"
        offer.responded_at = datetime.now(UTC)

        has_remaining_active = any(o.status in ("pending", "countered") for o in booking.offers)
        if not has_remaining_active:
            self._assert_transition(booking, "requested")
            booking.status = "requested"

        await self._db.commit()
        await self._db.refresh(booking)

        logger.info(
            "booking_counter_offer_declined",
            booking_id=str(booking.id),
            offer_id=str(offer.id),
            helper_id=str(offer.helper_id),
            reverted_to_requested=not has_remaining_active,
        )
        return self._to_booking_response(booking)

    async def decline_booking(
        self,
        booking_id: uuid.UUID,
        helper_id: uuid.UUID,
    ) -> BookingResponse:
        """Decline a pending offer; reverts matched -> requested when no pending offers remain."""
        await self._get_active_user(helper_id, required_role="helper")
        booking = await self._get_booking(booking_id, for_update=True)

        if booking.customer_id == helper_id:
            raise ForbiddenError(
                detail="You cannot accept your own booking.",
                context={"booking_id": str(booking_id), "helper_id": str(helper_id)},
            )

        if booking.status != "matched":
            raise BookingStateError(
                detail=(
                    "Offers can only be declined while booking is 'matched' "
                    f"(current: '{booking.status}')."
                ),
                context={"booking_id": str(booking_id), "current": booking.status},
            )

        offer = next(
            (o for o in booking.offers if o.helper_id == helper_id and o.status == "pending"),
            None,
        )
        if offer is None:
            raise BookingOfferNotFoundError(
                context={"booking_id": str(booking_id), "helper_id": str(helper_id)}
            )

        offer.status = "declined"
        offer.responded_at = datetime.now(UTC)

        has_remaining_active = any(o.status in ("pending", "countered") for o in booking.offers)
        if not has_remaining_active:
            self._assert_transition(booking, "requested")
            booking.status = "requested"

        await self._db.commit()
        await self._db.refresh(booking)

        logger.info(
            "booking_offer_declined",
            booking_id=str(booking.id),
            helper_id=str(helper_id),
            reverted_to_requested=not has_remaining_active,
        )
        return self._to_booking_response(booking)

    async def mark_en_route(
        self,
        booking_id: uuid.UUID,
        helper_id: uuid.UUID,
        *,
        latitude: float | None = None,
        longitude: float | None = None,
        accuracy_m: float | None = None,
    ) -> BookingResponse:
        """Transition an escrow-funded accepted booking to en_route."""
        await self._get_user(helper_id, required_role="helper")
        booking = await self._get_booking(booking_id, for_update=True)

        if booking.helper_id != helper_id:
            raise ForbiddenError(
                detail="Only the assigned helper can update this booking.",
                context={"booking_id": str(booking_id), "helper_id": str(helper_id)},
            )

        if booking.status == "en_route":
            if (
                latitude is not None
                and longitude is not None
                and self._tracking_lifecycle is not None
            ):
                try:
                    await self._tracking_lifecycle.on_booking_entered_en_route(
                        booking.id,
                        latitude=latitude,
                        longitude=longitude,
                        accuracy_m=accuracy_m,
                        dest_latitude=booking.latitude,
                        dest_longitude=booking.longitude,
                    )
                except Exception as exc:
                    logger.warning(
                        "booking_tracking_seed_failed",
                        booking_id=str(booking.id),
                        error=str(exc),
                    )
            logger.info(
                "booking_en_route_idempotent",
                booking_id=str(booking.id),
                helper_id=str(helper_id),
            )
            return self._to_booking_response(booking)

        self._assert_transition(booking, "en_route")

        paid_res = await self._db.execute(
            select(Payment.id).where(Payment.booking_id == booking.id, Payment.status == "paid")
        )
        if paid_res.scalar_one_or_none() is None:
            raise PaymentRequiredError(
                detail="Customer payment must be secured in escrow before heading to the job.",
                context={"booking_id": str(booking_id)},
            )

        booking.status = "en_route"
        booking.en_route_at = datetime.now(UTC)
        try:
            await self._db.commit()
        except IntegrityError as exc:
            await self._db.rollback()
            raise HelperBusyError(
                context={"helper_id": str(helper_id), "booking_id": str(booking_id)}
            ) from exc
        await self._db.refresh(booking)

        if latitude is not None and longitude is not None and self._tracking_lifecycle is not None:
            try:
                eta_seconds = await self._tracking_lifecycle.on_booking_entered_en_route(
                    booking.id,
                    latitude=latitude,
                    longitude=longitude,
                    accuracy_m=accuracy_m,
                    dest_latitude=booking.latitude,
                    dest_longitude=booking.longitude,
                )
                if (
                    isinstance(eta_seconds, (int, float))
                    and not isinstance(eta_seconds, bool)
                    and eta_seconds > 0
                ):
                    booking.en_route_eta_seconds = float(eta_seconds)
                    await self._db.commit()
                    await self._db.refresh(booking)
            except Exception as exc:
                logger.warning(
                    "booking_tracking_seed_failed",
                    booking_id=str(booking.id),
                    error=str(exc),
                )

        await self._notify_customer_status_event(
            booking,
            event_type="booking.en_route",
            title="Helper Is On The Way",
            body=f"Your helper is heading over for your {booking.category.name} booking.",
        )

        logger.info("booking_en_route", booking_id=str(booking.id), helper_id=str(helper_id))
        return self._to_booking_response(booking)

    async def start_booking(
        self,
        booking_id: uuid.UUID,
        helper_id: uuid.UUID,
        *,
        latitude: float | None = None,
        longitude: float | None = None,
    ) -> BookingResponse:
        """Transition an en_route booking to in_progress (helper arrived & started job)."""
        await self._get_user(helper_id, required_role="helper")
        booking = await self._get_booking(booking_id, for_update=True)

        if booking.helper_id != helper_id:
            raise ForbiddenError(
                detail="Only the assigned helper can start this booking.",
                context={"booking_id": str(booking_id), "helper_id": str(helper_id)},
            )
        self._assert_transition(booking, "in_progress")
        booking.status = "in_progress"
        booking.started_at = datetime.now(UTC)
        booking.stale_in_progress_nudge_sent_at = None
        await self._db.commit()
        await self._db.refresh(booking)

        if self._tracking_lifecycle is not None:
            try:
                await self._tracking_lifecycle.on_booking_left_en_route(booking.id)
            except Exception as exc:
                logger.warning(
                    "booking_tracking_teardown_failed",
                    booking_id=str(booking.id),
                    error=str(exc),
                )

        await self._notify_customer_status_event(
            booking,
            event_type="booking.started",
            title="Work Has Started",
            body=f"Your helper has arrived and started your {booking.category.name} job.",
        )

        logger.info(
            "booking_started",
            booking_id=str(booking.id),
            helper_id=str(helper_id),
            arrival_coords_supplied=latitude is not None and longitude is not None,
        )
        return self._to_booking_response(booking)

    async def mark_done(
        self,
        booking_id: uuid.UUID,
        helper_id: uuid.UUID,
    ) -> BookingResponse:
        """Mark work finished (in_progress -> awaiting_confirmation), freeing the helper."""
        await self._get_user(helper_id, required_role="helper")
        booking = await self._get_booking(booking_id, for_update=True)

        if booking.helper_id != helper_id:
            raise ForbiddenError(
                detail="Only the assigned helper can mark this booking done.",
                context={"booking_id": str(booking_id), "helper_id": str(helper_id)},
            )
        self._assert_transition(booking, "awaiting_confirmation")

        paid_res = await self._db.execute(
            select(Payment.id).where(Payment.booking_id == booking.id, Payment.status == "paid")
        )
        if paid_res.scalar_one_or_none() is None:
            raise PaymentRequiredError(context={"booking_id": str(booking_id)})

        booking.status = "awaiting_confirmation"
        booking.helper_completed_at = datetime.now(UTC)
        await self._db.commit()
        await self._db.refresh(booking)

        await self._notify_customer_status_event(
            booking,
            event_type="booking.awaiting_confirmation",
            title="Confirm Job Completion",
            body=(
                f"Your helper marked {booking.category.name} as done. Confirm to release payment "
                "or report an issue within 12 hours."
            ),
        )

        logger.info(
            "booking_marked_done",
            booking_id=str(booking.id),
            helper_id=str(helper_id),
        )
        return self._to_booking_response(booking)

    async def confirm_completion(
        self,
        booking_id: uuid.UUID,
        customer_id: uuid.UUID,
    ) -> BookingResponse:
        """Customer confirms finished job (awaiting_confirmation -> completed) and pays out."""
        await self._get_active_user(customer_id, required_role="customer")
        booking = await self._get_booking(booking_id, for_update=True)

        if booking.customer_id != customer_id:
            raise ForbiddenError(
                detail="Only the booking customer can confirm completion.",
                context={"booking_id": str(booking_id), "user_id": str(customer_id)},
            )
        self._assert_transition(booking, "completed")

        paid_res = await self._db.execute(
            select(Payment.id).where(Payment.booking_id == booking.id, Payment.status == "paid")
        )
        if paid_res.scalar_one_or_none() is None:
            raise PaymentRequiredError(context={"booking_id": str(booking_id)})

        booking.status = "completed"
        booking.completed_at = datetime.now(UTC)
        booking.auto_confirmed = False

        if booking.helper_id is not None:
            profile_result = await self._db.execute(
                select(HelperProfile).where(HelperProfile.user_id == booking.helper_id)
            )
            profile = profile_result.scalar_one_or_none()
            if profile is not None:
                profile.completed_jobs_count += 1

        await self._db.commit()
        payout_amount_ngn: float | None = None
        if self._payment_service is not None:
            payout_res = await self._payment_service.trigger_booking_payout(booking)
            raw_amt: object = getattr(payout_res, "amount_ngn", None)
            if isinstance(raw_amt, (int, float)) and not isinstance(raw_amt, bool) and raw_amt > 0:
                payout_amount_ngn = float(raw_amt)
        await self._db.refresh(booking)

        await self._notify_customer_booking_completed(booking)
        if booking.helper_id is not None:
            payout_body = (
                f"Customer confirmed your {booking.category.name} job. "
                f"Your NGN {payout_amount_ngn:,.2f} payout (after 10% platform fee) "
                "has been initiated to your bank account."
                if payout_amount_ngn is not None
                else (
                    f"Customer confirmed your {booking.category.name} job. "
                    "Your 90% payout has been initiated to your bank account."
                )
            )
            await self._notify_user_event(
                user_id=booking.helper_id,
                booking_id=booking.id,
                event_type="payout.released",
                title="Payment Released!",
                body=payout_body,
            )

        logger.info(
            "booking_completion_confirmed",
            booking_id=str(booking.id),
            customer_id=str(customer_id),
            helper_id=str(booking.helper_id),
        )
        return self._to_booking_response(booking)

    async def no_show_rematch(
        self,
        booking_id: uuid.UUID,
        customer_id: uuid.UUID,
    ) -> BookingResponse:
        """Penalty-free customer rematch when helper fails to go en_route past grace window."""
        await self._get_active_user(customer_id, required_role="customer")
        booking = await self._get_booking(booking_id, for_update=True)

        if booking.customer_id != customer_id:
            raise ForbiddenError(
                detail="Only the booking owner can request a no-show rematch.",
                context={"booking_id": str(booking_id), "user_id": str(customer_id)},
            )
        if booking.status != "accepted" or booking.helper_id is None:
            raise BookingStateError(
                detail=(
                    "No-show rematch is only available while a booking is 'accepted' "
                    f"(current: '{booking.status}')."
                ),
                context={"booking_id": str(booking_id), "current": booking.status},
            )

        paid_res = await self._db.execute(
            select(Payment).where(Payment.booking_id == booking.id, Payment.status == "paid")
        )
        paid_payment = paid_res.scalar_one_or_none()

        now = datetime.now(UTC)
        paid_at = (
            ensure_utc(paid_payment.paid_at)
            if paid_payment is not None and paid_payment.paid_at is not None
            else None
        )
        if booking.scheduled_at is not None:
            anchor = ensure_utc(booking.scheduled_at)
            if paid_at is not None and paid_at > anchor:
                anchor = paid_at
        else:
            fallback_anchor = booking.accepted_at or booking.created_at
            anchor = paid_at if paid_at is not None else ensure_utc(fallback_anchor)

        eligible_at = anchor + timedelta(minutes=self._no_show_grace_minutes)
        if now < eligible_at:
            raise NoShowGraceNotElapsedError(
                context={
                    "booking_id": str(booking_id),
                    "eligible_at": eligible_at.isoformat(),
                }
            )

        absent_helper_id = booking.helper_id
        for offer in booking.offers:
            if offer.helper_id == absent_helper_id:
                offer.status = "no_show"
                offer.responded_at = now
                break

        self._assert_transition(booking, "requested")
        booking.status = "requested"
        booking.helper_id = None
        booking.accepted_at = None
        booking.stale_accepted_nudge_sent_at = None
        # Carry escrow over price-locked if paid; otherwise clear agreed_price.
        if paid_payment is None:
            booking.agreed_price = None

        await self._db.commit()
        await self._db.refresh(booking)

        await self._notify_user_event(
            user_id=absent_helper_id,
            booking_id=booking.id,
            event_type="booking.cancelled",
            title="Booking Reassigned (No-Show)",
            body=(
                f"You did not mark en route in time for the {booking.category.name} booking, "
                "so it has been reopened for another helper."
            ),
        )
        await self._notify_customer_status_event(
            booking,
            event_type="booking.rematched",
            title="Ready to Match a New Helper",
            body=(
                "Your previous helper was removed for no-show. "
                + (
                    "Your escrow payment is safe and carried over at the same price."
                    if paid_payment is not None
                    else "You can match a new helper right away."
                )
            ),
        )

        logger.info(
            "booking_no_show_rematch",
            booking_id=str(booking.id),
            customer_id=str(customer_id),
            absent_helper_id=str(absent_helper_id),
            escrow_carried_over=paid_payment is not None,
        )
        return self._to_booking_response(booking)

    async def open_dispute(
        self,
        booking_id: uuid.UUID,
        actor_id: uuid.UUID,
        payload: OpenDisputeRequest,
    ) -> BookingDisputeResponse:
        """Open a formal dispute on an in_progress or awaiting_confirmation booking."""
        await self._get_active_user(actor_id)
        booking = await self._get_booking(booking_id, for_update=True)

        if actor_id not in {booking.customer_id, booking.helper_id}:
            raise ForbiddenError(
                detail="Only the booking customer or assigned helper can open a dispute.",
                context={"booking_id": str(booking_id), "user_id": str(actor_id)},
            )
        self._assert_transition(booking, "disputed")

        existing_res = await self._db.execute(
            select(BookingDispute).where(BookingDispute.booking_id == booking.id)
        )
        if existing_res.scalar_one_or_none() is not None:
            raise DisputeAlreadyExistsError(context={"booking_id": str(booking_id)})

        booking.status = "disputed"
        dispute = BookingDispute(
            booking_id=booking.id,
            opened_by=actor_id,
            reason=payload.reason,
            details=payload.details,
            evidence_photo_keys=[],
            status="open",
        )
        self._db.add(dispute)
        await self._db.commit()
        await self._db.refresh(dispute)

        counterparty_id = (
            booking.helper_id if actor_id == booking.customer_id else booking.customer_id
        )
        if counterparty_id is not None:
            await self._notify_user_event(
                user_id=counterparty_id,
                booking_id=booking.id,
                event_type="dispute.opened",
                title="Booking Under Dispute",
                body=(
                    f"A dispute was opened for the {booking.category.name} booking "
                    f"({payload.reason}). Escrow funds are held while support reviews."
                ),
            )

        logger.info(
            "booking_dispute_opened",
            dispute_id=str(dispute.id),
            booking_id=str(booking.id),
            opened_by=str(actor_id),
            reason=payload.reason,
        )
        return await self._to_dispute_response(dispute)

    async def upload_dispute_evidence(
        self,
        booking_id: uuid.UUID,
        actor_id: uuid.UUID,
        file: AsyncReadableFile,
    ) -> BookingDisputeResponse:
        """Attach an evidence photo (JPEG/PNG/WebP, max 5 MiB, max 4 photos) to an open dispute."""
        await self._get_active_user(actor_id)
        if self._storage is None:
            raise StorageError(detail="Object storage is not configured for dispute evidence.")

        res = await self._db.execute(
            select(BookingDispute).where(BookingDispute.booking_id == booking_id).with_for_update()
        )
        dispute = res.scalar_one_or_none()
        if dispute is None:
            raise DisputeNotFoundError(context={"booking_id": str(booking_id)})
        if dispute.opened_by != actor_id:
            raise ForbiddenError(
                detail="Only the user who opened this dispute can upload evidence.",
                context={"booking_id": str(booking_id), "user_id": str(actor_id)},
            )
        if dispute.status != "open":
            raise BookingStateError(
                detail="Evidence can only be added while the dispute is open.",
                context={"dispute_id": str(dispute.id), "status": dispute.status},
            )
        if len(dispute.evidence_photo_keys) >= MAX_DISPUTE_EVIDENCE_PHOTOS:
            raise BookingStateError(
                detail=f"At most {MAX_DISPUTE_EVIDENCE_PHOTOS} evidence photos may be attached.",
                context={"dispute_id": str(dispute.id)},
            )

        validated = await validate_image_upload(file, max_bytes=MAX_DISPUTE_PHOTO_BYTES)
        key = f"dispute-evidence/{booking_id}/{uuid.uuid4()}.{validated.extension}"
        await self._storage.upload(
            key,
            validated.data,
            content_type=validated.content_type,
        )
        dispute.evidence_photo_keys = [*dispute.evidence_photo_keys, key]
        await self._db.commit()
        await self._db.refresh(dispute)

        logger.info(
            "booking_dispute_evidence_uploaded",
            dispute_id=str(dispute.id),
            booking_id=str(booking_id),
            evidence_count=len(dispute.evidence_photo_keys),
        )
        return await self._to_dispute_response(dispute)

    async def get_booking_dispute(
        self,
        booking_id: uuid.UUID,
        actor_id: uuid.UUID,
    ) -> BookingDisputeResponse:
        """Fetch the dispute record for a booking (customer, assigned helper, or admin)."""
        actor = await self._get_user(actor_id)
        booking = await self._get_booking(booking_id)

        is_authorized = (
            actor.role == "admin"
            or actor_id == booking.customer_id
            or actor_id == booking.helper_id
        )
        if not is_authorized:
            raise ForbiddenError(
                detail="You do not have access to this booking's dispute.",
                context={"booking_id": str(booking_id), "user_id": str(actor_id)},
            )

        res = await self._db.execute(
            select(BookingDispute).where(BookingDispute.booking_id == booking.id)
        )
        dispute = res.scalar_one_or_none()
        if dispute is None:
            raise DisputeNotFoundError(context={"booking_id": str(booking_id)})
        return await self._to_dispute_response(dispute)

    async def preview_cancellation(
        self,
        booking_id: uuid.UUID,
        actor_id: uuid.UUID,
        *,
        now_utc: datetime | None = None,
    ) -> CancellationPreviewResponse:
        """Preview exact cancellation eligibility, fees, and refund split before confirming."""
        await self._get_active_user(actor_id)
        booking = await self._get_booking(booking_id)

        if actor_id not in {booking.customer_id, booking.helper_id}:
            raise ForbiddenError(
                detail="Only the customer or assigned helper can view cancellation details.",
                context={"booking_id": str(booking_id), "user_id": str(actor_id)},
            )

        current = ensure_utc(now_utc) if now_utc is not None else datetime.now(UTC)
        cancellable = booking.can_transition_to("cancelled")
        actor_is_customer = actor_id == booking.customer_id

        agreed_amount_kobo = 0
        paid_res = await self._db.execute(
            select(Payment.amount_kobo).where(
                Payment.booking_id == booking.id,
                Payment.status == "paid",
            )
        )
        paid_amount_raw: object = paid_res.scalar_one_or_none()
        if isinstance(paid_amount_raw, int) and paid_amount_raw > 0:
            agreed_amount_kobo = paid_amount_raw
        elif booking.agreed_price is not None and booking.agreed_price > 0:
            agreed_amount_kobo = round(booking.agreed_price * 100)

        evaluation = evaluate_en_route_cancellation(
            booking_status=booking.status,
            actor_is_customer=actor_is_customer,
            agreed_amount_kobo=agreed_amount_kobo,
            en_route_at=booking.en_route_at,
            en_route_eta_seconds=getattr(booking, "en_route_eta_seconds", None),
            now_utc=current,
            helper_rate=self._en_route_cancel_helper_rate,
            platform_rate=self._en_route_cancel_platform_rate,
            grace_minutes=self._en_route_cancel_grace_minutes,
            eta_buffer_minutes=self._en_route_cancel_eta_buffer_minutes,
            fallback_eta_minutes=self._en_route_cancel_fallback_eta_minutes,
        )

        message = evaluation.message
        if not cancellable:
            message = (
                f"This booking is in '{booking.status}' status and can no longer be cancelled."
            )

        return CancellationPreviewResponse(
            booking_id=booking.id,
            status=cast(BookingStatus, booking.status),
            cancellable=cancellable,
            fee_applies=evaluation.fee_applies if cancellable else False,
            policy_reason=evaluation.policy_reason,
            agreed_amount_kobo=evaluation.agreed_amount_kobo,
            agreed_amount_ngn=round(evaluation.agreed_amount_kobo / 100.0, 2),
            refund_kobo=evaluation.refund_kobo,
            refund_ngn=round(evaluation.refund_kobo / 100.0, 2),
            cancellation_fee_kobo=evaluation.cancellation_fee_kobo,
            cancellation_fee_ngn=round(evaluation.cancellation_fee_kobo / 100.0, 2),
            helper_compensation_kobo=evaluation.helper_compensation_kobo,
            helper_compensation_ngn=round(evaluation.helper_compensation_kobo / 100.0, 2),
            platform_fee_kobo=evaluation.platform_fee_kobo,
            platform_fee_ngn=round(evaluation.platform_fee_kobo / 100.0, 2),
            helper_rate=self._en_route_cancel_helper_rate,
            platform_rate=self._en_route_cancel_platform_rate,
            grace_ends_at=evaluation.grace_ends_at,
            free_cancel_at=evaluation.free_cancel_at,
            message=message,
        )

    async def cancel_booking(
        self,
        booking_id: uuid.UUID,
        actor_id: uuid.UUID,
        *,
        reason: str | None = None,
        now_utc: datetime | None = None,
    ) -> BookingResponse:
        """Cancel a booking from a cancellable state (customer or assigned helper)."""
        await self._get_active_user(actor_id)
        booking = await self._get_booking(booking_id, for_update=True)

        if actor_id not in {booking.customer_id, booking.helper_id}:
            raise ForbiddenError(
                detail="Only the customer or assigned helper can cancel this booking.",
                context={"booking_id": str(booking_id), "user_id": str(actor_id)},
            )
        self._assert_transition(booking, "cancelled")

        previous_status = booking.status
        actor_is_customer = actor_id == booking.customer_id
        now = ensure_utc(now_utc) if now_utc is not None else datetime.now(UTC)

        en_route_eval: EnRouteCancellationEvaluation | None = None
        if previous_status == "en_route":
            agreed_amount_kobo = 0
            if self._payment_service is not None:
                paid_res = await self._db.execute(
                    select(Payment.amount_kobo).where(
                        Payment.booking_id == booking.id,
                        Payment.status == "paid",
                    )
                )
                paid_amount_raw: object = paid_res.scalar_one_or_none()
                if isinstance(paid_amount_raw, int) and paid_amount_raw > 0:
                    agreed_amount_kobo = paid_amount_raw
            if agreed_amount_kobo == 0 and booking.agreed_price is not None:
                agreed_amount_kobo = round(booking.agreed_price * 100)

            en_route_eval = evaluate_en_route_cancellation(
                booking_status=previous_status,
                actor_is_customer=actor_is_customer,
                agreed_amount_kobo=agreed_amount_kobo,
                en_route_at=booking.en_route_at,
                en_route_eta_seconds=getattr(booking, "en_route_eta_seconds", None),
                now_utc=now,
                helper_rate=self._en_route_cancel_helper_rate,
                platform_rate=self._en_route_cancel_platform_rate,
                grace_minutes=self._en_route_cancel_grace_minutes,
                eta_buffer_minutes=self._en_route_cancel_eta_buffer_minutes,
                fallback_eta_minutes=self._en_route_cancel_fallback_eta_minutes,
            )

        booking.status = "cancelled"
        booking.cancellation_reason = reason
        booking.cancelled_by = actor_id
        for offer in booking.offers:
            if offer.status in ("pending", "countered"):
                offer.status = "expired"
                offer.responded_at = now

        await self._db.commit()

        if previous_status == "en_route" and self._tracking_lifecycle is not None:
            try:
                await self._tracking_lifecycle.on_booking_left_en_route(
                    booking.id,
                    reason="cancelled",
                )
            except Exception as exc:
                logger.warning(
                    "booking_cancel_tracking_teardown_failed",
                    booking_id=str(booking.id),
                    error=str(exc),
                )

        settled_compensation = False
        if self._payment_service is not None:
            if en_route_eval is not None and en_route_eval.fee_applies:
                settled = await self._payment_service.settle_en_route_cancellation(
                    booking,
                    refund_kobo=en_route_eval.refund_kobo,
                    helper_compensation_kobo=en_route_eval.helper_compensation_kobo,
                    platform_fee_kobo=en_route_eval.platform_fee_kobo,
                    now_utc=now,
                )
                settled_compensation = settled is not None
            else:
                await self._payment_service.refund_booking_payment_if_paid(booking.id)
        await self._db.refresh(booking)

        counterparty_id = booking.helper_id if actor_is_customer else booking.customer_id
        if settled_compensation and en_route_eval is not None and booking.helper_id is not None:
            comp_ngn = round(en_route_eval.helper_compensation_kobo / 100.0, 2)
            refund_ngn = round(en_route_eval.refund_kobo / 100.0, 2)
            fee_ngn = round(en_route_eval.cancellation_fee_kobo / 100.0, 2)
            await self._notify_user_event(
                user_id=booking.helper_id,
                booking_id=booking.id,
                event_type="booking.cancelled",
                title="Booking Cancelled — Compensation Queued",
                body=(
                    f"The customer cancelled the {booking.category.name} booking while you were "
                    f"en route. NGN {comp_ngn:,.2f} travel compensation has been queued for payout."
                ),
            )
            await self._notify_user_event(
                user_id=booking.customer_id,
                booking_id=booking.id,
                event_type="booking.cancelled",
                title="Booking Cancelled — 70% Refund Initiated",
                body=(
                    f"Your {booking.category.name} booking was cancelled while your helper was "
                    f"en route. NGN {refund_ngn:,.2f} is being refunded "
                    f"(NGN {fee_ngn:,.2f} cancellation fee applied)."
                ),
            )
        elif counterparty_id is not None:
            reason_suffix = (
                f" Reason: {booking.cancellation_reason}" if booking.cancellation_reason else ""
            )
            await self._notify_user_event(
                user_id=counterparty_id,
                booking_id=booking.id,
                event_type="booking.cancelled",
                title="Booking Cancelled",
                body=(
                    f"The {booking.category.name} booking near {booking.address} "
                    f"was cancelled.{reason_suffix}"
                ),
            )

        logger.info(
            "booking_cancelled",
            booking_id=str(booking.id),
            cancelled_by=str(actor_id),
            previous_status=previous_status,
            policy_reason=(
                en_route_eval.policy_reason if en_route_eval is not None else "not_en_route"
            ),
            fee_applied=settled_compensation,
        )
        return self._to_booking_response(booking)

    async def reschedule_booking(
        self,
        booking_id: uuid.UUID,
        customer_id: uuid.UUID,
        scheduled_at: datetime,
    ) -> BookingResponse:
        """Reschedule a booking to a concrete future appointment time."""
        await self._get_active_user(customer_id, required_role="customer")
        booking = await self._get_booking(booking_id, for_update=True)

        if booking.customer_id != customer_id:
            raise ForbiddenError(
                detail="Only the booking owner can reschedule this booking.",
                context={"booking_id": str(booking_id), "user_id": str(customer_id)},
            )
        if booking.status not in ("requested", "matched", "accepted"):
            raise BookingStateError(
                detail=(
                    "Bookings can only be rescheduled in 'requested', 'matched', or 'accepted' "
                    f"status (current: '{booking.status}')."
                ),
                context={"booking_id": str(booking_id), "current": booking.status},
            )

        previous_status = booking.status
        previous_helper_id = booking.helper_id
        normalized_scheduled_at = ensure_utc(scheduled_at)

        booking.scheduled_at = normalized_scheduled_at
        price = recommend_price(
            PricingRequest(
                category=booking.category.slug,
                distance_km=0.0,
                urgency=cast(BookingUrgency, booking.urgency),
                requested_at=normalized_scheduled_at,
                duration_hours=booking.duration_hours,
                base_price_override=booking.category.base_price_ngn,
            )
        )
        booking.min_price = price.minimum
        booking.recommended_price = price.recommended
        booking.max_price = price.maximum

        if previous_status in ("matched", "accepted"):
            paid_res = await self._db.execute(
                select(Payment.id).where(Payment.booking_id == booking.id, Payment.status == "paid")
            )
            is_paid = paid_res.scalar_one_or_none() is not None
            self._assert_transition(booking, "requested")
            booking.status = "requested"
            booking.helper_id = None
            booking.accepted_at = None
            booking.stale_accepted_nudge_sent_at = None
            if not is_paid:
                booking.agreed_price = None
            # Offers are bound to the previous slot; clear so helpers can be re-matched cleanly.
            booking.offers.clear()

        await self._db.commit()
        await self._db.refresh(booking)

        if previous_status == "accepted" and previous_helper_id is not None:
            await self._notify_helper_rescheduled(booking, previous_helper_id)

        logger.info(
            "booking_rescheduled",
            booking_id=str(booking.id),
            customer_id=str(customer_id),
            previous_status=previous_status,
            scheduled_at=normalized_scheduled_at.isoformat(),
        )
        return self._to_booking_response(booking)

    # ─── Read / List ──────────────────────────────────────────────────────────

    async def get_booking(
        self,
        booking_id: uuid.UUID,
        actor_id: uuid.UUID,
    ) -> BookingResponse:
        """Fetch booking detail for customer, assigned/offered helper, or admin."""
        actor = await self._get_user(actor_id)
        booking = await self._get_booking(booking_id)

        if not actor.is_active and actor_id != booking.helper_id:
            raise InactiveUserError(context={"user_id": str(actor_id)})

        offered_helper_ids = {o.helper_id for o in booking.offers}
        is_authorized = (
            actor.role == "admin"
            or actor_id == booking.customer_id
            or actor_id == booking.helper_id
            or actor_id in offered_helper_ids
        )
        if not is_authorized:
            raise ForbiddenError(
                detail="You do not have access to this booking.",
                context={"booking_id": str(booking_id), "user_id": str(actor_id)},
            )
        return self._to_booking_response(booking)

    @staticmethod
    def _build_list_filters_and_order(
        base_filters: list[ColumnElement[bool]],
        *,
        status: BookingStatus | None,
        scheduled_from: datetime | None,
        scheduled_to: datetime | None,
        sort_by: BookingSortBy,
        sort_order: SortOrder,
    ) -> tuple[list[ColumnElement[bool]], ColumnElement[datetime], ColumnElement[uuid.UUID]]:
        effective_time = func.coalesce(Booking.scheduled_at, Booking.created_at)
        filters = list(base_filters)
        if status is not None:
            filters.append(Booking.status == status)
        if scheduled_from is not None:
            filters.append(effective_time >= ensure_utc(scheduled_from))
        if scheduled_to is not None:
            filters.append(effective_time <= ensure_utc(scheduled_to))

        sort_expr = effective_time if sort_by == "scheduled_at" else Booking.created_at
        primary_order = sort_expr.asc() if sort_order == "asc" else sort_expr.desc()
        tie_order = Booking.id.asc() if sort_order == "asc" else Booking.id.desc()
        return filters, primary_order, tie_order

    async def list_customer_bookings(
        self,
        customer_id: uuid.UUID,
        *,
        status: BookingStatus | None = None,
        scheduled_from: datetime | None = None,
        scheduled_to: datetime | None = None,
        sort_by: BookingSortBy = "scheduled_at",
        sort_order: SortOrder = "desc",
        page: int = 1,
        page_size: int = 20,
    ) -> PaginatedBookingsResponse:
        """List a customer's bookings with scheduling filters and pagination."""
        await self._get_active_user(customer_id, required_role="customer")

        filters, primary_order, tie_order = self._build_list_filters_and_order(
            [Booking.customer_id == customer_id],
            status=status,
            scheduled_from=scheduled_from,
            scheduled_to=scheduled_to,
            sort_by=sort_by,
            sort_order=sort_order,
        )

        total_result = await self._db.execute(select(func.count(Booking.id)).where(*filters))
        total = int(total_result.scalar_one())

        offset = (page - 1) * page_size
        rows_result = await self._db.execute(
            select(Booking)
            .options(selectinload(Booking.category), selectinload(Booking.offers))
            .where(*filters)
            .order_by(primary_order, tie_order)
            .offset(offset)
            .limit(page_size)
        )
        bookings = list(rows_result.scalars().all())
        return PaginatedBookingsResponse(
            items=[self._to_booking_response(b) for b in bookings],
            total=total,
            page=page,
            page_size=page_size,
        )

    async def list_helper_bookings(
        self,
        helper_id: uuid.UUID,
        *,
        status: BookingStatus | None = None,
        scheduled_from: datetime | None = None,
        scheduled_to: datetime | None = None,
        sort_by: BookingSortBy = "scheduled_at",
        sort_order: SortOrder = "desc",
        page: int = 1,
        page_size: int = 20,
    ) -> PaginatedBookingsResponse:
        """List a helper's job queue (assigned bookings + pending offers)."""
        await self._get_user(helper_id, required_role="helper")

        pending_offer_subq = (
            select(BookingOffer.booking_id)
            .where(
                BookingOffer.helper_id == helper_id,
                BookingOffer.status.in_(("pending", "countered")),
            )
            .scalar_subquery()
        )
        ownership_filter = or_(
            Booking.helper_id == helper_id,
            Booking.id.in_(pending_offer_subq),
        )
        filters, primary_order, tie_order = self._build_list_filters_and_order(
            [ownership_filter],
            status=status,
            scheduled_from=scheduled_from,
            scheduled_to=scheduled_to,
            sort_by=sort_by,
            sort_order=sort_order,
        )

        total_result = await self._db.execute(select(func.count(Booking.id)).where(*filters))
        total = int(total_result.scalar_one())

        offset = (page - 1) * page_size
        rows_result = await self._db.execute(
            select(Booking)
            .options(selectinload(Booking.category), selectinload(Booking.offers))
            .where(*filters)
            .order_by(primary_order, tie_order)
            .offset(offset)
            .limit(page_size)
        )
        bookings = list(rows_result.scalars().all())
        return PaginatedBookingsResponse(
            items=[self._to_booking_response(b) for b in bookings],
            total=total,
            page=page,
            page_size=page_size,
        )
