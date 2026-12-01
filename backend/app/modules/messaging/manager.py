"""WebSocket ConnectionManager with Redis Pub/Sub fan-out and TTL presence."""

import asyncio
import contextlib
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime

import redis.asyncio as aioredis
import structlog
from app.modules.messaging.schemas import (
    WsOutboundFrame,
    WsPresenceUpdateEvent,
)
from fastapi import WebSocket
from starlette.websockets import WebSocketDisconnect

logger = structlog.get_logger(__name__)

PRESENCE_TTL_SECONDS: int = 60
_PUBSUB_POLL_TIMEOUT_SECONDS: float = 0.5
_PUBSUB_SUBSCRIBE_WAIT_SECONDS: float = 2.0
_PUBSUB_RETRY_BACKOFF_SECONDS: float = 0.25


def booking_channel(booking_id: uuid.UUID) -> str:
    """Return the Redis Pub/Sub channel name for a booking conversation."""
    return f"chat:booking:{booking_id}"


def presence_key(user_id: uuid.UUID, conn_id: str) -> str:
    """Return the Redis TTL key for one active socket connection."""
    return f"presence:user:{user_id}:{conn_id}"


def presence_set_key(user_id: uuid.UUID) -> str:
    """Return the Redis set key tracking active connection IDs for a user."""
    return f"presence:user_conns:{user_id}"


async def is_user_online(redis_client: aioredis.Redis, user_id: uuid.UUID) -> bool:
    """Return True if the user has at least one active TTL presence key in Redis."""
    set_key = presence_set_key(user_id)
    members_raw = await redis_client.smembers(set_key)
    conn_ids = [m.decode("utf-8") if isinstance(m, bytes) else str(m) for m in members_raw]
    if not conn_ids:
        return False

    keys = [presence_key(user_id, cid) for cid in conn_ids]
    values = await redis_client.mget(keys)
    expired = [cid for cid, val in zip(conn_ids, values, strict=True) if val is None]
    if expired:
        await redis_client.srem(set_key, *expired)
    return any(val is not None for val in values)


async def get_online_user_ids(
    redis_client: aioredis.Redis,
    user_ids: Iterable[uuid.UUID],
) -> set[uuid.UUID]:
    """Return the subset of ``user_ids`` that currently have active Redis presence."""
    unique_ids = set(user_ids)
    online: set[uuid.UUID] = set()
    for uid in unique_ids:
        if await is_user_online(redis_client, uid):
            online.add(uid)
    return online


class ConnectionManager:
    """Manages local WebSocket rooms, Redis Pub/Sub listeners, and TTL presence."""

    def __init__(self) -> None:
        self._rooms: dict[uuid.UUID, dict[str, tuple[uuid.UUID, WebSocket]]] = {}
        self._subscriber_tasks: dict[uuid.UUID, asyncio.Task[None]] = {}
        self._subscribe_events: dict[uuid.UUID, asyncio.Event] = {}
        self._subscribe_errors: dict[uuid.UUID, BaseException | None] = {}
        self._subscriber_redis: aioredis.Redis | None = None

    def active_connection_count(self, booking_id: uuid.UUID) -> int:
        """Return the number of local WebSocket connections in a booking room."""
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

    async def _mark_presence_online(
        self,
        user_id: uuid.UUID,
        conn_id: str,
        *,
        redis_client: aioredis.Redis,
    ) -> None:
        set_key = presence_set_key(user_id)
        await redis_client.set(presence_key(user_id, conn_id), "1", ex=PRESENCE_TTL_SECONDS)
        await redis_client.sadd(set_key, conn_id)
        await redis_client.expire(set_key, PRESENCE_TTL_SECONDS * 2)

    async def connect(
        self,
        booking_id: uuid.UUID,
        user_id: uuid.UUID,
        websocket: WebSocket,
        *,
        redis_client: aioredis.Redis,
    ) -> str:
        """Accept the WebSocket, subscribe to Redis Pub/Sub, and mark presence online."""
        await websocket.accept()
        conn_id = uuid.uuid4().hex
        room = self._rooms.setdefault(booking_id, {})
        room[conn_id] = (user_id, websocket)

        try:
            await self._ensure_subscriber(booking_id, redis_client)
            was_online = await is_user_online(redis_client, user_id)
            await self._mark_presence_online(user_id, conn_id, redis_client=redis_client)

            if not was_online:
                await self.publish_booking_event(
                    booking_id,
                    WsPresenceUpdateEvent(
                        booking_id=booking_id,
                        user_id=user_id,
                        is_online=True,
                        timestamp=datetime.now(UTC),
                    ),
                    redis_client=redis_client,
                )
        except Exception:
            await self.disconnect(booking_id, user_id, conn_id, redis_client=redis_client)
            raise

        logger.info(
            "ws_connected",
            booking_id=str(booking_id),
            user_id=str(user_id),
            conn_id=conn_id,
        )
        return conn_id

    async def refresh_presence(
        self,
        user_id: uuid.UUID,
        conn_id: str,
        *,
        redis_client: aioredis.Redis,
    ) -> None:
        """Refresh the 60s Redis presence TTL for a live connection."""
        await self._mark_presence_online(user_id, conn_id, redis_client=redis_client)

    async def disconnect(
        self,
        booking_id: uuid.UUID,
        user_id: uuid.UUID,
        conn_id: str,
        *,
        redis_client: aioredis.Redis,
    ) -> None:
        """Remove local socket, delete presence key, and tear down unused Pub/Sub task."""
        room = self._rooms.get(booking_id)
        if room is not None:
            room.pop(conn_id, None)
            if not room:
                self._rooms.pop(booking_id, None)

        try:
            await redis_client.delete(presence_key(user_id, conn_id))
            await redis_client.srem(presence_set_key(user_id), conn_id)
            still_online = await is_user_online(redis_client, user_id)
            if not still_online:
                await self.publish_booking_event(
                    booking_id,
                    WsPresenceUpdateEvent(
                        booking_id=booking_id,
                        user_id=user_id,
                        is_online=False,
                        timestamp=datetime.now(UTC),
                    ),
                    redis_client=redis_client,
                )
        except Exception as exc:
            logger.warning(
                "ws_disconnect_presence_cleanup_failed",
                booking_id=str(booking_id),
                user_id=str(user_id),
                error=str(exc),
            )

        if booking_id not in self._rooms:
            self._subscribe_errors.pop(booking_id, None)
            task = self._subscriber_tasks.pop(booking_id, None)
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

        logger.info(
            "ws_disconnected",
            booking_id=str(booking_id),
            user_id=str(user_id),
            conn_id=conn_id,
        )

    async def shutdown(self) -> None:
        """Cancel all active Pub/Sub subscriber tasks and close manager-owned Redis client."""
        tasks = list(self._subscriber_tasks.values())
        self._subscriber_tasks.clear()
        self._subscribe_events.clear()
        self._subscribe_errors.clear()
        self._rooms.clear()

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

    async def publish_booking_event(
        self,
        booking_id: uuid.UUID,
        event: WsOutboundFrame,
        *,
        redis_client: aioredis.Redis,
    ) -> None:
        """Publish an outbound event to the booking's Redis Pub/Sub channel."""
        await redis_client.publish(booking_channel(booking_id), event.model_dump_json())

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
                name=f"ws-pubsub-{booking_id}",
            )
            self._subscriber_tasks[booking_id] = task
        else:
            subscribed_event = self._subscribe_events.setdefault(booking_id, asyncio.Event())

        await asyncio.wait_for(subscribed_event.wait(), timeout=_PUBSUB_SUBSCRIBE_WAIT_SECONDS)
        err = self._subscribe_errors.pop(booking_id, None)
        if err is not None:
            raise err

    async def _pubsub_listener(
        self,
        booking_id: uuid.UUID,
        redis_client: aioredis.Redis,
    ) -> None:
        channel = booking_channel(booking_id)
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
                        "ws_pubsub_listener_error",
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
        stale_conn_ids: list[str] = []
        for conn_id, (_uid, ws) in list(room.items()):
            try:
                await ws.send_text(payload)
            except (WebSocketDisconnect, RuntimeError, OSError) as exc:
                logger.warning(
                    "ws_local_broadcast_failed",
                    booking_id=str(booking_id),
                    conn_id=conn_id,
                    error=str(exc),
                )
                stale_conn_ids.append(conn_id)
        for conn_id in stale_conn_ids:
            room.pop(conn_id, None)
        if not room:
            self._rooms.pop(booking_id, None)


connection_manager = ConnectionManager()


def get_connection_manager() -> ConnectionManager:
    """FastAPI dependency returning the process-wide ConnectionManager."""
    return connection_manager
