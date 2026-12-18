"""Notification service — preferences, push tokens, in-app store, SSE, and dispatch."""

import uuid
from datetime import UTC, datetime
from typing import Annotated, Protocol

import redis.asyncio as aioredis
import structlog
from app.core.config import Settings, get_settings
from app.core.exceptions import (
    EmailDispatchError,
    InactiveUserError,
    NotificationNotFoundError,
    TransactionalOptOutError,
    UrgentHelpError,
    UserNotFoundError,
)
from app.core.validators import CanonicalPhone
from app.db.redis import get_redis
from app.db.session import get_db
from app.modules.notifications.dispatcher import (
    DispatchPayload,
    InlineDispatcher,
    NotificationDispatcher,
    deactivate_push_token_standalone,
)
from app.modules.notifications.dispatcher import (
    mask_email as _mask_email,
)
from app.modules.notifications.email import EmailProvider, get_email_provider
from app.modules.notifications.model import Notification, NotificationPreference, PushToken
from app.modules.notifications.push import PushProvider, get_push_provider
from app.modules.notifications.registry import (
    DEFAULT_PREFERENCES,
    EVENT_REGISTRY,
    NON_OPT_OUT_CLASSES,
    VALID_CHANNELS,
    get_event_class,
    validate_channel,
)
from app.modules.notifications.schemas import (
    DeliveryResult,
    MarkAllReadResponse,
    NotificationContent,
    NotificationItemResponse,
    NotificationStreamTicketResponse,
    PaginatedNotificationsResponse,
    PreferenceItem,
    PreferencesResponse,
    PushTokenResponse,
    RegisterPushTokenRequest,
    UnregisterPushTokenRequest,
    UnregisterPushTokenResponse,
    UpdatePreferencesRequest,
)
from app.modules.notifications.sms import SMSProvider, get_sms_provider
from app.modules.notifications.stream import (
    consume_stream_ticket,
    issue_stream_ticket,
    publish_notification_event,
)
from app.modules.users.model import User
from fastapi import BackgroundTasks, Depends
from sqlalchemy import CursorResult, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

logger = structlog.get_logger(__name__)


class PreferenceSink(Protocol):
    """Observation/external-signal hook for notification preference suppression."""

    async def mark_channel_suppressed(
        self,
        user_id: uuid.UUID,
        channel: str,
        reason: str,
    ) -> None:
        """Record an external suppression signal (e.g. ESP bounce or SMS DND webhook)."""
        ...


class NoOpPreferenceSink:
    """M1 no-op PreferenceSink stub logging external suppression signals."""

    async def mark_channel_suppressed(
        self,
        user_id: uuid.UUID,
        channel: str,
        reason: str,
    ) -> None:
        logger.info(
            "preference_sink_noop",
            user_id=str(user_id),
            channel=channel,
            reason=reason,
        )


def get_background_tasks(background_tasks: BackgroundTasks) -> BackgroundTasks:
    """Expose FastAPI BackgroundTasks as a sub-dependency so optional callers keep None."""
    return background_tasks


class NotificationService:
    """Encapsulates notification preferences, tokens, in-app store, SSE, and dispatch."""

    def __init__(
        self,
        sms_provider: SMSProvider | None = None,
        email_provider: EmailProvider | None = None,
        settings: Settings | None = None,
        push_provider: PushProvider | None = None,
        db: AsyncSession | None = None,
        dispatcher: NotificationDispatcher | None = None,
        preference_sink: PreferenceSink | None = None,
        redis_client: aioredis.Redis | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._sms_provider = sms_provider or get_sms_provider(self._settings)
        self._email_provider = email_provider or get_email_provider(self._settings)
        self._push_provider = push_provider or get_push_provider(self._settings)
        self._db = db
        self._redis = redis_client
        self._dispatcher: NotificationDispatcher = dispatcher or InlineDispatcher(
            sms_provider=self._sms_provider,
            email_provider=self._email_provider,
            push_provider=self._push_provider,
        )
        self._preference_sink: PreferenceSink = preference_sink or NoOpPreferenceSink()

    def _require_db(self) -> AsyncSession:
        if self._db is None:
            raise UrgentHelpError(
                code="NOTIFICATION_DB_REQUIRED",
                detail="Database session is required for notification operations.",
            )
        return self._db

    def _require_redis(self) -> aioredis.Redis:
        if self._redis is None:
            raise UrgentHelpError(
                code="NOTIFICATION_REDIS_REQUIRED",
                detail="Redis client is required for notification streaming operations.",
            )
        return self._redis

    async def _get_active_user(self, db: AsyncSession, user_id: uuid.UUID) -> User:
        user = await db.get(User, user_id)
        if user is None:
            raise UserNotFoundError(context={"user_id": str(user_id)})
        if not user.is_active:
            raise InactiveUserError(context={"user_id": str(user_id)})
        return user

    # ─── Push Token Management (Multi-Device) ─────────────────────────────────

    async def register_push_token(
        self,
        user_id: uuid.UUID,
        payload: RegisterPushTokenRequest,
    ) -> PushTokenResponse:
        """Upsert an FCM device token for web/android/ios, reassigning ownership if reused."""
        db = self._require_db()
        await self._get_active_user(db, user_id)

        now = datetime.now(UTC)
        insert_stmt = pg_insert(PushToken).values(
            id=uuid.uuid4(),
            user_id=user_id,
            token=payload.token,
            platform=payload.platform,
            is_active=True,
            last_seen_at=now,
        )
        upsert_stmt = insert_stmt.on_conflict_do_update(
            index_elements=["token"],
            set_={
                "user_id": user_id,
                "platform": payload.platform,
                "is_active": True,
                "last_seen_at": now,
                "updated_at": func.now(),
            },
        ).returning(PushToken)
        try:
            result = await db.execute(upsert_stmt)
            token_row = result.scalar_one()
            await db.commit()
        except Exception:
            await db.rollback()
            raise

        logger.info(
            "push_token_registered",
            user_id=str(user_id),
            platform=payload.platform,
            token_id=str(token_row.id),
        )
        return PushTokenResponse.model_validate(token_row)

    async def unregister_push_token(
        self,
        user_id: uuid.UUID,
        payload: UnregisterPushTokenRequest,
    ) -> UnregisterPushTokenResponse:
        """Deactivate a push token belonging to the authenticated user (e.g. on logout)."""
        db = self._require_db()
        await self._get_active_user(db, user_id)

        stmt = (
            update(PushToken)
            .where(
                PushToken.user_id == user_id,
                PushToken.token == payload.token,
                PushToken.is_active.is_(True),
            )
            .values(is_active=False, updated_at=func.now())
        )
        try:
            result = await db.execute(stmt)
            await db.commit()
        except Exception:
            await db.rollback()
            raise

        rowcount = result.rowcount if isinstance(result, CursorResult) else 0
        removed = bool(rowcount and rowcount > 0)
        logger.info("push_token_unregistered", user_id=str(user_id), removed=removed)
        return UnregisterPushTokenResponse(removed=removed)

    async def list_push_tokens(self, user_id: uuid.UUID) -> list[PushTokenResponse]:
        """List active push tokens registered for the authenticated user."""
        db = self._require_db()
        await self._get_active_user(db, user_id)

        stmt = (
            select(PushToken)
            .where(PushToken.user_id == user_id, PushToken.is_active.is_(True))
            .order_by(PushToken.last_seen_at.desc())
        )
        result = await db.execute(stmt)
        rows = result.scalars().all()
        return [PushTokenResponse.model_validate(row) for row in rows]

    # ─── In-App Notification Store ────────────────────────────────────────────

    async def list_notifications(
        self,
        user_id: uuid.UUID,
        *,
        unread_only: bool = False,
        page: int = 1,
        page_size: int = 20,
    ) -> PaginatedNotificationsResponse:
        """Return paginated in-app notifications plus total unread badge count."""
        db = self._require_db()
        await self._get_active_user(db, user_id)

        unread_stmt = select(func.count(Notification.id)).where(
            Notification.user_id == user_id,
            Notification.read_at.is_(None),
        )
        unread_count = int((await db.execute(unread_stmt)).scalar_one() or 0)

        base_filter = [Notification.user_id == user_id]
        if unread_only:
            base_filter.append(Notification.read_at.is_(None))

        total_stmt = select(func.count(Notification.id)).where(*base_filter)
        total = int((await db.execute(total_stmt)).scalar_one() or 0)

        items_stmt = (
            select(Notification)
            .where(*base_filter)
            .order_by(Notification.created_at.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        rows = (await db.execute(items_stmt)).scalars().all()

        return PaginatedNotificationsResponse(
            items=[NotificationItemResponse.model_validate(row) for row in rows],
            total=total,
            unread_count=unread_count,
            page=page,
            page_size=page_size,
        )

    async def mark_notification_read(
        self,
        user_id: uuid.UUID,
        notification_id: uuid.UUID,
    ) -> NotificationItemResponse:
        """Mark a single notification as read (idempotent)."""
        db = self._require_db()
        await self._get_active_user(db, user_id)

        stmt = select(Notification).where(
            Notification.id == notification_id,
            Notification.user_id == user_id,
        )
        row = (await db.execute(stmt)).scalar_one_or_none()
        if row is None:
            raise NotificationNotFoundError(context={"notification_id": str(notification_id)})

        if row.read_at is None:
            row.read_at = datetime.now(UTC)
            try:
                await db.commit()
                await db.refresh(row)
            except Exception:
                await db.rollback()
                raise

        return NotificationItemResponse.model_validate(row)

    async def mark_all_read(self, user_id: uuid.UUID) -> MarkAllReadResponse:
        """Mark every unread notification for the authenticated user as read."""
        db = self._require_db()
        await self._get_active_user(db, user_id)

        now = datetime.now(UTC)
        stmt = (
            update(Notification)
            .where(Notification.user_id == user_id, Notification.read_at.is_(None))
            .values(read_at=now, updated_at=func.now())
        )
        try:
            result = await db.execute(stmt)
            await db.commit()
        except Exception:
            await db.rollback()
            raise

        rowcount = result.rowcount if isinstance(result, CursorResult) else 0
        marked_count = int(rowcount) if rowcount and rowcount > 0 else 0
        logger.info("notifications_marked_all_read", user_id=str(user_id), count=marked_count)
        return MarkAllReadResponse(marked_count=marked_count)

    # ─── SSE Stream Authentication ────────────────────────────────────────────

    async def issue_stream_ticket(self, user_id: uuid.UUID) -> NotificationStreamTicketResponse:
        """Issue a single-use 30s Redis ticket for EventSource SSE authentication."""
        db = self._require_db()
        redis_client = self._require_redis()
        await self._get_active_user(db, user_id)
        ticket, ttl = await issue_stream_ticket(redis_client, user_id)
        return NotificationStreamTicketResponse(ticket=ticket, expires_in_seconds=ttl)

    async def consume_stream_ticket(self, ticket: str) -> uuid.UUID:
        """Consume a single-use SSE stream ticket and return the authenticated user UUID."""
        redis_client = self._require_redis()
        return await consume_stream_ticket(redis_client, ticket)

    # ─── Unified In-App + SSE + Multi-Device Push Delivery ───────────────────

    async def _list_active_push_tokens(self, user_id: uuid.UUID) -> list[str]:
        """Return active FCM tokens for ``user_id`` inside a DB savepoint."""
        if self._db is None:
            return []
        try:
            async with self._db.begin_nested():
                stmt = (
                    select(PushToken.token)
                    .where(PushToken.user_id == user_id, PushToken.is_active.is_(True))
                    .order_by(PushToken.last_seen_at.desc())
                )
                result = await self._db.execute(stmt)
                raw_tokens = result.scalars().all()
                tokens = [t for t in raw_tokens if isinstance(t, str) and bool(t)]
                if tokens:
                    return tokens
                user = await self._db.get(User, user_id)
        except Exception as exc:
            logger.warning(
                "push_tokens_lookup_failed",
                user_id=str(user_id),
                error=str(exc),
            )
            return []

        if user is None:
            return []
        legacy_token: object = getattr(user, "fcm_token", None)
        if isinstance(legacy_token, str) and legacy_token:
            return [legacy_token]
        return []

    async def notify_user(
        self,
        *,
        user_id: uuid.UUID,
        event_type: str,
        title: str,
        body: str,
        data: dict[str, str] | None = None,
        send_push: bool = True,
        commit: bool = False,
    ) -> NotificationItemResponse | None:
        """Persist an in-app notification, publish to SSE, and fan out push to all active devices.

        Never raises provider or Redis errors so domain transactions (bookings, payments,
        messaging, reviews) remain resilient.
        """
        event_class = get_event_class(event_type)
        persisted_item: NotificationItemResponse | None = None

        if self._db is not None:
            try:
                now = datetime.now(UTC)
                async with self._db.begin_nested():
                    row = Notification(
                        id=uuid.uuid4(),
                        user_id=user_id,
                        event_type=event_type,
                        title=title[:200],
                        body=body,
                        data=data,
                        created_at=now,
                        updated_at=now,
                    )
                    self._db.add(row)
                    await self._db.flush()
                    persisted_item = NotificationItemResponse.model_validate(row)
                if commit:
                    await self._db.commit()
            except Exception as exc:
                logger.warning(
                    "notification_persist_failed",
                    user_id=str(user_id),
                    event_type=event_type,
                    error=str(exc),
                )

        if persisted_item is not None:
            await publish_notification_event(self._redis, persisted_item)

        if not send_push:
            return persisted_item

        allowed, pref_reason = await self._check_preference_with_reason(
            user_id=user_id,
            channel="push",
            event_type=event_type,
        )
        if not allowed:
            logger.info(
                "notification_push_suppressed",
                user_id=str(user_id),
                event_type=event_type,
                reason=pref_reason,
            )
            return persisted_item

        tokens = await self._list_active_push_tokens(user_id)
        if not tokens:
            logger.info(
                "notification_push_suppressed",
                user_id=str(user_id),
                event_type=event_type,
                reason="no_device_token",
            )
            return persisted_item

        content = NotificationContent(title=title, body=body, data=data)
        for token in tokens:
            payload = DispatchPayload(
                user_id=user_id,
                channel="push",
                event_type=event_type,
                event_class=event_class,
                recipient=token,
                content=content,
            )
            try:
                await self._dispatcher.dispatch(payload)
            except Exception as exc:
                logger.warning(
                    "notification_push_fanout_failed",
                    user_id=str(user_id),
                    event_type=event_type,
                    error=str(exc),
                )

        return persisted_item

    # ─── Preference Management ────────────────────────────────────────────────

    async def get_preferences(self, user_id: uuid.UUID) -> PreferencesResponse:
        """Return materialized VALID_CHANNELS x EVENT_REGISTRY preferences without DB writes."""
        db = self._require_db()
        await self._get_active_user(db, user_id)

        stmt = (
            select(NotificationPreference)
            .where(NotificationPreference.user_id == user_id)
            .execution_options(populate_existing=True)
        )
        result = await db.execute(stmt)
        rows = result.scalars().all()
        overrides: dict[tuple[str, str], bool] = {
            (row.channel, row.event_type): row.enabled for row in rows
        }

        items = [
            PreferenceItem(
                channel=channel,
                event_type=event_type,
                enabled=(
                    True
                    if event_class in NON_OPT_OUT_CLASSES
                    else overrides.get(
                        (channel, event_type),
                        DEFAULT_PREFERENCES[(channel, event_type)],
                    )
                ),
            )
            for channel in VALID_CHANNELS
            for event_type, event_class in EVENT_REGISTRY.items()
        ]
        return PreferencesResponse(preferences=items)

    async def upsert_preferences(
        self,
        user_id: uuid.UUID,
        payload: UpdatePreferencesRequest,
    ) -> PreferencesResponse:
        """MERGE preference updates in one transaction and return materialized preferences."""
        db = self._require_db()
        await self._get_active_user(db, user_id)

        deduped: dict[tuple[str, str], bool] = {}
        for item in payload.preferences:
            validate_channel(item.channel)
            event_class = get_event_class(item.event_type)
            if event_class in NON_OPT_OUT_CLASSES:
                if not item.enabled:
                    raise TransactionalOptOutError(
                        context={"channel": item.channel, "event_type": item.event_type}
                    )
                continue
            deduped[(item.channel, item.event_type)] = item.enabled

        if deduped:
            rows_to_upsert = [
                {
                    "id": uuid.uuid4(),
                    "user_id": user_id,
                    "channel": channel,
                    "event_type": event_type,
                    "enabled": enabled,
                }
                for (channel, event_type), enabled in deduped.items()
            ]
            insert_stmt = pg_insert(NotificationPreference).values(rows_to_upsert)
            upsert_stmt = insert_stmt.on_conflict_do_update(
                constraint="uq_notification_pref",
                set_={
                    "enabled": insert_stmt.excluded.enabled,
                    "updated_at": func.now(),
                },
            )
            try:
                await db.execute(upsert_stmt)
                await db.commit()
            except Exception:
                await db.rollback()
                raise

        return await self.get_preferences(user_id)

    # ─── Pre-Dispatch Gating & Unified Dispatch ──────────────────────────────

    async def _check_preference_with_reason(
        self,
        user_id: uuid.UUID,
        channel: str,
        event_type: str,
    ) -> tuple[bool, str | None]:
        """Check whether (user_id, channel, event_type) is enabled inside a DB savepoint."""
        validate_channel(channel)
        event_class = get_event_class(event_type)
        fail_open = event_class in NON_OPT_OUT_CLASSES

        if self._db is None:
            logger.warning(
                "preference_lookup_no_db",
                user_id=str(user_id),
                channel=channel,
                event_type=event_type,
                fail_open=fail_open,
            )
            return fail_open, (None if fail_open else "no_db_session")

        try:
            async with self._db.begin_nested():
                stmt = select(NotificationPreference.enabled).where(
                    NotificationPreference.user_id == user_id,
                    NotificationPreference.channel == channel,
                    NotificationPreference.event_type == event_type,
                )
                result = await self._db.execute(stmt)
                stored = result.scalar_one_or_none()
        except Exception as exc:
            logger.warning(
                "preference_lookup_failed",
                user_id=str(user_id),
                channel=channel,
                event_type=event_type,
                event_class=event_class.value,
                fail_open=fail_open,
                error=str(exc),
            )
            return fail_open, (None if fail_open else "preference_lookup_failed")

        if fail_open:
            return True, None
        enabled = bool(stored) if stored is not None else DEFAULT_PREFERENCES[(channel, event_type)]
        return enabled, (None if enabled else "preference_disabled")

    async def _check_preference(
        self,
        user_id: uuid.UUID,
        channel: str,
        event_type: str,
    ) -> bool:
        """Check whether (user_id, channel, event_type) is enabled inside a DB savepoint."""
        allowed, _ = await self._check_preference_with_reason(
            user_id=user_id,
            channel=channel,
            event_type=event_type,
        )
        return allowed

    async def _resolve_contact_with_reason(
        self,
        user_id: uuid.UUID,
        channel: str,
        *,
        bypass_readiness: bool = False,
    ) -> tuple[str | None, str | None]:
        validate_channel(channel)
        if self._db is None:
            return None, "no_db_session"

        try:
            async with self._db.begin_nested():
                user = await self._db.get(User, user_id)
        except Exception as exc:
            logger.warning(
                "user_lookup_failed",
                user_id=str(user_id),
                channel=channel,
                error=str(exc),
            )
            return None, "db_lookup_failed"

        if user is None:
            return None, "user_not_found"
        if not bypass_readiness and not user.is_active:
            return None, "user_inactive"

        if channel == "email":
            if not user.email:
                return None, "missing_email"
            if not bypass_readiness and user.email_verified_at is None:
                return None, "email_unverified"
            return user.email, None

        if channel == "sms":
            if not user.phone:
                return None, "missing_phone"
            if not bypass_readiness and user.phone_verified_at is None:
                return None, "phone_unverified"
            return user.phone, None

        try:
            async with self._db.begin_nested():
                token_stmt = (
                    select(PushToken.token)
                    .where(PushToken.user_id == user_id, PushToken.is_active.is_(True))
                    .order_by(PushToken.last_seen_at.desc())
                    .limit(1)
                )
                stored_token: object = (await self._db.execute(token_stmt)).scalar_one_or_none()
                if isinstance(stored_token, str) and stored_token:
                    return stored_token, None
        except Exception as exc:
            logger.warning(
                "push_token_lookup_failed",
                user_id=str(user_id),
                error=str(exc),
            )

        raw_token: object = getattr(user, "fcm_token", None)
        if not isinstance(raw_token, str) or not raw_token:
            return None, "no_device_token"
        return raw_token, None

    async def resolve_contact(
        self,
        user_id: uuid.UUID,
        channel: str,
        *,
        bypass_readiness: bool = False,
    ) -> str | None:
        """Resolve a deliverable recipient identifier for (user_id, channel), or None if unready."""
        recipient, _ = await self._resolve_contact_with_reason(
            user_id=user_id,
            channel=channel,
            bypass_readiness=bypass_readiness,
        )
        return recipient

    async def send_notification(
        self,
        user_id: uuid.UUID,
        channel: str,
        event_type: str,
        content: NotificationContent,
    ) -> DeliveryResult:
        """Evaluate preferences and contact readiness, then dispatch a DB-free payload."""
        validate_channel(channel)
        event_class = get_event_class(event_type)

        allowed, pref_reason = await self._check_preference_with_reason(
            user_id=user_id,
            channel=channel,
            event_type=event_type,
        )
        if not allowed:
            logger.info(
                "notification_suppressed",
                status="suppressed",
                user_id=str(user_id),
                channel=channel,
                event_type=event_type,
                reason=pref_reason,
            )
            return DeliveryResult(status="suppressed", reason=pref_reason)

        bypass_readiness = event_class in NON_OPT_OUT_CLASSES
        recipient, reason = await self._resolve_contact_with_reason(
            user_id=user_id,
            channel=channel,
            bypass_readiness=bypass_readiness,
        )
        if recipient is None:
            logger.info(
                "notification_suppressed",
                status="suppressed",
                user_id=str(user_id),
                channel=channel,
                event_type=event_type,
                reason=reason,
            )
            return DeliveryResult(status="suppressed", reason=reason)

        payload = DispatchPayload(
            user_id=user_id,
            channel=channel,
            event_type=event_type,
            event_class=event_class,
            recipient=recipient,
            content=content,
        )
        return await self._dispatcher.dispatch(payload)

    # ─── Legacy Ungated Transactional Methods ─────────────────────────────────

    async def send_otp_sms(
        self,
        to: CanonicalPhone,
        otp: str,
        expire_minutes: int,
    ) -> None:
        """Format and dispatch OTP SMS to the recipient."""
        message = f"Your UrgentHelp verification code is {otp}. Valid for {expire_minutes} minutes."
        await self._sms_provider.send_sms(to=to, message=message)
        logger.info("otp_sms_sent", phone=f"...{to[-4:]}")

    async def send_verification_email(
        self,
        to: str,
        otp: str,
        expire_hours: int,
    ) -> None:
        """Format and dispatch email verification code to the recipient."""
        subject = "Verify your UrgentHelp email address"
        body = f"Your UrgentHelp verification code is {otp}. Valid for {expire_hours} hours."
        logged_email = _mask_email(to) if self._settings.is_production else to
        try:
            await self._email_provider.send_email(
                to=to,
                subject=subject,
                body=body,
            )
            logger.info("email_verification_sent", email=logged_email)
        except EmailDispatchError:
            raise
        except Exception as exc:
            logger.error("email_dispatch_failed", email=logged_email, error=str(exc))
            raise EmailDispatchError(
                detail="Failed to dispatch verification email. Please try again.",
                context={"email": logged_email, "error": str(exc)},
            ) from exc

    async def send_password_reset_email(
        self,
        to: str,
        token: str,
        expire_minutes: int,
    ) -> None:
        """Format and dispatch password reset link/token to the recipient."""
        subject = "Reset your UrgentHelp password"
        body = (
            f"Use the following token to reset your password: {token}. "
            f"This link/token is valid for {expire_minutes} minutes."
        )
        logged_email = _mask_email(to) if self._settings.is_production else to
        try:
            await self._email_provider.send_email(
                to=to,
                subject=subject,
                body=body,
            )
            logger.info("password_reset_email_sent", email=logged_email)
        except EmailDispatchError:
            raise
        except Exception as exc:
            logger.error("password_reset_email_failed", email=logged_email, error=str(exc))
            raise EmailDispatchError(
                detail="Failed to dispatch password reset email. Please try again.",
                context={"email": logged_email, "error": str(exc)},
            ) from exc

    async def send_password_reset_sms(
        self,
        to: CanonicalPhone,
        otp: str,
        expire_minutes: int,
    ) -> None:
        """Format and dispatch password reset SMS OTP to the recipient."""
        message = (
            f"Your UrgentHelp password reset code is {otp}. Valid for {expire_minutes} minutes."
        )
        await self._sms_provider.send_sms(to=to, message=message)
        logger.info("password_reset_sms_sent", phone=f"...{to[-4:]}")


def get_notification_service(
    db: Annotated[AsyncSession | None, Depends(get_db)] = None,
    settings: Annotated[Settings | None, Depends(get_settings)] = None,
    background_tasks: Annotated[BackgroundTasks | None, Depends(get_background_tasks)] = None,
    redis_client: Annotated[aioredis.Redis | None, Depends(get_redis)] = None,
) -> NotificationService:
    """FastAPI dependency factory wiring NotificationService with DB, Redis, and dispatcher."""
    resolved_settings = settings or get_settings()
    sms_provider = get_sms_provider(resolved_settings)
    email_provider = get_email_provider(resolved_settings)
    push_provider = get_push_provider(resolved_settings)
    dispatcher = InlineDispatcher(
        sms_provider=sms_provider,
        email_provider=email_provider,
        push_provider=push_provider,
        background_tasks=background_tasks,
        on_unregistered_token=deactivate_push_token_standalone,
    )
    return NotificationService(
        sms_provider=sms_provider,
        email_provider=email_provider,
        settings=resolved_settings,
        push_provider=push_provider,
        db=db,
        dispatcher=dispatcher,
        redis_client=redis_client,
    )
