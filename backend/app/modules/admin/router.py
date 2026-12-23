"""Admin dashboard router — HTTP endpoints guarded by RequireAdmin."""

import uuid
from datetime import datetime
from functools import lru_cache
from typing import Annotated, Literal

from app.core.config import Settings, get_settings
from app.core.exceptions import InvalidTokenError
from app.core.security import RequireAdmin, TokenPayload
from app.core.storage import StorageBackend, get_storage_backend
from app.db.session import get_db
from app.modules.admin.schemas import (
    AdminDisputeItem,
    AdminPayoutItem,
    AdminUserActionResponse,
    AdminUserDetailResponse,
    AdminVerificationItem,
    BookingStatsResponse,
    CreateCategoryRequest,
    PaginatedAdminBookingsResponse,
    PaginatedAdminDisputesResponse,
    PaginatedAdminPayoutsResponse,
    PaginatedAdminUsersResponse,
    PaginatedAdminVerificationsResponse,
    RejectVerificationRequest,
    ResolveDisputeRequest,
    UpdateCategoryRequest,
    UserRole,
)
from app.modules.admin.service import AdminService
from app.modules.bookings.schemas import BookingStatus, DisputeStatus
from app.modules.bookings.service import ensure_utc
from app.modules.categories.schemas import CategoryResponse
from app.modules.notifications.service import (
    NotificationService,
    get_background_tasks,
    get_notification_service,
)
from app.modules.payments.router import _get_service as _get_payment_service
from app.modules.payments.schemas import PayoutStatus
from app.modules.payments.service import PaymentService
from app.modules.users.schemas import VerificationStatus
from app.schemas.errors import error_responses
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from pydantic import AnyHttpUrl
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter()


@lru_cache
def _cached_storage_backend(
    provider: Literal["s3", "local", "memory"],
    local_dir: str,
    bucket: str | None,
    region: str,
    access_key: str | None,
    secret_key: str | None,
    endpoint_url: str | None,
) -> StorageBackend:
    return get_storage_backend(
        Settings.model_construct(
            STORAGE_PROVIDER=provider,
            LOCAL_STORAGE_DIR=local_dir,
            AWS_S3_BUCKET=bucket,
            AWS_S3_REGION=region,
            AWS_ACCESS_KEY_ID=access_key,
            AWS_SECRET_ACCESS_KEY=secret_key,
            AWS_S3_ENDPOINT_URL=AnyHttpUrl(endpoint_url) if endpoint_url is not None else None,
        )
    )


def _get_storage_backend(
    settings: Annotated[Settings, Depends(get_settings)],
) -> StorageBackend:
    endpoint_url = (
        str(settings.AWS_S3_ENDPOINT_URL) if settings.AWS_S3_ENDPOINT_URL is not None else None
    )
    return _cached_storage_backend(
        settings.STORAGE_PROVIDER,
        settings.LOCAL_STORAGE_DIR,
        settings.AWS_S3_BUCKET,
        settings.AWS_S3_REGION,
        settings.AWS_ACCESS_KEY_ID,
        settings.AWS_SECRET_ACCESS_KEY,
        endpoint_url,
    )


def _get_notification_service(
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[AsyncSession | None, Depends(get_db)] = None,
    background_tasks: Annotated[BackgroundTasks | None, Depends(get_background_tasks)] = None,
) -> NotificationService:
    return get_notification_service(
        db=db,
        settings=settings,
        background_tasks=background_tasks,
    )


def _get_service(
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    storage_backend: Annotated[StorageBackend, Depends(_get_storage_backend)],
    notification_service: Annotated[NotificationService, Depends(_get_notification_service)],
    payment_service: Annotated[PaymentService, Depends(_get_payment_service)],
) -> AdminService:
    return AdminService(
        db=db,
        storage_backend=storage_backend,
        notification_service=notification_service,
        presigned_url_expire_seconds=settings.S3_PRESIGNED_URL_EXPIRE_SECONDS,
        payment_service=payment_service,
    )


def _parse_admin_id(current_admin: TokenPayload) -> uuid.UUID:
    try:
        return uuid.UUID(current_admin.sub)
    except ValueError as exc:
        raise InvalidTokenError(detail="Token subject is not a valid UUID.") from exc


# ─── Users ────────────────────────────────────────────────────────────────────


@router.get(
    "/users",
    response_model=PaginatedAdminUsersResponse,
    status_code=200,
    summary="List platform users (admin)",
    responses=error_responses(401, 403, 422),
)
async def list_users(
    _current_admin: Annotated[TokenPayload, RequireAdmin],
    service: Annotated[AdminService, Depends(_get_service)],
    role: Annotated[UserRole | None, Query()] = None,
    is_active: Annotated[bool | None, Query()] = None,
    is_id_verified: Annotated[bool | None, Query()] = None,
    search: Annotated[str | None, Query(max_length=100)] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=50)] = 20,
) -> PaginatedAdminUsersResponse:
    """List registered users with role, active status, ID verification, and search filters."""
    return await service.list_users(
        role=role,
        is_active=is_active,
        is_id_verified=is_id_verified,
        search=search,
        page=page,
        page_size=page_size,
    )


@router.get(
    "/users/{user_id}",
    response_model=AdminUserDetailResponse,
    status_code=200,
    summary="Get full user detail (admin)",
    responses=error_responses(401, 403, 404),
)
async def get_user_detail(
    user_id: uuid.UUID,
    _current_admin: Annotated[TokenPayload, RequireAdmin],
    service: Annotated[AdminService, Depends(_get_service)],
) -> AdminUserDetailResponse:
    """Fetch full user details including helper profile and latest verification submission."""
    return await service.get_user_detail(user_id=user_id)


@router.post(
    "/users/{user_id}/suspend",
    response_model=AdminUserActionResponse,
    status_code=200,
    summary="Suspend user account (admin)",
    responses=error_responses(400, 401, 403, 404, 409),
)
async def suspend_user(
    user_id: uuid.UUID,
    current_admin: Annotated[TokenPayload, RequireAdmin],
    service: Annotated[AdminService, Depends(_get_service)],
) -> AdminUserActionResponse:
    """Suspend an account: blocks new bookings and expires pending offers."""
    return await service.suspend_user(
        admin_id=_parse_admin_id(current_admin),
        user_id=user_id,
    )


@router.post(
    "/users/{user_id}/activate",
    response_model=AdminUserActionResponse,
    status_code=200,
    summary="Reactivate suspended user account (admin)",
    responses=error_responses(400, 401, 403, 404, 409),
)
async def activate_user(
    user_id: uuid.UUID,
    current_admin: Annotated[TokenPayload, RequireAdmin],
    service: Annotated[AdminService, Depends(_get_service)],
) -> AdminUserActionResponse:
    """Reactivate a suspended user account."""
    return await service.activate_user(
        admin_id=_parse_admin_id(current_admin),
        user_id=user_id,
    )


# ─── Identity Verifications ───────────────────────────────────────────────────


@router.get(
    "/verifications",
    response_model=PaginatedAdminVerificationsResponse,
    status_code=200,
    summary="List identity verification queue (admin)",
    responses=error_responses(401, 403, 422),
)
async def list_verifications(
    _current_admin: Annotated[TokenPayload, RequireAdmin],
    service: Annotated[AdminService, Depends(_get_service)],
    status: Annotated[VerificationStatus | None, Query()] = "pending",
    include_all: Annotated[bool, Query()] = False,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=50)] = 20,
) -> PaginatedAdminVerificationsResponse:
    """List identity verification submissions (defaults to pending queue with presigned ID URLs)."""
    effective_status = None if include_all else status
    return await service.list_verifications(
        status=effective_status,
        page=page,
        page_size=page_size,
    )


@router.post(
    "/verifications/{verification_id}/approve",
    response_model=AdminVerificationItem,
    status_code=200,
    summary="Approve pending identity verification (admin)",
    responses=error_responses(401, 403, 404, 409),
)
async def approve_verification(
    verification_id: uuid.UUID,
    current_admin: Annotated[TokenPayload, RequireAdmin],
    service: Annotated[AdminService, Depends(_get_service)],
) -> AdminVerificationItem:
    """Approve a pending identity verification and notify the user via verified email."""
    return await service.approve_verification(
        admin_id=_parse_admin_id(current_admin),
        verification_id=verification_id,
    )


@router.post(
    "/verifications/{verification_id}/reject",
    response_model=AdminVerificationItem,
    status_code=200,
    summary="Reject pending identity verification (admin)",
    responses=error_responses(401, 403, 404, 409, 422),
)
async def reject_verification(
    verification_id: uuid.UUID,
    payload: RejectVerificationRequest,
    current_admin: Annotated[TokenPayload, RequireAdmin],
    service: Annotated[AdminService, Depends(_get_service)],
) -> AdminVerificationItem:
    """Reject a pending identity verification with a reason and email the user."""
    return await service.reject_verification(
        admin_id=_parse_admin_id(current_admin),
        verification_id=verification_id,
        rejection_reason=payload.rejection_reason,
    )


# ─── Service Categories ───────────────────────────────────────────────────────


@router.get(
    "/categories",
    response_model=list[CategoryResponse],
    status_code=200,
    summary="List all service categories including inactive (admin)",
    responses=error_responses(401, 403),
)
async def list_categories(
    _current_admin: Annotated[TokenPayload, RequireAdmin],
    service: Annotated[AdminService, Depends(_get_service)],
    include_inactive: Annotated[bool, Query()] = True,
) -> list[CategoryResponse]:
    """List service categories including soft-deleted ones by default."""
    return await service.list_categories(include_inactive=include_inactive)


@router.post(
    "/categories",
    response_model=CategoryResponse,
    status_code=201,
    summary="Create a new service category (admin)",
    responses=error_responses(401, 403, 409, 422),
)
async def create_category(
    payload: CreateCategoryRequest,
    current_admin: Annotated[TokenPayload, RequireAdmin],
    service: Annotated[AdminService, Depends(_get_service)],
) -> CategoryResponse:
    """Create a new service category."""
    return await service.create_category(
        admin_id=_parse_admin_id(current_admin),
        payload=payload,
    )


@router.put(
    "/categories/{category_id}",
    response_model=CategoryResponse,
    status_code=200,
    summary="Update or reactivate a service category (admin)",
    responses=error_responses(401, 403, 404, 409, 422),
)
async def update_category(
    category_id: uuid.UUID,
    payload: UpdateCategoryRequest,
    current_admin: Annotated[TokenPayload, RequireAdmin],
    service: Annotated[AdminService, Depends(_get_service)],
) -> CategoryResponse:
    """Update an existing service category (or reactivate a soft-deleted one)."""
    return await service.update_category(
        admin_id=_parse_admin_id(current_admin),
        category_id=category_id,
        payload=payload,
    )


@router.delete(
    "/categories/{category_id}",
    response_model=CategoryResponse,
    status_code=200,
    summary="Soft-delete a service category (admin)",
    responses=error_responses(401, 403, 404),
)
async def delete_category(
    category_id: uuid.UUID,
    current_admin: Annotated[TokenPayload, RequireAdmin],
    service: Annotated[AdminService, Depends(_get_service)],
) -> CategoryResponse:
    """Soft-delete a service category (sets is_active=False)."""
    return await service.soft_delete_category(
        admin_id=_parse_admin_id(current_admin),
        category_id=category_id,
    )


# ─── Bookings Overview ────────────────────────────────────────────────────────


@router.get(
    "/bookings",
    response_model=PaginatedAdminBookingsResponse,
    status_code=200,
    summary="List all platform bookings with filters (admin)",
    responses=error_responses(401, 403, 422),
)
async def list_bookings(
    _current_admin: Annotated[TokenPayload, RequireAdmin],
    service: Annotated[AdminService, Depends(_get_service)],
    status: Annotated[BookingStatus | None, Query()] = None,
    date_from: Annotated[datetime | None, Query()] = None,
    date_to: Annotated[datetime | None, Query()] = None,
    category_id: Annotated[uuid.UUID | None, Query()] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=50)] = 20,
) -> PaginatedAdminBookingsResponse:
    """List platform bookings with status, created_at date window, and category filters."""
    if (
        date_from is not None
        and date_to is not None
        and ensure_utc(date_from) > ensure_utc(date_to)
    ):
        raise HTTPException(
            status_code=422,
            detail="date_from must be less than or equal to date_to.",
        )
    return await service.list_bookings(
        status=status,
        date_from=date_from,
        date_to=date_to,
        category_id=category_id,
        page=page,
        page_size=page_size,
    )


@router.get(
    "/bookings/stats",
    response_model=BookingStatsResponse,
    status_code=200,
    summary="Get booking volume and status breakdown stats (admin)",
    responses=error_responses(401, 403),
)
async def get_booking_stats(
    _current_admin: Annotated[TokenPayload, RequireAdmin],
    service: Annotated[AdminService, Depends(_get_service)],
) -> BookingStatsResponse:
    """Return booking counts by status and rolling 7-day volume comparison."""
    return await service.get_booking_stats()


# ─── Disputes Queue ───────────────────────────────────────────────────────────


@router.get(
    "/disputes",
    response_model=PaginatedAdminDisputesResponse,
    status_code=200,
    summary="List booking disputes queue (admin)",
    responses=error_responses(401, 403, 422),
)
async def list_disputes(
    _current_admin: Annotated[TokenPayload, RequireAdmin],
    service: Annotated[AdminService, Depends(_get_service)],
    status: Annotated[DisputeStatus | None, Query()] = "open",
    include_all: Annotated[bool, Query()] = False,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=50)] = 20,
) -> PaginatedAdminDisputesResponse:
    """List booking disputes (defaults to open queue with presigned evidence URLs)."""
    effective_status = None if include_all else status
    return await service.list_disputes(
        status=effective_status,
        page=page,
        page_size=page_size,
    )


@router.post(
    "/disputes/{dispute_id}/resolve",
    response_model=AdminDisputeItem,
    status_code=200,
    summary="Resolve an open booking dispute (release payout or refund customer)",
    responses=error_responses(401, 403, 404, 409, 422),
)
async def resolve_dispute(
    dispute_id: uuid.UUID,
    payload: ResolveDisputeRequest,
    current_admin: Annotated[TokenPayload, RequireAdmin],
    service: Annotated[AdminService, Depends(_get_service)],
) -> AdminDisputeItem:
    """Resolve an open dispute, transitioning the booking and triggering payout or refund."""
    return await service.resolve_dispute(
        admin_id=_parse_admin_id(current_admin),
        dispute_id=dispute_id,
        payload=payload,
    )


# ─── Payouts Recovery Queue ───────────────────────────────────────────────────


@router.get(
    "/payouts",
    response_model=PaginatedAdminPayoutsResponse,
    status_code=200,
    summary="List helper payouts queue for ops monitoring (admin)",
    responses=error_responses(401, 403, 422),
)
async def list_payouts(
    _current_admin: Annotated[TokenPayload, RequireAdmin],
    service: Annotated[AdminService, Depends(_get_service)],
    status: Annotated[PayoutStatus | None, Query()] = "failed",
    include_all: Annotated[bool, Query()] = False,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=50)] = 20,
) -> PaginatedAdminPayoutsResponse:
    """List helper payouts with raw gateway failure reasons (defaults to failed payouts)."""
    effective_status = None if include_all else status
    return await service.list_payouts(
        status=effective_status,
        page=page,
        page_size=page_size,
    )


@router.post(
    "/payouts/{payout_id}/retry",
    response_model=AdminPayoutItem,
    status_code=200,
    summary="Retry a failed helper payout with a fresh transfer reference (admin)",
    responses=error_responses(401, 403, 404, 422),
)
async def retry_payout(
    payout_id: uuid.UUID,
    current_admin: Annotated[TokenPayload, RequireAdmin],
    service: Annotated[AdminService, Depends(_get_service)],
) -> AdminPayoutItem:
    """Re-initiate a failed helper payout using a fresh transfer reference."""
    return await service.retry_payout(
        admin_id=_parse_admin_id(current_admin),
        payout_id=payout_id,
    )


@router.post(
    "/payouts/{payout_id}/sync",
    response_model=AdminPayoutItem,
    status_code=200,
    summary="Sync a pending/processing payout status with Paystack (admin)",
    responses=error_responses(401, 403, 404, 409, 422),
)
async def sync_payout(
    payout_id: uuid.UUID,
    current_admin: Annotated[TokenPayload, RequireAdmin],
    service: Annotated[AdminService, Depends(_get_service)],
) -> AdminPayoutItem:
    """Reconcile a pending or processing helper payout without risking double-payout."""
    return await service.sync_payout(
        admin_id=_parse_admin_id(current_admin),
        payout_id=payout_id,
    )
