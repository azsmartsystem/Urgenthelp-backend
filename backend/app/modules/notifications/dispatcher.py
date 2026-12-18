"""Pre-dispatch notification delivery protocols and InlineDispatcher."""

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol

import sentry_sdk
import structlog
from app.core.exceptions import (
    EmailDispatchError,
    ExternalServiceError,
    PushDispatchError,
    SMSDispatchError,
    UrgentHelpError,
)
from app.core.validators import CanonicalPhone
from app.db.session import AsyncSessionLocal
from app.modules.notifications.email import EmailProvider
from app.modules.notifications.model import PushToken
from app.modules.notifications.push import PushProvider, UnregisteredPushTokenError
from app.modules.notifications.registry import (
    NON_OPT_OUT_CLASSES,
    EventClass,
    validate_channel,
)
from app.modules.notifications.schemas import DeliveryResult, NotificationContent
from app.modules.notifications.sms import SMSProvider
from fastapi import BackgroundTasks
from sqlalchemy import func, update

logger = structlog.get_logger(__name__)

UnregisteredTokenCallback = Callable[[str], Awaitable[None]]


async def deactivate_push_token_standalone(token: str) -> None:
    """Deactivate an unregistered FCM token using a fresh short-lived DB session.

    Safe to call from FastAPI BackgroundTasks after the request session closes.
    """
    try:
        async with AsyncSessionLocal() as session:
            stmt = (
                update(PushToken)
                .where(PushToken.token == token, PushToken.is_active.is_(True))
                .values(is_active=False, updated_at=func.now())
            )
            await session.execute(stmt)
            await session.commit()
        logger.info("push_token_deactivated", token=mask_recipient("push", token))
    except Exception as exc:
        logger.warning(
            "push_token_deactivation_failed",
            token=mask_recipient("push", token),
            error=str(exc),
        )


def mask_email(email: str) -> str:
    """Mask email local part for PII-safe structured logging."""
    parts = email.split("@", 1)
    if len(parts) != 2:
        return "***"
    name, domain = parts
    masked_name = name[0] + "***" if len(name) > 1 else "***"
    return f"{masked_name}@{domain}"


def mask_recipient(channel: str, recipient: str) -> str:
    """Mask recipient identifier according to channel PII sensitivity."""
    if channel == "email":
        return mask_email(recipient)
    if channel == "sms":
        return f"...{recipient[-4:]}" if len(recipient) >= 4 else "***"
    if channel == "push":
        return f"...{recipient[-4:]}" if len(recipient) >= 8 else "***"
    return "***"


@dataclass(frozen=True, slots=True)
class DispatchPayload:
    """Immutable, DB-free notification payload handed off to a dispatcher."""

    user_id: uuid.UUID
    channel: str
    event_type: str
    event_class: EventClass
    recipient: str
    content: NotificationContent


class NotificationDispatcher(Protocol):
    """Port for dispatching resolved, DB-free notification payloads."""

    async def dispatch(self, payload: DispatchPayload) -> DeliveryResult:
        """Dispatch a notification payload and return its delivery status."""
        ...


class InlineDispatcher:
    """Dispatcher: inline await for critical events, BackgroundTasks for preferential."""

    def __init__(
        self,
        sms_provider: SMSProvider,
        email_provider: EmailProvider,
        push_provider: PushProvider,
        background_tasks: BackgroundTasks | None = None,
        on_unregistered_token: UnregisteredTokenCallback | None = None,
    ) -> None:
        self._sms_provider = sms_provider
        self._email_provider = email_provider
        self._push_provider = push_provider
        self._background_tasks = background_tasks
        self._on_unregistered_token = on_unregistered_token

    async def _handle_unregistered_token(self, token: str) -> None:
        if self._on_unregistered_token is None:
            return
        try:
            await self._on_unregistered_token(token)
        except Exception as exc:
            logger.warning(
                "unregistered_token_callback_failed",
                token=mask_recipient("push", token),
                error=str(exc),
            )

    async def dispatch(self, payload: DispatchPayload) -> DeliveryResult:
        """Dispatch payload inline or via FastAPI BackgroundTasks depending on event class."""
        validate_channel(payload.channel)
        if payload.event_class in NON_OPT_OUT_CLASSES:
            return await self._send_inline_strict(payload)

        if self._background_tasks is not None:
            self._background_tasks.add_task(self._run_isolated, payload)
            logger.info(
                "notification_queued",
                status="queued",
                user_id=str(payload.user_id),
                channel=payload.channel,
                event_type=payload.event_type,
                recipient=mask_recipient(payload.channel, payload.recipient),
            )
            return DeliveryResult(status="queued")

        succeeded = await self._run_isolated(payload)
        return DeliveryResult(status="sent" if succeeded else "failed")

    async def _send_inline_strict(self, payload: DispatchPayload) -> DeliveryResult:
        masked_recipient = mask_recipient(payload.channel, payload.recipient)
        try:
            await self._send_via_provider(payload)
        except UnregisteredPushTokenError as exc:
            await self._handle_unregistered_token(payload.recipient)
            logger.warning(
                "notification_inline_unregistered_token",
                status="failed",
                user_id=str(payload.user_id),
                channel=payload.channel,
                event_type=payload.event_type,
                recipient=masked_recipient,
                error=str(exc),
            )
            raise
        except UrgentHelpError as exc:
            logger.error(
                "notification_inline_failed",
                status="failed",
                user_id=str(payload.user_id),
                channel=payload.channel,
                event_type=payload.event_type,
                recipient=masked_recipient,
                error_type=type(exc).__name__,
                error=str(exc),
            )
            raise
        except Exception as exc:
            logger.error(
                "notification_inline_failed",
                status="failed",
                user_id=str(payload.user_id),
                channel=payload.channel,
                event_type=payload.event_type,
                recipient=masked_recipient,
                error_type=type(exc).__name__,
                error=str(exc),
            )
            raise self._wrap_provider_error(payload.channel, exc) from exc

        logger.info(
            "notification_dispatched",
            status="sent",
            user_id=str(payload.user_id),
            channel=payload.channel,
            event_type=payload.event_type,
            recipient=masked_recipient,
        )
        return DeliveryResult(status="sent")

    async def _run_isolated(self, payload: DispatchPayload) -> bool:
        """Execute preferential delivery inside a zero-throw boundary."""
        masked_recipient = mask_recipient(payload.channel, payload.recipient)
        try:
            await self._send_via_provider(payload)
        except UnregisteredPushTokenError as exc:
            await self._handle_unregistered_token(payload.recipient)
            logger.warning(
                "push_token_unregistered",
                status="failed",
                user_id=str(payload.user_id),
                channel=payload.channel,
                event_type=payload.event_type,
                recipient=masked_recipient,
                error=str(exc),
            )
            return False
        except Exception as exc:
            logger.error(
                "notification_dispatch_failed",
                status="failed",
                user_id=str(payload.user_id),
                channel=payload.channel,
                event_type=payload.event_type,
                recipient=masked_recipient,
                error_type=type(exc).__name__,
                error=str(exc),
            )
            if sentry_sdk.is_initialized():
                sentry_sdk.capture_exception(exc)
            return False

        logger.info(
            "notification_dispatched",
            status="sent",
            user_id=str(payload.user_id),
            channel=payload.channel,
            event_type=payload.event_type,
            recipient=masked_recipient,
        )
        return True

    async def _send_via_provider(self, payload: DispatchPayload) -> None:
        if payload.channel == "sms":
            await self._sms_provider.send_sms(
                to=CanonicalPhone(payload.recipient),
                message=payload.content.body,
            )
            return

        if payload.channel == "email":
            subject = payload.content.subject or payload.content.title or "UrgentHelp Notification"
            await self._email_provider.send_email(
                to=payload.recipient,
                subject=subject,
                body=payload.content.body,
                html_body=payload.content.html_body,
            )
            return

        title = payload.content.title or payload.content.subject or "UrgentHelp"
        await self._push_provider.send_push(
            token=payload.recipient,
            title=title,
            body=payload.content.body,
            data=payload.content.data,
        )

    @staticmethod
    def _wrap_provider_error(channel: str, exc: Exception) -> UrgentHelpError:
        context: dict[str, object] = {"channel": channel, "error": str(exc)}
        if channel == "sms":
            return SMSDispatchError(context=context)
        if channel == "email":
            return EmailDispatchError(context=context)
        if channel == "push":
            return PushDispatchError(context=context)
        return ExternalServiceError(context=context)
