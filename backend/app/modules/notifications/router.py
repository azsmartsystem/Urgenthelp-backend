"""Notifications module router — inbox, preferences, push tokens, and SSE stream."""

import uuid
from typing import Annotated

import redis.asyncio as aioredis
from app.core.exceptions import InvalidTokenError
from app.core.security import TokenPayload, get_current_user
from app.db.redis import get_redis
from app.modules.notifications.schemas import (
    MarkAllReadResponse,
    NotificationItemResponse,
    NotificationStreamTicketResponse,
    PaginatedNotificationsResponse,
    PreferencesResponse,
    PushTokenResponse,
    UpdatePreferencesRequest,
)
from app.modules.notifications.service import NotificationService, get_notification_service
from app.modules.notifications.stream import notification_event_generator
from app.schemas.errors import error_responses
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse

router = APIRouter()


def _parse_user_id(current_user: TokenPayload) -> uuid.UUID:
    try:
        return uuid.UUID(current_user.sub)
    except ValueError as exc:
        raise InvalidTokenError(detail="Token subject is not a valid UUID.") from exc


@router.get(
    "",
    response_model=PaginatedNotificationsResponse,
    status_code=200,
    summary="List in-app notifications and unread badge count",
    responses=error_responses(401, 422),
)
async def list_notifications(
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[NotificationService, Depends(get_notification_service)],
    unread_only: Annotated[bool, Query()] = False,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=50)] = 20,
) -> PaginatedNotificationsResponse:
    """List paginated in-app notifications and total unread badge count."""
    return await service.list_notifications(
        user_id=_parse_user_id(current_user),
        unread_only=unread_only,
        page=page,
        page_size=page_size,
    )


@router.post(
    "/read-all",
    response_model=MarkAllReadResponse,
    status_code=200,
    summary="Mark all unread notifications as read",
    responses=error_responses(401),
)
async def mark_all_notifications_read(
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[NotificationService, Depends(get_notification_service)],
) -> MarkAllReadResponse:
    """Mark all unread notifications for the authenticated user as read."""
    return await service.mark_all_read(user_id=_parse_user_id(current_user))


@router.post(
    "/{notification_id}/read",
    response_model=NotificationItemResponse,
    status_code=200,
    summary="Mark a single notification as read",
    responses=error_responses(401, 404),
)
async def mark_notification_read(
    notification_id: uuid.UUID,
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[NotificationService, Depends(get_notification_service)],
) -> NotificationItemResponse:
    """Mark a single notification as read."""
    return await service.mark_notification_read(
        user_id=_parse_user_id(current_user),
        notification_id=notification_id,
    )


@router.get(
    "/push-tokens",
    response_model=list[PushTokenResponse],
    status_code=200,
    summary="List active FCM device push tokens",
    responses=error_responses(401),
)
async def list_push_tokens(
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[NotificationService, Depends(get_notification_service)],
) -> list[PushTokenResponse]:
    """List active registered FCM push tokens for the authenticated user."""
    return await service.list_push_tokens(user_id=_parse_user_id(current_user))


@router.post(
    "/stream-ticket",
    response_model=NotificationStreamTicketResponse,
    status_code=200,
    summary="Mint single-use 30s SSE notification stream ticket",
    responses=error_responses(401, 403),
)
async def create_stream_ticket(
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[NotificationService, Depends(get_notification_service)],
) -> NotificationStreamTicketResponse:
    """Issue a single-use 30-second Redis ticket for authenticating SSE EventSource streams."""
    return await service.issue_stream_ticket(user_id=_parse_user_id(current_user))


@router.get(
    "/stream",
    status_code=200,
    summary="Subscribe to live notifications via Server-Sent Events (SSE)",
    responses=error_responses(401, 422),
)
async def stream_notifications(
    request: Request,
    ticket: Annotated[str, Query(min_length=1)],
    service: Annotated[NotificationService, Depends(get_notification_service)],
    redis_client: Annotated[aioredis.Redis, Depends(get_redis)],
) -> StreamingResponse:
    """Stream real-time user notifications via Server-Sent Events (SSE)."""
    user_id = await service.consume_stream_ticket(ticket)
    generator = notification_event_generator(
        redis_client=redis_client,
        user_id=user_id,
        is_disconnected=request.is_disconnected,
    )
    return StreamingResponse(
        generator,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get(
    "/preferences",
    response_model=PreferencesResponse,
    status_code=200,
    summary="Get per-channel notification preferences",
    responses=error_responses(401),
)
async def get_preferences(
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[NotificationService, Depends(get_notification_service)],
) -> PreferencesResponse:
    """Return materialized notification preferences for the authenticated user."""
    user_id = _parse_user_id(current_user)
    return await service.get_preferences(user_id=user_id)


@router.put(
    "/preferences",
    response_model=PreferencesResponse,
    status_code=200,
    summary="Update per-channel notification preferences",
    responses=error_responses(400, 401, 422),
)
async def update_preferences(
    payload: UpdatePreferencesRequest,
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[NotificationService, Depends(get_notification_service)],
) -> PreferencesResponse:
    """Partially update (MERGE) notification preferences for the authenticated user."""
    user_id = _parse_user_id(current_user)
    return await service.upsert_preferences(user_id=user_id, payload=payload)
