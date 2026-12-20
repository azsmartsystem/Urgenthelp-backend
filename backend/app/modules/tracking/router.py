"""Tracking module router — WS ticket REST endpoint and live tracking WebSocket endpoint."""

import asyncio
import contextlib
import json
import time
import uuid
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import asynccontextmanager
from typing import Annotated

import redis.asyncio as aioredis
import structlog
from app.core.config import Settings, get_settings
from app.core.exceptions import (
    ForbiddenError,
    InactiveUserError,
    InvalidTokenError,
    InvalidTrackingTicketError,
    TrackingNotFoundError,
    TrackingUnavailableError,
    UrgentHelpError,
    UserNotFoundError,
)
from app.core.routing import RoutingService, get_routing_service
from app.core.security import TokenPayload, get_current_user
from app.db.redis import get_redis
from app.db.session import get_db
from app.modules.tracking.manager import TrackingManager, get_tracking_manager
from app.modules.tracking.schemas import (
    TrackingWsTicketResponse,
    WsErrorEvent,
    WsGpsPingFrame,
    WsInboundFrame,
    WsPingFrame,
    WsPongEvent,
)
from app.modules.tracking.service import TrackingService
from app.schemas.errors import error_responses
from fastapi import APIRouter, Depends, FastAPI, Query, WebSocket
from pydantic import TypeAdapter, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.websockets import WebSocketDisconnect

logger = structlog.get_logger(__name__)

router = APIRouter()
ws_router = APIRouter()

_WS_INBOUND_ADAPTER: TypeAdapter[WsInboundFrame] = TypeAdapter(WsInboundFrame)
WS_RECEIVE_TIMEOUT_SECONDS: float = 60.0


def _get_routing_service(
    settings: Annotated[Settings, Depends(get_settings)],
    redis_client: Annotated[aioredis.Redis, Depends(get_redis)],
) -> RoutingService:
    return get_routing_service(settings=settings, redis_client=redis_client)


def _get_service(
    db: Annotated[AsyncSession, Depends(get_db)],
    redis_client: Annotated[aioredis.Redis, Depends(get_redis)],
    manager: Annotated[TrackingManager, Depends(get_tracking_manager)],
    routing_service: Annotated[RoutingService, Depends(_get_routing_service)],
) -> TrackingService:
    return TrackingService(
        db=db,
        redis_client=redis_client,
        manager=manager,
        routing_service=routing_service,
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
    if isinstance(exc, (InvalidTrackingTicketError, UserNotFoundError)):
        return (4401, "Invalid or expired tracking ticket.")
    if isinstance(exc, (InactiveUserError, ForbiddenError)):
        return (4403, "Forbidden.")
    if isinstance(exc, TrackingNotFoundError):
        return (4404, "Booking not found.")
    if isinstance(exc, TrackingUnavailableError):
        return (4409, "Live tracking is only available while en_route.")
    return None


async def _safe_close_ws(websocket: WebSocket, *, code: int, reason: str) -> None:
    with contextlib.suppress(WebSocketDisconnect, RuntimeError, OSError):
        await websocket.close(code=code, reason=reason)


# ─── REST Endpoints ───────────────────────────────────────────────────────────


@router.post(
    "/ws-ticket",
    response_model=TrackingWsTicketResponse,
    status_code=200,
    summary="Mint single-use 30s live tracking WebSocket ticket",
    responses=error_responses(401, 403),
)
async def issue_ws_ticket(
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[TrackingService, Depends(_get_service)],
) -> TrackingWsTicketResponse:
    """Issue a single-use 30-second tracking WebSocket authentication ticket."""
    return await service.issue_ws_ticket(user_id=_parse_user_id(current_user))


# ─── WebSocket Endpoint ───────────────────────────────────────────────────────


@ws_router.websocket("/{booking_id}")
async def booking_tracking_websocket(
    booking_id: uuid.UUID,
    websocket: WebSocket,
    redis_client: Annotated[aioredis.Redis, Depends(get_redis)],
    routing_service: Annotated[RoutingService, Depends(_get_routing_service)],
    manager: Annotated[TrackingManager, Depends(get_tracking_manager)],
    ticket: Annotated[str | None, Query()] = None,
) -> None:
    """Real-time helper location and route/ETA WebSocket gated on ``en_route`` bookings."""
    try:
        async with _ws_db_session(websocket) as db:
            auth_service = TrackingService(
                db=db,
                redis_client=redis_client,
                manager=manager,
                routing_service=routing_service,
            )
            user_id = await auth_service.consume_ws_ticket(ticket or "")
            booking, role = await auth_service.verify_ws_access(booking_id, user_id)
            dest_latitude = booking.latitude
            dest_longitude = booking.longitude
    except UrgentHelpError as exc:
        close_info = _ws_close_code_for_error(exc)
        if close_info is not None:
            await _safe_close_ws(websocket, code=close_info[0], reason=close_info[1])
        else:
            await _safe_close_ws(websocket, code=4403, reason=exc.detail)
        return

    try:
        conn_id = await manager.connect(
            booking_id,
            user_id,
            role,
            websocket,
            redis_client=redis_client,
        )
    except Exception as exc:
        logger.error(
            "tracking_ws_connect_failed",
            booking_id=str(booking_id),
            error=str(exc),
        )
        await _safe_close_ws(websocket, code=1011, reason="Tracking service unavailable.")
        return

    live_service = TrackingService(
        db=None,
        redis_client=redis_client,
        manager=manager,
        routing_service=routing_service,
    )

    try:
        cached_location, cached_route = await live_service.get_initial_snapshot(booking_id)
        if cached_location is not None and role == "customer":
            await manager.send_personal_event(websocket, cached_location)
        if cached_route is not None:
            await manager.send_personal_event(websocket, cached_route)

        last_ping_monotonic: float | None = None
        last_recheck_monotonic = time.monotonic()

        while True:
            should_recheck = False
            ws_event: Mapping[str, object] | None = None
            try:
                ws_event = await asyncio.wait_for(
                    websocket.receive(),
                    timeout=WS_RECEIVE_TIMEOUT_SECONDS,
                )
            except TimeoutError:
                should_recheck = True

            if should_recheck or (
                time.monotonic() - last_recheck_monotonic >= WS_RECEIVE_TIMEOUT_SECONDS
            ):
                try:
                    async with _ws_db_session(websocket) as db:
                        recheck_service = TrackingService(
                            db=db,
                            redis_client=redis_client,
                            manager=manager,
                            routing_service=routing_service,
                        )
                        booking, role = await recheck_service.verify_ws_access(booking_id, user_id)
                        dest_latitude = booking.latitude
                        dest_longitude = booking.longitude
                        last_recheck_monotonic = time.monotonic()
                except UrgentHelpError as exc:
                    close_info = _ws_close_code_for_error(exc)
                    if close_info is not None:
                        await _safe_close_ws(websocket, code=close_info[0], reason=close_info[1])
                    else:
                        await _safe_close_ws(websocket, code=4403, reason=exc.detail)
                    break
                if should_recheck:
                    continue

            assert ws_event is not None
            if ws_event.get("type") == "websocket.disconnect":
                break

            raw_text = ws_event.get("text")
            if not isinstance(raw_text, str):
                await manager.send_personal_event(
                    websocket,
                    WsErrorEvent(
                        code="TRACKING_INVALID_FRAME",
                        detail="Only UTF-8 JSON text frames are supported.",
                    ),
                )
                continue

            try:
                raw_json: object = json.loads(raw_text)
            except json.JSONDecodeError:
                await manager.send_personal_event(
                    websocket,
                    WsErrorEvent(
                        code="TRACKING_INVALID_FRAME",
                        detail="Malformed JSON frame.",
                    ),
                )
                continue

            if not isinstance(raw_json, dict):
                await manager.send_personal_event(
                    websocket,
                    WsErrorEvent(
                        code="TRACKING_INVALID_FRAME",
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
                        code="TRACKING_INVALID_FRAME",
                        detail="Unsupported or invalid WebSocket frame payload.",
                    ),
                )
                continue

            if isinstance(frame, WsPingFrame):
                await manager.send_personal_event(websocket, WsPongEvent())
            elif isinstance(frame, WsGpsPingFrame):
                try:
                    last_ping_monotonic, _ = await live_service.handle_gps_ping(
                        booking_id=booking_id,
                        user_id=user_id,
                        role=role,
                        frame=frame,
                        dest_latitude=dest_latitude,
                        dest_longitude=dest_longitude,
                        last_ping_monotonic=last_ping_monotonic,
                    )
                except UrgentHelpError as exc:
                    await manager.send_personal_event(
                        websocket,
                        WsErrorEvent(code=exc.code, detail=exc.detail),
                    )
                except Exception as exc:
                    logger.error(
                        "tracking_gps_ping_failed",
                        booking_id=str(booking_id),
                        error=str(exc),
                    )
                    await manager.send_personal_event(
                        websocket,
                        WsErrorEvent(
                            code="TRACKING_INTERNAL_ERROR",
                            detail="Temporary tracking error.",
                        ),
                    )
    except WebSocketDisconnect:
        pass
    finally:
        await manager.disconnect(booking_id, user_id, conn_id)
