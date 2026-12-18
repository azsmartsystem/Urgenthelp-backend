"""Unit and router tests for MessagingService, ConnectionManager, and endpoints."""

import asyncio
import json
import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from io import BytesIO
from unittest.mock import AsyncMock, MagicMock

import fakeredis.aioredis
import pytest
from app.core.exceptions import (
    ConversationNotFoundError,
    ConversationReadOnlyError,
    ConversationUnavailableError,
    EmptyMessageError,
    FileTooLargeError,
    ForbiddenError,
    InactiveUserError,
    InvalidWebSocketTicketError,
    StorageError,
    UnsupportedMediaTypeError,
    UserNotFoundError,
)
from app.core.security import TokenPayload, get_current_user
from app.core.storage import InMemoryStorageBackend
from app.db.redis import get_redis
from app.db.session import get_db
from app.main import app
from app.modules.bookings.model import Booking
from app.modules.categories.model import ServiceCategory
from app.modules.messaging.manager import (
    PRESENCE_TTL_SECONDS,
    ConnectionManager,
    booking_channel,
    get_connection_manager,
    is_user_online,
    presence_key,
)
from app.modules.messaging.model import Conversation, Message
from app.modules.messaging.router import _get_storage_backend as _get_msg_storage
from app.modules.messaging.schemas import (
    SendMessageRequest,
    WsMessageNewEvent,
    WsPongEvent,
)
from app.modules.messaging.service import (
    MAX_CHAT_IMAGE_BYTES,
    MessagingService,
    mask_phone,
)
from app.modules.users.model import User
from fastapi import UploadFile
from fastapi.testclient import TestClient
from pydantic import ValidationError
from starlette.websockets import WebSocketDisconnect

PNG_HEADER = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
JPEG_HEADER = b"\xff\xd8\xff\xe0" + b"\x00" * 32
WEBP_HEADER = b"RIFF\x24\x00\x00\x00WEBP" + b"\x00" * 32


def _make_user(
    *,
    user_id: uuid.UUID | None = None,
    role: str = "customer",
    phone: str = "2348012345678",
    full_name: str = "Adaeze Obi",
    is_active: bool = True,
    profile_photo_url: str | None = None,
) -> User:
    return User(
        id=user_id or uuid.uuid4(),
        phone=phone,
        full_name=full_name,
        hashed_password="hash",
        role=role,
        is_active=is_active,
        is_id_verified=True,
        is_phone_verified=True,
        trust_score=85.0,
        profile_photo_url=profile_photo_url,
    )


def _make_category(name: str = "Plumbing") -> ServiceCategory:
    return ServiceCategory(
        id=uuid.uuid4(),
        name=name,
        slug=name.lower(),
        description="Repairs",
        base_price_ngn=8000.0,
        is_active=True,
    )


def _make_booking(
    customer: User,
    helper: User | None,
    category: ServiceCategory,
    *,
    status: str = "accepted",
    completed_at: datetime | None = None,
    updated_at: datetime | None = None,
) -> Booking:
    now = datetime.now(UTC)
    booking = Booking(
        id=uuid.uuid4(),
        customer_id=customer.id,
        helper_id=helper.id if helper is not None else None,
        category_id=category.id,
        status=status,
        urgency="standard",
        duration_hours=1.0,
        matching_mode="auto",
        address="Lekki Phase 1, Lagos",
        latitude=6.4474,
        longitude=3.4723,
        completed_at=completed_at,
    )
    booking.customer = customer
    booking.helper = helper
    booking.category = category
    booking.created_at = now - timedelta(hours=2)
    booking.updated_at = updated_at or now
    return booking


def _scalar_result(value: object) -> MagicMock:
    res = MagicMock()
    res.scalar_one_or_none.return_value = value
    res.scalar_one.return_value = value
    return res


def _scalars_result(values: list[object]) -> MagicMock:
    res = MagicMock()
    res.scalars.return_value.all.return_value = values
    return res


def _rows_result(rows: list[tuple[object, ...]]) -> MagicMock:
    res = MagicMock()
    res.all.return_value = rows
    return res


def _make_service(
    db: AsyncMock,
    redis_client: fakeredis.aioredis.FakeRedis,
    storage: InMemoryStorageBackend | None = None,
    publisher: AsyncMock | None = None,
) -> MessagingService:
    return MessagingService(
        db=db,
        redis_client=redis_client,
        storage_backend=storage or InMemoryStorageBackend(),
        event_publisher=publisher,
    )


def _make_nested_db() -> AsyncMock:
    db = AsyncMock()
    db.add = MagicMock()
    nested = AsyncMock()
    nested.__aenter__ = AsyncMock(return_value=nested)
    nested.__aexit__ = AsyncMock(return_value=False)
    db.begin_nested = MagicMock(return_value=nested)
    return db


# ─── Phone Masking & Schemas ──────────────────────────────────────────────────


def test_mask_phone_formats_nigerian_and_short_numbers() -> None:
    assert mask_phone("2348012345678") == "234****5678"
    assert mask_phone(" 2348153551975 ") == "234****1975"
    assert mask_phone("12345") == "****"


def test_send_message_request_strips_and_rejects_whitespace() -> None:
    req = SendMessageRequest(content="  Hello helper  ")
    assert req.content == "Hello helper"

    with pytest.raises(ValidationError):
        SendMessageRequest(content="   ")

    with pytest.raises(ValidationError):
        SendMessageRequest(content="a" * 2001)


# ─── WebSocket Ticket Issuance & Consumption ──────────────────────────────────


@pytest.mark.asyncio
async def test_issue_and_consume_ws_ticket_single_use() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    user = _make_user()
    db = AsyncMock()
    db.get.return_value = user
    service = _make_service(db, redis)

    ticket_res = await service.issue_ws_ticket(user.id)
    assert ticket_res.expires_in == 30
    assert await redis.ttl(f"ws_ticket:{ticket_res.ticket}") > 0

    consumed_uid = await service.consume_ws_ticket(ticket_res.ticket)
    assert consumed_uid == user.id

    # Second use must fail atomically
    with pytest.raises(InvalidWebSocketTicketError):
        await service.consume_ws_ticket(ticket_res.ticket)

    await redis.aclose()


@pytest.mark.asyncio
async def test_issue_ws_ticket_rejects_missing_or_inactive_user() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    db = AsyncMock()
    db.get.return_value = None
    service = _make_service(db, redis)

    with pytest.raises(UserNotFoundError):
        await service.issue_ws_ticket(uuid.uuid4())

    db.get.return_value = _make_user(is_active=False)
    with pytest.raises(InactiveUserError):
        await service.issue_ws_ticket(uuid.uuid4())

    await redis.aclose()


@pytest.mark.asyncio
async def test_consume_ws_ticket_rejects_empty_and_corrupt_values() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    db = AsyncMock()
    service = _make_service(db, redis)

    with pytest.raises(InvalidWebSocketTicketError):
        await service.consume_ws_ticket("   ")

    await redis.set("ws_ticket:bad", "not-a-uuid", ex=30)
    with pytest.raises(InvalidWebSocketTicketError):
        await service.consume_ws_ticket("bad")

    await redis.aclose()


# ─── Writability & WS Access Verification ─────────────────────────────────────


def test_evaluate_writability_across_booking_statuses() -> None:
    customer = _make_user(role="customer")
    helper = _make_user(role="helper")
    category = _make_category()
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)

    for status in ("accepted", "en_route", "in_progress", "disputed"):
        b = _make_booking(customer, helper, category, status=status)
        writable, ro = MessagingService.evaluate_writability(
            b, None, actor_role="customer", now=now
        )
        assert writable is True
        assert ro is None
        admin_writable, _ = MessagingService.evaluate_writability(
            b, None, actor_role="admin", now=now
        )
        assert admin_writable is False

    # Cancelled -> immediately read-only
    cancelled = _make_booking(customer, helper, category, status="cancelled")
    assert MessagingService.evaluate_writability(
        cancelled, None, actor_role="customer", now=now
    ) == (False, None)

    # Completed -> anchored to completed_at (+24h), NOT updated_at
    completed_at = now - timedelta(hours=23)
    b_23h = _make_booking(
        customer,
        helper,
        category,
        status="completed",
        completed_at=completed_at,
        updated_at=now - timedelta(hours=40),
    )
    writable_23h, ro_23h = MessagingService.evaluate_writability(
        b_23h, None, actor_role="customer", now=now
    )
    assert writable_23h is True
    assert ro_23h == completed_at + timedelta(hours=24)

    # Past 24h even if updated_at was touched recently -> read-only!
    b_25h = _make_booking(
        customer,
        helper,
        category,
        status="completed",
        completed_at=now - timedelta(hours=25),
        updated_at=now,
    )
    writable_25h, ro_25h = MessagingService.evaluate_writability(
        b_25h, None, actor_role="helper", now=now
    )
    assert writable_25h is False
    assert ro_25h == now - timedelta(hours=1)


@pytest.mark.asyncio
async def test_verify_ws_access_enforces_participant_role_and_status() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    customer = _make_user(role="customer")
    helper = _make_user(role="helper")
    stranger = _make_user(role="customer")
    admin = _make_user(role="admin")
    category = _make_category()
    booking = _make_booking(customer, helper, category, status="accepted")

    db = AsyncMock()
    service = _make_service(db, redis)

    # Valid customer
    db.get.return_value = customer
    db.execute.return_value = _scalar_result(booking)
    assert (await service.verify_ws_access(booking.id, customer.id)).id == booking.id

    # Admin blocked
    db.get.return_value = admin
    with pytest.raises(ForbiddenError):
        await service.verify_ws_access(booking.id, admin.id)

    # Inactive blocked
    db.get.return_value = _make_user(is_active=False)
    with pytest.raises(InactiveUserError):
        await service.verify_ws_access(booking.id, uuid.uuid4())

    # Stranger blocked
    db.get.return_value = stranger
    db.execute.return_value = _scalar_result(booking)
    with pytest.raises(ForbiddenError):
        await service.verify_ws_access(booking.id, stranger.id)

    # Missing booking -> ConversationNotFoundError
    db.get.return_value = customer
    db.execute.return_value = _scalar_result(None)
    with pytest.raises(ConversationNotFoundError):
        await service.verify_ws_access(booking.id, customer.id)

    # Requested/matched -> ConversationUnavailableError
    requested = _make_booking(customer, None, category, status="requested")
    db.execute.return_value = _scalar_result(requested)
    with pytest.raises(ConversationUnavailableError):
        await service.verify_ws_access(requested.id, customer.id)

    await redis.aclose()


# ─── Send Text & Image Messages ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_send_text_message_persists_and_publishes_event() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    customer = _make_user(role="customer")
    helper = _make_user(role="helper")
    category = _make_category()
    booking = _make_booking(customer, helper, category, status="in_progress")
    conv = Conversation(id=uuid.uuid4(), booking_id=booking.id)

    db = _make_nested_db()
    db.get.return_value = customer
    db.execute.side_effect = [
        _scalar_result(booking),  # _get_booking
        _scalar_result(conv),  # _get_conversation_by_booking
    ]

    async def fake_refresh(obj: object) -> None:
        if isinstance(obj, Message):
            obj.id = obj.id or uuid.uuid4()
            obj.created_at = datetime.now(UTC)
            obj.updated_at = obj.created_at

    db.refresh.side_effect = fake_refresh

    publisher = AsyncMock()
    service = _make_service(db, redis, publisher=publisher)

    res = await service.send_text_message(booking.id, customer.id, "  On my way!  ")
    assert res.content == "On my way!"
    assert res.message_type == "text"
    assert res.booking_id == booking.id
    assert conv.last_message_at is not None
    db.commit.assert_awaited_once()
    publisher.publish_booking_event.assert_awaited_once()
    published_event = publisher.publish_booking_event.call_args.args[1]
    assert isinstance(published_event, WsMessageNewEvent)
    assert published_event.message.content == "On my way!"

    await redis.aclose()


@pytest.mark.asyncio
async def test_send_text_message_rejects_empty_oversized_and_readonly() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    customer = _make_user(role="customer")
    helper = _make_user(role="helper")
    category = _make_category()

    db = _make_nested_db()
    service = _make_service(db, redis)

    with pytest.raises(EmptyMessageError):
        await service.send_text_message(uuid.uuid4(), customer.id, "   ")

    with pytest.raises(EmptyMessageError):
        await service.send_text_message(uuid.uuid4(), customer.id, "x" * 2001)

    # Cancelled booking -> ConversationReadOnlyError
    cancelled = _make_booking(customer, helper, category, status="cancelled")
    db.get.return_value = customer
    db.execute.side_effect = [_scalar_result(cancelled), _scalar_result(None)]
    with pytest.raises(ConversationReadOnlyError):
        await service.send_text_message(cancelled.id, customer.id, "hello")

    # Completed > 24h -> ConversationReadOnlyError
    expired = _make_booking(
        customer,
        helper,
        category,
        status="completed",
        completed_at=datetime.now(UTC) - timedelta(hours=25),
    )
    db.execute.side_effect = [_scalar_result(expired), _scalar_result(None)]
    with pytest.raises(ConversationReadOnlyError):
        await service.send_text_message(expired.id, customer.id, "hello")

    await redis.aclose()


@pytest.mark.asyncio
async def test_send_image_message_validates_uploads_presigns_and_cleans_up_on_db_error() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    customer = _make_user(role="customer")
    helper = _make_user(role="helper")
    category = _make_category()
    booking = _make_booking(customer, helper, category, status="accepted")
    conv = Conversation(id=uuid.uuid4(), booking_id=booking.id)
    storage = InMemoryStorageBackend()
    publisher = AsyncMock()

    db = _make_nested_db()
    db.get.return_value = helper
    db.execute.side_effect = [_scalar_result(booking), _scalar_result(conv)]

    async def fake_refresh(obj: object) -> None:
        if isinstance(obj, Message):
            obj.id = obj.id or uuid.uuid4()
            obj.created_at = datetime.now(UTC)
            obj.updated_at = obj.created_at

    db.refresh.side_effect = fake_refresh

    service = _make_service(db, redis, storage=storage, publisher=publisher)
    upload = UploadFile(file=BytesIO(PNG_HEADER), filename="leak.png")
    res = await service.send_image_message(booking.id, helper.id, upload, caption=" Pipe leak ")

    assert res.message_type == "image"
    assert res.content == "Pipe leak"
    assert res.media_key is not None
    assert res.media_key.startswith(f"chat-media/{booking.id}/")
    assert res.media_key.endswith(".png")
    assert res.media_url is not None and "expires_in=900" in res.media_url
    assert storage.get_object(res.media_key) is not None
    publisher.publish_booking_event.assert_awaited_once()

    # Invalid magic bytes -> 415 UnsupportedMediaTypeError
    db.execute.side_effect = [_scalar_result(booking), _scalar_result(conv)]
    bad_file = UploadFile(file=BytesIO(b"not an image"), filename="evil.exe")
    with pytest.raises(UnsupportedMediaTypeError):
        await service.send_image_message(booking.id, helper.id, bad_file)

    # Oversized file -> 413 FileTooLargeError
    db.execute.side_effect = [_scalar_result(booking), _scalar_result(conv)]
    huge_file = UploadFile(
        file=BytesIO(JPEG_HEADER + b"a" * MAX_CHAT_IMAGE_BYTES),
        filename="big.jpg",
    )
    with pytest.raises(FileTooLargeError):
        await service.send_image_message(booking.id, helper.id, huge_file)

    # DB failure cleans up uploaded storage key
    db.execute.side_effect = [_scalar_result(booking), _scalar_result(conv)]
    db.commit.side_effect = RuntimeError("db lost")
    webp_file = UploadFile(file=BytesIO(WEBP_HEADER), filename="ok.webp")
    with pytest.raises(RuntimeError, match="db lost"):
        await service.send_image_message(booking.id, helper.id, webp_file)
    # Only the first PNG upload remains in storage
    assert len(storage._objects) == 1

    await redis.aclose()


# ─── Read Receipts, History & Inbox ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_mark_as_read_updates_and_publishes_and_blocks_admin() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    customer = _make_user(role="customer")
    helper = _make_user(role="helper")
    admin = _make_user(role="admin")
    category = _make_category()
    booking = _make_booking(customer, helper, category, status="accepted")
    conv = Conversation(id=uuid.uuid4(), booking_id=booking.id)
    publisher = AsyncMock()

    db = AsyncMock()
    service = _make_service(db, redis, publisher=publisher)

    # Admin blocked
    db.get.return_value = admin
    with pytest.raises(ForbiddenError):
        await service.mark_as_read(booking.id, admin.id)

    # Participant marks 2 unread messages
    db.get.return_value = helper
    db.execute.side_effect = [
        _scalar_result(booking),
        _scalar_result(conv),
        _scalars_result([uuid.uuid4(), uuid.uuid4()]),
    ]
    res = await service.mark_as_read(booking.id, helper.id)
    assert res.marked_count == 2
    publisher.publish_booking_event.assert_awaited_once()

    await redis.aclose()


@pytest.mark.asyncio
async def test_get_history_supports_participants_and_readonly_admin() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    customer = _make_user(role="customer", phone="2348011112222", full_name="Cust One")
    helper = _make_user(role="helper", phone="2348033334444", full_name="Help One")
    admin = _make_user(role="admin", phone="2348099990000", full_name="Admin")
    category = _make_category()
    booking = _make_booking(customer, helper, category, status="accepted")
    conv = Conversation(id=uuid.uuid4(), booking_id=booking.id)
    msg = Message(
        id=uuid.uuid4(),
        conversation_id=conv.id,
        sender_id=customer.id,
        message_type="image",
        content="Look",
        media_key=f"chat-media/{booking.id}/abc.png",
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )

    # Put helper online in Redis
    from app.modules.messaging.manager import presence_set_key

    await redis.set(presence_key(helper.id, "conn1"), "1", ex=60)
    await redis.sadd(presence_set_key(helper.id), "conn1")

    db = AsyncMock()
    service = _make_service(db, redis)

    # Customer sees counterparty helper with masked phone + call_enabled=False + is_online=True
    db.get.return_value = customer
    db.execute.side_effect = [
        _scalar_result(booking),
        _scalar_result(conv),
        _scalar_result(1),
        _scalars_result([msg]),
    ]
    cust_hist = await service.get_history(booking.id, customer.id)
    assert cust_hist.is_writable is True
    assert cust_hist.call_enabled is False
    assert cust_hist.counterparty is not None
    assert cust_hist.counterparty.masked_phone == "234****4444"
    assert cust_hist.counterparty.call_enabled is False
    assert cust_hist.counterparty.is_online is True
    assert len(cust_hist.items) == 1
    assert cust_hist.items[0].media_url is not None

    # Admin sees read-only history with masked participant phones
    db.get.return_value = admin
    db.execute.side_effect = [
        _scalar_result(booking),
        _scalar_result(conv),
        _scalar_result(1),
        _scalars_result([msg]),
    ]
    admin_hist = await service.get_history(booking.id, admin.id)
    assert admin_hist.is_writable is False
    assert admin_hist.counterparty is None
    assert {p.masked_phone for p in admin_hist.participants} == {"234****2222", "234****4444"}

    await redis.aclose()


@pytest.mark.asyncio
async def test_list_conversations_returns_masked_inbox_and_empty_state() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    customer = _make_user(role="customer", phone="2348012345678", profile_photo_url="avatars/c.jpg")
    helper = _make_user(role="helper", phone="2348087654321", profile_photo_url="avatars/h.jpg")
    category = _make_category("Electrical")
    booking = _make_booking(customer, helper, category, status="accepted")
    now = datetime.now(UTC)
    conv = Conversation(
        id=uuid.uuid4(),
        booking_id=booking.id,
        last_message_at=now,
        created_at=now,
        updated_at=now,
    )
    conv.booking = booking
    last_msg = Message(
        id=uuid.uuid4(),
        conversation_id=conv.id,
        sender_id=helper.id,
        message_type="text",
        content="Arriving shortly",
        created_at=now,
        updated_at=now,
    )
    from app.modules.messaging.manager import presence_set_key

    await redis.set(presence_key(helper.id, "tab1"), "1", ex=60)
    await redis.sadd(presence_set_key(helper.id), "tab1")

    db = AsyncMock()
    service = _make_service(db, redis)

    # Empty case
    db.get.return_value = customer
    db.execute.return_value = _scalar_result(0)
    empty_res = await service.list_conversations(customer.id)
    assert empty_res.total == 0
    assert empty_res.items == []

    # Populated case
    db.execute.side_effect = [
        _scalar_result(1),
        _scalars_result([conv]),
        _rows_result([(conv.id, 3)]),
        _scalars_result([last_msg]),
    ]
    inbox = await service.list_conversations(customer.id)
    assert inbox.total == 1
    item = inbox.items[0]
    assert item.booking_id == booking.id
    assert item.category_name == "Electrical"
    assert item.unread_count == 3
    assert item.call_enabled is False
    assert item.counterparty.masked_phone == "234****4321"
    assert item.counterparty.call_enabled is False
    assert item.counterparty.is_online is True
    assert item.last_message is not None and item.last_message.content == "Arriving shortly"

    await redis.aclose()


# ─── ConnectionManager Pub/Sub Fan-out & Multi-tab Presence ───────────────────


@pytest.mark.asyncio
async def test_connection_manager_pubsub_fanout_and_multitab_presence() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    manager_worker1 = ConnectionManager()
    manager_worker2 = ConnectionManager()

    booking_id = uuid.uuid4()
    user_a = uuid.uuid4()
    user_b = uuid.uuid4()

    ws_a1 = AsyncMock()
    ws_a2 = AsyncMock()
    ws_b1 = AsyncMock()

    conn_a1 = await manager_worker1.connect(booking_id, user_a, ws_a1, redis_client=redis)
    conn_a2 = await manager_worker1.connect(booking_id, user_a, ws_a2, redis_client=redis)
    conn_b1 = await manager_worker2.connect(booking_id, user_b, ws_b1, redis_client=redis)

    assert await is_user_online(redis, user_a) is True
    assert await is_user_online(redis, user_b) is True
    assert manager_worker1.active_connection_count(booking_id) == 2
    assert manager_worker2.active_connection_count(booking_id) == 1

    # Refresh presence TTL on ping
    await manager_worker1.refresh_presence(user_a, conn_a1, redis_client=redis)
    ttl = await redis.ttl(presence_key(user_a, conn_a1))
    assert 0 < ttl <= PRESENCE_TTL_SECONDS

    # Cross-worker Pub/Sub fan-out via Redis channel
    msg_dto = WsPongEvent(timestamp=datetime.now(UTC))
    await manager_worker1.publish_booking_event(booking_id, msg_dto, redis_client=redis)
    await asyncio.sleep(0.05)

    assert any(
        json.loads(call.args[0]).get("type") == "pong" for call in ws_b1.send_text.call_args_list
    )

    # Disconnecting tab 1 of user_a keeps user_a online because tab 2 is alive
    ws_b1.send_text.reset_mock()
    await manager_worker1.disconnect(booking_id, user_a, conn_a1, redis_client=redis)
    await asyncio.sleep(0.05)
    assert await is_user_online(redis, user_a) is True
    assert not any(
        json.loads(call.args[0]).get("type") == "presence.update"
        and json.loads(call.args[0]).get("is_online") is False
        for call in ws_b1.send_text.call_args_list
    )

    # Disconnecting last tab of user_a marks offline & broadcasts presence.update=False
    await manager_worker1.disconnect(booking_id, user_a, conn_a2, redis_client=redis)
    await asyncio.sleep(0.05)
    assert await is_user_online(redis, user_a) is False
    assert any(
        json.loads(call.args[0]).get("type") == "presence.update"
        and json.loads(call.args[0]).get("user_id") == str(user_a)
        and json.loads(call.args[0]).get("is_online") is False
        for call in ws_b1.send_text.call_args_list
    )

    await manager_worker2.disconnect(booking_id, user_b, conn_b1, redis_client=redis)
    assert booking_channel(booking_id) == f"chat:booking:{booking_id}"
    await redis.aclose()


# ─── Router & WebSocket Protocol Tests ────────────────────────────────────────


def test_router_rest_and_websocket_frames_and_close_codes() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    storage = InMemoryStorageBackend()
    manager = ConnectionManager()

    customer = _make_user(role="customer", phone="2348011111111")
    helper = _make_user(role="helper", phone="2348022222222")
    admin = _make_user(role="admin", phone="2348033333333")
    category = _make_category()
    booking = _make_booking(customer, helper, category, status="accepted")
    conv = Conversation(
        id=uuid.uuid4(),
        booking_id=booking.id,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    conv.booking = booking

    db = _make_nested_db()
    db.get.side_effect = lambda model, uid: {
        customer.id: customer,
        helper.id: helper,
        admin.id: admin,
    }.get(uid)

    async def fake_refresh(obj: object) -> None:
        if isinstance(obj, Message):
            obj.id = obj.id or uuid.uuid4()
            obj.created_at = datetime.now(UTC)
            obj.updated_at = obj.created_at

    db.refresh.side_effect = fake_refresh

    async def _override_db() -> AsyncGenerator[AsyncMock, None]:
        yield db

    async def _override_redis() -> AsyncGenerator[fakeredis.aioredis.FakeRedis, None]:
        yield redis

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_redis] = _override_redis
    app.dependency_overrides[_get_msg_storage] = lambda: storage
    app.dependency_overrides[get_connection_manager] = lambda: manager
    app.dependency_overrides[get_current_user] = lambda: TokenPayload(
        sub=str(customer.id),
        role="customer",
        type="access",
        iat=datetime.now(UTC),
        exp=datetime.now(UTC) + timedelta(minutes=30),
    )

    try:
        client = TestClient(app)
        # Issue WS ticket
        t_resp = client.post("/api/v1/messages/ws-ticket")
        assert t_resp.status_code == 200
        ticket = t_resp.json()["ticket"]
        assert t_resp.json()["expires_in"] == 30

        # Invalid WS ticket -> 4401
        with pytest.raises(WebSocketDisconnect) as exc_4401:
            with client.websocket_connect(f"/api/v1/messages/ws/{booking.id}?ticket=invalid"):
                pass
        assert exc_4401.value.code == 4401

        # Missing booking -> 4404
        db.execute.return_value = _scalar_result(None)
        t2 = client.post("/api/v1/messages/ws-ticket").json()["ticket"]
        with pytest.raises(WebSocketDisconnect) as exc_4404:
            with client.websocket_connect(f"/api/v1/messages/ws/{uuid.uuid4()}?ticket={t2}"):
                pass
        assert exc_4404.value.code == 4404

        # Booking requested (not yet accepted) -> 4409
        requested_booking = _make_booking(customer, None, category, status="requested")
        db.execute.return_value = _scalar_result(requested_booking)
        t3 = client.post("/api/v1/messages/ws-ticket").json()["ticket"]
        with pytest.raises(WebSocketDisconnect) as exc_4409:
            with client.websocket_connect(
                f"/api/v1/messages/ws/{requested_booking.id}?ticket={t3}"
            ):
                pass
        assert exc_4409.value.code == 4409

        # Admin ticket -> 4403
        app.dependency_overrides[get_current_user] = lambda: TokenPayload(
            sub=str(admin.id),
            role="admin",
            type="access",
            iat=datetime.now(UTC),
            exp=datetime.now(UTC) + timedelta(minutes=30),
        )
        t_admin = client.post("/api/v1/messages/ws-ticket").json()["ticket"]
        with pytest.raises(WebSocketDisconnect) as exc_4403:
            with client.websocket_connect(f"/api/v1/messages/ws/{booking.id}?ticket={t_admin}"):
                pass
        assert exc_4403.value.code == 4403

        # Restore customer auth for REST + WS tests
        app.dependency_overrides[get_current_user] = lambda: TokenPayload(
            sub=str(customer.id),
            role="customer",
            type="access",
            iat=datetime.now(UTC),
            exp=datetime.now(UTC) + timedelta(minutes=30),
        )

        # REST GET /conversations (empty)
        db.execute.side_effect = [_scalar_result(0)]
        conv_res = client.get("/api/v1/messages/conversations")
        assert conv_res.status_code == 200
        assert conv_res.json()["total"] == 0

        # REST GET /{booking_id}
        db.execute.side_effect = [_scalar_result(booking), _scalar_result(None)]
        hist_res = client.get(f"/api/v1/messages/{booking.id}")
        assert hist_res.status_code == 200
        assert hist_res.json()["is_writable"] is True

        # REST POST /{booking_id}
        db.execute.side_effect = [_scalar_result(booking), _scalar_result(conv)]
        send_res = client.post(
            f"/api/v1/messages/{booking.id}",
            json={"content": "REST hello"},
        )
        assert send_res.status_code == 201
        assert send_res.json()["content"] == "REST hello"

        # REST POST /{booking_id}/image
        db.execute.side_effect = [_scalar_result(booking), _scalar_result(conv)]
        img_res = client.post(
            f"/api/v1/messages/{booking.id}/image",
            files={"file": ("photo.png", PNG_HEADER, "image/png")},
            data={"caption": "Attached"},
        )
        assert img_res.status_code == 201
        assert img_res.json()["message_type"] == "image"
        assert img_res.json()["media_url"] is not None

        # REST POST /{booking_id}/read
        db.execute.side_effect = [
            _scalar_result(booking),
            _scalar_result(conv),
            _scalars_result([uuid.uuid4()]),
        ]
        read_res = client.post(f"/api/v1/messages/{booking.id}/read")
        assert read_res.status_code == 200
        assert read_res.json()["marked_count"] == 1

        # Valid customer WS flow: presence, ping/pong, binary/errors, message.send, typing, read
        cancelled_ro = _make_booking(customer, helper, category, status="cancelled")
        db.execute.side_effect = [
            _scalar_result(booking),  # handshake verify_ws_access
            _scalar_result(booking),  # ping -> verify_ws_access
            _scalar_result(booking),  # message.send -> _get_booking
            _scalar_result(conv),  # message.send -> _get_conversation_by_booking
            _scalar_result(None),  # message.send -> notify_user push preference lookup
            _scalars_result([]),  # message.send -> notify_user active push tokens lookup
            _scalar_result(booking),  # typing -> verify_ws_typing -> _get_booking
            _scalar_result(conv),  # typing -> verify_ws_typing -> _get_conversation_by_booking
            _scalar_result(cancelled_ro),  # typing on read-only -> _get_booking
            _scalar_result(conv),  # typing on read-only -> _get_conversation_by_booking
            _scalar_result(booking),  # message.read -> _get_booking
            _scalar_result(conv),  # message.read -> _get_conversation_by_booking
            _scalars_result([uuid.uuid4()]),  # message.read -> update returning
        ]
        with client.websocket_connect(f"/api/v1/messages/ws/{booking.id}?ticket={ticket}") as ws:
            # Reusing the same ticket on a 2nd connection fails with 4401
            with pytest.raises(WebSocketDisconnect) as exc_reuse:
                with client.websocket_connect(f"/api/v1/messages/ws/{booking.id}?ticket={ticket}"):
                    pass
            assert exc_reuse.value.code == 4401

            # Expect initial presence.update
            first = ws.receive_json()
            assert first["type"] == "presence.update"
            assert first["is_online"] is True

            # Ping -> pong
            ws.send_json({"type": "ping"})
            pong = ws.receive_json()
            assert pong["type"] == "pong"

            # Binary frame -> error frame without closing socket
            ws.send_bytes(b"\x00\x01\x02")
            err_bin = ws.receive_json()
            assert err_bin["type"] == "error"
            assert err_bin["code"] == "MESSAGING_INVALID_FRAME"

            # Malformed JSON -> error frame without closing socket
            ws.send_text("{not-json")
            err1 = ws.receive_json()
            assert err1["type"] == "error"
            assert err1["code"] == "MESSAGING_INVALID_FRAME"

            # Non-object JSON -> error frame
            ws.send_text("[]")
            err_arr = ws.receive_json()
            assert err_arr["type"] == "error"
            assert err_arr["code"] == "MESSAGING_INVALID_FRAME"

            # Unknown frame type -> error frame
            ws.send_json({"type": "unknown"})
            err_unk = ws.receive_json()
            assert err_unk["type"] == "error"
            assert err_unk["code"] == "MESSAGING_INVALID_FRAME"

            # Empty message.send -> error frame without closing socket
            ws.send_json({"type": "message.send", "content": "   "})
            err2 = ws.receive_json()
            assert err2["type"] == "error"
            assert err2["code"] == "MESSAGING_EMPTY_MESSAGE"

            # Valid message.send -> message.new via Pub/Sub
            ws.send_json({"type": "message.send", "content": "Hello via WS"})
            msg_event = ws.receive_json()
            assert msg_event["type"] == "message.new"
            assert msg_event["message"]["content"] == "Hello via WS"

            # Typing indicator on writable booking
            ws.send_json({"type": "typing", "is_typing": True})
            typing_event = ws.receive_json()
            assert typing_event["type"] == "typing"
            assert typing_event["is_typing"] is True

            # Typing indicator on read-only booking -> error frame without closing socket
            ws.send_json({"type": "typing", "is_typing": False})
            typing_ro_err = ws.receive_json()
            assert typing_ro_err["type"] == "error"
            assert typing_ro_err["code"] == "MESSAGING_CONVERSATION_READ_ONLY"

            # Read receipt
            ws.send_json({"type": "message.read"})
            read_event = ws.receive_json()
            assert read_event["type"] == "message.read"
            assert read_event["marked_count"] == 1

        # Open socket closes 4403 if access is revoked (e.g. helper unassigned) before ping
        t_revoke = client.post("/api/v1/messages/ws-ticket").json()["ticket"]
        unassigned = _make_booking(helper, None, category, status="accepted")
        db.execute.side_effect = [
            _scalar_result(booking),  # handshake
            _scalar_result(unassigned),  # ping -> verify_ws_access -> ForbiddenError
        ]
        with client.websocket_connect(f"/api/v1/messages/ws/{booking.id}?ticket={t_revoke}") as ws2:
            assert ws2.receive_json()["type"] == "presence.update"
            ws2.send_json({"type": "ping"})
            with pytest.raises(WebSocketDisconnect) as exc_revoked:
                ws2.receive_json()
            assert exc_revoked.value.code == 4403
    finally:
        app.dependency_overrides.clear()


def test_storage_failure_on_presign_falls_back_gracefully() -> None:
    """Verify _resolve_media_url logs warning and returns None on StorageError."""
    bad_storage = MagicMock()
    bad_storage.get_presigned_url = AsyncMock(side_effect=StorageError())
    redis = MagicMock()
    db = AsyncMock()
    svc = MessagingService(db=db, redis_client=redis, storage_backend=bad_storage)

    result = asyncio.run(svc._resolve_media_url("chat-media/123/img.png"))
    assert result is None


def test_evaluate_writability_falls_back_to_updated_at_when_completed_at_none() -> None:
    customer = _make_user(role="customer")
    helper = _make_user(role="helper")
    category = _make_category()
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)

    b_23h = _make_booking(
        customer,
        helper,
        category,
        status="completed",
        completed_at=None,
        updated_at=now - timedelta(hours=23),
    )
    writable_23h, ro_23h = MessagingService.evaluate_writability(
        b_23h, None, actor_role="customer", now=now
    )
    assert writable_23h is True
    assert ro_23h == (now - timedelta(hours=23)) + timedelta(hours=24)

    b_25h = _make_booking(
        customer,
        helper,
        category,
        status="completed",
        completed_at=None,
        updated_at=now - timedelta(hours=25),
    )
    writable_25h, _ = MessagingService.evaluate_writability(
        b_25h, None, actor_role="customer", now=now
    )
    assert writable_25h is False


def test_router_get_storage_backend_factory() -> None:
    from app.core.config import Settings
    from app.core.storage import LocalStorageBackend

    mem_settings = Settings.model_construct(
        STORAGE_PROVIDER="memory",
        LOCAL_STORAGE_DIR="./storage",
        AWS_S3_BUCKET=None,
        AWS_S3_REGION="us-east-1",
        AWS_ACCESS_KEY_ID=None,
        AWS_SECRET_ACCESS_KEY=None,
        AWS_S3_ENDPOINT_URL=None,
    )
    assert isinstance(_get_msg_storage(mem_settings), InMemoryStorageBackend)

    local_settings = Settings.model_construct(
        STORAGE_PROVIDER="local",
        LOCAL_STORAGE_DIR="./storage",
        AWS_S3_BUCKET=None,
        AWS_S3_REGION="us-east-1",
        AWS_ACCESS_KEY_ID=None,
        AWS_SECRET_ACCESS_KEY=None,
        AWS_S3_ENDPOINT_URL=None,
    )
    assert isinstance(_get_msg_storage(local_settings), LocalStorageBackend)


@pytest.mark.asyncio
async def test_send_image_message_rejects_missing_storage_and_long_caption() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    customer = _make_user(role="customer")
    helper = _make_user(role="helper")
    category = _make_category()
    booking = _make_booking(customer, helper, category, status="accepted")

    db = _make_nested_db()
    svc_no_storage = MessagingService(db=db, redis_client=redis, storage_backend=None)
    with pytest.raises(StorageError):
        await svc_no_storage.send_image_message(
            booking.id,
            customer.id,
            UploadFile(file=BytesIO(PNG_HEADER), filename="a.png"),
        )

    db.get.return_value = customer
    db.execute.side_effect = [_scalar_result(booking), _scalar_result(None)]
    svc = _make_service(db, redis)
    with pytest.raises(EmptyMessageError):
        await svc.send_image_message(
            booking.id,
            customer.id,
            UploadFile(file=BytesIO(PNG_HEADER), filename="a.png"),
            caption="x" * 1001,
        )

    await redis.aclose()


@pytest.mark.asyncio
async def test_send_text_message_swallows_pubsub_publish_failure_after_commit() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    customer = _make_user(role="customer")
    helper = _make_user(role="helper")
    category = _make_category()
    booking = _make_booking(customer, helper, category, status="accepted")
    conv = Conversation(id=uuid.uuid4(), booking_id=booking.id)

    db = _make_nested_db()
    db.get.return_value = customer
    db.execute.side_effect = [_scalar_result(booking), _scalar_result(conv)]

    async def fake_refresh(obj: object) -> None:
        if isinstance(obj, Message):
            obj.id = obj.id or uuid.uuid4()
            obj.created_at = datetime.now(UTC)
            obj.updated_at = obj.created_at

    db.refresh.side_effect = fake_refresh

    failing_publisher = AsyncMock()
    failing_publisher.publish_booking_event.side_effect = ConnectionError("redis down")
    svc = _make_service(db, redis, publisher=failing_publisher)

    res = await svc.send_text_message(booking.id, customer.id, "Persisted despite Redis blip")
    assert res.content == "Persisted despite Redis blip"
    db.commit.assert_awaited_once()
    failing_publisher.publish_booking_event.assert_awaited_once()

    await redis.aclose()


@pytest.mark.asyncio
async def test_get_history_pagination_page_2() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    customer = _make_user(role="customer")
    helper = _make_user(role="helper")
    category = _make_category()
    booking = _make_booking(customer, helper, category, status="accepted")
    conv = Conversation(id=uuid.uuid4(), booking_id=booking.id)
    now = datetime.now(UTC)
    page2_msg = Message(
        id=uuid.uuid4(),
        conversation_id=conv.id,
        sender_id=helper.id,
        message_type="text",
        content="Page 2 message",
        created_at=now,
        updated_at=now,
    )

    db = AsyncMock()
    db.get.return_value = customer
    db.execute.side_effect = [
        _scalar_result(booking),
        _scalar_result(conv),
        _scalar_result(3),
        _scalars_result([page2_msg]),
    ]
    svc = _make_service(db, redis)
    res = await svc.get_history(booking.id, customer.id, page=2, page_size=2)
    assert res.total == 3
    assert res.page == 2
    assert res.page_size == 2
    assert len(res.items) == 1
    assert res.items[0].content == "Page 2 message"

    await redis.aclose()


@pytest.mark.asyncio
async def test_connection_manager_presence_pruning_cleanup_and_shutdown() -> None:
    from app.modules.messaging.manager import presence_set_key

    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    mgr = ConnectionManager()
    booking_id = uuid.uuid4()
    user_id = uuid.uuid4()

    # Stale conn_id in set without TTL key is pruned cleanly by is_user_online
    await redis.sadd(presence_set_key(user_id), "expired-conn")
    assert await is_user_online(redis, user_id) is False
    assert await redis.smembers(presence_set_key(user_id)) == set()

    # Multi-tab connect emits presence.update(is_online=True) only once for first socket
    ws1 = AsyncMock()
    ws2 = AsyncMock()
    c1 = await mgr.connect(booking_id, user_id, ws1, redis_client=redis)
    c2 = await mgr.connect(booking_id, user_id, ws2, redis_client=redis)
    await asyncio.sleep(0.05)

    presence_true_events = [
        json.loads(call.args[0])
        for call in ws1.send_text.call_args_list
        if json.loads(call.args[0]).get("type") == "presence.update"
        and json.loads(call.args[0]).get("is_online") is True
    ]
    assert len(presence_true_events) == 1

    # send_personal_event suppresses closed-socket errors
    broken_ws = AsyncMock()
    broken_ws.send_text.side_effect = RuntimeError("socket closed")
    await mgr.send_personal_event(broken_ws, WsPongEvent(timestamp=datetime.now(UTC)))

    # _broadcast_local pops empty room when all sockets fail
    ws1.send_text.side_effect = RuntimeError("closed")
    ws2.send_text.side_effect = RuntimeError("closed")
    await mgr._broadcast_local(booking_id, "{}")
    assert mgr.active_connection_count(booking_id) == 0

    # connect cleans up room & presence if subscribe fails
    bad_redis = MagicMock()
    bad_pubsub = AsyncMock()
    bad_pubsub.subscribe.side_effect = ConnectionError("redis subscribe failed")
    bad_redis.pubsub.return_value = bad_pubsub
    bad_redis.set = AsyncMock()
    bad_redis.sadd = AsyncMock()
    bad_redis.expire = AsyncMock()
    bad_redis.delete = AsyncMock()
    bad_redis.srem = AsyncMock()
    bad_redis.smembers = AsyncMock(return_value=set())
    bad_booking = uuid.uuid4()
    ws3 = AsyncMock()
    with pytest.raises(ConnectionError, match="redis subscribe failed"):
        await mgr.connect(bad_booking, user_id, ws3, redis_client=bad_redis)
    assert mgr.active_connection_count(bad_booking) == 0

    await mgr.disconnect(booking_id, user_id, c1, redis_client=redis)
    await mgr.disconnect(booking_id, user_id, c2, redis_client=redis)
    await mgr.shutdown()
    await redis.aclose()


@pytest.mark.asyncio
async def test_dual_role_counterparty_role_derived_from_booking() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    # A helper-role user books a customer-role user who has a HelperProfile
    booker = _make_user(role="helper", phone="2348011111111")
    assigned_helper = _make_user(role="customer", phone="2348022222222")
    category = _make_category()
    booking = _make_booking(booker, assigned_helper, category, status="accepted")

    db = _make_nested_db()
    db.get.side_effect = lambda model, uid: {
        booker.id: booker,
        assigned_helper.id: assigned_helper,
    }.get(uid)
    db.execute.side_effect = [
        _scalar_result(booking),
        _scalar_result(None),
    ]

    svc = _make_service(db, redis)
    history = await svc.get_history(booking.id, booker.id)
    assert history.counterparty is not None
    assert history.counterparty.id == assigned_helper.id
    assert history.counterparty.role == "helper"

    roles_by_id = {p.id: p.role for p in history.participants}
    assert roles_by_id[booker.id] == "customer"
    assert roles_by_id[assigned_helper.id] == "helper"
    await redis.aclose()


def test_is_conversation_archived_respects_7_day_window() -> None:
    customer = _make_user(role="customer")
    helper = _make_user(role="helper")
    category = _make_category()
    now = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)

    for status in ("accepted", "en_route", "in_progress", "disputed"):
        active = _make_booking(
            customer,
            helper,
            category,
            status=status,
            updated_at=now - timedelta(days=30),
        )
        assert MessagingService.is_conversation_archived(active, now=now) is False

    completed_6d = _make_booking(
        customer,
        helper,
        category,
        status="completed",
        completed_at=now - timedelta(days=6),
    )
    assert MessagingService.is_conversation_archived(completed_6d, now=now) is False

    completed_8d = _make_booking(
        customer,
        helper,
        category,
        status="completed",
        completed_at=now - timedelta(days=8),
        updated_at=now,
    )
    assert MessagingService.is_conversation_archived(completed_8d, now=now) is True

    completed_null_fallback = _make_booking(
        customer,
        helper,
        category,
        status="completed",
        completed_at=None,
        updated_at=now - timedelta(days=8),
    )
    assert MessagingService.is_conversation_archived(completed_null_fallback, now=now) is True

    cancelled_6d = _make_booking(
        customer,
        helper,
        category,
        status="cancelled",
        updated_at=now - timedelta(days=6),
    )
    assert MessagingService.is_conversation_archived(cancelled_6d, now=now) is False

    cancelled_8d = _make_booking(
        customer,
        helper,
        category,
        status="cancelled",
        updated_at=now - timedelta(days=8),
    )
    assert MessagingService.is_conversation_archived(cancelled_8d, now=now) is True
