"""Reviews module service — post-booking ratings and automatic trust score recalculation."""

import uuid
from datetime import UTC, datetime, timedelta

import structlog
from app.core.exceptions import (
    BookingNotFoundError,
    InactiveUserError,
    ReviewAlreadyExistsError,
    ReviewBookingNotCompletedError,
    ReviewNotAllowedError,
    ReviewWindowExpiredError,
    UserNotFoundError,
)
from app.engines.trust import TrustInput, calculate_trust_score
from app.modules.bookings.model import Booking
from app.modules.bookings.service import ensure_utc
from app.modules.helpers.model import HelperProfile
from app.modules.notifications.service import NotificationService
from app.modules.reviews.model import Review
from app.modules.reviews.schemas import (
    CreateReviewRequest,
    PaginatedHelperReviewsResponse,
    ReviewResponse,
)
from app.modules.users.model import User
from sqlalchemy import case, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

logger = structlog.get_logger(__name__)

_ACCEPTED_OUTCOME_STATUSES: tuple[str, ...] = (
    "accepted",
    "en_route",
    "in_progress",
    "completed",
    "cancelled",
    "disputed",
)


class ReviewService:
    """Business logic for post-booking customer reviews and helper trust score updates."""

    def __init__(
        self,
        db: AsyncSession,
        *,
        review_window_days: int = 14,
        notification_service: NotificationService | None = None,
    ) -> None:
        self._db = db
        self._review_window_days = review_window_days
        self._notification_service = notification_service

    async def _get_active_user(self, user_id: uuid.UUID) -> User:
        user = await self._db.get(User, user_id)
        if user is None:
            raise UserNotFoundError(context={"user_id": str(user_id)})
        if not user.is_active:
            raise InactiveUserError(context={"user_id": str(user_id)})
        return user

    async def _recalculate_helper_reputation(self, helper_id: uuid.UUID) -> tuple[float, float]:
        """Recompute helper avg_rating and trust_score from reviews and booking history."""
        avg_res = await self._db.execute(
            select(func.avg(Review.rating)).where(Review.reviewee_id == helper_id)
        )
        raw_avg = avg_res.scalar_one_or_none()
        avg_rating = round(float(raw_avg), 2) if raw_avg is not None else 0.0

        stats_stmt = select(
            func.count(Booking.id).label("total_accepted"),
            func.coalesce(
                func.sum(case((Booking.status == "completed", 1), else_=0)),
                0,
            ).label("completed_count"),
            func.coalesce(
                func.sum(
                    case(
                        (
                            (Booking.status == "cancelled") & (Booking.cancelled_by == helper_id),
                            1,
                        ),
                        else_=0,
                    )
                ),
                0,
            ).label("helper_cancelled_count"),
            func.coalesce(
                func.sum(case((Booking.status == "disputed", 1), else_=0)),
                0,
            ).label("open_disputes"),
        ).where(
            Booking.helper_id == helper_id,
            Booking.status.in_(_ACCEPTED_OUTCOME_STATUSES),
        )
        stats_row = (await self._db.execute(stats_stmt)).one()
        total_accepted = int(stats_row.total_accepted or 0)
        completed_count = int(stats_row.completed_count or 0)
        helper_cancelled_count = int(stats_row.helper_cancelled_count or 0)
        open_disputes = int(stats_row.open_disputes or 0)

        completion_rate = completed_count / total_accepted if total_accepted > 0 else 1.0
        cancellation_rate = helper_cancelled_count / total_accepted if total_accepted > 0 else 0.0

        helper_user = await self._db.get(User, helper_id)
        is_id_verified = bool(helper_user.is_id_verified) if helper_user is not None else False

        new_trust_score = calculate_trust_score(
            TrustInput(
                avg_rating=avg_rating,
                completion_rate=completion_rate,
                is_id_verified=is_id_verified,
                open_disputes=open_disputes,
                cancellation_rate=cancellation_rate,
            )
        )

        if helper_user is not None:
            helper_user.trust_score = new_trust_score

        profile_res = await self._db.execute(
            select(HelperProfile).where(HelperProfile.user_id == helper_id)
        )
        profile = profile_res.scalar_one_or_none()
        if profile is not None:
            profile.avg_rating = avg_rating

        return avg_rating, new_trust_score

    async def create_review(
        self,
        reviewer_id: uuid.UUID,
        payload: CreateReviewRequest,
    ) -> ReviewResponse:
        """Create an immutable customer review after completion and update helper trust score."""
        reviewer = await self._get_active_user(reviewer_id)

        booking_res = await self._db.execute(
            select(Booking).where(Booking.id == payload.booking_id).with_for_update()
        )
        booking = booking_res.scalar_one_or_none()
        if booking is None:
            raise BookingNotFoundError(context={"booking_id": str(payload.booking_id)})

        if booking.customer_id != reviewer_id or booking.helper_id is None:
            raise ReviewNotAllowedError(
                context={"booking_id": str(booking.id), "reviewer_id": str(reviewer_id)}
            )

        if booking.status != "completed":
            raise ReviewBookingNotCompletedError(
                context={"booking_id": str(booking.id), "status": booking.status}
            )

        completed_ref = (
            booking.completed_at if booking.completed_at is not None else booking.updated_at
        )
        deadline = ensure_utc(completed_ref) + timedelta(days=self._review_window_days)
        if datetime.now(UTC) > deadline:
            raise ReviewWindowExpiredError(
                detail=(
                    f"Reviews must be submitted within {self._review_window_days} days "
                    "of completion."
                ),
                context={
                    "booking_id": str(booking.id),
                    "window_days": self._review_window_days,
                },
            )

        existing_res = await self._db.execute(
            select(Review.id).where(
                Review.booking_id == booking.id,
                Review.reviewer_id == reviewer_id,
            )
        )
        if existing_res.scalar_one_or_none() is not None:
            raise ReviewAlreadyExistsError(
                context={"booking_id": str(booking.id), "reviewer_id": str(reviewer_id)}
            )

        review = Review(
            booking_id=booking.id,
            reviewer_id=reviewer_id,
            reviewee_id=booking.helper_id,
            rating=payload.rating,
            comment=payload.comment,
        )
        self._db.add(review)
        try:
            await self._db.flush()
        except IntegrityError as exc:
            await self._db.rollback()
            raise ReviewAlreadyExistsError(
                context={"booking_id": str(booking.id), "reviewer_id": str(reviewer_id)}
            ) from exc

        avg_rating, new_trust_score = await self._recalculate_helper_reputation(booking.helper_id)
        await self._db.commit()
        await self._db.refresh(review)

        logger.info(
            "review_created",
            review_id=str(review.id),
            booking_id=str(booking.id),
            reviewer_id=str(reviewer_id),
            reviewee_id=str(booking.helper_id),
            rating=review.rating,
            helper_avg_rating=avg_rating,
            helper_trust_score=new_trust_score,
        )

        if self._notification_service is not None:
            try:
                await self._notification_service.notify_user(
                    user_id=booking.helper_id,
                    event_type="review.received",
                    title="New Customer Review",
                    body=f"{reviewer.full_name} rated your service {review.rating}/5.",
                    data={
                        "event": "review.received",
                        "booking_id": str(booking.id),
                        "review_id": str(review.id),
                        "rating": str(review.rating),
                    },
                    commit=True,
                )
            except Exception as exc:
                logger.warning(
                    "review_received_notification_failed",
                    review_id=str(review.id),
                    helper_id=str(booking.helper_id),
                    error=str(exc),
                )

        return ReviewResponse(
            id=review.id,
            booking_id=review.booking_id,
            reviewer_id=review.reviewer_id,
            reviewer_name=reviewer.full_name,
            reviewee_id=review.reviewee_id,
            rating=review.rating,
            comment=review.comment,
            created_at=review.created_at,
        )

    async def list_helper_reviews(
        self,
        helper_id: uuid.UUID,
        *,
        page: int = 1,
        page_size: int = 20,
    ) -> PaginatedHelperReviewsResponse:
        """Return paginated public reviews and aggregate rating for a helper."""
        helper_user = await self._db.get(User, helper_id)
        if helper_user is None:
            raise UserNotFoundError(context={"user_id": str(helper_id)})

        agg_res = await self._db.execute(
            select(func.count(Review.id), func.avg(Review.rating)).where(
                Review.reviewee_id == helper_id
            )
        )
        total_raw, avg_raw = agg_res.one()
        total_reviews = int(total_raw or 0)
        avg_rating = round(float(avg_raw), 2) if avg_raw is not None else 0.0

        rows_stmt = (
            select(Review)
            .options(selectinload(Review.reviewer))
            .where(Review.reviewee_id == helper_id)
            .order_by(Review.created_at.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        rows = (await self._db.execute(rows_stmt)).scalars().all()

        items = [
            ReviewResponse(
                id=row.id,
                booking_id=row.booking_id,
                reviewer_id=row.reviewer_id,
                reviewer_name=row.reviewer.full_name if row.reviewer is not None else None,
                reviewee_id=row.reviewee_id,
                rating=row.rating,
                comment=row.comment,
                created_at=row.created_at,
            )
            for row in rows
        ]
        return PaginatedHelperReviewsResponse(
            helper_id=helper_id,
            avg_rating=avg_rating,
            total_reviews=total_reviews,
            items=items,
            page=page,
            page_size=page_size,
        )
