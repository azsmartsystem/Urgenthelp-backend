"""Helper service — helper profile management and geospatial nearby search."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import cast
from zoneinfo import ZoneInfo

import structlog
from app.core.exceptions import (
    CategoryNotFoundError,
    ForbiddenError,
    InactiveUserError,
    UserNotFoundError,
)
from app.core.geo import bounding_box, haversine_km
from app.modules.bookings.model import Booking
from app.modules.bookings.service import (
    DEFAULT_CONFLICT_BUFFER_MINUTES,
    booking_time_window,
    ensure_utc,
    windows_overlap,
)
from app.modules.categories.model import ServiceCategory
from app.modules.helpers.model import HelperCategory, HelperProfile
from app.modules.helpers.schemas import (
    AddressType,
    DayOfWeek,
    DaySchedule,
    EarningsPeriodBreakdown,
    HelperAvailabilityResponse,
    HelperCategorySummary,
    HelperEarningsResponse,
    HelperProfileResponse,
    HelperStatsResponse,
    NearbyHelperResponse,
    UpdateHelperProfileRequest,
)
from app.modules.payments.model import Payment, Payout
from app.modules.reviews.model import Review
from app.modules.users.model import User
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

logger = structlog.get_logger(__name__)

LAGOS_TZ = ZoneInfo("Africa/Lagos")
DEFAULT_ON_TIME_GRACE_MINUTES = 15


class HelperService:
    """Business logic for helper profiles and nearby helper discovery."""

    def __init__(
        self,
        db: AsyncSession,
        conflict_buffer_minutes: int = DEFAULT_CONFLICT_BUFFER_MINUTES,
        on_time_grace_minutes: int = DEFAULT_ON_TIME_GRACE_MINUTES,
    ) -> None:
        self._db = db
        self._conflict_buffer_minutes = conflict_buffer_minutes
        self._on_time_grace_minutes = on_time_grace_minutes

    async def _get_active_helper_user(self, user_id: uuid.UUID) -> User:
        result = await self._db.execute(select(User).where(User.id == user_id))
        user = result.scalar_one_or_none()
        if user is None:
            raise UserNotFoundError(context={"user_id": str(user_id)})
        if not user.is_active:
            raise InactiveUserError(context={"user_id": str(user_id)})
        if user.role == "admin":
            raise ForbiddenError(
                detail="Only helper accounts can access helper profile endpoints.",
                context={"user_id": str(user_id), "role": user.role},
            )
        if user.role != "helper":
            profile_res = await self._db.execute(
                select(HelperProfile.id).where(HelperProfile.user_id == user.id)
            )
            profile_id: object = profile_res.scalar_one_or_none()
            if not isinstance(profile_id, uuid.UUID):
                raise ForbiddenError(
                    detail="Only helper accounts can access helper profile endpoints.",
                    context={"user_id": str(user_id), "role": user.role},
                )
        return user

    async def become_helper(self, user_id: uuid.UUID) -> HelperProfileResponse:
        """Idempotently activate helper capability for any active non-admin user."""
        result = await self._db.execute(select(User).where(User.id == user_id))
        user = result.scalar_one_or_none()
        if user is None:
            raise UserNotFoundError(context={"user_id": str(user_id)})
        if not user.is_active:
            raise InactiveUserError(context={"user_id": str(user_id)})
        if user.role == "admin":
            raise ForbiddenError(
                detail="Admin accounts cannot become helpers.",
                context={"user_id": str(user_id), "role": user.role},
            )
        profile = await self._get_or_create_profile(user)
        logger.info("helper_profile_activated", user_id=str(user_id), profile_id=str(profile.id))
        return self._to_profile_response(user, profile)

    async def _get_or_create_profile(self, user: User) -> HelperProfile:
        result = await self._db.execute(
            select(HelperProfile)
            .options(selectinload(HelperProfile.categories))
            .where(HelperProfile.user_id == user.id)
        )
        profile = result.scalar_one_or_none()
        if profile is not None:
            return profile

        profile = HelperProfile(user_id=user.id)
        self._db.add(profile)
        await self._db.commit()
        await self._db.refresh(profile)
        return profile

    @staticmethod
    def _parse_schedule(
        raw: dict[str, object] | None,
    ) -> dict[DayOfWeek, DaySchedule] | None:
        if raw is None:
            return None
        parsed: dict[DayOfWeek, DaySchedule] = {}
        for day_key, window in raw.items():
            parsed[cast(DayOfWeek, day_key)] = DaySchedule.model_validate(window)
        return parsed

    @classmethod
    def _to_profile_response(cls, user: User, profile: HelperProfile) -> HelperProfileResponse:
        categories = [
            HelperCategorySummary.model_validate(cat)
            for cat in sorted(profile.categories, key=lambda c: c.name)
        ]
        return HelperProfileResponse(
            id=profile.id,
            user_id=user.id,
            full_name=user.full_name,
            profile_photo_url=user.profile_photo_url,
            is_id_verified=user.is_id_verified,
            trust_score=user.trust_score,
            address=user.address,
            address_type=cast(AddressType | None, user.address_type),
            latitude=user.latitude,
            longitude=user.longitude,
            nearest_landmark=profile.nearest_landmark,
            bio=profile.bio,
            service_radius_km=profile.service_radius_km,
            is_available=profile.is_available,
            availability_schedule=cls._parse_schedule(profile.availability_schedule),
            certifications=list(profile.certifications),
            avg_rating=profile.avg_rating,
            completed_jobs_count=profile.completed_jobs_count,
            categories=categories,
        )

    async def get_my_profile(self, user_id: uuid.UUID) -> HelperProfileResponse:
        """Fetch (or lazily initialize) the authenticated helper's profile."""
        user = await self._get_active_helper_user(user_id)
        profile = await self._get_or_create_profile(user)
        return self._to_profile_response(user, profile)

    async def update_helper_profile(
        self,
        user_id: uuid.UUID,
        payload: UpdateHelperProfileRequest,
    ) -> HelperProfileResponse:
        """Update helper skills (categories), radius, availability, bio, and certifications."""
        user = await self._get_active_helper_user(user_id)
        profile = await self._get_or_create_profile(user)
        fields = payload.model_fields_set

        if "bio" in fields:
            profile.bio = payload.bio
        if "nearest_landmark" in fields and payload.nearest_landmark is not None:
            profile.nearest_landmark = payload.nearest_landmark
        if "address_type" in fields and payload.address_type is not None:
            user.address_type = payload.address_type
        if "service_radius_km" in fields and payload.service_radius_km is not None:
            profile.service_radius_km = payload.service_radius_km
        if "is_available" in fields and payload.is_available is not None:
            profile.is_available = payload.is_available
        if "availability_schedule" in fields:
            if payload.availability_schedule is None:
                profile.availability_schedule = None
            else:
                profile.availability_schedule = {
                    day: window.model_dump()
                    for day, window in payload.availability_schedule.items()
                }
        if "certifications" in fields and payload.certifications is not None:
            profile.certifications = list(payload.certifications)

        if "category_ids" in fields and payload.category_ids is not None:
            deduped_ids = list(dict.fromkeys(payload.category_ids))
            if not deduped_ids:
                profile.categories = []
            else:
                cat_result = await self._db.execute(
                    select(ServiceCategory).where(
                        ServiceCategory.id.in_(deduped_ids),
                        ServiceCategory.is_active.is_(True),
                    )
                )
                found_categories = list(cat_result.scalars().all())
                found_ids = {cat.id for cat in found_categories}
                missing = [str(cid) for cid in deduped_ids if cid not in found_ids]
                if missing:
                    raise CategoryNotFoundError(
                        detail="One or more service categories do not exist or are inactive.",
                        context={"missing_category_ids": missing},
                    )
                profile.categories = found_categories

        await self._db.commit()
        await self._db.refresh(profile)

        logger.info("helper_profile_updated", user_id=str(user_id), profile_id=str(profile.id))
        return self._to_profile_response(user, profile)

    async def set_availability(
        self,
        user_id: uuid.UUID,
        *,
        is_available: bool,
    ) -> HelperAvailabilityResponse:
        """Toggle a helper's online availability status."""
        user = await self._get_active_helper_user(user_id)
        profile = await self._get_or_create_profile(user)
        profile.is_available = is_available
        await self._db.commit()
        await self._db.refresh(profile)
        logger.info(
            "helper_availability_updated",
            user_id=str(user_id),
            is_available=profile.is_available,
        )
        return HelperAvailabilityResponse(is_available=profile.is_available)

    @staticmethod
    def _build_earnings_bucket(payouts: list[Payout]) -> EarningsPeriodBreakdown:
        settled_kobo = sum(p.amount_kobo for p in payouts if p.status == "success")
        pending_kobo = sum(p.amount_kobo for p in payouts if p.status in ("pending", "processing"))
        completed_jobs_count = sum(
            1 for p in payouts if (p.payout_type or "job_settlement") == "job_settlement"
        )
        return EarningsPeriodBreakdown(
            settled_kobo=settled_kobo,
            settled_ngn=round(settled_kobo / 100.0, 2),
            pending_kobo=pending_kobo,
            pending_ngn=round(pending_kobo / 100.0, 2),
            jobs_count=completed_jobs_count,
        )

    async def get_my_earnings(
        self,
        user_id: uuid.UUID,
        *,
        now_utc: datetime | None = None,
    ) -> HelperEarningsResponse:
        """Compute helper earnings across WAT (Africa/Lagos) day/week/month/all-time windows."""
        user = await self._get_active_helper_user(user_id)
        await self._get_or_create_profile(user)

        current_utc = ensure_utc(now_utc) if now_utc is not None else datetime.now(UTC)
        now_wat = current_utc.astimezone(LAGOS_TZ)
        today_start_utc = now_wat.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(UTC)
        week_start_wat = now_wat.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(
            days=now_wat.weekday()
        )
        week_start_utc = week_start_wat.astimezone(UTC)
        month_start_utc = now_wat.replace(
            day=1, hour=0, minute=0, second=0, microsecond=0
        ).astimezone(UTC)

        payout_res = await self._db.execute(
            select(Payout).where(
                Payout.helper_id == user_id,
                Payout.status != "failed",
            )
        )
        all_payouts = list(payout_res.scalars().all())

        today_payouts: list[Payout] = []
        week_payouts: list[Payout] = []
        month_payouts: list[Payout] = []
        for payout in all_payouts:
            ts = ensure_utc(payout.settled_at or payout.created_at)
            if ts >= today_start_utc:
                today_payouts.append(payout)
            if ts >= week_start_utc:
                week_payouts.append(payout)
            if ts >= month_start_utc:
                month_payouts.append(payout)

        escrow_res = await self._db.execute(
            select(
                func.coalesce(func.sum(Payment.helper_payout_kobo), 0),
                func.count(Booking.id),
            )
            .join(Payment, Payment.booking_id == Booking.id)
            .where(
                Booking.helper_id == user_id,
                Booking.status == "awaiting_confirmation",
                Payment.status == "paid",
            )
        )
        escrow_kobo_raw, escrow_count_raw = escrow_res.one()
        escrow_kobo = int(escrow_kobo_raw)
        escrow_count = int(escrow_count_raw)

        return HelperEarningsResponse(
            today=self._build_earnings_bucket(today_payouts),
            this_week=self._build_earnings_bucket(week_payouts),
            this_month=self._build_earnings_bucket(month_payouts),
            all_time=self._build_earnings_bucket(all_payouts),
            awaiting_confirmation_kobo=escrow_kobo,
            awaiting_confirmation_ngn=round(escrow_kobo / 100.0, 2),
            awaiting_confirmation_count=escrow_count,
        )

    async def get_my_stats(self, user_id: uuid.UUID) -> HelperStatsResponse:
        """Return helper dashboard performance stats including honest on-time rate."""
        user = await self._get_active_helper_user(user_id)
        profile = await self._get_or_create_profile(user)

        reviews_count_res = await self._db.execute(
            select(func.count(Review.id)).where(Review.reviewee_id == user_id)
        )
        reviews_count = int(reviews_count_res.scalar_one())

        tracked_res = await self._db.execute(
            select(
                Booking.scheduled_at,
                Booking.accepted_at,
                Booking.created_at,
                Booking.en_route_at,
                Payment.paid_at,
            )
            .outerjoin(
                Payment,
                (Payment.booking_id == Booking.id) & (Payment.status == "paid"),
            )
            .where(
                Booking.helper_id == user_id,
                Booking.en_route_at.is_not(None),
                Booking.status.in_(
                    ("en_route", "in_progress", "awaiting_confirmation", "completed")
                ),
            )
        )
        tracked_rows = list(tracked_res.all())
        on_time_count = 0
        grace = timedelta(minutes=self._on_time_grace_minutes)
        for scheduled_at, accepted_at, created_at, en_route_at, paid_at in tracked_rows:
            if en_route_at is None:
                continue
            paid_utc = ensure_utc(paid_at) if paid_at is not None else None
            if scheduled_at is not None:
                target_start = ensure_utc(scheduled_at)
                if paid_utc is not None and paid_utc > target_start:
                    target_start = paid_utc
            else:
                target_start = paid_utc or ensure_utc(accepted_at or created_at)
            if ensure_utc(en_route_at) <= target_start + grace:
                on_time_count += 1

        sample_size = len(tracked_rows)
        on_time_rate = round((on_time_count / sample_size) * 100.0, 1) if sample_size > 0 else None

        return HelperStatsResponse(
            avg_rating=round(profile.avg_rating, 2),
            reviews_count=reviews_count,
            completed_jobs_count=profile.completed_jobs_count,
            trust_score=round(user.trust_score, 2),
            on_time_rate=on_time_rate,
            on_time_jobs_sample=sample_size,
            is_available=profile.is_available,
            is_id_verified=user.is_id_verified,
        )

    async def get_helpers_nearby(
        self,
        *,
        latitude: float,
        longitude: float,
        radius_km: float = 10.0,
        category_id: uuid.UUID | None = None,
        limit: int = 20,
    ) -> list[NearbyHelperResponse]:
        """Find active, available helpers within both the search radius and their service radius."""
        min_lat, max_lat, min_lon, max_lon = bounding_box(latitude, longitude, radius_km)

        stmt = (
            select(HelperProfile, User)
            .join(User, HelperProfile.user_id == User.id)
            .options(selectinload(HelperProfile.categories))
            .where(
                User.role != "admin",
                User.is_active.is_(True),
                User.latitude.is_not(None),
                User.longitude.is_not(None),
                User.latitude >= min_lat,
                User.latitude <= max_lat,
                User.longitude >= min_lon,
                User.longitude <= max_lon,
                HelperProfile.is_available.is_(True),
            )
        )
        if category_id is not None:
            stmt = stmt.join(
                HelperCategory,
                HelperCategory.helper_profile_id == HelperProfile.id,
            ).where(HelperCategory.category_id == category_id)

        rows = (await self._db.execute(stmt)).all()

        candidate_user_ids = [user.id for _, user in rows]
        busy_helper_ids: set[uuid.UUID] = set()
        if candidate_user_ids:
            busy_result = await self._db.execute(
                select(Booking).where(
                    Booking.helper_id.in_(candidate_user_ids),
                    Booking.status.in_(Booking.ACTIVE_HELPER_STATUSES),
                )
            )
            now = datetime.now(UTC)
            probe_end = now + timedelta(hours=1)
            for active_booking in busy_result.scalars().all():
                if active_booking.helper_id is None:
                    continue
                if active_booking.status in Booking.IN_FLIGHT_HELPER_STATUSES:
                    busy_helper_ids.add(active_booking.helper_id)
                    continue
                act_start, act_end = booking_time_window(
                    scheduled_at=active_booking.scheduled_at,
                    created_at=active_booking.created_at,
                    duration_hours=active_booking.duration_hours,
                    now=now,
                    status=active_booking.status,
                )
                if windows_overlap(
                    now,
                    probe_end,
                    act_start,
                    act_end,
                    buffer_minutes=self._conflict_buffer_minutes,
                ):
                    busy_helper_ids.add(active_booking.helper_id)

        nearby: list[NearbyHelperResponse] = []
        for profile, user in rows:
            if user.latitude is None or user.longitude is None:
                continue
            dist = haversine_km(latitude, longitude, user.latitude, user.longitude)
            effective_radius = min(radius_km, profile.service_radius_km)
            if dist <= effective_radius:
                categories = [
                    HelperCategorySummary.model_validate(cat)
                    for cat in sorted(profile.categories, key=lambda c: c.name)
                ]
                nearby.append(
                    NearbyHelperResponse(
                        helper_id=user.id,
                        profile_id=profile.id,
                        full_name=user.full_name,
                        profile_photo_url=user.profile_photo_url,
                        is_id_verified=user.is_id_verified,
                        trust_score=user.trust_score,
                        avg_rating=profile.avg_rating,
                        completed_jobs_count=profile.completed_jobs_count,
                        bio=profile.bio,
                        nearest_landmark=profile.nearest_landmark,
                        service_radius_km=profile.service_radius_km,
                        distance_km=round(dist, 2),
                        is_busy=user.id in busy_helper_ids,
                        categories=categories,
                    )
                )

        nearby.sort(key=lambda item: (item.is_busy, item.distance_km))
        return nearby[:limit]
