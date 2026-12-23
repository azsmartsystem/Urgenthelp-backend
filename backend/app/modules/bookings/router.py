"""Bookings module router — HTTP endpoints for booking lifecycle and matching."""

import uuid
from datetime import datetime
from functools import lru_cache
from typing import Annotated, Literal

import redis.asyncio as aioredis
from app.core.config import Settings, get_settings
from app.core.exceptions import InvalidTokenError
from app.core.routing import get_routing_service
from app.core.security import TokenPayload, get_current_user
from app.core.storage import StorageBackend, get_storage_backend
from app.db.redis import get_redis
from app.db.session import get_db
from app.modules.bookings.schemas import (
    BookingDisputeResponse,
    BookingLocationUpdateRequest,
    BookingResponse,
    BookingSortBy,
    BookingStatus,
    CancelBookingRequest,
    CancellationPreviewResponse,
    CounterOfferRequest,
    CreateBookingRequest,
    CreateBookingResponse,
    EstimateBookingPriceRequest,
    EstimateBookingPriceResponse,
    MatchBookingResponse,
    OpenDisputeRequest,
    PaginatedBookingsResponse,
    RescheduleBookingRequest,
    SelectHelperRequest,
    SortOrder,
)
from app.modules.bookings.service import BookingService, ensure_utc
from app.modules.notifications.push import get_push_provider
from app.modules.notifications.service import NotificationService, get_notification_service
from app.modules.payments.router import _get_service as _get_payment_service
from app.modules.payments.service import PaymentService
from app.modules.tracking.manager import TrackingManager, get_tracking_manager
from app.modules.tracking.service import RedisTrackingLifecycleHook
from app.schemas.errors import error_responses
from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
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


def _get_service(
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    payment_service: Annotated[PaymentService, Depends(_get_payment_service)],
    redis_client: Annotated[aioredis.Redis, Depends(get_redis)],
    tracking_manager: Annotated[TrackingManager, Depends(get_tracking_manager)],
    notification_service: Annotated[NotificationService, Depends(get_notification_service)],
    storage_backend: Annotated[StorageBackend, Depends(_get_storage_backend)],
) -> BookingService:
    return BookingService(
        db=db,
        push_provider=get_push_provider(settings),
        conflict_buffer_minutes=settings.BOOKING_CONFLICT_BUFFER_MINUTES,
        payment_service=payment_service,
        tracking_lifecycle=RedisTrackingLifecycleHook(
            redis_client=redis_client,
            manager=tracking_manager,
            routing_service=get_routing_service(settings=settings, redis_client=redis_client),
        ),
        notification_service=notification_service,
        storage_backend=storage_backend,
        no_show_grace_minutes=settings.BOOKING_NO_SHOW_GRACE_MINUTES,
        presigned_url_expire_seconds=settings.S3_PRESIGNED_URL_EXPIRE_SECONDS,
        en_route_cancel_helper_rate=settings.EN_ROUTE_CANCEL_HELPER_RATE,
        en_route_cancel_platform_rate=settings.EN_ROUTE_CANCEL_PLATFORM_RATE,
        en_route_cancel_grace_minutes=settings.EN_ROUTE_CANCEL_GRACE_MINUTES,
        en_route_cancel_eta_buffer_minutes=settings.EN_ROUTE_CANCEL_ETA_BUFFER_MINUTES,
        en_route_cancel_fallback_eta_minutes=settings.EN_ROUTE_CANCEL_FALLBACK_ETA_MINUTES,
    )


def _parse_user_id(current_user: TokenPayload) -> uuid.UUID:
    try:
        return uuid.UUID(current_user.sub)
    except ValueError as exc:
        raise InvalidTokenError(detail="Token subject is not a valid UUID.") from exc


@router.post(
    "/estimate",
    response_model=EstimateBookingPriceResponse,
    status_code=200,
    summary="Estimate fair price and ±30% offer bounds before booking",
    responses=error_responses(400, 401, 403, 404, 422),
)
async def estimate_booking_price(
    payload: EstimateBookingPriceRequest,
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[BookingService, Depends(_get_service)],
) -> EstimateBookingPriceResponse:
    """Preview AI price recommendation and ±30% offer bounds without creating a booking."""
    return await service.estimate_booking_price(
        customer_id=_parse_user_id(current_user),
        payload=payload,
    )


@router.post(
    "",
    response_model=CreateBookingResponse,
    status_code=201,
    summary="Create a new booking with AI price recommendation",
    responses=error_responses(400, 401, 403, 404, 422),
)
async def create_booking(
    payload: CreateBookingRequest,
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[BookingService, Depends(_get_service)],
) -> CreateBookingResponse:
    """Create a new booking and return its recommended price range."""
    return await service.create_booking(
        customer_id=_parse_user_id(current_user),
        payload=payload,
    )


@router.get(
    "",
    response_model=PaginatedBookingsResponse,
    status_code=200,
    summary="List authenticated customer bookings",
    responses=error_responses(401, 422),
)
async def list_customer_bookings(
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[BookingService, Depends(_get_service)],
    status: Annotated[BookingStatus | None, Query()] = None,
    scheduled_from: Annotated[datetime | None, Query()] = None,
    scheduled_to: Annotated[datetime | None, Query()] = None,
    sort_by: Annotated[BookingSortBy, Query()] = "scheduled_at",
    sort_order: Annotated[SortOrder, Query()] = "desc",
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=50)] = 20,
) -> PaginatedBookingsResponse:
    """List the authenticated customer's bookings with scheduling filters and pagination."""
    if (
        scheduled_from is not None
        and scheduled_to is not None
        and ensure_utc(scheduled_from) > ensure_utc(scheduled_to)
    ):
        raise HTTPException(
            status_code=422,
            detail="scheduled_from must be less than or equal to scheduled_to.",
        )
    return await service.list_customer_bookings(
        customer_id=_parse_user_id(current_user),
        status=status,
        scheduled_from=scheduled_from,
        scheduled_to=scheduled_to,
        sort_by=sort_by,
        sort_order=sort_order,
        page=page,
        page_size=page_size,
    )


@router.get(
    "/{booking_id}",
    response_model=BookingResponse,
    status_code=200,
    summary="Get booking details",
    responses=error_responses(401, 403, 404),
)
async def get_booking(
    booking_id: uuid.UUID,
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[BookingService, Depends(_get_service)],
) -> BookingResponse:
    """Return booking details for the customer, assigned/offered helper, or admin."""
    return await service.get_booking(
        booking_id=booking_id,
        actor_id=_parse_user_id(current_user),
    )


@router.post(
    "/{booking_id}/match",
    response_model=MatchBookingResponse,
    status_code=200,
    summary="Run AI helper matching for a booking",
    responses=error_responses(401, 403, 404, 409),
)
async def match_helpers(
    booking_id: uuid.UUID,
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[BookingService, Depends(_get_service)],
    include_busy: Annotated[bool, Query()] = False,
) -> MatchBookingResponse:
    """Run AI matching (auto broadcasts top-3; manual returns ranked candidates)."""
    return await service.match_helpers(
        booking_id=booking_id,
        customer_id=_parse_user_id(current_user),
        include_busy=include_busy,
    )


@router.post(
    "/{booking_id}/select-helper",
    response_model=BookingResponse,
    status_code=200,
    summary="Select a specific helper in manual matching mode",
    responses=error_responses(400, 401, 403, 404, 409, 422),
)
async def select_helper(
    booking_id: uuid.UUID,
    payload: SelectHelperRequest,
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[BookingService, Depends(_get_service)],
) -> BookingResponse:
    """Manually pick a specific available helper and dispatch a targeted offer."""
    return await service.select_helper(
        booking_id=booking_id,
        customer_id=_parse_user_id(current_user),
        helper_id=payload.helper_id,
    )


@router.post(
    "/{booking_id}/accept",
    response_model=BookingResponse,
    status_code=200,
    summary="Accept a pending booking offer (helper)",
    responses=error_responses(
        401,
        403,
        404,
        409,
        422,
        overrides={
            409: "Offer already claimed, helper already busy, or invalid booking state.",
            422: "Helper must verify a Nigerian payout bank account before accepting bookings.",
        },
    ),
)
async def accept_booking(
    booking_id: uuid.UUID,
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[BookingService, Depends(_get_service)],
) -> BookingResponse:
    """Accept a pending booking offer (matched -> accepted)."""
    return await service.accept_booking(
        booking_id=booking_id,
        helper_id=_parse_user_id(current_user),
    )


@router.post(
    "/{booking_id}/decline",
    response_model=BookingResponse,
    status_code=200,
    summary="Decline a pending booking offer (helper)",
    responses=error_responses(401, 403, 404, 409),
)
async def decline_booking(
    booking_id: uuid.UUID,
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[BookingService, Depends(_get_service)],
) -> BookingResponse:
    """Decline a pending offer (reverts matched -> requested if no active offers remain)."""
    return await service.decline_booking(
        booking_id=booking_id,
        helper_id=_parse_user_id(current_user),
    )


@router.post(
    "/{booking_id}/counter-offer",
    response_model=BookingResponse,
    status_code=200,
    summary="Submit 1-round ±30% price counter-offer (helper)",
    responses=error_responses(400, 401, 403, 404, 409, 422),
)
async def counter_offer_booking(
    booking_id: uuid.UUID,
    payload: CounterOfferRequest,
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[BookingService, Depends(_get_service)],
) -> BookingResponse:
    """Submit a 1-round helper counter-offer price within ±30% of the recommended price."""
    return await service.counter_offer(
        booking_id=booking_id,
        helper_id=_parse_user_id(current_user),
        payload=payload,
    )


@router.post(
    "/{booking_id}/offers/{offer_id}/accept",
    response_model=BookingResponse,
    status_code=200,
    summary="Accept a helper counter-offer (customer)",
    responses=error_responses(401, 403, 404, 409),
)
async def accept_counter_offer(
    booking_id: uuid.UUID,
    offer_id: uuid.UUID,
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[BookingService, Depends(_get_service)],
) -> BookingResponse:
    """Customer accepts a helper's counter-offer (matched -> accepted)."""
    return await service.accept_counter_offer(
        booking_id=booking_id,
        offer_id=offer_id,
        customer_id=_parse_user_id(current_user),
    )


@router.post(
    "/{booking_id}/offers/{offer_id}/decline",
    response_model=BookingResponse,
    status_code=200,
    summary="Decline a helper counter-offer (customer)",
    responses=error_responses(401, 403, 404, 409),
)
async def decline_counter_offer(
    booking_id: uuid.UUID,
    offer_id: uuid.UUID,
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[BookingService, Depends(_get_service)],
) -> BookingResponse:
    """Customer declines a helper's counter-offer (reverts to requested if none remain)."""
    return await service.decline_counter_offer(
        booking_id=booking_id,
        offer_id=offer_id,
        customer_id=_parse_user_id(current_user),
    )


@router.post(
    "/{booking_id}/en-route",
    response_model=BookingResponse,
    status_code=200,
    summary="Mark helper en route to job location (requires paid escrow)",
    responses=error_responses(
        401,
        402,
        403,
        404,
        409,
        422,
        overrides={402: "Customer payment must be secured in escrow before heading to the job."},
    ),
)
async def mark_booking_en_route(
    booking_id: uuid.UUID,
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[BookingService, Depends(_get_service)],
    payload: BookingLocationUpdateRequest | None = None,
) -> BookingResponse:
    """Mark booking as en_route (accepted -> en_route), optionally seeding GPS coordinates.

    Idempotent when the assigned helper calls this on a booking already in ``en_route``:
    returns 200 without duplicating notifications and refreshes seeded GPS/route if provided.
    """
    return await service.mark_en_route(
        booking_id=booking_id,
        helper_id=_parse_user_id(current_user),
        latitude=payload.latitude if payload is not None else None,
        longitude=payload.longitude if payload is not None else None,
        accuracy_m=payload.accuracy_m if payload is not None else None,
    )


@router.post(
    "/{booking_id}/start",
    response_model=BookingResponse,
    status_code=200,
    summary="Mark booking work in progress on arrival",
    responses=error_responses(401, 403, 404, 409, 422),
)
async def start_booking(
    booking_id: uuid.UUID,
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[BookingService, Depends(_get_service)],
    payload: BookingLocationUpdateRequest | None = None,
) -> BookingResponse:
    """Start work on arrival (en_route -> in_progress), tearing down live tracking."""
    return await service.start_booking(
        booking_id=booking_id,
        helper_id=_parse_user_id(current_user),
        latitude=payload.latitude if payload is not None else None,
        longitude=payload.longitude if payload is not None else None,
    )


@router.post(
    "/{booking_id}/mark-done",
    response_model=BookingResponse,
    status_code=200,
    summary="Mark job finished and request customer confirmation (helper)",
    responses=error_responses(401, 402, 403, 404, 409, 422),
)
async def mark_booking_done(
    booking_id: uuid.UUID,
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[BookingService, Depends(_get_service)],
) -> BookingResponse:
    """Mark a job done (in_progress -> awaiting_confirmation), freeing the helper for new jobs."""
    return await service.mark_done(
        booking_id=booking_id,
        helper_id=_parse_user_id(current_user),
    )


@router.post(
    "/{booking_id}/confirm",
    response_model=BookingResponse,
    status_code=200,
    summary="Confirm job completion and release 90/10 helper payout (customer)",
    responses=error_responses(401, 402, 403, 404, 409, 422),
)
async def confirm_booking_completion(
    booking_id: uuid.UUID,
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[BookingService, Depends(_get_service)],
) -> BookingResponse:
    """Customer confirms completion (awaiting_confirmation -> completed) and releases payout."""
    return await service.confirm_completion(
        booking_id=booking_id,
        customer_id=_parse_user_id(current_user),
    )


@router.post(
    "/{booking_id}/no-show-rematch",
    response_model=BookingResponse,
    status_code=200,
    summary="Penalty-free customer rematch after helper no-show (carries over escrow)",
    responses=error_responses(401, 403, 404, 409, 422),
)
async def no_show_rematch_booking(
    booking_id: uuid.UUID,
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[BookingService, Depends(_get_service)],
) -> BookingResponse:
    """Remove a no-show helper and reopen the booking for rematching with escrow intact."""
    return await service.no_show_rematch(
        booking_id=booking_id,
        customer_id=_parse_user_id(current_user),
    )


@router.post(
    "/{booking_id}/dispute",
    response_model=BookingDisputeResponse,
    status_code=201,
    summary="Open a dispute on an in-progress or awaiting-confirmation booking",
    responses=error_responses(401, 403, 404, 409, 422),
)
async def open_booking_dispute(
    booking_id: uuid.UUID,
    payload: OpenDisputeRequest,
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[BookingService, Depends(_get_service)],
) -> BookingDisputeResponse:
    """Freeze escrow and open a dispute for admin resolution."""
    return await service.open_dispute(
        booking_id=booking_id,
        actor_id=_parse_user_id(current_user),
        payload=payload,
    )


@router.post(
    "/{booking_id}/dispute/evidence",
    response_model=BookingDisputeResponse,
    status_code=200,
    summary="Attach an evidence photo to an open booking dispute",
    responses=error_responses(401, 403, 404, 409, 413, 415, 422, 502),
)
async def upload_booking_dispute_evidence(
    booking_id: uuid.UUID,
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[BookingService, Depends(_get_service)],
    file: Annotated[UploadFile, File(...)],
) -> BookingDisputeResponse:
    """Upload a JPEG, PNG, or WebP evidence photo (max 5 MiB, up to 4 per dispute)."""
    return await service.upload_dispute_evidence(
        booking_id=booking_id,
        actor_id=_parse_user_id(current_user),
        file=file,
    )


@router.get(
    "/{booking_id}/dispute",
    response_model=BookingDisputeResponse,
    status_code=200,
    summary="Get booking dispute details and evidence URLs",
    responses=error_responses(401, 403, 404),
)
async def get_booking_dispute(
    booking_id: uuid.UUID,
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[BookingService, Depends(_get_service)],
) -> BookingDisputeResponse:
    """Return the dispute attached to a booking for participants or admin."""
    return await service.get_booking_dispute(
        booking_id=booking_id,
        actor_id=_parse_user_id(current_user),
    )


@router.patch(
    "/{booking_id}/reschedule",
    response_model=BookingResponse,
    status_code=200,
    summary="Reschedule a booking to a new future time",
    responses=error_responses(400, 401, 403, 404, 409, 422),
)
async def reschedule_booking(
    booking_id: uuid.UUID,
    payload: RescheduleBookingRequest,
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[BookingService, Depends(_get_service)],
) -> BookingResponse:
    """Reschedule a booking to a new future appointment time."""
    return await service.reschedule_booking(
        booking_id=booking_id,
        customer_id=_parse_user_id(current_user),
        scheduled_at=payload.scheduled_at,
    )


@router.get(
    "/{booking_id}/cancel-preview",
    response_model=CancellationPreviewResponse,
    status_code=200,
    summary="Preview cancellation fee and refund split before confirming",
    responses=error_responses(401, 403, 404),
)
async def preview_booking_cancellation(
    booking_id: uuid.UUID,
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[BookingService, Depends(_get_service)],
) -> CancellationPreviewResponse:
    """Return server-authoritative cancellation fee and refund breakdown."""
    return await service.preview_cancellation(
        booking_id=booking_id,
        actor_id=_parse_user_id(current_user),
    )


@router.post(
    "/{booking_id}/cancel",
    response_model=BookingResponse,
    status_code=200,
    summary="Cancel a booking (auto-refunds if already paid)",
    responses=error_responses(401, 403, 404, 409, 422),
)
async def cancel_booking(
    booking_id: uuid.UUID,
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[BookingService, Depends(_get_service)],
    payload: CancelBookingRequest | None = None,
) -> BookingResponse:
    """Cancel a booking from a cancellable state."""
    return await service.cancel_booking(
        booking_id=booking_id,
        actor_id=_parse_user_id(current_user),
        reason=payload.reason if payload is not None else None,
    )
