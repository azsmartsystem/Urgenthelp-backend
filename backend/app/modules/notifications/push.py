"""Push notification gateway integrations — FCM Admin SDK and Mock provider."""

import asyncio
import hashlib
import threading
from dataclasses import dataclass
from functools import lru_cache
from typing import Protocol

import firebase_admin
import structlog
from app.core.config import Settings, get_settings
from app.core.exceptions import PushDispatchError
from firebase_admin import credentials as firebase_credentials
from firebase_admin import exceptions as firebase_exceptions
from firebase_admin import messaging as firebase_messaging

logger = structlog.get_logger(__name__)

_firebase_init_lock = threading.Lock()


def _mask_token(token: str) -> str:
    if len(token) >= 8:
        return f"...{token[-4:]}"
    return "***"


@dataclass
class UnregisteredPushTokenError(PushDispatchError):
    """Raised when FCM reports that a device token is no longer registered/valid."""

    code: str = "PUSH_TOKEN_UNREGISTERED"
    detail: str = "Push notification token is no longer registered."


class PushProvider(Protocol):
    """Abstract Push notification provider protocol."""

    async def send_push(
        self,
        token: str,
        title: str,
        body: str,
        data: dict[str, str] | None = None,
    ) -> None:
        """Dispatch a push notification to a device token."""
        ...


class MockPushProvider:
    """Mock Push provider that records dispatched pushes for testing and development."""

    def __init__(self) -> None:
        self.sent_pushes: list[dict[str, str | dict[str, str] | None]] = []

    async def send_push(
        self,
        token: str,
        title: str,
        body: str,
        data: dict[str, str] | None = None,
    ) -> None:
        self.sent_pushes.append(
            {
                "token": token,
                "title": title,
                "body": body,
                "data": data,
            }
        )
        logger.info("mock_push_dispatched", token=_mask_token(token), title=title)


def _get_or_init_firebase_app(credentials_path: str) -> firebase_admin.App:
    """Lazily initialize and cache a named Firebase Admin app per credentials file."""
    app_name = f"urgenthelp-{hashlib.sha256(credentials_path.encode('utf-8')).hexdigest()[:16]}"
    with _firebase_init_lock:
        try:
            return firebase_admin.get_app(app_name)
        except ValueError:
            cred = firebase_credentials.Certificate(credentials_path)
            app = firebase_admin.initialize_app(cred, name=app_name)
            logger.info("firebase_app_initialized", app_name=app_name)
            return app


class FCMPushProvider:
    """Firebase Cloud Messaging provider using firebase-admin via asyncio.to_thread."""

    def __init__(self, credentials_path: str) -> None:
        if not credentials_path.strip():
            raise PushDispatchError(
                detail="Firebase credentials path is not configured.",
                context={"provider": "fcm"},
            )
        self._credentials_path = credentials_path

    def _send_sync(
        self,
        token: str,
        title: str,
        body: str,
        data: dict[str, str] | None = None,
    ) -> str:
        app = _get_or_init_firebase_app(self._credentials_path)
        message = firebase_messaging.Message(
            token=token,
            notification=firebase_messaging.Notification(title=title, body=body),
            data=data if data else None,
        )
        message_id: str = str(firebase_messaging.send(message, dry_run=False, app=app))
        return message_id

    async def send_push(
        self,
        token: str,
        title: str,
        body: str,
        data: dict[str, str] | None = None,
    ) -> None:
        """Dispatch a push notification without blocking the asyncio event loop."""
        masked = _mask_token(token)
        try:
            message_id = await asyncio.to_thread(self._send_sync, token, title, body, data)
        except (
            firebase_messaging.UnregisteredError,
            firebase_messaging.SenderIdMismatchError,
        ) as exc:
            logger.warning("fcm_token_unregistered", token=masked, error=str(exc))
            raise UnregisteredPushTokenError(
                context={"token": masked, "error": str(exc)},
            ) from exc
        except firebase_exceptions.FirebaseError as exc:
            logger.error("fcm_push_failed", token=masked, error=str(exc))
            raise PushDispatchError(
                context={"token": masked, "error": str(exc)},
            ) from exc
        except PushDispatchError:
            raise
        except Exception as exc:
            logger.error("fcm_push_unexpected_error", token=masked, error=str(exc))
            raise PushDispatchError(
                context={"token": masked, "error": str(exc)},
            ) from exc

        logger.info("fcm_push_dispatched", token=masked, message_id=message_id)


@lru_cache
def _cached_fcm_provider(credentials_path: str) -> FCMPushProvider:
    return FCMPushProvider(credentials_path=credentials_path)


def get_push_provider(settings: Settings | None = None) -> PushProvider:
    """Factory to create the configured PushProvider according to settings."""
    resolved = settings or get_settings()
    if resolved.PUSH_PROVIDER == "fcm":
        return _cached_fcm_provider(resolved.FIREBASE_CREDENTIALS_JSON)
    return MockPushProvider()
