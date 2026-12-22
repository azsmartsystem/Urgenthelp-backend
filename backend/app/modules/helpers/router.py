"""Helpers module router — helper profile management and nearby discovery."""

import uuid
from datetime import datetime
from typing import Annotated

from app.core.config import Settings, get_settings
from app.core.exceptions import InvalidTokenError
from app.core.security import TokenPayload, get_current_user
from app.db.session import get_db
from app.modules.bookings.schemas import (
    BookingSortBy,
    BookingStatus,
    PaginatedBookingsResponse,
    SortOrder,
)
from app.modules.bookings.service import BookingService, ensure_utc
from app.modules.helpers.schemas import (
    HelperAvailabilityResponse,
    HelperEarningsResponse,
    HelperProfileResponse,
    HelperStatsResponse,
    NearbyHelperResponse,
    UpdateAvailabilityRequest,
    UpdateHelperProfileRequest,
)
from app.modules.helpers.service import HelperService
from app.modules.notifications.push import get_push_provider
from app.modules.notifications.service import NotificationService, get_notification_service
from app.modules.payments.router import _get_service as _get_payment_service
from app.modules.payments.schemas import HelperBankAccountResponse, SetHelperBankAccountRequest
from app.modules.payments.service import PaymentService
from app.modules.reviews.schemas import PaginatedHelperReviewsResponse
from app.modules.reviews.service import ReviewService
from app.schemas.errors import error_responses
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter()


def _get_service(
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> HelperService:
    return HelperService(
        db=db,
        conflict_buffer_minutes=settings.BOOKING_CONFLICT_BUFFER_MINUTES,
        on_time_grace_minutes=settings.BOOKING_ON_TIME_GRACE_MINUTES,
    )


def _get_booking_service(
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    payment_service: Annotated[PaymentService, Depends(_get_payment_service)],
    notification_service: Annotated[NotificationService, Depends(get_notification_service)],
) -> BookingService:
    return BookingService(
        db=db,
        push_provider=get_push_provider(settings),
        conflict_buffer_minutes=settings.BOOKING_CONFLICT_BUFFER_MINUTES,
        payment_service=payment_service,
        notification_service=notification_service,
    )


def _get_review_service(
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> ReviewService:
    return ReviewService(
        db=db,
        review_window_days=settings.REVIEW_WINDOW_DAYS,
    )


def _parse_user_id(current_user: TokenPayload) -> uuid.UUID:
    try:
        return uuid.UUID(current_user.sub)
    except ValueError as exc:
        raise InvalidTokenError(detail="Token subject is not a valid UUID.") from exc


@router.post(
    "/become",
    response_model=HelperProfileResponse,
    status_code=200,
    summary="Activate helper capability on current account",
    responses=error_responses(401, 403, 404),
)
async def become_helper(
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[HelperService, Depends(_get_service)],
) -> HelperProfileResponse:
    """Activate helper capability for the authenticated active non-admin user."""
    return await service.become_helper(user_id=_parse_user_id(current_user))


@router.get(
    "/me",
    response_model=HelperProfileResponse,
    status_code=200,
    summary="Get authenticated helper profile",
    responses=error_responses(401, 403, 404),
)
async def get_my_helper_profile(
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[HelperService, Depends(_get_service)],
) -> HelperProfileResponse:
    """Return the authenticated helper's profile."""
    return await service.get_my_profile(user_id=_parse_user_id(current_user))


@router.put(
    "/me",
    response_model=HelperProfileResponse,
    status_code=200,
    summary="Update helper skills, radius, availability, and bio",
    responses=error_responses(400, 401, 403, 404, 422),
)
async def update_my_helper_profile(
    payload: UpdateHelperProfileRequest,
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[HelperService, Depends(_get_service)],
) -> HelperProfileResponse:
    """Update the authenticated helper's skills, radius, availability, bio, and certifications."""
    return await service.update_helper_profile(
        user_id=_parse_user_id(current_user),
        payload=payload,
    )


@router.put(
    "/me/availability",
    response_model=HelperAvailabilityResponse,
    status_code=200,
    summary="Toggle helper online/offline availability",
    responses=error_responses(401, 403, 404, 422),
)
async def update_my_availability(
    payload: UpdateAvailabilityRequest,
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[HelperService, Depends(_get_service)],
) -> HelperAvailabilityResponse:
    """Set the authenticated helper's online/offline availability toggle."""
    return await service.set_availability(
        user_id=_parse_user_id(current_user),
        is_available=payload.is_available,
    )


@router.get(
    "/me/earnings",
    response_model=HelperEarningsResponse,
    status_code=200,
    summary="Get helper WAT earnings summary (today, week, month, all-time + escrow)",
    responses=error_responses(401, 403, 404),
)
async def get_my_earnings(
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[HelperService, Depends(_get_service)],
) -> HelperEarningsResponse:
    """Return WAT (Africa/Lagos) earnings buckets and locked awaiting-confirmation escrow."""
    return await service.get_my_earnings(user_id=_parse_user_id(current_user))


@router.get(
    "/me/stats",
    response_model=HelperStatsResponse,
    status_code=200,
    summary="Get helper rating, completed jobs, trust score, and on-time rate",
    responses=error_responses(401, 403, 404),
)
async def get_my_stats(
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[HelperService, Depends(_get_service)],
) -> HelperStatsResponse:
    """Return authenticated helper performance metrics for dashboard and profile screens."""
    return await service.get_my_stats(user_id=_parse_user_id(current_user))


@router.get(
    "/me/bank-account",
    response_model=HelperBankAccountResponse,
    status_code=200,
    summary="Get helper payout bank account summary",
    responses=error_responses(401, 403, 404),
)
async def get_my_bank_account(
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    payment_service: Annotated[PaymentService, Depends(_get_payment_service)],
) -> HelperBankAccountResponse:
    """Return the authenticated helper's masked Nigerian payout bank account."""
    return await payment_service.get_helper_bank_account(helper_id=_parse_user_id(current_user))


@router.put(
    "/me/bank-account",
    response_model=HelperBankAccountResponse,
    status_code=200,
    summary="Verify Nigerian NUBAN bank account for payouts",
    responses=error_responses(400, 401, 403, 422, 502),
)
async def set_my_bank_account(
    payload: SetHelperBankAccountRequest,
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    payment_service: Annotated[PaymentService, Depends(_get_payment_service)],
) -> HelperBankAccountResponse:
    """Verify and link a helper's Nigerian NUBAN bank account for automatic payouts."""
    return await payment_service.set_helper_bank_account(
        helper_id=_parse_user_id(current_user),
        payload=payload,
    )


@router.get(
    "/me/bookings",
    response_model=PaginatedBookingsResponse,
    status_code=200,
    summary="List helper job queue and pending offers",
    responses=error_responses(401, 403, 422),
)
async def list_my_helper_bookings(
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[BookingService, Depends(_get_booking_service)],
    status: Annotated[BookingStatus | None, Query()] = None,
    scheduled_from: Annotated[datetime | None, Query()] = None,
    scheduled_to: Annotated[datetime | None, Query()] = None,
    sort_by: Annotated[BookingSortBy, Query()] = "scheduled_at",
    sort_order: Annotated[SortOrder, Query()] = "desc",
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=50)] = 20,
) -> PaginatedBookingsResponse:
    """List the authenticated helper's job queue (assigned jobs + pending offers)."""
    if (
        scheduled_from is not None
        and scheduled_to is not None
        and ensure_utc(scheduled_from) > ensure_utc(scheduled_to)
    ):
        raise HTTPException(
            status_code=422,
            detail="scheduled_from must be less than or equal to scheduled_to.",
        )
    return await service.list_helper_bookings(
        helper_id=_parse_user_id(current_user),
        status=status,
        scheduled_from=scheduled_from,
        scheduled_to=scheduled_to,
        sort_by=sort_by,
        sort_order=sort_order,
        page=page,
        page_size=page_size,
    )


@router.get(
    "/nearby",
    response_model=list[NearbyHelperResponse],
    status_code=200,
    summary="Find nearby helpers sorted by availability and distance",
    responses=error_responses(422),
)
async def get_helpers_nearby(
    latitude: Annotated[float, Query(ge=-90.0, le=90.0)],
    longitude: Annotated[float, Query(ge=-180.0, le=180.0)],
    service: Annotated[HelperService, Depends(_get_service)],
    radius_km: Annotated[float, Query(gt=0.0, le=50.0)] = 10.0,
    category_id: Annotated[uuid.UUID | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
) -> list[NearbyHelperResponse]:
    """List available helpers near ``(latitude, longitude)`` ordered by distance."""
    if latitude == 0.0 and longitude == 0.0:
        raise HTTPException(
            status_code=422,
            detail="Coordinates (0.0, 0.0) are not allowed.",
        )
    return await service.get_helpers_nearby(
        latitude=latitude,
        longitude=longitude,
        radius_km=radius_km,
        category_id=category_id,
        limit=limit,
    )


@router.get(
    "/{helper_id}/reviews",
    response_model=PaginatedHelperReviewsResponse,
    status_code=200,
    summary="List public reviews and aggregate rating for a helper",
    responses=error_responses(404, 422),
)
async def list_helper_reviews(
    helper_id: uuid.UUID,
    service: Annotated[ReviewService, Depends(_get_review_service)],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=50)] = 20,
) -> PaginatedHelperReviewsResponse:
    """Return paginated public reviews and aggregate rating for a helper."""
    return await service.list_helper_reviews(
        helper_id=helper_id,
        page=page,
        page_size=page_size,
    )
