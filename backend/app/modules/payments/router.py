"""Payments module router — banks, checkout initiation, webhooks, and payout history."""

import uuid
from typing import Annotated

import redis.asyncio as aioredis
from app.core.config import Settings, get_settings
from app.core.exceptions import InvalidTokenError
from app.core.security import TokenPayload, get_current_user
from app.db.redis import get_redis
from app.db.session import get_db
from app.modules.notifications.service import NotificationService, get_notification_service
from app.modules.payments.gateway import PaymentGateway, get_payment_gateway
from app.modules.payments.schemas import (
    BankResponse,
    BookingPaymentSummaryResponse,
    InitiatePaymentRequest,
    InitiatePaymentResponse,
    PaginatedPayoutsResponse,
    WebhookAckResponse,
)
from app.modules.payments.service import PaymentService
from app.schemas.errors import error_responses
from fastapi import APIRouter, Depends, Header, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter()


def _get_gateway(settings: Annotated[Settings, Depends(get_settings)]) -> PaymentGateway:
    return get_payment_gateway(settings)


def _get_service(
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    gateway: Annotated[PaymentGateway, Depends(_get_gateway)],
    redis: Annotated[aioredis.Redis, Depends(get_redis)],
    notification_service: Annotated[NotificationService, Depends(get_notification_service)],
) -> PaymentService:
    return PaymentService(
        db=db,
        gateway=gateway,
        paystack_secret_key=settings.PAYSTACK_SECRET_KEY,
        paystack_webhook_secret=settings.PAYSTACK_WEBHOOK_SECRET,
        commission_rate=settings.COMMISSION_RATE,
        redis=redis,
        banks_cache_ttl_seconds=settings.PAYSTACK_BANKS_CACHE_TTL_SECONDS,
        notification_service=notification_service,
        mock_transfers=settings.PAYSTACK_MOCK_TRANSFERS,
        compensation_delay_hours=settings.EN_ROUTE_COMPENSATION_DELAY_HOURS,
        compensation_monthly_cap=settings.EN_ROUTE_COMPENSATION_MONTHLY_CAP,
    )


def _parse_user_id(current_user: TokenPayload) -> uuid.UUID:
    try:
        return uuid.UUID(current_user.sub)
    except ValueError as exc:
        raise InvalidTokenError(detail="Token subject is not a valid UUID.") from exc


@router.get(
    "/banks",
    response_model=list[BankResponse],
    status_code=200,
    summary="List supported Nigerian banks",
    responses=error_responses(401, 502),
)
async def list_banks(
    _current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[PaymentService, Depends(_get_service)],
) -> list[BankResponse]:
    """List supported Nigerian banks for helper payout account verification."""
    return await service.list_banks()


@router.post(
    "/initiate",
    response_model=InitiatePaymentResponse,
    status_code=200,
    summary="Initialize Paystack escrow checkout for a booking",
    responses=error_responses(
        401,
        403,
        404,
        409,
        422,
        502,
        overrides={409: "Booking is already paid or not in a payable state."},
    ),
)
async def initiate_payment(
    payload: InitiatePaymentRequest,
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[PaymentService, Depends(_get_service)],
) -> InitiatePaymentResponse:
    """Initialize Paystack checkout for an accepted/en_route/in_progress booking."""
    return await service.initiate_booking_payment(
        customer_id=_parse_user_id(current_user),
        booking_id=payload.booking_id,
    )


@router.post(
    "/webhook",
    response_model=WebhookAckResponse,
    status_code=200,
    summary="Handle signed Paystack webhook events",
    responses=error_responses(
        400,
        401,
        overrides={401: "Invalid or missing Paystack HMAC-SHA512 webhook signature."},
    ),
)
async def paystack_webhook(
    request: Request,
    service: Annotated[PaymentService, Depends(_get_service)],
    x_paystack_signature: Annotated[str, Header()] = "",
    paystack_signature: Annotated[str, Header()] = "",
) -> WebhookAckResponse:
    """Receive and verify Paystack webhook notifications (v2 and legacy headers)."""
    raw_body = await request.body()
    return await service.handle_paystack_webhook(
        raw_body=raw_body,
        signature=x_paystack_signature,
        v2_signature=paystack_signature,
    )


@router.get(
    "/bookings/{booking_id}",
    response_model=BookingPaymentSummaryResponse,
    status_code=200,
    summary="Get payment and payout summary for a booking",
    responses=error_responses(401, 403, 404),
)
async def get_booking_payment_summary(
    booking_id: uuid.UUID,
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[PaymentService, Depends(_get_service)],
) -> BookingPaymentSummaryResponse:
    """Get payment and payout status for a booking."""
    return await service.get_booking_payment_summary(
        booking_id=booking_id,
        actor_id=_parse_user_id(current_user),
    )


@router.get(
    "/payouts",
    response_model=PaginatedPayoutsResponse,
    status_code=200,
    summary="List authenticated helper payout history",
    responses=error_responses(401, 403, 422),
)
async def list_my_payouts(
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[PaymentService, Depends(_get_service)],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=50)] = 20,
) -> PaginatedPayoutsResponse:
    """List the authenticated helper's payout history."""
    return await service.list_helper_payouts(
        helper_id=_parse_user_id(current_user),
        page=page,
        page_size=page_size,
    )
