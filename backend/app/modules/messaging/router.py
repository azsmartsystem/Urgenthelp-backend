"""Messaging module router — REST endpoints and WebSocket endpoint."""

import asyncio
import contextlib
import json
import uuid
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from functools import lru_cache
from typing import Annotated, Literal

import redis.asyncio as aioredis
import structlog
from app.core.config import Settings, get_settings
from app.core.exceptions import (
    ConversationNotFoundError,
    ConversationUnavailableError,
    ForbiddenError,
    InactiveUserError,
    InvalidTokenError,
    InvalidWebSocketTicketError,
    UrgentHelpError,
    UserNotFoundError,
)
from app.core.security import TokenPayload, get_current_user
from app.core.storage import StorageBackend, get_storage_backend
from app.db.redis import get_redis
from app.db.session import get_db
from app.modules.messaging.manager import ConnectionManager, get_connection_manager
from app.modules.messaging.schemas import (
    ConversationHistoryResponse,
    MarkReadResponse,
    MessageResponse,
    PaginatedConversationsResponse,
    SendMessageRequest,
    WsErrorEvent,
    WsInboundFrame,
    WsMessageReadFrame,
    WsMessageSendFrame,
    WsPingFrame,
    WsPongEvent,
    WsTicketResponse,
    WsTypingEvent,
    WsTypingFrame,
)
from app.modules.messaging.service import MessagingService
from app.modules.notifications.service import NotificationService, get_notification_service
from app.schemas.errors import error_responses
from fastapi import (
    APIRouter,
    Depends,
    FastAPI,
    File,
    Form,
    Query,
    UploadFile,
    WebSocket,
)
from pydantic import AnyHttpUrl, TypeAdapter, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.websockets import WebSocketDisconnect

logger = structlog.get_logger(__name__)

router = APIRouter()

_WS_INBOUND_ADAPTER: TypeAdapter[WsInboundFrame] = TypeAdapter(WsInboundFrame)
WS_RECEIVE_TIMEOUT_SECONDS: float = 60.0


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


def _build_service(
    *,
    db: AsyncSession,
    redis_client: aioredis.Redis,
    settings: Settings,
    storage_backend: StorageBackend,
    manager: ConnectionManager,
    notification_service: NotificationService | None = None,
) -> MessagingService:
    resolved_notifications = notification_service or get_notification_service(
        db=db,
        settings=settings,
        redis_client=redis_client,
    )
    return MessagingService(
        db=db,
        redis_client=redis_client,
        storage_backend=storage_backend,
        event_publisher=manager,
        presigned_url_expire_seconds=settings.S3_PRESIGNED_URL_EXPIRE_SECONDS,
        notification_service=resolved_notifications,
    )


def _get_service(
    db: Annotated[AsyncSession, Depends(get_db)],
    redis_client: Annotated[aioredis.Redis, Depends(get_redis)],
    settings: Annotated[Settings, Depends(get_settings)],
    storage_backend: Annotated[StorageBackend, Depends(_get_storage_backend)],
    manager: Annotated[ConnectionManager, Depends(get_connection_manager)],
    notification_service: Annotated[NotificationService, Depends(get_notification_service)],
) -> MessagingService:
    return _build_service(
        db=db,
        redis_client=redis_client,
        settings=settings,
        storage_backend=storage_backend,
        manager=manager,
        notification_service=notification_service,
    )


def _parse_user_id(current_user: TokenPayload) -> uuid.UUID:
    try:
        return uuid.UUID(current_user.sub)
    except ValueError as exc:
        raise InvalidTokenError(detail="Token subject is not a valid UUID.") from exc


@asynccontextmanager
async def _ws_db_session(websocket: WebSocket) -> AsyncGenerator[AsyncSession, None]:
    """Open a short-lived DB session per WS operation, honoring dependency overrides."""
    provider: Callable[[], AsyncGenerator[AsyncSession, None]] = get_db
    if isinstance(websocket.app, FastAPI):
        override = websocket.app.dependency_overrides.get(get_db)
        if callable(override):
            provider = override

    gen = provider()
    session = await anext(gen)
    try:
        yield session
    except BaseException as exc:
        with contextlib.suppress(StopAsyncIteration):
            await gen.athrow(exc)
    else:
        with contextlib.suppress(StopAsyncIteration):
            await anext(gen)
    finally:
        await gen.aclose()


def _ws_close_code_for_error(exc: UrgentHelpError) -> tuple[int, str] | None:
    if isinstance(exc, (InvalidWebSocketTicketError, UserNotFoundError)):
        return (4401, "Invalid or expired WebSocket ticket.")
    if isinstance(exc, (InactiveUserError, ForbiddenError)):
        return (4403, "Forbidden.")
    if isinstance(exc, ConversationNotFoundError):
        return (4404, "Booking not found.")
    if isinstance(exc, ConversationUnavailableError):
        return (4409, "Conversation unavailable until booking accepted.")
    return None


async def _safe_close_ws(websocket: WebSocket, *, code: int, reason: str) -> None:
    with contextlib.suppress(WebSocketDisconnect, RuntimeError, OSError):
        await websocket.close(code=code, reason=reason)


# ─── REST Endpoints ───────────────────────────────────────────────────────────


@router.post(
    "/ws-ticket",
    response_model=WsTicketResponse,
    status_code=200,
    summary="Mint single-use 30s WebSocket chat ticket",
    responses=error_responses(401, 403),
)
async def issue_ws_ticket(
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[MessagingService, Depends(_get_service)],
) -> WsTicketResponse:
    """Issue a single-use 30-second WebSocket authentication ticket."""
    return await service.issue_ws_ticket(user_id=_parse_user_id(current_user))


@router.get(
    "/conversations",
    response_model=PaginatedConversationsResponse,
    status_code=200,
    summary="List booking chat conversations inbox",
    responses=error_responses(401, 422),
)
async def list_conversations(
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[MessagingService, Depends(_get_service)],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=50)] = 20,
    include_archived: Annotated[bool, Query()] = False,
) -> PaginatedConversationsResponse:
    """List the authenticated user's booking conversations ordered by most recent activity."""
    return await service.list_conversations(
        user_id=_parse_user_id(current_user),
        page=page,
        page_size=page_size,
        include_archived=include_archived,
    )


@router.get(
    "/{booking_id}",
    response_model=ConversationHistoryResponse,
    status_code=200,
    summary="Get paginated booking chat message history",
    responses=error_responses(401, 403, 404, 409, 422),
)
async def get_conversation_history(
    booking_id: uuid.UUID,
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[MessagingService, Depends(_get_service)],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 50,
) -> ConversationHistoryResponse:
    """Fetch paginated message history for a booking (participants or read-only admin)."""
    return await service.get_history(
        booking_id=booking_id,
        actor_id=_parse_user_id(current_user),
        page=page,
        page_size=page_size,
    )


@router.post(
    "/{booking_id}",
    response_model=MessageResponse,
    status_code=201,
    summary="Send text message via REST fallback",
    responses=error_responses(401, 403, 404, 409, 422),
)
async def send_text_message(
    booking_id: uuid.UUID,
    payload: SendMessageRequest,
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[MessagingService, Depends(_get_service)],
) -> MessageResponse:
    """Send a text message in a booking conversation (REST fallback)."""
    return await service.send_text_message(
        booking_id=booking_id,
        sender_id=_parse_user_id(current_user),
        content=payload.content,
    )


@router.post(
    "/{booking_id}/image",
    response_model=MessageResponse,
    status_code=201,
    summary="Upload and send image attachment in chat",
    responses=error_responses(400, 401, 403, 404, 409, 413, 415),
)
async def send_image_message(
    booking_id: uuid.UUID,
    file: Annotated[UploadFile, File(...)],
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[MessagingService, Depends(_get_service)],
    caption: Annotated[str | None, Form(max_length=1000)] = None,
) -> MessageResponse:
    """Upload an image attachment (JPEG/PNG/WebP, max 5 MiB) and send it in chat."""
    return await service.send_image_message(
        booking_id=booking_id,
        sender_id=_parse_user_id(current_user),
        file=file,
        caption=caption,
    )


@router.post(
    "/{booking_id}/read",
    response_model=MarkReadResponse,
    status_code=200,
    summary="Mark unread booking messages as read",
    responses=error_responses(401, 403, 404, 409),
)
async def mark_messages_read(
    booking_id: uuid.UUID,
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[MessagingService, Depends(_get_service)],
) -> MarkReadResponse:
    """Mark all unread counterparty messages in a booking conversation as read."""
    return await service.mark_as_read(
        booking_id=booking_id,
        reader_id=_parse_user_id(current_user),
    )


# ─── WebSocket Endpoint ───────────────────────────────────────────────────────


@router.websocket("/ws/{booking_id}")
async def booking_chat_websocket(
    booking_id: uuid.UUID,
    websocket: WebSocket,
    redis_client: Annotated[aioredis.Redis, Depends(get_redis)],
    settings: Annotated[Settings, Depends(get_settings)],
    storage_backend: Annotated[StorageBackend, Depends(_get_storage_backend)],
    manager: Annotated[ConnectionManager, Depends(get_connection_manager)],
    ticket: Annotated[str | None, Query()] = None,
) -> None:
    """Real-time booking chat WebSocket authenticated via single-use Redis ticket."""
    try:
        async with _ws_db_session(websocket) as db:
            ws_service = _build_service(
                db=db,
                redis_client=redis_client,
                settings=settings,
                storage_backend=storage_backend,
                manager=manager,
            )
            user_id = await ws_service.consume_ws_ticket(ticket or "")
            await ws_service.verify_ws_access(booking_id, user_id)
    except UrgentHelpError as exc:
        close_info = _ws_close_code_for_error(exc)
        if close_info is not None:
            await _safe_close_ws(websocket, code=close_info[0], reason=close_info[1])
        else:
            await _safe_close_ws(websocket, code=4403, reason=exc.detail)
        return

    conn_id = await manager.connect(
        booking_id,
        user_id,
        websocket,
        redis_client=redis_client,
    )

    try:
        while True:
            try:
                ws_event = await asyncio.wait_for(
                    websocket.receive(),
                    timeout=WS_RECEIVE_TIMEOUT_SECONDS,
                )
            except TimeoutError:
                try:
                    async with _ws_db_session(websocket) as db:
                        ws_service = _build_service(
                            db=db,
                            redis_client=redis_client,
                            settings=settings,
                            storage_backend=storage_backend,
                            manager=manager,
                        )
                        await ws_service.verify_ws_access(booking_id, user_id)
                except UrgentHelpError as exc:
                    close_info = _ws_close_code_for_error(exc)
                    if close_info is not None:
                        await _safe_close_ws(websocket, code=close_info[0], reason=close_info[1])
                        break
                continue

            if ws_event.get("type") == "websocket.disconnect":
                break

            raw_text = ws_event.get("text")
            if not isinstance(raw_text, str):
                await manager.send_personal_event(
                    websocket,
                    WsErrorEvent(
                        code="MESSAGING_INVALID_FRAME",
                        detail="Only UTF-8 JSON text frames are supported.",
                    ),
                )
                continue

            try:
                raw_json = json.loads(raw_text)
            except json.JSONDecodeError:
                await manager.send_personal_event(
                    websocket,
                    WsErrorEvent(
                        code="MESSAGING_INVALID_FRAME",
                        detail="Malformed JSON frame.",
                    ),
                )
                continue

            if not isinstance(raw_json, dict):
                await manager.send_personal_event(
                    websocket,
                    WsErrorEvent(
                        code="MESSAGING_INVALID_FRAME",
                        detail="WebSocket frame must be a JSON object.",
                    ),
                )
                continue

            try:
                frame = _WS_INBOUND_ADAPTER.validate_python(raw_json)
            except ValidationError:
                await manager.send_personal_event(
                    websocket,
                    WsErrorEvent(
                        code="MESSAGING_INVALID_FRAME",
                        detail="Unsupported or invalid WebSocket frame payload.",
                    ),
                )
                continue

            try:
                async with _ws_db_session(websocket) as db:
                    ws_service = _build_service(
                        db=db,
                        redis_client=redis_client,
                        settings=settings,
                        storage_backend=storage_backend,
                        manager=manager,
                    )
                    if isinstance(frame, WsMessageSendFrame):
                        await ws_service.send_text_message(
                            booking_id=booking_id,
                            sender_id=user_id,
                            content=frame.content,
                        )
                    elif isinstance(frame, WsMessageReadFrame):
                        await ws_service.mark_as_read(
                            booking_id=booking_id,
                            reader_id=user_id,
                        )
                    elif isinstance(frame, WsTypingFrame):
                        await ws_service.verify_ws_typing(booking_id, user_id)
                        await manager.publish_booking_event(
                            booking_id,
                            WsTypingEvent(
                                booking_id=booking_id,
                                user_id=user_id,
                                is_typing=frame.is_typing,
                                timestamp=datetime.now(UTC),
                            ),
                            redis_client=redis_client,
                        )
                    elif isinstance(frame, WsPingFrame):
                        await ws_service.verify_ws_access(booking_id, user_id)
                        await manager.refresh_presence(
                            user_id,
                            conn_id,
                            redis_client=redis_client,
                        )
                        await manager.send_personal_event(
                            websocket,
                            WsPongEvent(timestamp=datetime.now(UTC)),
                        )
            except UrgentHelpError as exc:
                close_info = _ws_close_code_for_error(exc)
                if close_info is not None:
                    await _safe_close_ws(websocket, code=close_info[0], reason=close_info[1])
                    break
                await manager.send_personal_event(
                    websocket,
                    WsErrorEvent(code=exc.code, detail=exc.detail),
                )
    except WebSocketDisconnect:
        pass
    finally:
        await manager.disconnect(
            booking_id,
            user_id,
            conn_id,
            redis_client=redis_client,
        )
