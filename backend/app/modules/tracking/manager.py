"""TrackingManager — role-aware WebSocket rooms, Redis ephemeral state, and Pub/Sub fan-out."""

import asyncio
import contextlib
import json
import uuid

import redis.asyncio as aioredis
import structlog
from app.modules.tracking.schemas import (
    CachedLocationState,
    CachedRouteState,
    TrackingRole,
    WsOutboundFrame,
)
from fastapi import WebSocket
from pydantic import ValidationError
from starlette.websockets import WebSocketDisconnect

logger = structlog.get_logger(__name__)

TRACKING_STATE_TTL_SECONDS: int = 7200
_PUBSUB_POLL_TIMEOUT_SECONDS: float = 0.5
_PUBSUB_SUBSCRIBE_WAIT_SECONDS: float = 2.0
_PUBSUB_RETRY_BACKOFF_SECONDS: float = 0.25


def tracking_channel(booking_id: uuid.UUID) -> str:
    """Return the Redis Pub/Sub channel name for a booking's live tracking stream."""
    return f"tracking:booking:{booking_id}"


def tracking_location_key(booking_id: uuid.UUID) -> str:
    """Return the Redis key storing the latest helper GPS snapshot."""
    return f"tracking:booking:{booking_id}:location"


def tracking_route_key(booking_id: uuid.UUID) -> str:
    """Return the Redis key storing the latest backend-computed route/ETA snapshot."""
    return f"tracking:booking:{booking_id}:route"


def _decode_redis_str(raw: object) -> str | None:
    if isinstance(raw, bytes):
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return None
    if isinstance(raw, str):
        return raw
    return None


def _extract_event_type(payload: str) -> str | None:
    try:
        parsed: object = json.loads(payload)
    except ValueError:
        return None
    if isinstance(parsed, dict):
        event_type = parsed.get("type")
        if isinstance(event_type, str):
            return event_type
    return None


class TrackingManager:
    """Manages role-tagged tracking WS rooms, Redis ephemeral state, and Pub/Sub fan-out."""

    def __init__(self) -> None:
        self._rooms: dict[uuid.UUID, dict[str, tuple[uuid.UUID, TrackingRole, WebSocket]]] = {}
        self._subscriber_tasks: dict[uuid.UUID, asyncio.Task[None]] = {}
        self._subscribe_events: dict[uuid.UUID, asyncio.Event] = {}
        self._subscribe_errors: dict[uuid.UUID, BaseException | None] = {}
        self._subscriber_redis: aioredis.Redis | None = None

    def active_connection_count(self, booking_id: uuid.UUID) -> int:
        """Return the number of local WebSocket connections in a booking tracking room."""
        return len(self._rooms.get(booking_id, {}))

    def _get_subscriber_redis(self, fallback_client: aioredis.Redis) -> aioredis.Redis:
        """Return a pool-backed Redis client, or fallback for test/in-memory clients."""
        if type(fallback_client) is aioredis.Redis:
            if self._subscriber_redis is None:
                self._subscriber_redis = aioredis.Redis(
                    connection_pool=fallback_client.connection_pool
                )
            return self._subscriber_redis
        return fallback_client

    # ─── Ephemeral Redis State ────────────────────────────────────────────────

    async def get_location(
        self,
        booking_id: uuid.UUID,
        *,
        redis_client: aioredis.Redis,
    ) -> CachedLocationState | None:
        """Fetch cached helper GPS coordinates from Redis, or ``None`` if absent/corrupt."""
        raw: object = await redis_client.get(tracking_location_key(booking_id))
        raw_str = _decode_redis_str(raw)
        if raw_str is None:
            return None
        try:
            return CachedLocationState.model_validate_json(raw_str)
        except ValidationError as exc:
            logger.warning(
                "tracking_cached_location_invalid",
                booking_id=str(booking_id),
                error=str(exc),
            )
            return None

    async def set_location(
        self,
        booking_id: uuid.UUID,
        state: CachedLocationState,
        *,
        redis_client: aioredis.Redis,
    ) -> None:
        """Persist latest helper GPS snapshot in Redis with a 7200s TTL."""
        await redis_client.set(
            tracking_location_key(booking_id),
            state.model_dump_json(),
            ex=TRACKING_STATE_TTL_SECONDS,
        )

    async def get_route(
        self,
        booking_id: uuid.UUID,
        *,
        redis_client: aioredis.Redis,
    ) -> CachedRouteState | None:
        """Fetch cached route/ETA snapshot from Redis, or ``None`` if absent/corrupt."""
        raw: object = await redis_client.get(tracking_route_key(booking_id))
        raw_str = _decode_redis_str(raw)
        if raw_str is None:
            return None
        try:
            return CachedRouteState.model_validate_json(raw_str)
        except ValidationError as exc:
            logger.warning(
                "tracking_cached_route_invalid",
                booking_id=str(booking_id),
                error=str(exc),
            )
            return None

    async def set_route(
        self,
        booking_id: uuid.UUID,
        state: CachedRouteState,
        *,
        redis_client: aioredis.Redis,
    ) -> None:
        """Persist latest route/ETA snapshot in Redis with a 7200s TTL."""
        await redis_client.set(
            tracking_route_key(booking_id),
            state.model_dump_json(),
            ex=TRACKING_STATE_TTL_SECONDS,
        )

    async def delete_booking_state(
        self,
        booking_id: uuid.UUID,
        *,
        redis_client: aioredis.Redis,
    ) -> None:
        """Delete both ephemeral location and route Redis keys for ``booking_id``."""
        await redis_client.delete(
            tracking_location_key(booking_id),
            tracking_route_key(booking_id),
        )

    # ─── Connection Lifecycle ─────────────────────────────────────────────────

    async def connect(
        self,
        booking_id: uuid.UUID,
        user_id: uuid.UUID,
        role: TrackingRole,
        websocket: WebSocket,
        *,
        redis_client: aioredis.Redis,
    ) -> str:
        """Accept the WebSocket, register it with its role, and subscribe to Redis Pub/Sub."""
        await websocket.accept()
        conn_id = uuid.uuid4().hex
        room = self._rooms.setdefault(booking_id, {})
        room[conn_id] = (user_id, role, websocket)

        try:
            await self._ensure_subscriber(booking_id, redis_client)
        except Exception:
            await self.disconnect(booking_id, user_id, conn_id)
            raise

        logger.info(
            "tracking_ws_connected",
            booking_id=str(booking_id),
            user_id=str(user_id)[:8] + "...",
            role=role,
            conn_id=conn_id,
        )
        return conn_id

    async def disconnect(
        self,
        booking_id: uuid.UUID,
        user_id: uuid.UUID,
        conn_id: str,
    ) -> None:
        """Remove local socket and tear down unused Pub/Sub task when room becomes empty."""
        room = self._rooms.get(booking_id)
        if room is not None:
            room.pop(conn_id, None)
            if not room:
                self._rooms.pop(booking_id, None)

        if booking_id not in self._rooms:
            self._subscribe_errors.pop(booking_id, None)
            self._subscribe_events.pop(booking_id, None)
            task = self._subscriber_tasks.pop(booking_id, None)
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

        logger.info(
            "tracking_ws_disconnected",
            booking_id=str(booking_id),
            user_id=str(user_id)[:8] + "...",
            conn_id=conn_id,
        )

    async def shutdown(self) -> None:
        """Close active sockets, cancel Pub/Sub tasks, and close manager-owned Redis client."""
        active_sockets = [
            ws for room in self._rooms.values() for (_uid, _role, ws) in room.values()
        ]
        tasks = list(self._subscriber_tasks.values())
        self._subscriber_tasks.clear()
        self._subscribe_events.clear()
        self._subscribe_errors.clear()
        self._rooms.clear()

        for ws in active_sockets:
            with contextlib.suppress(WebSocketDisconnect, RuntimeError, OSError):
                await ws.close(code=1001, reason="Server shutting down.")

        for task in tasks:
            if not task.done():
                task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task

        if self._subscriber_redis is not None:
            with contextlib.suppress(Exception):
                await self._subscriber_redis.aclose()
            self._subscriber_redis = None

    # ─── Event Publishing & Delivery ──────────────────────────────────────────

    async def publish_event(
        self,
        booking_id: uuid.UUID,
        event: WsOutboundFrame,
        *,
        redis_client: aioredis.Redis,
    ) -> None:
        """Publish an outbound tracking event to the booking's Redis Pub/Sub channel."""
        await redis_client.publish(tracking_channel(booking_id), event.model_dump_json())

    async def send_personal_event(self, websocket: WebSocket, event: WsOutboundFrame) -> None:
        """Send an outbound frame directly to one WebSocket, suppressing closed-socket errors."""
        with contextlib.suppress(WebSocketDisconnect, RuntimeError, OSError):
            await websocket.send_text(event.model_dump_json())

    async def _ensure_subscriber(
        self,
        booking_id: uuid.UUID,
        redis_client: aioredis.Redis,
    ) -> None:
        existing = self._subscriber_tasks.get(booking_id)
        if existing is None or existing.done():
            subscribed_event = asyncio.Event()
            self._subscribe_events[booking_id] = subscribed_event
            self._subscribe_errors[booking_id] = None
            sub_redis = self._get_subscriber_redis(redis_client)
            task = asyncio.create_task(
                self._pubsub_listener(booking_id, sub_redis),
                name=f"tracking-ws-pubsub-{booking_id}",
            )
            self._subscriber_tasks[booking_id] = task
        else:
            subscribed_event = self._subscribe_events.setdefault(booking_id, asyncio.Event())

        await asyncio.wait_for(subscribed_event.wait(), timeout=_PUBSUB_SUBSCRIBE_WAIT_SECONDS)
        err = self._subscribe_errors.get(booking_id)
        if err is not None:
            raise err

    async def _pubsub_listener(
        self,
        booking_id: uuid.UUID,
        redis_client: aioredis.Redis,
    ) -> None:
        channel = tracking_channel(booking_id)
        initial_attempt = True
        try:
            while self._rooms.get(booking_id):
                pubsub = redis_client.pubsub()
                try:
                    await pubsub.subscribe(channel)
                    if initial_attempt:
                        initial_attempt = False
                        self._subscribe_errors[booking_id] = None
                        if event := self._subscribe_events.get(booking_id):
                            event.set()
                    while self._rooms.get(booking_id):
                        message = await pubsub.get_message(
                            ignore_subscribe_messages=True,
                            timeout=_PUBSUB_POLL_TIMEOUT_SECONDS,
                        )
                        if message is None or message.get("type") != "message":
                            continue
                        raw_data = message.get("data")
                        if raw_data is None:
                            continue
                        payload = (
                            raw_data.decode("utf-8")
                            if isinstance(raw_data, bytes)
                            else str(raw_data)
                        )
                        await self._broadcast_local(booking_id, payload)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.error(
                        "tracking_ws_pubsub_listener_error",
                        booking_id=str(booking_id),
                        initial_attempt=initial_attempt,
                        error=str(exc),
                    )
                    if initial_attempt:
                        self._subscribe_errors[booking_id] = exc
                        if event := self._subscribe_events.get(booking_id):
                            event.set()
                        return
                    await asyncio.sleep(_PUBSUB_RETRY_BACKOFF_SECONDS)
                finally:
                    with contextlib.suppress(Exception):
                        await pubsub.unsubscribe(channel)
                    with contextlib.suppress(Exception):
                        await pubsub.aclose()  # type: ignore[no-untyped-call]  # redis-py PubSub.aclose() omits return annotation
        finally:
            if event := self._subscribe_events.get(booking_id):
                event.set()
            if self._subscriber_tasks.get(booking_id) is asyncio.current_task():
                self._subscriber_tasks.pop(booking_id, None)
            self._subscribe_events.pop(booking_id, None)

    async def _broadcast_local(self, booking_id: uuid.UUID, payload: str) -> None:
        room = self._rooms.get(booking_id)
        if not room:
            return

        event_type = _extract_event_type(payload)
        customer_only = event_type == "location_update"
        should_close_all = event_type == "tracking_ended"

        stale_conn_ids: list[str] = []
        for conn_id, (_uid, role, ws) in list(room.items()):
            if customer_only and role != "customer":
                continue
            try:
                await ws.send_text(payload)
            except (WebSocketDisconnect, RuntimeError, OSError) as exc:
                logger.warning(
                    "tracking_ws_local_broadcast_failed",
                    booking_id=str(booking_id),
                    conn_id=conn_id,
                    error=str(exc),
                )
                stale_conn_ids.append(conn_id)
                continue

            if should_close_all:
                with contextlib.suppress(WebSocketDisconnect, RuntimeError, OSError):
                    await ws.close(code=1000, reason="Tracking ended.")
                stale_conn_ids.append(conn_id)

        for conn_id in stale_conn_ids:
            room.pop(conn_id, None)
        if not room:
            self._rooms.pop(booking_id, None)


tracking_manager = TrackingManager()


def get_tracking_manager() -> TrackingManager:
    """FastAPI dependency returning the process-wide TrackingManager."""
    return tracking_manager
