"""Messaging business logic — WS tickets, inbox, history, text/image messages, read receipts."""

import secrets
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Protocol, cast

import redis.asyncio as aioredis
import structlog
from app.core.exceptions import (
    ConversationNotFoundError,
    ConversationReadOnlyError,
    ConversationUnavailableError,
    EmptyMessageError,
    ForbiddenError,
    InactiveUserError,
    InvalidWebSocketTicketError,
    StorageError,
    UserNotFoundError,
)
from app.core.storage import (
    AsyncReadableFile,
    StorageBackend,
    validate_image_upload,
)
from app.modules.bookings.model import Booking
from app.modules.bookings.schemas import BookingStatus
from app.modules.bookings.service import ensure_utc
from app.modules.messaging.manager import get_online_user_ids, is_user_online
from app.modules.messaging.model import Conversation, Message
from app.modules.messaging.schemas import (
    MAX_IMAGE_CAPTION_LENGTH,
    MAX_TEXT_MESSAGE_LENGTH,
    ConversationHistoryResponse,
    ConversationSummaryResponse,
    CounterpartySummary,
    MarkReadResponse,
    MessageResponse,
    MessageType,
    PaginatedConversationsResponse,
    ParticipantRole,
    WsMessageNewEvent,
    WsMessageReadEvent,
    WsOutboundFrame,
    WsTicketResponse,
)
from app.modules.notifications.service import NotificationService
from app.modules.users.model import User
from sqlalchemy import ColumnElement, and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

logger = structlog.get_logger(__name__)

WS_TICKET_TTL_SECONDS: int = 30
COMPLETED_GRACE_HOURS: int = 24
INBOX_ARCHIVE_AFTER_DAYS: int = 7
MAX_CHAT_IMAGE_BYTES: int = 5 * 1024 * 1024  # 5 MiB
DEFAULT_PRESIGNED_URL_TTL_SECONDS: int = 900  # 15 minutes

UNAVAILABLE_BOOKING_STATUSES: frozenset[str] = frozenset({"requested", "matched"})
WRITABLE_BOOKING_STATUSES: frozenset[str] = frozenset(
    {"accepted", "en_route", "in_progress", "awaiting_confirmation", "disputed"}
)


class MessagingEventPublisher(Protocol):
    """Protocol for broadcasting persisted messaging events to connected sockets."""

    async def publish_booking_event(
        self,
        booking_id: uuid.UUID,
        event: WsOutboundFrame,
        *,
        redis_client: aioredis.Redis,
    ) -> None:
        """Publish an outbound event for ``booking_id``."""
        ...


def mask_phone(phone: str) -> str:
    """Mask a phone number while keeping prefix and last 4 digits (e.g. ``234****5678``)."""
    cleaned = phone.strip()
    if len(cleaned) >= 7:
        return f"{cleaned[:3]}****{cleaned[-4:]}"
    return "****"


def _ws_ticket_key(ticket: str) -> str:
    return f"ws_ticket:{ticket}"


class MessagingService:
    """Business logic for 1-to-1 booking conversations with zero HTTP awareness."""

    def __init__(
        self,
        db: AsyncSession,
        redis_client: aioredis.Redis,
        storage_backend: StorageBackend | None = None,
        event_publisher: MessagingEventPublisher | None = None,
        presigned_url_expire_seconds: int = DEFAULT_PRESIGNED_URL_TTL_SECONDS,
        notification_service: NotificationService | None = None,
    ) -> None:
        self._db = db
        self._redis = redis_client
        self._storage = storage_backend
        self._publisher = event_publisher
        self._presigned_url_expire_seconds = presigned_url_expire_seconds
        self._notification_service = notification_service

    async def _notify_message_received(
        self,
        *,
        booking: Booking,
        sender_id: uuid.UUID,
        message_id: uuid.UUID,
        preview: str,
    ) -> None:
        """Persist in-app notification + SSE, firing FCM push ONLY when recipient is offline."""
        if self._notification_service is None:
            return
        recipient_id = (
            booking.helper_id if sender_id == booking.customer_id else booking.customer_id
        )
        if recipient_id is None:
            return

        try:
            recipient_online = await self.is_user_online(recipient_id)
        except Exception as exc:
            logger.warning(
                "message_presence_check_failed",
                recipient_id=str(recipient_id),
                error=str(exc),
            )
            recipient_online = False

        truncated = preview if len(preview) <= 140 else f"{preview[:137]}..."
        try:
            await self._notification_service.notify_user(
                user_id=recipient_id,
                event_type="message.received",
                title="New Message",
                body=truncated,
                data={
                    "event": "message.received",
                    "booking_id": str(booking.id),
                    "message_id": str(message_id),
                },
                send_push=not recipient_online,
                commit=True,
            )
        except Exception as exc:
            logger.warning(
                "message_received_notification_failed",
                booking_id=str(booking.id),
                recipient_id=str(recipient_id),
                error=str(exc),
            )

    # ─── Internal Helpers ─────────────────────────────────────────────────────

    async def _get_user(self, user_id: uuid.UUID) -> User:
        user = await self._db.get(User, user_id)
        if user is None:
            raise UserNotFoundError(context={"user_id": str(user_id)})
        return user

    async def _get_active_user(self, user_id: uuid.UUID) -> User:
        user = await self._get_user(user_id)
        if not user.is_active:
            raise InactiveUserError(context={"user_id": str(user_id)})
        return user

    async def _get_booking(self, booking_id: uuid.UUID) -> Booking:
        stmt = (
            select(Booking)
            .options(
                selectinload(Booking.customer),
                selectinload(Booking.helper),
                selectinload(Booking.category),
            )
            .where(Booking.id == booking_id)
            .execution_options(populate_existing=True)
        )
        result = await self._db.execute(stmt)
        booking = result.scalar_one_or_none()
        if booking is None:
            raise ConversationNotFoundError(context={"booking_id": str(booking_id)})
        return booking

    async def _get_conversation_by_booking(self, booking_id: uuid.UUID) -> Conversation | None:
        result = await self._db.execute(
            select(Conversation)
            .where(Conversation.booking_id == booking_id)
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    async def _get_or_create_conversation(self, booking_id: uuid.UUID) -> Conversation:
        existing = await self._get_conversation_by_booking(booking_id)
        if existing is not None:
            return existing

        conversation = Conversation(booking_id=booking_id)
        try:
            async with self._db.begin_nested():
                self._db.add(conversation)
                await self._db.flush()
            return conversation
        except IntegrityError:
            fetched = await self._get_conversation_by_booking(booking_id)
            if fetched is not None:
                return fetched
            raise

    @staticmethod
    def evaluate_writability(
        booking: Booking,
        conversation: Conversation | None,
        *,
        actor_role: str,
        now: datetime | None = None,
    ) -> tuple[bool, datetime | None]:
        """Determine whether a conversation is writable and return its ``read_only_after``."""
        current_time = ensure_utc(now) if now is not None else datetime.now(UTC)

        if booking.status == "completed":
            if conversation is not None and conversation.read_only_after is not None:
                read_only_after = ensure_utc(conversation.read_only_after)
            else:
                anchor = (
                    ensure_utc(booking.completed_at)
                    if booking.completed_at is not None
                    else ensure_utc(booking.updated_at)
                )
                read_only_after = anchor + timedelta(hours=COMPLETED_GRACE_HOURS)
            writable = actor_role != "admin" and current_time < read_only_after
            return writable, read_only_after

        if booking.status == "cancelled":
            existing_ro = (
                ensure_utc(conversation.read_only_after)
                if conversation is not None and conversation.read_only_after is not None
                else None
            )
            return False, existing_ro

        if booking.status in WRITABLE_BOOKING_STATUSES:
            return actor_role != "admin", None

        return False, None

    def _resolve_profile_photo_url(self, raw_photo: str | None) -> str | None:
        cleaned = (raw_photo or "").strip()
        if not cleaned:
            return None
        if cleaned.startswith(("https://", "http://", "/")):
            return cleaned
        if self._storage is None:
            return None
        try:
            return self._storage.get_public_url(cleaned)
        except StorageError as exc:
            logger.warning("messaging_profile_photo_url_failed", error=str(exc))
            return None

    async def _resolve_media_url(self, media_key: str | None) -> str | None:
        if not media_key:
            return None
        if self._storage is None:
            return None
        try:
            return await self._storage.get_presigned_url(
                media_key,
                expires_in=self._presigned_url_expire_seconds,
            )
        except StorageError as exc:
            logger.warning(
                "messaging_media_presign_failed",
                media_key=media_key,
                error=str(exc),
            )
            return None

    async def _to_message_response(
        self,
        message: Message,
        *,
        booking_id: uuid.UUID,
    ) -> MessageResponse:
        media_url = (
            await self._resolve_media_url(message.media_key)
            if message.message_type == "image"
            else None
        )
        return MessageResponse(
            id=message.id,
            conversation_id=message.conversation_id,
            booking_id=booking_id,
            sender_id=message.sender_id,
            message_type=cast(MessageType, message.message_type),
            content=message.content,
            media_key=message.media_key,
            media_url=media_url,
            read_at=message.read_at,
            created_at=message.created_at,
        )

    def _to_counterparty_summary(
        self,
        user: User,
        *,
        is_online: bool,
        booking: Booking | None = None,
    ) -> CounterpartySummary:
        if booking is not None:
            role: ParticipantRole = "helper" if booking.helper_id == user.id else "customer"
        else:
            role = "helper" if user.role == "helper" else "customer"
        return CounterpartySummary(
            id=user.id,
            full_name=user.full_name,
            profile_photo_url=self._resolve_profile_photo_url(user.profile_photo_url),
            role=role,
            masked_phone=mask_phone(user.phone),
            call_enabled=False,
            is_online=is_online,
        )

    async def _authorize_participant_write(
        self,
        booking_id: uuid.UUID,
        sender_id: uuid.UUID,
    ) -> tuple[User, Booking, Conversation | None]:
        actor = await self._get_active_user(sender_id)
        if actor.role == "admin":
            raise ForbiddenError(
                detail="Administrators have read-only access to conversations.",
                context={"booking_id": str(booking_id), "user_id": str(sender_id)},
            )

        booking = await self._get_booking(booking_id)
        if sender_id not in {booking.customer_id, booking.helper_id}:
            raise ForbiddenError(
                detail="Only the booking customer or assigned helper may send messages.",
                context={"booking_id": str(booking_id), "user_id": str(sender_id)},
            )

        if booking.status in UNAVAILABLE_BOOKING_STATUSES:
            raise ConversationUnavailableError(
                context={"booking_id": str(booking_id), "status": booking.status}
            )

        conversation = await self._get_conversation_by_booking(booking_id)
        is_writable, read_only_after = self.evaluate_writability(
            booking,
            conversation,
            actor_role=actor.role,
        )
        if not is_writable:
            raise ConversationReadOnlyError(
                context={
                    "booking_id": str(booking_id),
                    "status": booking.status,
                    "read_only_after": (
                        read_only_after.isoformat() if read_only_after is not None else None
                    ),
                }
            )
        return actor, booking, conversation

    async def _publish_event(self, booking_id: uuid.UUID, event: WsOutboundFrame) -> None:
        if self._publisher is None:
            return
        try:
            await self._publisher.publish_booking_event(
                booking_id,
                event,
                redis_client=self._redis,
            )
        except Exception as exc:
            logger.warning(
                "messaging_event_publish_failed",
                booking_id=str(booking_id),
                event_type=event.type,
                error=str(exc),
            )

    # ─── Presence & WebSocket Tickets ─────────────────────────────────────────

    async def is_user_online(self, user_id: uuid.UUID) -> bool:
        """Return True if ``user_id`` currently holds an active Redis presence key."""
        return await is_user_online(self._redis, user_id)

    async def get_online_user_ids(self, user_ids: Iterable[uuid.UUID]) -> set[uuid.UUID]:
        """Return the subset of ``user_ids`` currently online in Redis."""
        return await get_online_user_ids(self._redis, user_ids)

    async def issue_ws_ticket(self, user_id: uuid.UUID) -> WsTicketResponse:
        """Issue a single-use 30-second WebSocket authentication ticket stored in Redis."""
        await self._get_active_user(user_id)
        ticket = secrets.token_urlsafe(32)
        await self._redis.set(
            _ws_ticket_key(ticket),
            str(user_id),
            ex=WS_TICKET_TTL_SECONDS,
        )
        logger.info("ws_ticket_issued", user_id=str(user_id), expires_in=WS_TICKET_TTL_SECONDS)
        return WsTicketResponse(ticket=ticket, expires_in=WS_TICKET_TTL_SECONDS)

    async def consume_ws_ticket(self, ticket: str) -> uuid.UUID:
        """Atomically consume a WebSocket ticket via Redis ``GETDEL`` and return ``user_id``."""
        cleaned = ticket.strip()
        if not cleaned:
            raise InvalidWebSocketTicketError()
        raw_user_id = await self._redis.getdel(_ws_ticket_key(cleaned))
        if raw_user_id is None:
            raise InvalidWebSocketTicketError()
        try:
            return uuid.UUID(str(raw_user_id))
        except ValueError as exc:
            raise InvalidWebSocketTicketError() from exc

    async def verify_ws_access(self, booking_id: uuid.UUID, user_id: uuid.UUID) -> Booking:
        """Validate that ``user_id`` may connect via WebSocket to ``booking_id``."""
        actor = await self._get_user(user_id)
        if not actor.is_active:
            raise InactiveUserError(context={"user_id": str(user_id)})
        if actor.role == "admin":
            raise ForbiddenError(
                detail="Administrators have read-only access and cannot connect via WebSocket.",
                context={"booking_id": str(booking_id), "user_id": str(user_id)},
            )

        booking = await self._get_booking(booking_id)
        if user_id not in {booking.customer_id, booking.helper_id}:
            raise ForbiddenError(
                detail="Only booking participants may connect to this conversation.",
                context={"booking_id": str(booking_id), "user_id": str(user_id)},
            )

        if booking.status in UNAVAILABLE_BOOKING_STATUSES:
            raise ConversationUnavailableError(
                context={"booking_id": str(booking_id), "status": booking.status}
            )
        return booking

    async def verify_ws_typing(self, booking_id: uuid.UUID, user_id: uuid.UUID) -> None:
        """Validate that ``user_id`` is an authorized participant on a writable booking."""
        await self._authorize_participant_write(booking_id, user_id)

    # ─── Inbox & History ──────────────────────────────────────────────────────

    @staticmethod
    def is_conversation_archived(
        booking: Booking,
        *,
        now: datetime | None = None,
    ) -> bool:
        """Return True when a closed booking has passed the 7-day inbox visibility window."""
        current_time = ensure_utc(now) if now is not None else datetime.now(UTC)
        cutoff = current_time - timedelta(days=INBOX_ARCHIVE_AFTER_DAYS)
        if booking.status == "completed":
            anchor = (
                ensure_utc(booking.completed_at)
                if booking.completed_at is not None
                else ensure_utc(booking.updated_at)
            )
            return anchor < cutoff
        if booking.status == "cancelled":
            return ensure_utc(booking.updated_at) < cutoff
        return False

    async def list_conversations(
        self,
        user_id: uuid.UUID,
        *,
        page: int = 1,
        page_size: int = 20,
        include_archived: bool = False,
    ) -> PaginatedConversationsResponse:
        """List paginated booking conversations for the authenticated caller."""
        await self._get_active_user(user_id)

        now = datetime.now(UTC)
        ownership_filter = or_(Booking.customer_id == user_id, Booking.helper_id == user_id)
        base_filters: list[ColumnElement[bool]] = [
            ownership_filter,
            Booking.helper_id.is_not(None),
            Booking.status.not_in(UNAVAILABLE_BOOKING_STATUSES),
        ]
        if not include_archived:
            archive_cutoff = now - timedelta(days=INBOX_ARCHIVE_AFTER_DAYS)
            base_filters.append(
                or_(
                    Booking.status.not_in(("completed", "cancelled")),
                    and_(
                        Booking.status == "completed",
                        func.coalesce(Booking.completed_at, Booking.updated_at) >= archive_cutoff,
                    ),
                    and_(
                        Booking.status == "cancelled",
                        Booking.updated_at >= archive_cutoff,
                    ),
                )
            )

        count_res = await self._db.execute(
            select(func.count(Conversation.id))
            .join(Booking, Conversation.booking_id == Booking.id)
            .where(*base_filters)
        )
        total = int(count_res.scalar_one())
        if total == 0:
            return PaginatedConversationsResponse(
                items=[],
                total=0,
                page=page,
                page_size=page_size,
            )

        offset = (page - 1) * page_size
        order_expr = func.coalesce(Conversation.last_message_at, Conversation.created_at)
        rows_res = await self._db.execute(
            select(Conversation)
            .join(Booking, Conversation.booking_id == Booking.id)
            .options(
                selectinload(Conversation.booking).selectinload(Booking.customer),
                selectinload(Conversation.booking).selectinload(Booking.helper),
                selectinload(Conversation.booking).selectinload(Booking.category),
            )
            .where(*base_filters)
            .order_by(order_expr.desc(), Conversation.id.desc())
            .offset(offset)
            .limit(page_size)
        )
        conversations = list(rows_res.scalars().all())
        if not conversations:
            return PaginatedConversationsResponse(
                items=[],
                total=total,
                page=page,
                page_size=page_size,
            )

        conv_ids = [c.id for c in conversations]

        unread_res = await self._db.execute(
            select(Message.conversation_id, func.count(Message.id))
            .where(
                Message.conversation_id.in_(conv_ids),
                Message.sender_id != user_id,
                Message.read_at.is_(None),
            )
            .group_by(Message.conversation_id)
        )
        unread_by_conv: dict[uuid.UUID, int] = {row[0]: int(row[1]) for row in unread_res.all()}

        ranked_subq = (
            select(
                Message.id.label("msg_id"),
                func.row_number()
                .over(
                    partition_by=Message.conversation_id,
                    order_by=(Message.created_at.desc(), Message.id.desc()),
                )
                .label("rn"),
            )
            .where(Message.conversation_id.in_(conv_ids))
            .subquery()
        )
        last_msgs_res = await self._db.execute(
            select(Message)
            .join(ranked_subq, Message.id == ranked_subq.c.msg_id)
            .where(ranked_subq.c.rn == 1)
        )
        last_msg_by_conv: dict[uuid.UUID, Message] = {
            msg.conversation_id: msg for msg in last_msgs_res.scalars().all()
        }

        counterparty_users: dict[uuid.UUID, User] = {}
        for conv in conversations:
            booking = conv.booking
            counterparty = booking.helper if user_id == booking.customer_id else booking.customer
            if counterparty is not None:
                counterparty_users[conv.id] = counterparty

        online_ids = await self.get_online_user_ids(u.id for u in counterparty_users.values())

        items: list[ConversationSummaryResponse] = []
        for conv in conversations:
            booking = conv.booking
            counterparty = counterparty_users.get(conv.id)
            if counterparty is None:
                continue

            is_writable, read_only_after = self.evaluate_writability(
                booking,
                conv,
                actor_role="customer" if user_id == booking.customer_id else "helper",
                now=now,
            )
            last_msg_obj = last_msg_by_conv.get(conv.id)
            last_msg_dto = (
                await self._to_message_response(last_msg_obj, booking_id=booking.id)
                if last_msg_obj is not None
                else None
            )
            items.append(
                ConversationSummaryResponse(
                    id=conv.id,
                    booking_id=booking.id,
                    booking_status=cast(BookingStatus, booking.status),
                    category_name=booking.category.name if booking.category is not None else None,
                    counterparty=self._to_counterparty_summary(
                        counterparty,
                        is_online=counterparty.id in online_ids,
                        booking=booking,
                    ),
                    last_message=last_msg_dto,
                    unread_count=unread_by_conv.get(conv.id, 0),
                    is_writable=is_writable,
                    is_archived=self.is_conversation_archived(booking, now=now),
                    read_only_after=read_only_after,
                    call_enabled=False,
                    last_message_at=conv.last_message_at,
                    created_at=conv.created_at,
                    updated_at=conv.updated_at,
                )
            )

        return PaginatedConversationsResponse(
            items=items,
            total=total,
            page=page,
            page_size=page_size,
        )

    async def get_history(
        self,
        booking_id: uuid.UUID,
        actor_id: uuid.UUID,
        *,
        page: int = 1,
        page_size: int = 50,
    ) -> ConversationHistoryResponse:
        """Return paginated message history for participants or read-only admin audit."""
        actor = await self._get_active_user(actor_id)
        booking = await self._get_booking(booking_id)

        is_participant = actor_id in {booking.customer_id, booking.helper_id}
        if actor.role != "admin" and not is_participant:
            raise ForbiddenError(
                detail="You do not have access to this conversation.",
                context={"booking_id": str(booking_id), "user_id": str(actor_id)},
            )

        if booking.status in UNAVAILABLE_BOOKING_STATUSES:
            raise ConversationUnavailableError(
                context={"booking_id": str(booking_id), "status": booking.status}
            )

        conversation = await self._get_conversation_by_booking(booking_id)
        is_writable, read_only_after = self.evaluate_writability(
            booking,
            conversation,
            actor_role=actor.role,
        )

        participant_users: list[User] = [booking.customer]
        if booking.helper is not None:
            participant_users.append(booking.helper)
        online_ids = await self.get_online_user_ids(u.id for u in participant_users)

        participants = [
            self._to_counterparty_summary(u, is_online=u.id in online_ids, booking=booking)
            for u in participant_users
        ]

        counterparty_summary: CounterpartySummary | None = None
        if actor.role != "admin":
            counterparty_user = (
                booking.helper if actor_id == booking.customer_id else booking.customer
            )
            if counterparty_user is not None:
                counterparty_summary = self._to_counterparty_summary(
                    counterparty_user,
                    is_online=counterparty_user.id in online_ids,
                    booking=booking,
                )

        if conversation is None:
            return ConversationHistoryResponse(
                conversation_id=None,
                booking_id=booking.id,
                booking_status=cast(BookingStatus, booking.status),
                is_writable=is_writable,
                read_only_after=read_only_after,
                call_enabled=False,
                counterparty=counterparty_summary,
                participants=participants,
                items=[],
                total=0,
                page=page,
                page_size=page_size,
            )

        count_res = await self._db.execute(
            select(func.count(Message.id)).where(Message.conversation_id == conversation.id)
        )
        total = int(count_res.scalar_one())

        offset = (page - 1) * page_size
        msgs_res = await self._db.execute(
            select(Message)
            .where(Message.conversation_id == conversation.id)
            .order_by(Message.created_at.asc(), Message.id.asc())
            .offset(offset)
            .limit(page_size)
        )
        messages = [
            await self._to_message_response(msg, booking_id=booking.id)
            for msg in msgs_res.scalars().all()
        ]

        return ConversationHistoryResponse(
            conversation_id=conversation.id,
            booking_id=booking.id,
            booking_status=cast(BookingStatus, booking.status),
            is_writable=is_writable,
            read_only_after=read_only_after,
            call_enabled=False,
            counterparty=counterparty_summary,
            participants=participants,
            items=messages,
            total=total,
            page=page,
            page_size=page_size,
        )

    # ─── Writes & Read Receipts ───────────────────────────────────────────────

    async def send_text_message(
        self,
        booking_id: uuid.UUID,
        sender_id: uuid.UUID,
        content: str,
    ) -> MessageResponse:
        """Persist a text message and broadcast ``message.new`` over Redis Pub/Sub."""
        stripped = content.strip()
        if not stripped:
            raise EmptyMessageError()
        if len(stripped) > MAX_TEXT_MESSAGE_LENGTH:
            raise EmptyMessageError(
                detail=f"Message content cannot exceed {MAX_TEXT_MESSAGE_LENGTH} characters.",
                context={"length": len(stripped), "max_length": MAX_TEXT_MESSAGE_LENGTH},
            )

        _, booking, existing_conv = await self._authorize_participant_write(booking_id, sender_id)
        conversation = (
            existing_conv
            if existing_conv is not None
            else await self._get_or_create_conversation(booking.id)
        )

        now = datetime.now(UTC)
        message = Message(
            conversation_id=conversation.id,
            sender_id=sender_id,
            message_type="text",
            content=stripped,
            created_at=now,
            updated_at=now,
        )
        self._db.add(message)
        conversation.last_message_at = now

        await self._db.commit()
        await self._db.refresh(message)

        dto = await self._to_message_response(message, booking_id=booking.id)
        await self._publish_event(
            booking.id,
            WsMessageNewEvent(booking_id=booking.id, message=dto),
        )
        await self._notify_message_received(
            booking=booking,
            sender_id=sender_id,
            message_id=message.id,
            preview=stripped,
        )
        logger.info(
            "message_sent",
            booking_id=str(booking.id),
            conversation_id=str(conversation.id),
            message_id=str(message.id),
            sender_id=str(sender_id),
            message_type="text",
        )
        return dto

    async def send_image_message(
        self,
        booking_id: uuid.UUID,
        sender_id: uuid.UUID,
        file: AsyncReadableFile,
        *,
        caption: str | None = None,
    ) -> MessageResponse:
        """Validate, upload to private storage, persist image message, and broadcast."""
        if self._storage is None:
            raise StorageError(detail="Object storage backend is not configured.")

        _, booking, existing_conv = await self._authorize_participant_write(booking_id, sender_id)

        normalized_caption = caption.strip() if caption is not None else None
        if normalized_caption == "":
            normalized_caption = None
        if normalized_caption is not None and len(normalized_caption) > MAX_IMAGE_CAPTION_LENGTH:
            raise EmptyMessageError(
                detail=f"Image caption cannot exceed {MAX_IMAGE_CAPTION_LENGTH} characters.",
                context={
                    "length": len(normalized_caption),
                    "max_length": MAX_IMAGE_CAPTION_LENGTH,
                },
            )

        validated = await validate_image_upload(file, max_bytes=MAX_CHAT_IMAGE_BYTES)
        raw_key = f"chat-media/{booking.id}/{uuid.uuid4().hex}.{validated.extension}"
        stored_key = await self._storage.upload(raw_key, validated.data, validated.content_type)

        try:
            conversation = (
                existing_conv
                if existing_conv is not None
                else await self._get_or_create_conversation(booking.id)
            )
            now = datetime.now(UTC)
            message = Message(
                conversation_id=conversation.id,
                sender_id=sender_id,
                message_type="image",
                content=normalized_caption,
                media_key=stored_key,
                created_at=now,
                updated_at=now,
            )
            self._db.add(message)
            conversation.last_message_at = now
            await self._db.commit()
            await self._db.refresh(message)
        except Exception:
            await self._db.rollback()
            try:
                await self._storage.delete(stored_key)
            except StorageError as cleanup_exc:
                logger.warning(
                    "chat_image_cleanup_failed",
                    media_key=stored_key,
                    error=str(cleanup_exc),
                )
            raise

        dto = await self._to_message_response(message, booking_id=booking.id)
        await self._publish_event(
            booking.id,
            WsMessageNewEvent(booking_id=booking.id, message=dto),
        )
        await self._notify_message_received(
            booking=booking,
            sender_id=sender_id,
            message_id=message.id,
            preview=normalized_caption or "Sent an image",
        )
        logger.info(
            "image_message_sent",
            booking_id=str(booking.id),
            conversation_id=str(conversation.id),
            message_id=str(message.id),
            sender_id=str(sender_id),
            media_key=stored_key,
        )
        return dto

    async def mark_as_read(
        self,
        booking_id: uuid.UUID,
        reader_id: uuid.UUID,
    ) -> MarkReadResponse:
        """Mark all unread counterparty messages in ``booking_id`` as read and broadcast."""
        actor = await self._get_active_user(reader_id)
        if actor.role == "admin":
            raise ForbiddenError(
                detail="Administrators cannot mutate conversation read receipts.",
                context={"booking_id": str(booking_id), "user_id": str(reader_id)},
            )

        booking = await self._get_booking(booking_id)
        if reader_id not in {booking.customer_id, booking.helper_id}:
            raise ForbiddenError(
                detail="Only booking participants may mark messages as read.",
                context={"booking_id": str(booking_id), "user_id": str(reader_id)},
            )

        if booking.status in UNAVAILABLE_BOOKING_STATUSES:
            raise ConversationUnavailableError(
                context={"booking_id": str(booking_id), "status": booking.status}
            )

        conversation = await self._get_conversation_by_booking(booking_id)
        now = datetime.now(UTC)
        if conversation is None:
            return MarkReadResponse(booking_id=booking_id, marked_count=0, read_at=now)

        upd_res = await self._db.execute(
            update(Message)
            .where(
                Message.conversation_id == conversation.id,
                Message.sender_id != reader_id,
                Message.read_at.is_(None),
            )
            .values(read_at=now)
            .returning(Message.id)
        )
        updated_ids = list(upd_res.scalars().all())
        marked_count = len(updated_ids)
        await self._db.commit()

        if marked_count > 0:
            await self._publish_event(
                booking.id,
                WsMessageReadEvent(
                    booking_id=booking.id,
                    reader_id=reader_id,
                    marked_count=marked_count,
                    read_at=now,
                ),
            )
        logger.info(
            "messages_marked_read",
            booking_id=str(booking.id),
            reader_id=str(reader_id),
            marked_count=marked_count,
        )
        return MarkReadResponse(booking_id=booking.id, marked_count=marked_count, read_at=now)
