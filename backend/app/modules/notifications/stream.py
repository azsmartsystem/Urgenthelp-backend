"""Redis Pub/Sub fan-out, single-use SSE tickets, and text/event-stream generator."""

import contextlib
import json
import secrets
import time
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable

import redis.asyncio as aioredis
import structlog
from app.core.exceptions import InvalidNotificationStreamTicketError
from app.modules.notifications.schemas import NotificationItemResponse

logger = structlog.get_logger(__name__)

NOTIFICATION_STREAM_TICKET_TTL_SECONDS: int = 30
SSE_HEARTBEAT_INTERVAL_SECONDS: float = 25.0
SSE_PUBSUB_POLL_TIMEOUT_SECONDS: float = 1.0


def user_notification_channel(user_id: uuid.UUID) -> str:
    """Return the Redis Pub/Sub channel name for a user's live notifications."""
    return f"notifications:user:{user_id}"


def stream_ticket_key(ticket: str) -> str:
    """Return the Redis key storing a single-use SSE authentication ticket."""
    return f"notif:sse_ticket:{ticket}"


async def issue_stream_ticket(
    redis_client: aioredis.Redis,
    user_id: uuid.UUID,
) -> tuple[str, int]:
    """Create a 30-second single-use Redis ticket bound to ``user_id``."""
    ticket = secrets.token_urlsafe(32)
    await redis_client.set(
        stream_ticket_key(ticket),
        str(user_id),
        ex=NOTIFICATION_STREAM_TICKET_TTL_SECONDS,
    )
    return ticket, NOTIFICATION_STREAM_TICKET_TTL_SECONDS


async def consume_stream_ticket(
    redis_client: aioredis.Redis,
    ticket: str,
) -> uuid.UUID:
    """Atomically consume a single-use SSE ticket and return its bound user UUID."""
    cleaned = ticket.strip()
    if not cleaned:
        raise InvalidNotificationStreamTicketError()

    raw_value: object = await redis_client.getdel(stream_ticket_key(cleaned))
    if raw_value is None:
        raise InvalidNotificationStreamTicketError()

    decoded = raw_value.decode("utf-8") if isinstance(raw_value, bytes) else str(raw_value)
    try:
        return uuid.UUID(decoded)
    except ValueError as exc:
        raise InvalidNotificationStreamTicketError() from exc


async def publish_notification_event(
    redis_client: aioredis.Redis | None,
    notification: NotificationItemResponse,
) -> None:
    """Publish a newly persisted notification to Redis Pub/Sub for SSE listeners."""
    if redis_client is None:
        return
    try:
        await redis_client.publish(
            user_notification_channel(notification.user_id),
            notification.model_dump_json(),
        )
    except Exception as exc:
        logger.warning(
            "notification_sse_publish_failed",
            user_id=str(notification.user_id),
            notification_id=str(notification.id),
            error=str(exc),
        )


def _format_sse_message(raw_payload: str) -> str:
    event_id: str | None = None
    try:
        parsed: object = json.loads(raw_payload)
        if isinstance(parsed, dict):
            raw_id = parsed.get("id")
            if isinstance(raw_id, str) and raw_id:
                event_id = raw_id
    except ValueError:
        event_id = None

    lines: list[str] = []
    if event_id is not None:
        lines.append(f"id: {event_id}")
    lines.append("event: notification")
    lines.append(f"data: {raw_payload}")
    return "\n".join(lines) + "\n\n"


async def notification_event_generator(
    redis_client: aioredis.Redis,
    user_id: uuid.UUID,
    is_disconnected: Callable[[], Awaitable[bool]],
    *,
    heartbeat_seconds: float = SSE_HEARTBEAT_INTERVAL_SECONDS,
    poll_timeout_seconds: float = SSE_PUBSUB_POLL_TIMEOUT_SECONDS,
) -> AsyncGenerator[str, None]:
    """Stream SSE frames from a user's Redis Pub/Sub notification channel."""
    dedicated_client: aioredis.Redis | None = None
    sub_client = redis_client
    if type(redis_client) is aioredis.Redis:
        dedicated_client = aioredis.Redis(connection_pool=redis_client.connection_pool)
        sub_client = dedicated_client

    channel = user_notification_channel(user_id)
    pubsub = sub_client.pubsub()
    await pubsub.subscribe(channel)
    logger.info("notification_sse_connected", user_id=str(user_id))

    try:
        yield ": connected\n\n"
        last_emit = time.monotonic()

        while True:
            if await is_disconnected():
                break

            message = await pubsub.get_message(
                ignore_subscribe_messages=True,
                timeout=poll_timeout_seconds,
            )
            if message is not None and message.get("type") == "message":
                raw_data = message.get("data")
                if isinstance(raw_data, bytes):
                    payload_str = raw_data.decode("utf-8")
                elif isinstance(raw_data, str):
                    payload_str = raw_data
                else:
                    continue
                yield _format_sse_message(payload_str)
                last_emit = time.monotonic()
                continue

            now = time.monotonic()
            if now - last_emit >= heartbeat_seconds:
                yield ": ping\n\n"
                last_emit = now
    finally:
        with contextlib.suppress(Exception):
            await pubsub.unsubscribe(channel)
        with contextlib.suppress(Exception):
            await pubsub.aclose()  # type: ignore[no-untyped-call]  # redis-py PubSub.aclose() omits return annotation
        if dedicated_client is not None:
            with contextlib.suppress(Exception):
                await dedicated_client.aclose()
        logger.info("notification_sse_disconnected", user_id=str(user_id))
