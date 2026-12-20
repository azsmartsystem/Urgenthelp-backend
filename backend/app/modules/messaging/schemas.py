"""Pydantic v2 schemas for real-time messaging REST endpoints and WebSocket frames."""

import uuid
from datetime import datetime
from typing import Annotated, Literal

from app.modules.bookings.schemas import BookingStatus
from app.schemas.base import AppBaseModel
from pydantic import ConfigDict, Field, Strict, field_validator

MessageType = Literal["text", "image"]
ParticipantRole = Literal["customer", "helper"]

MAX_TEXT_MESSAGE_LENGTH = 2000
MAX_IMAGE_CAPTION_LENGTH = 1000


class WsTicketResponse(AppBaseModel):
    """Short-lived single-use WebSocket authentication ticket."""

    ticket: str
    expires_in: int = 30


class CounterpartySummary(AppBaseModel):
    """Privacy-safe counterparty summary (phone masked, calling disabled)."""

    id: Annotated[uuid.UUID, Strict(False)]
    full_name: str
    profile_photo_url: str | None = None
    role: ParticipantRole
    masked_phone: str
    call_enabled: bool = False
    is_online: bool = False


class MessageResponse(AppBaseModel):
    """Persisted message representation returned by REST and WS `message.new`."""

    id: Annotated[uuid.UUID, Strict(False)]
    conversation_id: Annotated[uuid.UUID, Strict(False)]
    booking_id: Annotated[uuid.UUID, Strict(False)]
    sender_id: Annotated[uuid.UUID, Strict(False)]
    message_type: MessageType
    content: str | None = None
    media_key: str | None = None
    media_url: str | None = None
    read_at: Annotated[datetime | None, Strict(False)] = None
    created_at: Annotated[datetime, Strict(False)]


class ConversationSummaryResponse(AppBaseModel):
    """Inbox item for a booking conversation."""

    id: Annotated[uuid.UUID, Strict(False)]
    booking_id: Annotated[uuid.UUID, Strict(False)]
    booking_status: BookingStatus
    category_name: str | None = None
    counterparty: CounterpartySummary
    last_message: MessageResponse | None = None
    unread_count: int = 0
    is_writable: bool
    is_archived: bool = False
    read_only_after: Annotated[datetime | None, Strict(False)] = None
    call_enabled: bool = False
    last_message_at: Annotated[datetime | None, Strict(False)] = None
    created_at: Annotated[datetime, Strict(False)]
    updated_at: Annotated[datetime, Strict(False)]


class PaginatedConversationsResponse(AppBaseModel):
    """Paginated list of conversations for the caller's inbox."""

    items: list[ConversationSummaryResponse]
    total: int
    page: int
    page_size: int


class ConversationHistoryResponse(AppBaseModel):
    """Paginated message history and metadata for a booking conversation."""

    conversation_id: Annotated[uuid.UUID | None, Strict(False)] = None
    booking_id: Annotated[uuid.UUID, Strict(False)]
    booking_status: BookingStatus
    is_writable: bool
    read_only_after: Annotated[datetime | None, Strict(False)] = None
    call_enabled: bool = False
    counterparty: CounterpartySummary | None = None
    participants: list[CounterpartySummary] = Field(default_factory=list)
    items: list[MessageResponse]
    total: int
    page: int
    page_size: int


class SendMessageRequest(AppBaseModel):
    """REST payload to send a text message."""

    model_config = ConfigDict(
        from_attributes=True,
        strict=True,
        populate_by_name=True,
        extra="forbid",
    )

    content: str = Field(
        min_length=1,
        max_length=MAX_TEXT_MESSAGE_LENGTH,
        examples=["I am at the estate gate, please let security know."],
    )

    @field_validator("content")
    @classmethod
    def validate_non_empty_content(cls, v: str) -> str:
        stripped = v.strip()
        if not stripped:
            raise ValueError("Message content cannot be empty or whitespace-only.")
        return stripped


class MarkReadResponse(AppBaseModel):
    """Result of marking unread counterparty messages as read."""

    booking_id: Annotated[uuid.UUID, Strict(False)]
    marked_count: int
    read_at: Annotated[datetime, Strict(False)]


# ─── WebSocket Inbound Frames ─────────────────────────────────────────────────


class WsMessageSendFrame(AppBaseModel):
    """Inbound WS frame to persist and broadcast a text message."""

    model_config = ConfigDict(
        from_attributes=True,
        strict=True,
        populate_by_name=True,
        extra="forbid",
    )

    type: Literal["message.send"]
    content: str = Field(max_length=MAX_TEXT_MESSAGE_LENGTH)


class WsMessageReadFrame(AppBaseModel):
    """Inbound WS frame to mark counterparty messages as read."""

    model_config = ConfigDict(
        from_attributes=True,
        strict=True,
        populate_by_name=True,
        extra="forbid",
    )

    type: Literal["message.read"]


class WsTypingFrame(AppBaseModel):
    """Inbound WS frame indicating typing state."""

    model_config = ConfigDict(
        from_attributes=True,
        strict=True,
        populate_by_name=True,
        extra="forbid",
    )

    type: Literal["typing"]
    is_typing: bool = True


class WsPingFrame(AppBaseModel):
    """Inbound WS heartbeat frame refreshing Redis presence TTL."""

    model_config = ConfigDict(
        from_attributes=True,
        strict=True,
        populate_by_name=True,
        extra="forbid",
    )

    type: Literal["ping"]


WsInboundFrame = Annotated[
    WsMessageSendFrame | WsMessageReadFrame | WsTypingFrame | WsPingFrame,
    Field(discriminator="type"),
]


# ─── WebSocket Outbound Frames ────────────────────────────────────────────────


class WsMessageNewEvent(AppBaseModel):
    """Outbound WS event emitted when a text or image message is persisted."""

    type: Literal["message.new"] = "message.new"
    booking_id: Annotated[uuid.UUID, Strict(False)]
    message: MessageResponse


class WsMessageReadEvent(AppBaseModel):
    """Outbound WS event emitted when messages are marked read."""

    type: Literal["message.read"] = "message.read"
    booking_id: Annotated[uuid.UUID, Strict(False)]
    reader_id: Annotated[uuid.UUID, Strict(False)]
    marked_count: int
    read_at: Annotated[datetime, Strict(False)]


class WsPresenceUpdateEvent(AppBaseModel):
    """Outbound WS event emitted when a participant's online presence changes."""

    type: Literal["presence.update"] = "presence.update"
    booking_id: Annotated[uuid.UUID, Strict(False)]
    user_id: Annotated[uuid.UUID, Strict(False)]
    is_online: bool
    timestamp: Annotated[datetime, Strict(False)]


class WsTypingEvent(AppBaseModel):
    """Outbound WS event emitted when a participant sends a typing indicator."""

    type: Literal["typing"] = "typing"
    booking_id: Annotated[uuid.UUID, Strict(False)]
    user_id: Annotated[uuid.UUID, Strict(False)]
    is_typing: bool
    timestamp: Annotated[datetime, Strict(False)]


class WsPongEvent(AppBaseModel):
    """Outbound WS heartbeat response."""

    type: Literal["pong"] = "pong"
    timestamp: Annotated[datetime, Strict(False)]


class WsErrorEvent(AppBaseModel):
    """Outbound WS error frame emitted on malformed or disallowed operations."""

    type: Literal["error"] = "error"
    code: str
    detail: str


WsOutboundFrame = (
    WsMessageNewEvent
    | WsMessageReadEvent
    | WsPresenceUpdateEvent
    | WsTypingEvent
    | WsPongEvent
    | WsErrorEvent
)
