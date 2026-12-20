"""Pydantic DTOs for notification preferences, push tokens, in-app inbox, and SSE."""

import uuid
from datetime import datetime
from typing import Literal

from app.schemas.base import AppBaseModel
from pydantic import ConfigDict, Field, field_validator

DeliveryStatus = Literal["sent", "queued", "suppressed", "failed"]
PushPlatform = Literal["web", "android", "ios"]


class PreferenceItem(AppBaseModel):
    """Single (channel, event_type, enabled) notification preference entry."""

    channel: str
    event_type: str
    enabled: bool


class PreferencesResponse(AppBaseModel):
    """Materialized preference list covering VALID_CHANNELS x EVENT_REGISTRY."""

    preferences: list[PreferenceItem]


class UpdatePreferencesRequest(AppBaseModel):
    """Batch MERGE update request for user notification preferences."""

    preferences: list[PreferenceItem] = Field(max_length=100)


class NotificationContent(AppBaseModel):
    """Immutable typed content payload passed to NotificationService.send_notification."""

    model_config = ConfigDict(
        from_attributes=True,
        strict=True,
        populate_by_name=True,
        frozen=True,
    )

    body: str = Field(min_length=1)
    subject: str | None = None
    title: str | None = None
    html_body: str | None = None
    data: dict[str, str] | None = None

    @field_validator("body")
    @classmethod
    def reject_blank_body(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("Notification body must not be blank.")
        return v


class DeliveryResult(AppBaseModel):
    """Result of a pre-dispatch notification attempt."""

    status: DeliveryStatus
    reason: str | None = None


class RegisterPushTokenRequest(AppBaseModel):
    """Register or refresh an FCM device token for web/android/ios."""

    token: str = Field(
        min_length=10,
        max_length=512,
        examples=["fcm_web_token_example_9f8e7d6c5b4a3210"],
    )
    platform: PushPlatform = "web"

    @field_validator("token")
    @classmethod
    def strip_and_validate_token(cls, v: str) -> str:
        cleaned = v.strip()
        if len(cleaned) < 10:
            raise ValueError("Push token must be at least 10 non-whitespace characters.")
        return cleaned


class UnregisterPushTokenRequest(AppBaseModel):
    """Deactivate an FCM device token (e.g. on logout)."""

    token: str = Field(min_length=10, max_length=512)

    @field_validator("token")
    @classmethod
    def strip_token(cls, v: str) -> str:
        cleaned = v.strip()
        if len(cleaned) < 10:
            raise ValueError("Push token must be at least 10 non-whitespace characters.")
        return cleaned


class PushTokenResponse(AppBaseModel):
    """Registered multi-device push token record."""

    id: uuid.UUID
    user_id: uuid.UUID
    platform: PushPlatform
    is_active: bool
    last_seen_at: datetime
    created_at: datetime


class UnregisterPushTokenResponse(AppBaseModel):
    """Confirmation returned when deactivating a push token."""

    removed: bool


class NotificationItemResponse(AppBaseModel):
    """Persisted in-app notification returned in REST list and SSE events."""

    id: uuid.UUID
    user_id: uuid.UUID
    event_type: str
    title: str
    body: str
    data: dict[str, str] | None = None
    read_at: datetime | None = None
    created_at: datetime


class PaginatedNotificationsResponse(AppBaseModel):
    """Paginated user notifications inbox with unread badge count."""

    items: list[NotificationItemResponse]
    total: int
    unread_count: int
    page: int
    page_size: int


class MarkAllReadResponse(AppBaseModel):
    """Count of notifications marked read in bulk."""

    marked_count: int


class NotificationStreamTicketResponse(AppBaseModel):
    """Single-use short-lived ticket for authenticating SSE EventSource streams."""

    ticket: str
    expires_in_seconds: int
