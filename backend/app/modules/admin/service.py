"""Admin dashboard service — user governance, KYC review, categories, and booking analytics.

No HTTP awareness here. Receives typed inputs, returns typed outputs.
"""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Literal, cast

import structlog
from app.core.exceptions import (
    BookingStateError,
    CategoryAlreadyExistsError,
    CategoryNotFoundError,
    DisputeAlreadyResolvedError,
    DisputeNotFoundError,
    EmailNotVerifiedError,
    ForbiddenError,
    UserNotFoundError,
    VerificationAlreadyReviewedError,
    VerificationNotFoundError,
)
from app.core.storage import StorageBackend
from app.modules.admin.schemas import (
    AdminBookingItem,
    AdminDisputeItem,
    AdminHelperProfileSummary,
    AdminPayoutItem,
    AdminUserActionResponse,
    AdminUserDetailResponse,
    AdminUserSummary,
    AdminVerificationBrief,
    AdminVerificationItem,
    BookingStatsResponse,
    CreateCategoryRequest,
    PaginatedAdminBookingsResponse,
    PaginatedAdminDisputesResponse,
    PaginatedAdminPayoutsResponse,
    PaginatedAdminUsersResponse,
    PaginatedAdminVerificationsResponse,
    ResolveDisputeRequest,
    UpdateCategoryRequest,
    UserRole,
    WeeklyComparisonStats,
)
from app.modules.bookings.model import Booking, BookingDispute, BookingOffer
from app.modules.bookings.schemas import BookingOfferSummary, BookingStatus, DisputeStatus
from app.modules.bookings.service import ensure_utc
from app.modules.categories.model import ServiceCategory
from app.modules.categories.schemas import CategoryResponse
from app.modules.helpers.model import HelperProfile
from app.modules.notifications.schemas import NotificationContent
from app.modules.notifications.service import NotificationService
from app.modules.payments.model import Payment, Payout
from app.modules.payments.schemas import PayoutStatus, PayoutType
from app.modules.payments.service import PaymentService
from app.modules.users.model import IdentityVerification, User
from app.modules.users.schemas import AddressType, IdentityDocumentType, VerificationStatus
from sqlalchemy import ColumnElement, case, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

logger = structlog.get_logger(__name__)

_ALL_BOOKING_STATUSES: tuple[BookingStatus, ...] = (
    "requested",
    "matched",
    "accepted",
    "en_route",
    "in_progress",
    "awaiting_confirmation",
    "completed",
    "cancelled",
    "disputed",
)


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class AdminService:
    """Encapsulates all administrative operations across users, KYC, categories, and bookings."""

    def __init__(
        self,
        db: AsyncSession,
        storage_backend: StorageBackend,
        notification_service: NotificationService,
        *,
        presigned_url_expire_seconds: int = 900,
        payment_service: PaymentService | None = None,
    ) -> None:
        self._db = db
        self._storage = storage_backend
        self._notifications = notification_service
        self._presigned_url_expire_seconds = presigned_url_expire_seconds
        self._payment_service = payment_service

    # ─── Helpers ──────────────────────────────────────────────────────────────

    def _to_user_summary(self, user: User) -> AdminUserSummary:
        return AdminUserSummary(
            id=user.id,
            phone=user.phone,
            email=user.email,
            full_name=user.full_name,
            role=cast(UserRole, user.role),
            is_active=user.is_active,
            is_id_verified=user.is_id_verified,
            is_phone_verified=user.is_phone_verified,
            email_verified_at=user.email_verified_at,
            phone_verified_at=user.phone_verified_at,
            trust_score=user.trust_score,
            profile_photo_url=(
                self._storage.get_public_url(user.profile_photo_url)
                if user.profile_photo_url
                else None
            ),
            created_at=user.created_at,
            updated_at=user.updated_at,
        )

    async def _to_verification_item(
        self,
        verification: IdentityVerification,
        user: User,
    ) -> AdminVerificationItem:
        presigned_url = await self._storage.get_presigned_url(
            verification.document_url,
            expires_in=self._presigned_url_expire_seconds,
        )
        return AdminVerificationItem(
            id=verification.id,
            user_id=verification.user_id,
            user_full_name=user.full_name,
            user_phone=user.phone,
            user_email=user.email,
            user_email_verified=user.email_verified_at is not None,
            user_role=cast(UserRole, user.role),
            document_type=cast(IdentityDocumentType, verification.document_type),
            document_url=presigned_url,
            status=cast(VerificationStatus, verification.status),
            rejection_reason=verification.rejection_reason,
            reviewed_by=verification.reviewed_by,
            reviewed_at=verification.reviewed_at,
            created_at=verification.created_at,
        )

    @staticmethod
    def _to_admin_booking_item(booking: Booking) -> AdminBookingItem:
        category = booking.category
        return AdminBookingItem(
            id=booking.id,
            customer_id=booking.customer_id,
            helper_id=booking.helper_id,
            customer_name=booking.customer.full_name if booking.customer is not None else None,
            helper_name=booking.helper.full_name if booking.helper is not None else None,
            category_id=booking.category_id,
            category_name=category.name if category is not None else None,
            category_slug=category.slug if category is not None else None,
            status=cast(BookingStatus, booking.status),
            urgency=cast(LiteralUrgency, booking.urgency),
            duration_hours=booking.duration_hours,
            scheduled_at=booking.scheduled_at,
            matching_mode=cast(LiteralMatchingMode, booking.matching_mode),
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
            started_at=booking.started_at,
            helper_completed_at=booking.helper_completed_at,
            completed_at=booking.completed_at,
            auto_confirmed=bool(booking.auto_confirmed),
            offers=[BookingOfferSummary.model_validate(o) for o in booking.offers],
            created_at=booking.created_at,
            updated_at=booking.updated_at,
        )

    async def _lock_user(self, user_id: uuid.UUID) -> User:
        result = await self._db.execute(
            select(User).where(User.id == user_id).with_for_update(),
        )
        user = result.scalar_one_or_none()
        if user is None:
            raise UserNotFoundError(context={"user_id": str(user_id)})
        return user

    async def _assert_category_unique(
        self,
        *,
        name: str,
        slug: str,
        exclude_id: uuid.UUID | None = None,
    ) -> None:
        filters: list[ColumnElement[bool]] = [
            or_(
                func.lower(ServiceCategory.name) == name.lower(),
                func.lower(ServiceCategory.slug) == slug.lower(),
            )
        ]
        if exclude_id is not None:
            filters.append(ServiceCategory.id != exclude_id)

        result = await self._db.execute(select(ServiceCategory).where(*filters))
        if result.scalar_one_or_none() is not None:
            raise CategoryAlreadyExistsError(context={"name": name, "slug": slug})

    # ─── User Management ──────────────────────────────────────────────────────

    async def list_users(
        self,
        *,
        role: UserRole | None = None,
        is_active: bool | None = None,
        is_id_verified: bool | None = None,
        search: str | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> PaginatedAdminUsersResponse:
        """List registered users with role, status, verification, and search filters."""
        filters: list[ColumnElement[bool]] = []
        if role is not None:
            filters.append(User.role == role)
        if is_active is not None:
            filters.append(User.is_active.is_(is_active))
        if is_id_verified is not None:
            filters.append(User.is_id_verified.is_(is_id_verified))
        if search is not None and search.strip():
            escaped = _escape_like(search.strip())
            pattern = f"%{escaped}%"
            filters.append(
                or_(
                    User.full_name.ilike(pattern, escape="\\"),
                    User.phone.ilike(pattern, escape="\\"),
                )
            )

        total_res = await self._db.execute(select(func.count(User.id)).where(*filters))
        total = int(total_res.scalar_one())

        offset = (page - 1) * page_size
        rows_res = await self._db.execute(
            select(User)
            .where(*filters)
            .order_by(User.created_at.desc(), User.id.desc())
            .offset(offset)
            .limit(page_size)
        )
        users = list(rows_res.scalars().all())
        return PaginatedAdminUsersResponse(
            items=[self._to_user_summary(u) for u in users],
            total=total,
            page=page,
            page_size=page_size,
        )

    async def get_user_detail(self, user_id: uuid.UUID) -> AdminUserDetailResponse:
        """Return full user details including helper profile, latest KYC, and active job count."""
        user_res = await self._db.execute(select(User).where(User.id == user_id))
        user = user_res.scalar_one_or_none()
        if user is None:
            raise UserNotFoundError(context={"user_id": str(user_id)})

        profile_res = await self._db.execute(
            select(HelperProfile)
            .options(selectinload(HelperProfile.categories))
            .where(HelperProfile.user_id == user_id)
        )
        profile = profile_res.scalar_one_or_none()

        verif_res = await self._db.execute(
            select(IdentityVerification)
            .where(IdentityVerification.user_id == user_id)
            .order_by(IdentityVerification.created_at.desc(), IdentityVerification.id.desc())
            .limit(1)
        )
        latest_verification = verif_res.scalar_one_or_none()

        active_count_res = await self._db.execute(
            select(func.count(Booking.id)).where(
                or_(Booking.customer_id == user_id, Booking.helper_id == user_id),
                Booking.status.in_(Booking.ACTIVE_HELPER_STATUSES),
            )
        )
        active_bookings_count = int(active_count_res.scalar_one())

        summary = self._to_user_summary(user)
        helper_summary = (
            AdminHelperProfileSummary(
                id=profile.id,
                bio=profile.bio,
                nearest_landmark=profile.nearest_landmark,
                service_radius_km=profile.service_radius_km,
                is_available=profile.is_available,
                certifications=list(profile.certifications),
                avg_rating=profile.avg_rating,
                completed_jobs_count=profile.completed_jobs_count,
                categories=[CategoryResponse.model_validate(c) for c in profile.categories],
            )
            if profile is not None
            else None
        )
        verification_brief = (
            AdminVerificationBrief.model_validate(latest_verification)
            if latest_verification is not None
            else None
        )
        return AdminUserDetailResponse(
            **summary.model_dump(),
            address=user.address,
            address_type=cast(AddressType | None, user.address_type),
            latitude=user.latitude,
            longitude=user.longitude,
            helper_profile=helper_summary,
            latest_verification=verification_brief,
            active_bookings_count=active_bookings_count,
        )

    async def suspend_user(
        self,
        admin_id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> AdminUserActionResponse:
        """Suspend an account: block new bookings, expire pending offers, drain active jobs."""
        if admin_id == user_id:
            raise ForbiddenError(
                detail="Admins cannot suspend their own account.",
                context={"admin_id": str(admin_id)},
            )

        user = await self._lock_user(user_id)
        user.is_active = False

        now = datetime.now(UTC)
        expired_offers_count = 0
        reverted_bookings_count = 0

        pending_offers_res = await self._db.execute(
            select(BookingOffer).where(
                BookingOffer.helper_id == user_id,
                BookingOffer.status == "pending",
            )
        )
        pending_offers = list(pending_offers_res.scalars().all())
        affected_booking_ids = list({offer.booking_id for offer in pending_offers})

        if affected_booking_ids:
            bookings_res = await self._db.execute(
                select(Booking)
                .options(selectinload(Booking.offers))
                .where(Booking.id.in_(affected_booking_ids))
                .with_for_update()
            )
            affected_bookings = list(bookings_res.scalars().all())

            for booking in affected_bookings:
                for offer in booking.offers:
                    if offer.helper_id == user_id and offer.status == "pending":
                        offer.status = "expired"
                        offer.responded_at = now
                        expired_offers_count += 1

                if (
                    booking.status == "matched"
                    and not any(o.status == "pending" for o in booking.offers)
                    and booking.can_transition_to("requested")
                ):
                    booking.status = "requested"
                    reverted_bookings_count += 1

        await self._db.commit()
        await self._db.refresh(user)

        logger.info(
            "admin_user_suspended",
            admin_id=str(admin_id),
            user_id=str(user_id),
            expired_offers_count=expired_offers_count,
            reverted_bookings_count=reverted_bookings_count,
        )
        return AdminUserActionResponse(
            user=self._to_user_summary(user),
            expired_offers_count=expired_offers_count,
            reverted_bookings_count=reverted_bookings_count,
        )

    async def activate_user(
        self,
        admin_id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> AdminUserActionResponse:
        """Reactivate a suspended user account."""
        user = await self._lock_user(user_id)
        user.is_active = True

        await self._db.commit()
        await self._db.refresh(user)

        logger.info(
            "admin_user_activated",
            admin_id=str(admin_id),
            user_id=str(user_id),
        )
        return AdminUserActionResponse(user=self._to_user_summary(user))

    # ─── Identity Verification Queue ──────────────────────────────────────────

    async def list_verifications(
        self,
        *,
        status: VerificationStatus | None = "pending",
        page: int = 1,
        page_size: int = 20,
    ) -> PaginatedAdminVerificationsResponse:
        """List identity verification submissions in FIFO order with presigned document URLs."""
        filters: list[ColumnElement[bool]] = []
        if status is not None:
            filters.append(IdentityVerification.status == status)

        counts_res = await self._db.execute(
            select(IdentityVerification.status, func.count(IdentityVerification.id)).group_by(
                IdentityVerification.status
            )
        )
        counts_by_status: dict[str, int] = {"pending": 0, "approved": 0, "rejected": 0}
        for row_status, row_count in counts_res.all():
            counts_by_status[str(row_status)] = int(row_count)
        counts_by_status["all"] = sum(
            counts_by_status[k] for k in ("pending", "approved", "rejected")
        )
        total = counts_by_status[status] if status is not None else counts_by_status["all"]

        offset = (page - 1) * page_size
        rows_res = await self._db.execute(
            select(IdentityVerification, User)
            .join(User, IdentityVerification.user_id == User.id)
            .where(*filters)
            .order_by(IdentityVerification.created_at.asc(), IdentityVerification.id.asc())
            .offset(offset)
            .limit(page_size)
        )
        rows = list(rows_res.all())
        items = [
            await self._to_verification_item(verification, user) for verification, user in rows
        ]
        return PaginatedAdminVerificationsResponse(
            items=items,
            total=total,
            page=page,
            page_size=page_size,
            counts_by_status=counts_by_status,
        )

    async def _review_verification(
        self,
        *,
        admin_id: uuid.UUID,
        verification_id: uuid.UUID,
        target_status: Literal["approved", "rejected"],
        rejection_reason: str | None,
    ) -> AdminVerificationItem:
        verif_res = await self._db.execute(
            select(IdentityVerification)
            .where(IdentityVerification.id == verification_id)
            .with_for_update()
        )
        verification = verif_res.scalar_one_or_none()
        if verification is None:
            raise VerificationNotFoundError(context={"verification_id": str(verification_id)})
        if verification.status != "pending":
            raise VerificationAlreadyReviewedError(
                context={
                    "verification_id": str(verification_id),
                    "current_status": verification.status,
                }
            )

        user = await self._lock_user(verification.user_id)
        if not user.email or user.email_verified_at is None:
            logger.warning(
                "admin_verification_review_email_unverified",
                admin_id=str(admin_id),
                verification_id=str(verification_id),
                user_id=str(user.id),
                action=target_status,
            )
            raise EmailNotVerifiedError(
                detail=(
                    "User must have a verified email address before identity verification "
                    "can be reviewed."
                ),
                context={"user_id": str(user.id), "verification_id": str(verification_id)},
            )

        now = datetime.now(UTC)
        verification.status = target_status
        verification.rejection_reason = rejection_reason
        verification.reviewed_by = admin_id
        verification.reviewed_at = now
        user.is_id_verified = target_status == "approved"

        await self._db.commit()
        await self._db.refresh(verification)
        await self._db.refresh(user)

        if target_status == "approved":
            event_type = "verification.approved"
            content = NotificationContent(
                title="Identity Verification Approved",
                subject="Your UrgentHelp identity verification is approved",
                body=(
                    f"Hello {user.full_name}, your identity verification has been approved. "
                    "Your UrgentHelp account is now marked as ID verified."
                ),
            )
        else:
            event_type = "verification.rejected"
            content = NotificationContent(
                title="Identity Verification Rejected",
                subject="Action required: your UrgentHelp identity verification was rejected",
                body=(
                    f"Hello {user.full_name}, your identity verification was rejected for the "
                    f"following reason: {rejection_reason}. Please upload a clearer document and "
                    "resubmit."
                ),
            )

        await self._notifications.send_notification(
            user_id=user.id,
            channel="email",
            event_type=event_type,
            content=content,
        )

        logger.info(
            "admin_verification_reviewed",
            admin_id=str(admin_id),
            verification_id=str(verification.id),
            user_id=str(user.id),
            status=target_status,
        )
        return await self._to_verification_item(verification, user)

    async def approve_verification(
        self,
        admin_id: uuid.UUID,
        verification_id: uuid.UUID,
    ) -> AdminVerificationItem:
        """Approve a pending identity verification, verify the user, and email them."""
        return await self._review_verification(
            admin_id=admin_id,
            verification_id=verification_id,
            target_status="approved",
            rejection_reason=None,
        )

    async def reject_verification(
        self,
        admin_id: uuid.UUID,
        verification_id: uuid.UUID,
        *,
        rejection_reason: str,
    ) -> AdminVerificationItem:
        """Reject a pending identity verification with a reason and email the user."""
        return await self._review_verification(
            admin_id=admin_id,
            verification_id=verification_id,
            target_status="rejected",
            rejection_reason=rejection_reason,
        )

    # ─── Category Management ──────────────────────────────────────────────────

    async def list_categories(self, *, include_inactive: bool = True) -> list[CategoryResponse]:
        """List service categories (including inactive/soft-deleted ones by default)."""
        stmt = select(ServiceCategory).order_by(ServiceCategory.name.asc())
        if not include_inactive:
            stmt = stmt.where(ServiceCategory.is_active.is_(True))
        result = await self._db.execute(stmt)
        return [CategoryResponse.model_validate(c) for c in result.scalars().all()]

    async def create_category(
        self,
        admin_id: uuid.UUID,
        payload: CreateCategoryRequest,
    ) -> CategoryResponse:
        """Create a new service category after verifying unique name and slug."""
        assert payload.slug is not None
        await self._assert_category_unique(name=payload.name, slug=payload.slug)

        category = ServiceCategory(
            name=payload.name,
            slug=payload.slug,
            description=payload.description,
            base_price_ngn=payload.base_price_ngn,
            is_active=payload.is_active,
        )
        self._db.add(category)
        try:
            await self._db.commit()
        except IntegrityError as exc:
            await self._db.rollback()
            raise CategoryAlreadyExistsError(
                context={"name": payload.name, "slug": payload.slug}
            ) from exc
        await self._db.refresh(category)

        logger.info(
            "admin_category_created",
            admin_id=str(admin_id),
            category_id=str(category.id),
            slug=category.slug,
        )
        return CategoryResponse.model_validate(category)

    async def update_category(
        self,
        admin_id: uuid.UUID,
        category_id: uuid.UUID,
        payload: UpdateCategoryRequest,
    ) -> CategoryResponse:
        """Update category fields (and optionally reactivate soft-deleted categories)."""
        res = await self._db.execute(
            select(ServiceCategory).where(ServiceCategory.id == category_id)
        )
        category = res.scalar_one_or_none()
        if category is None:
            raise CategoryNotFoundError(context={"category_id": str(category_id)})

        new_name = (
            payload.name if "name" in payload.model_fields_set and payload.name else category.name
        )
        new_slug = (
            payload.slug if "slug" in payload.model_fields_set and payload.slug else category.slug
        )
        if new_name != category.name or new_slug != category.slug:
            await self._assert_category_unique(
                name=new_name,
                slug=new_slug,
                exclude_id=category_id,
            )

        if "name" in payload.model_fields_set and payload.name is not None:
            category.name = payload.name
        if "slug" in payload.model_fields_set and payload.slug is not None:
            category.slug = payload.slug
        if "description" in payload.model_fields_set:
            category.description = payload.description
        if "base_price_ngn" in payload.model_fields_set and payload.base_price_ngn is not None:
            category.base_price_ngn = payload.base_price_ngn
        if "is_active" in payload.model_fields_set and payload.is_active is not None:
            category.is_active = payload.is_active

        try:
            await self._db.commit()
        except IntegrityError as exc:
            await self._db.rollback()
            raise CategoryAlreadyExistsError(
                context={"category_id": str(category_id), "name": new_name, "slug": new_slug}
            ) from exc
        await self._db.refresh(category)

        logger.info(
            "admin_category_updated",
            admin_id=str(admin_id),
            category_id=str(category.id),
            is_active=category.is_active,
        )
        return CategoryResponse.model_validate(category)

    async def soft_delete_category(
        self,
        admin_id: uuid.UUID,
        category_id: uuid.UUID,
    ) -> CategoryResponse:
        """Soft-delete a service category by setting is_active=False."""
        res = await self._db.execute(
            select(ServiceCategory).where(ServiceCategory.id == category_id)
        )
        category = res.scalar_one_or_none()
        if category is None:
            raise CategoryNotFoundError(context={"category_id": str(category_id)})

        category.is_active = False
        await self._db.commit()
        await self._db.refresh(category)

        logger.info(
            "admin_category_soft_deleted",
            admin_id=str(admin_id),
            category_id=str(category.id),
        )
        return CategoryResponse.model_validate(category)

    # ─── Bookings Overview ────────────────────────────────────────────────────

    async def list_bookings(
        self,
        *,
        status: BookingStatus | None = None,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        category_id: uuid.UUID | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> PaginatedAdminBookingsResponse:
        """List all bookings across the platform with status, date, and category filters."""
        filters: list[ColumnElement[bool]] = []
        if status is not None:
            filters.append(Booking.status == status)
        if date_from is not None:
            filters.append(Booking.created_at >= ensure_utc(date_from))
        if date_to is not None:
            filters.append(Booking.created_at <= ensure_utc(date_to))
        if category_id is not None:
            filters.append(Booking.category_id == category_id)

        total_res = await self._db.execute(select(func.count(Booking.id)).where(*filters))
        total = int(total_res.scalar_one())

        offset = (page - 1) * page_size
        rows_res = await self._db.execute(
            select(Booking)
            .options(
                selectinload(Booking.category),
                selectinload(Booking.offers),
                selectinload(Booking.customer),
                selectinload(Booking.helper),
            )
            .where(*filters)
            .order_by(Booking.created_at.desc(), Booking.id.desc())
            .offset(offset)
            .limit(page_size)
        )
        bookings = list(rows_res.scalars().all())
        return PaginatedAdminBookingsResponse(
            items=[self._to_admin_booking_item(b) for b in bookings],
            total=total,
            page=page,
            page_size=page_size,
        )

    async def get_booking_stats(self) -> BookingStatsResponse:
        """Return booking counts by status and rolling 7-day comparison in UTC."""
        status_res = await self._db.execute(
            select(Booking.status, func.count(Booking.id)).group_by(Booking.status)
        )
        counts_by_status: dict[BookingStatus, int] = dict.fromkeys(_ALL_BOOKING_STATUSES, 0)
        for status_val, count_val in status_res.all():
            if status_val in counts_by_status:
                counts_by_status[status_val] = int(count_val)

        now = datetime.now(UTC)
        current_start = now - timedelta(days=7)
        previous_start = now - timedelta(days=14)

        weekly_res = await self._db.execute(
            select(
                func.coalesce(
                    func.sum(
                        case(
                            (
                                (Booking.created_at >= current_start) & (Booking.created_at <= now),
                                1,
                            ),
                            else_=0,
                        )
                    ),
                    0,
                ),
                func.coalesce(
                    func.sum(
                        case(
                            (
                                (Booking.created_at >= previous_start)
                                & (Booking.created_at < current_start),
                                1,
                            ),
                            else_=0,
                        )
                    ),
                    0,
                ),
            )
        )
        row = weekly_res.one()
        current_7d = int(row[0])
        previous_7d = int(row[1])
        delta = current_7d - previous_7d
        percent_change = round((delta / previous_7d) * 100.0, 2) if previous_7d > 0 else None

        total_bookings = sum(counts_by_status.values())
        return BookingStatsResponse(
            total_bookings=total_bookings,
            counts_by_status=counts_by_status,
            weekly_comparison=WeeklyComparisonStats(
                current_7d_count=current_7d,
                previous_7d_count=previous_7d,
                delta=delta,
                percent_change=percent_change,
            ),
            as_of=now,
        )

    # ─── Dispute Resolution Queue ─────────────────────────────────────────────

    async def _to_admin_dispute_item(self, dispute: BookingDispute) -> AdminDisputeItem:
        booking = dispute.booking
        evidence_urls: list[str] = []
        for key in dispute.evidence_photo_keys:
            try:
                evidence_urls.append(
                    await self._storage.get_presigned_url(
                        key,
                        expires_in=self._presigned_url_expire_seconds,
                    )
                )
            except Exception as exc:
                logger.warning(
                    "admin_dispute_evidence_presign_failed",
                    dispute_id=str(dispute.id),
                    key=key,
                    error=str(exc),
                )
        return AdminDisputeItem(
            id=dispute.id,
            booking_id=dispute.booking_id,
            booking_status=cast(BookingStatus, booking.status),
            category_name=booking.category.name if booking.category is not None else None,
            agreed_price=booking.agreed_price,
            customer_id=booking.customer_id,
            customer_name=booking.customer.full_name if booking.customer is not None else None,
            helper_id=booking.helper_id,
            helper_name=booking.helper.full_name if booking.helper is not None else None,
            opened_by=dispute.opened_by,
            opener_name=dispute.opener.full_name if dispute.opener is not None else None,
            reason=dispute.reason,
            details=dispute.details,
            evidence_photo_urls=evidence_urls,
            status=cast(DisputeStatus, dispute.status),
            resolved_by=dispute.resolved_by,
            resolution_notes=dispute.resolution_notes,
            resolved_at=dispute.resolved_at,
            created_at=dispute.created_at,
            updated_at=dispute.updated_at,
        )

    async def list_disputes(
        self,
        *,
        status: DisputeStatus | None = "open",
        page: int = 1,
        page_size: int = 20,
    ) -> PaginatedAdminDisputesResponse:
        """List booking disputes ordered oldest-first for open queue or newest-first overall."""
        filters: list[ColumnElement[bool]] = []
        if status is not None:
            filters.append(BookingDispute.status == status)

        counts_res = await self._db.execute(
            select(BookingDispute.status, func.count(BookingDispute.id)).group_by(
                BookingDispute.status
            )
        )
        counts_by_status: dict[str, int] = {
            "open": 0,
            "resolved_completed": 0,
            "resolved_cancelled": 0,
        }
        for row_status, row_count in counts_res.all():
            counts_by_status[str(row_status)] = int(row_count)
        counts_by_status["all"] = sum(
            counts_by_status[k] for k in ("open", "resolved_completed", "resolved_cancelled")
        )
        total = counts_by_status[status] if status is not None else counts_by_status["all"]

        offset = (page - 1) * page_size
        order_col = (
            BookingDispute.created_at.asc()
            if status == "open"
            else BookingDispute.created_at.desc()
        )
        rows_res = await self._db.execute(
            select(BookingDispute)
            .options(
                selectinload(BookingDispute.opener),
                selectinload(BookingDispute.booking).selectinload(Booking.category),
                selectinload(BookingDispute.booking).selectinload(Booking.customer),
                selectinload(BookingDispute.booking).selectinload(Booking.helper),
            )
            .where(*filters)
            .order_by(order_col, BookingDispute.id.asc())
            .offset(offset)
            .limit(page_size)
        )
        disputes = list(rows_res.scalars().all())
        items = [await self._to_admin_dispute_item(d) for d in disputes]
        return PaginatedAdminDisputesResponse(
            items=items,
            total=total,
            page=page,
            page_size=page_size,
            counts_by_status=counts_by_status,
        )

    async def resolve_dispute(
        self,
        *,
        admin_id: uuid.UUID,
        dispute_id: uuid.UUID,
        payload: ResolveDisputeRequest,
    ) -> AdminDisputeItem:
        """Resolve an open dispute by releasing payout to helper or refunding customer."""
        dispute_res = await self._db.execute(
            select(BookingDispute)
            .options(
                selectinload(BookingDispute.opener),
                selectinload(BookingDispute.booking).selectinload(Booking.category),
                selectinload(BookingDispute.booking).selectinload(Booking.customer),
                selectinload(BookingDispute.booking).selectinload(Booking.helper),
            )
            .where(BookingDispute.id == dispute_id)
            .with_for_update()
        )
        dispute = dispute_res.scalar_one_or_none()
        if dispute is None:
            raise DisputeNotFoundError(context={"dispute_id": str(dispute_id)})
        if dispute.status != "open":
            raise DisputeAlreadyResolvedError(
                context={"dispute_id": str(dispute_id), "status": dispute.status}
            )

        booking_res = await self._db.execute(
            select(Booking)
            .options(
                selectinload(Booking.category),
                selectinload(Booking.customer),
                selectinload(Booking.helper),
            )
            .where(Booking.id == dispute.booking_id)
            .with_for_update()
        )
        booking = booking_res.scalar_one_or_none()
        if booking is None or booking.status != "disputed":
            raise BookingStateError(
                detail="Only bookings in 'disputed' status can be resolved.",
                context={
                    "dispute_id": str(dispute_id),
                    "booking_status": booking.status if booking is not None else "missing",
                },
            )

        now = datetime.now(UTC)
        dispute.resolved_by = admin_id
        dispute.resolution_notes = payload.resolution_notes
        dispute.resolved_at = now

        if payload.outcome == "release_to_helper":
            booking.status = "completed"
            booking.completed_at = now
            booking.auto_confirmed = False
            dispute.status = "resolved_completed"
            if booking.helper_id is not None:
                profile_res = await self._db.execute(
                    select(HelperProfile).where(HelperProfile.user_id == booking.helper_id)
                )
                profile = profile_res.scalar_one_or_none()
                if profile is not None:
                    profile.completed_jobs_count += 1
        else:
            booking.status = "cancelled"
            booking.cancellation_reason = f"Dispute resolved: {payload.resolution_notes}"
            booking.cancelled_by = admin_id
            dispute.status = "resolved_cancelled"

        await self._db.commit()

        if self._payment_service is not None:
            if payload.outcome == "release_to_helper":
                paid_res = await self._db.execute(
                    select(Payment.id).where(
                        Payment.booking_id == booking.id, Payment.status == "paid"
                    )
                )
                if paid_res.scalar_one_or_none() is not None:
                    await self._payment_service.trigger_booking_payout(booking)
            else:
                await self._payment_service.refund_booking_payment_if_paid(booking.id)

        await self._db.refresh(dispute)
        await self._db.refresh(booking)

        outcome_summary = (
            "Payment has been released to the helper and the booking is marked complete."
            if payload.outcome == "release_to_helper"
            else "The booking was cancelled and a refund has been initiated to the customer."
        )
        for recipient_id in (booking.customer_id, booking.helper_id):
            if recipient_id is None:
                continue
            try:
                await self._notifications.notify_user(
                    user_id=recipient_id,
                    event_type="dispute.resolved",
                    title="Dispute Resolved",
                    body=f"{outcome_summary} Notes: {payload.resolution_notes}",
                    data={
                        "event": "dispute.resolved",
                        "booking_id": str(booking.id),
                        "dispute_id": str(dispute.id),
                        "outcome": payload.outcome,
                    },
                    commit=True,
                )
            except Exception as exc:
                logger.warning(
                    "admin_dispute_resolved_notification_failed",
                    dispute_id=str(dispute.id),
                    recipient_id=str(recipient_id),
                    error=str(exc),
                )

        logger.info(
            "admin_dispute_resolved",
            admin_id=str(admin_id),
            dispute_id=str(dispute.id),
            booking_id=str(booking.id),
            outcome=payload.outcome,
        )
        return await self._to_admin_dispute_item(dispute)

    # ─── Payouts Monitoring & Retry ───────────────────────────────────────────

    @staticmethod
    def _to_admin_payout_item(
        payout: Payout,
        helper: User | None,
        booking: Booking | None,
    ) -> AdminPayoutItem:
        return AdminPayoutItem(
            id=payout.id,
            payment_id=payout.payment_id,
            booking_id=payout.booking_id,
            helper_id=payout.helper_id,
            payout_type=cast(PayoutType, payout.payout_type or "job_settlement"),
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
            helper_name=helper.full_name if helper is not None else None,
            helper_phone=helper.phone if helper is not None else None,
            booking_status=cast(BookingStatus, booking.status) if booking is not None else None,
        )

    async def list_payouts(
        self,
        *,
        status: PayoutStatus | None = "failed",
        page: int = 1,
        page_size: int = 20,
    ) -> PaginatedAdminPayoutsResponse:
        """List helper payouts (defaults to failed queue for ops recovery)."""
        filters: list[ColumnElement[bool]] = []
        if status is not None:
            filters.append(Payout.status == status)

        counts_res = await self._db.execute(
            select(Payout.status, func.count(Payout.id)).group_by(Payout.status)
        )
        counts_by_status: dict[str, int] = {
            "failed": 0,
            "processing": 0,
            "pending": 0,
            "success": 0,
        }
        for row_status, row_count in counts_res.all():
            counts_by_status[str(row_status)] = int(row_count)
        counts_by_status["all"] = sum(
            counts_by_status[k] for k in ("failed", "processing", "pending", "success")
        )
        total = counts_by_status[status] if status is not None else counts_by_status["all"]

        offset = (page - 1) * page_size
        rows_res = await self._db.execute(
            select(Payout, User, Booking)
            .outerjoin(User, User.id == Payout.helper_id)
            .outerjoin(Booking, Booking.id == Payout.booking_id)
            .where(*filters)
            .order_by(Payout.created_at.desc(), Payout.id.desc())
            .offset(offset)
            .limit(page_size)
        )
        rows = list(rows_res.all())
        items = [self._to_admin_payout_item(p, u, b) for p, u, b in rows]
        return PaginatedAdminPayoutsResponse(
            items=items,
            total=total,
            page=page,
            page_size=page_size,
            counts_by_status=counts_by_status,
        )

    async def retry_payout(
        self,
        *,
        admin_id: uuid.UUID,
        payout_id: uuid.UUID,
    ) -> AdminPayoutItem:
        """Re-dispatch a failed helper payout via PaymentService."""
        if self._payment_service is None:
            raise RuntimeError("PaymentService is required to retry payouts.")
        retried = await self._payment_service.retry_failed_payout(payout_id)
        row_res = await self._db.execute(
            select(Payout, User, Booking)
            .outerjoin(User, User.id == Payout.helper_id)
            .outerjoin(Booking, Booking.id == Payout.booking_id)
            .where(Payout.id == retried.id)
        )
        row = row_res.first()
        logger.info(
            "admin_payout_retried",
            admin_id=str(admin_id),
            payout_id=str(payout_id),
            new_status=retried.status,
            transfer_reference=retried.transfer_reference,
        )
        if row is not None:
            return self._to_admin_payout_item(row[0], row[1], row[2])
        return AdminPayoutItem(**retried.model_dump())

    async def sync_payout(
        self,
        *,
        admin_id: uuid.UUID,
        payout_id: uuid.UUID,
    ) -> AdminPayoutItem:
        """Reconcile a pending/processing payout's status with the gateway."""
        if self._payment_service is None:
            raise RuntimeError("PaymentService is required to sync payouts.")
        synced = await self._payment_service.sync_payout_status(payout_id)
        row_res = await self._db.execute(
            select(Payout, User, Booking)
            .outerjoin(User, User.id == Payout.helper_id)
            .outerjoin(Booking, Booking.id == Payout.booking_id)
            .where(Payout.id == synced.id)
        )
        row = row_res.first()
        logger.info(
            "admin_payout_synced",
            admin_id=str(admin_id),
            payout_id=str(payout_id),
            new_status=synced.status,
            transfer_reference=synced.transfer_reference,
        )
        if row is not None:
            return self._to_admin_payout_item(row[0], row[1], row[2])
        return AdminPayoutItem(**synced.model_dump())


LiteralUrgency = Literal["standard", "urgent"]
LiteralMatchingMode = Literal["auto", "manual"]
