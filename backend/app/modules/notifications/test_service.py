"""Unit tests for notification service and SMS providers (Termii, Twilio, Mock)."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import cast
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from app.core.config import Settings, get_settings
from app.core.exceptions import (
    EmailDispatchError,
    EmailOTPExpiredError,
    EmailRateLimitError,
    OTPExpiredError,
    OTPRateLimitError,
    SMSDispatchError,
)
from app.core.validators import CanonicalPhone
from app.modules.notifications.email import (
    MockEmailProvider,
    get_email_provider,
)
from app.modules.notifications.model import NotificationPreference
from app.modules.notifications.service import NotificationService
from app.modules.notifications.sms import (
    MockSMSProvider,
    TermiiSMSProvider,
    TwilioSMSProvider,
    get_sms_provider,
)
from app.modules.notifications.verification import (
    TwilioVerifyProvider,
    get_twilio_verify_provider,
)
from app.modules.users.model import User
from pydantic import ValidationError

CANONICAL_PHONE = CanonicalPhone("2348153551975")


@pytest.fixture
def settings() -> Settings:
    return get_settings()


@pytest.fixture
def mock_sms_provider() -> MockSMSProvider:
    return MockSMSProvider()


@pytest.fixture
def notification_service(mock_sms_provider: MockSMSProvider) -> NotificationService:
    return NotificationService(sms_provider=mock_sms_provider)


# ─── NotificationService Tests ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_notification_service_send_otp_sms_success(
    notification_service: NotificationService,
    mock_sms_provider: MockSMSProvider,
) -> None:
    await notification_service.send_otp_sms(
        to=CANONICAL_PHONE,
        otp="123456",
        expire_minutes=10,
    )
    assert len(mock_sms_provider.sent_messages) == 1
    phone, msg = mock_sms_provider.sent_messages[0]
    assert phone == CANONICAL_PHONE
    assert "123456" in msg
    assert "10 minutes" in msg


@pytest.mark.asyncio
async def test_notification_service_propagates_provider_error() -> None:
    provider = AsyncMock()
    provider.send_sms.side_effect = SMSDispatchError(detail="Provider down")
    service = NotificationService(sms_provider=provider)

    with pytest.raises(SMSDispatchError):
        await service.send_otp_sms(to=CANONICAL_PHONE, otp="123456", expire_minutes=10)


# ─── TermiiSMSProvider Tests ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_termii_sms_provider_success() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url == "https://api.ng.termii.com/api/sms/send"
        return httpx.Response(200, json={"message_id": "123", "message": "Successfully Sent"})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        provider = TermiiSMSProvider(
            api_key="test_api_key",
            sender_id="UrgentHelp",
            client=client,
        )
        await provider.send_sms(CANONICAL_PHONE, "Test message")


@pytest.mark.asyncio
async def test_termii_sms_provider_http_failure() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"message": "Insufficient balance"})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        provider = TermiiSMSProvider(
            api_key="test_api_key",
            sender_id="UrgentHelp",
            client=client,
        )
        with pytest.raises(SMSDispatchError) as exc_info:
            await provider.send_sms(CANONICAL_PHONE, "Test message")
        assert exc_info.value.context.get("status_code") == 400


@pytest.mark.asyncio
async def test_termii_sms_provider_rejection_in_200() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"message": "Failed to route to telco"})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        provider = TermiiSMSProvider(
            api_key="test_api_key",
            sender_id="UrgentHelp",
            client=client,
        )
        with pytest.raises(SMSDispatchError) as exc_info:
            await provider.send_sms(CANONICAL_PHONE, "Test message")
        assert "rejected" in exc_info.value.detail.lower()


@pytest.mark.asyncio
async def test_termii_sms_provider_timeout() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.TimeoutException("Timeout connecting to Termii")

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        provider = TermiiSMSProvider(
            api_key="test_api_key",
            sender_id="UrgentHelp",
            client=client,
        )
        with pytest.raises(SMSDispatchError) as exc_info:
            await provider.send_sms(CANONICAL_PHONE, "Test message")
        assert exc_info.value.context.get("error") == "timeout"


@pytest.mark.asyncio
async def test_termii_sms_provider_request_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused")

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        provider = TermiiSMSProvider(
            api_key="test_api_key",
            sender_id="UrgentHelp",
            client=client,
        )
        with pytest.raises(SMSDispatchError) as exc_info:
            await provider.send_sms(CANONICAL_PHONE, "Test message")
        assert "unable to reach" in exc_info.value.detail.lower()


# ─── TwilioSMSProvider Tests ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_twilio_sms_provider_success() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        # Request content is form-urlencoded, so '+' is encoded as '%2B'
        content = request.content.decode("utf-8")
        assert "%2B2348153551975" in content or "+2348153551975" in content
        return httpx.Response(201, json={"sid": "SM123"})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        provider = TwilioSMSProvider(
            account_sid="AC123",
            auth_token="auth_secret",
            from_number="+1234567890",
            client=client,
        )
        await provider.send_sms(CANONICAL_PHONE, "Test message")


@pytest.mark.asyncio
async def test_twilio_sms_provider_http_failure() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"code": 21608, "message": "The number +2348153551975 is unverified."},
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        provider = TwilioSMSProvider(
            account_sid="AC123",
            auth_token="auth_secret",
            from_number="+1234567890",
            client=client,
        )
        with pytest.raises(SMSDispatchError) as exc_info:
            await provider.send_sms(CANONICAL_PHONE, "Test message")
        assert exc_info.value.context.get("status_code") == 400
        assert exc_info.value.context.get("twilio_code") == 21608


@pytest.mark.asyncio
async def test_twilio_sms_provider_http_failure_non_json() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="Bad Gateway")

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        provider = TwilioSMSProvider(
            account_sid="AC123",
            auth_token="auth_secret",
            from_number="+1234567890",
            client=client,
        )
        with pytest.raises(SMSDispatchError) as exc_info:
            await provider.send_sms(CANONICAL_PHONE, "Test message")
        assert exc_info.value.context.get("status_code") == 502
        assert "twilio_code" not in exc_info.value.context


@pytest.mark.asyncio
async def test_twilio_sms_provider_timeout() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.TimeoutException("Twilio timed out")

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        provider = TwilioSMSProvider(
            account_sid="AC123",
            auth_token="auth_secret",
            from_number="+1234567890",
            client=client,
        )
        with pytest.raises(SMSDispatchError) as exc_info:
            await provider.send_sms(CANONICAL_PHONE, "Test message")
        assert exc_info.value.context.get("error") == "timeout"


# ─── Provider Factory Tests ─────────────────────────────────────────────────


def test_get_sms_provider_mock(settings: Settings) -> None:
    s = settings.model_copy(update={"SMS_PROVIDER": "mock"})
    provider = get_sms_provider(s)
    assert isinstance(provider, MockSMSProvider)


def test_get_sms_provider_termii_configured(settings: Settings) -> None:
    s = settings.model_copy(update={"SMS_PROVIDER": "termii", "TERMII_API_KEY": "test_key"})
    provider = get_sms_provider(s)
    assert isinstance(provider, TermiiSMSProvider)


def test_get_sms_provider_termii_unconfigured_falls_back_to_mock(settings: Settings) -> None:
    s = settings.model_copy(update={"SMS_PROVIDER": "termii", "TERMII_API_KEY": None})
    provider = get_sms_provider(s)
    assert isinstance(provider, MockSMSProvider)


def test_get_sms_provider_twilio_configured(settings: Settings) -> None:
    s = settings.model_copy(
        update={
            "SMS_PROVIDER": "twilio",
            "TWILIO_ACCOUNT_SID": "AC123",
            "TWILIO_AUTH_TOKEN": "token123",
            "TWILIO_FROM_NUMBER": "+1234567890",
        }
    )
    provider = get_sms_provider(s)
    assert isinstance(provider, TwilioSMSProvider)


def test_get_sms_provider_twilio_unconfigured_falls_back_to_mock(settings: Settings) -> None:
    s = settings.model_copy(
        update={
            "SMS_PROVIDER": "twilio",
            "TWILIO_ACCOUNT_SID": None,
        }
    )
    provider = get_sms_provider(s)
    assert isinstance(provider, MockSMSProvider)


def test_get_sms_provider_unsupported(settings: Settings) -> None:
    # Cast to bypass strict type checking when testing bad runtime settings
    s = settings.model_copy(update={"SMS_PROVIDER": cast(object, "unsupported_vendor")})
    with pytest.raises(ValueError):
        get_sms_provider(s)


# ─── Email Provider Tests ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_notification_service_send_verification_email_success() -> None:
    mock_email = MockEmailProvider()
    service = NotificationService(email_provider=mock_email)
    await service.send_verification_email(
        to="user@example.com",
        otp="654321",
        expire_hours=24,
    )
    assert len(mock_email.sent_emails) == 1
    sent = mock_email.sent_emails[0]
    assert sent["to"] == "user@example.com"
    assert "654321" in str(sent["body"])
    assert "24 hours" in str(sent["body"])


@pytest.mark.asyncio
async def test_notification_service_send_verification_email_wraps_exception() -> None:
    failing_provider = AsyncMock()
    failing_provider.send_email.side_effect = RuntimeError("SMTP connection failed")
    service = NotificationService(email_provider=failing_provider)

    with pytest.raises(EmailDispatchError) as exc_info:
        await service.send_verification_email(
            to="user@example.com",
            otp="654321",
            expire_hours=24,
        )
    assert exc_info.value.code == "EMAIL_DISPATCH_FAILED"
    assert exc_info.value.status_code == 502


@pytest.mark.asyncio
async def test_notification_service_send_verification_email_re_raises_dispatch_error() -> None:
    failing_provider = AsyncMock()
    failing_provider.send_email.side_effect = EmailDispatchError()
    service = NotificationService(email_provider=failing_provider)

    with pytest.raises(EmailDispatchError):
        await service.send_verification_email(
            to="user@example.com",
            otp="654321",
            expire_hours=24,
        )


@pytest.mark.asyncio
async def test_notification_service_send_verification_email_production_logging() -> None:
    from unittest.mock import patch

    with patch.dict("os.environ", {"ENVIRONMENT": "production"}):
        prod_settings = Settings()

    mock_email = MockEmailProvider()
    service = NotificationService(email_provider=mock_email, settings=prod_settings)
    await service.send_verification_email(
        to="user@example.com",
        otp="123456",
        expire_hours=24,
    )
    assert len(mock_email.sent_emails) == 1

    # Also test error logging in production
    failing = AsyncMock()
    failing.send_email.side_effect = RuntimeError("network glitch")
    fail_service = NotificationService(email_provider=failing, settings=prod_settings)
    with pytest.raises(EmailDispatchError):
        await fail_service.send_verification_email(
            to="invalid",
            otp="123456",
            expire_hours=24,
        )


@pytest.mark.asyncio
async def test_notification_service_send_password_reset_email_success() -> None:
    mock_email = MockEmailProvider()
    service = NotificationService(email_provider=mock_email)
    await service.send_password_reset_email(
        to="user@example.com",
        token="test_token_123",
        expire_minutes=30,
    )
    assert len(mock_email.sent_emails) == 1
    sent = mock_email.sent_emails[0]
    assert sent["to"] == "user@example.com"
    assert "test_token_123" in str(sent["body"])
    assert "30 minutes" in str(sent["body"])


@pytest.mark.asyncio
async def test_notification_service_send_password_reset_email_wraps_exception() -> None:
    failing_provider = AsyncMock()
    failing_provider.send_email.side_effect = RuntimeError("SMTP connection failed")
    service = NotificationService(email_provider=failing_provider)

    with pytest.raises(EmailDispatchError) as exc_info:
        await service.send_password_reset_email(
            to="user@example.com",
            token="test_token_123",
            expire_minutes=30,
        )
    assert exc_info.value.code == "EMAIL_DISPATCH_FAILED"
    assert exc_info.value.status_code == 502


@pytest.mark.asyncio
async def test_notification_service_send_password_reset_email_re_raises_dispatch_error() -> None:
    failing_provider = AsyncMock()
    failing_provider.send_email.side_effect = EmailDispatchError()
    service = NotificationService(email_provider=failing_provider)

    with pytest.raises(EmailDispatchError):
        await service.send_password_reset_email(
            to="user@example.com",
            token="test_token_123",
            expire_minutes=30,
        )


@pytest.mark.asyncio
async def test_notification_service_send_password_reset_email_production_logging() -> None:
    from unittest.mock import patch

    with patch.dict("os.environ", {"ENVIRONMENT": "production"}):
        prod_settings = Settings()

    mock_email = MockEmailProvider()
    service = NotificationService(email_provider=mock_email, settings=prod_settings)
    await service.send_password_reset_email(
        to="user@example.com",
        token="test_token_123",
        expire_minutes=30,
    )
    assert len(mock_email.sent_emails) == 1

    failing = AsyncMock()
    failing.send_email.side_effect = RuntimeError("network glitch")
    fail_service = NotificationService(email_provider=failing, settings=prod_settings)
    with pytest.raises(EmailDispatchError):
        await fail_service.send_password_reset_email(
            to="invalid",
            token="test_token_123",
            expire_minutes=30,
        )


@pytest.mark.asyncio
async def test_notification_service_send_password_reset_sms_success() -> None:
    mock_sms = AsyncMock()
    service = NotificationService(sms_provider=mock_sms)
    await service.send_password_reset_sms(
        to=CanonicalPhone("2348012345678"),
        otp="654321",
        expire_minutes=30,
    )
    mock_sms.send_sms.assert_awaited_once()
    assert "654321" in mock_sms.send_sms.call_args.kwargs["message"]
    assert "30 minutes" in mock_sms.send_sms.call_args.kwargs["message"]


def test_get_email_provider(settings: Settings) -> None:
    provider = get_email_provider(settings)
    assert isinstance(provider, MockEmailProvider)

    # In dev with no api key
    s_dev = settings.model_copy(
        update={"EMAIL_PROVIDER_API_KEY": None, "ENVIRONMENT": "development"}
    )
    assert isinstance(get_email_provider(s_dev), MockEmailProvider)

    # In prod with api key
    s_prod = settings.model_copy(
        update={"EMAIL_PROVIDER_API_KEY": "resend_123", "ENVIRONMENT": "production"}
    )
    assert isinstance(get_email_provider(s_prod), MockEmailProvider)


# ─── Registry, PushProvider, InlineDispatcher & Preference Tests ─────────────


def _make_mock_db() -> AsyncMock:
    db = AsyncMock()
    db.add = MagicMock()
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    db.begin_nested = MagicMock(return_value=AsyncMock())
    return db


def _make_user(
    user_id: uuid.UUID,
    *,
    is_active: bool = True,
    email: str | None = "user@example.com",
    email_verified_at: datetime | None = datetime(2026, 1, 1, tzinfo=UTC),
    phone: str = "2348012345678",
    phone_verified_at: datetime | None = datetime(2026, 1, 1, tzinfo=UTC),
    fcm_token: str | None = None,
) -> User:
    user = User(
        id=user_id,
        phone=phone,
        email=email,
        full_name="Test User",
        hashed_password="hashed_password",
        role="customer",
        is_active=is_active,
        is_id_verified=False,
        is_phone_verified=phone_verified_at is not None,
        email_verified_at=email_verified_at,
        phone_verified_at=phone_verified_at,
        trust_score=50.0,
    )
    if fcm_token is not None:
        user.__dict__["fcm_token"] = fcm_token
    return user


def _scalars_result(rows: list[NotificationPreference]) -> MagicMock:
    scalars = MagicMock()
    scalars.all.return_value = rows
    result = MagicMock()
    result.scalars.return_value = scalars
    return result


def _scalar_one_or_none_result(value: object) -> MagicMock:
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


def test_registry_constants_and_helpers() -> None:
    from app.core.exceptions import (
        InvalidNotificationChannelError,
        InvalidNotificationEventError,
    )
    from app.modules.notifications.registry import (
        DEFAULT_PREFERENCES,
        EVENT_REGISTRY,
        VALID_CHANNELS,
        EventClass,
        get_event_class,
        validate_channel,
    )

    assert VALID_CHANNELS == ("push", "email", "sms")
    assert len(EVENT_REGISTRY) == 26
    assert len(DEFAULT_PREFERENCES) == len(VALID_CHANNELS) * len(EVENT_REGISTRY)

    for (channel, event_type), default_enabled in DEFAULT_PREFERENCES.items():
        if EVENT_REGISTRY[event_type] == EventClass.PREFERENTIAL and channel == "sms":
            assert default_enabled is False
        else:
            assert default_enabled is True

    assert validate_channel("email") == "email"
    with pytest.raises(InvalidNotificationChannelError):
        validate_channel("in_app")

    assert get_event_class("password.reset") == EventClass.TRANSACTIONAL
    assert get_event_class("verification.approved") == EventClass.TRANSACTIONAL
    assert get_event_class("verification.rejected") == EventClass.TRANSACTIONAL
    assert get_event_class("account.deleted") == EventClass.SYSTEM_CRITICAL
    assert get_event_class("booking.matched") == EventClass.PREFERENTIAL
    with pytest.raises(InvalidNotificationEventError):
        get_event_class("unknown.event")


@pytest.mark.asyncio
async def test_mock_push_provider_and_masking(settings: Settings) -> None:
    from app.modules.notifications.push import MockPushProvider, get_push_provider

    provider = get_push_provider(settings.model_copy(update={"PUSH_PROVIDER": "mock"}))
    assert isinstance(provider, MockPushProvider)

    await provider.send_push(
        token="fcm_secret_token_abcd",
        title="Booking Match",
        body="Helper found",
        data={"booking_id": "123"},
    )
    await provider.send_push(token="short", title="Short", body="Body")
    assert len(provider.sent_pushes) == 2
    assert provider.sent_pushes[0]["title"] == "Booking Match"


def test_masking_helpers() -> None:
    from app.modules.notifications.dispatcher import mask_email, mask_recipient

    assert mask_email("john@example.com") == "j***@example.com"
    assert mask_email("a@example.com") == "***@example.com"
    assert mask_email("invalid") == "***"

    assert mask_recipient("email", "john@example.com") == "j***@example.com"
    assert mask_recipient("sms", "2348012345678") == "...5678"
    assert mask_recipient("sms", "12") == "***"
    assert mask_recipient("push", "fcm_token_value_1234") == "...1234"
    assert mask_recipient("push", "short") == "***"
    assert mask_recipient("unknown", "abc") == "***"


@pytest.mark.asyncio
async def test_inline_dispatcher_transactional_channels_and_errors() -> None:
    from app.core.exceptions import (
        InvalidNotificationChannelError,
        PushDispatchError,
    )
    from app.modules.notifications.dispatcher import DispatchPayload, InlineDispatcher
    from app.modules.notifications.push import MockPushProvider
    from app.modules.notifications.registry import EventClass
    from app.modules.notifications.schemas import NotificationContent

    mock_sms = MockSMSProvider()
    mock_email = MockEmailProvider()
    mock_push = MockPushProvider()
    dispatcher = InlineDispatcher(
        sms_provider=mock_sms,
        email_provider=mock_email,
        push_provider=mock_push,
    )
    uid = uuid.uuid4()

    res_sms = await dispatcher.dispatch(
        DispatchPayload(
            user_id=uid,
            channel="sms",
            event_type="otp.sent",
            event_class=EventClass.TRANSACTIONAL,
            recipient="2348012345678",
            content=NotificationContent(body="Code 1234"),
        )
    )
    assert res_sms.status == "sent"
    assert mock_sms.sent_messages == [(CanonicalPhone("2348012345678"), "Code 1234")]

    res_email = await dispatcher.dispatch(
        DispatchPayload(
            user_id=uid,
            channel="email",
            event_type="account.deleted",
            event_class=EventClass.SYSTEM_CRITICAL,
            recipient="user@example.com",
            content=NotificationContent(
                subject="Account Deleted",
                body="Confirmed",
                html_body="<p>Confirmed</p>",
            ),
        )
    )
    assert res_email.status == "sent"
    assert mock_email.sent_emails[0] == {
        "to": "user@example.com",
        "subject": "Account Deleted",
        "body": "Confirmed",
        "html_body": "<p>Confirmed</p>",
    }

    # Email subject fallbacks: title -> default
    await dispatcher.dispatch(
        DispatchPayload(
            user_id=uid,
            channel="email",
            event_type="password.reset",
            event_class=EventClass.TRANSACTIONAL,
            recipient="user@example.com",
            content=NotificationContent(title="Title Fallback", body="Reset body"),
        )
    )
    await dispatcher.dispatch(
        DispatchPayload(
            user_id=uid,
            channel="email",
            event_type="password.reset",
            event_class=EventClass.TRANSACTIONAL,
            recipient="user@example.com",
            content=NotificationContent(body="Plain body"),
        )
    )
    assert mock_email.sent_emails[1]["subject"] == "Title Fallback"
    assert mock_email.sent_emails[2]["subject"] == "UrgentHelp Notification"

    res_push = await dispatcher.dispatch(
        DispatchPayload(
            user_id=uid,
            channel="push",
            event_type="security.alert",
            event_class=EventClass.TRANSACTIONAL,
            recipient="fcm_secret_token_9999",
            content=NotificationContent(title="Alert", body="New login", data={"ip": "1.2.3.4"}),
        )
    )
    assert res_push.status == "sent"
    assert mock_push.sent_pushes[0] == {
        "token": "fcm_secret_token_9999",
        "title": "Alert",
        "body": "New login",
        "data": {"ip": "1.2.3.4"},
    }

    # Push title fallbacks: subject -> default
    await dispatcher.dispatch(
        DispatchPayload(
            user_id=uid,
            channel="push",
            event_type="security.alert",
            event_class=EventClass.TRANSACTIONAL,
            recipient="fcm_secret_token_9999",
            content=NotificationContent(subject="Subject Fallback", body="Alert body"),
        )
    )
    await dispatcher.dispatch(
        DispatchPayload(
            user_id=uid,
            channel="push",
            event_type="security.alert",
            event_class=EventClass.TRANSACTIONAL,
            recipient="fcm_secret_token_9999",
            content=NotificationContent(body="Default title body"),
        )
    )
    assert mock_push.sent_pushes[1]["title"] == "Subject Fallback"
    assert mock_push.sent_pushes[2]["title"] == "UrgentHelp"

    # Unexpected error on push wraps in PushDispatchError (502)
    failing_push = AsyncMock()
    failing_push.send_push.side_effect = RuntimeError("FCM outage")
    failing_sms = AsyncMock()
    failing_sms.send_sms.side_effect = RuntimeError("Termii down")
    failing_email = AsyncMock()
    failing_email.send_email.side_effect = EmailDispatchError()

    err_dispatcher = InlineDispatcher(
        sms_provider=failing_sms,
        email_provider=failing_email,
        push_provider=failing_push,
    )
    with pytest.raises(PushDispatchError):
        await err_dispatcher.dispatch(
            DispatchPayload(
                user_id=uid,
                channel="push",
                event_type="security.alert",
                event_class=EventClass.TRANSACTIONAL,
                recipient="fcm_secret_token_9999",
                content=NotificationContent(body="Alert"),
            )
        )
    with pytest.raises(SMSDispatchError):
        await err_dispatcher.dispatch(
            DispatchPayload(
                user_id=uid,
                channel="sms",
                event_type="otp.sent",
                event_class=EventClass.TRANSACTIONAL,
                recipient="2348012345678",
                content=NotificationContent(body="OTP"),
            )
        )
    with pytest.raises(EmailDispatchError):
        await err_dispatcher.dispatch(
            DispatchPayload(
                user_id=uid,
                channel="email",
                event_type="password.reset",
                event_class=EventClass.TRANSACTIONAL,
                recipient="user@example.com",
                content=NotificationContent(body="Reset"),
            )
        )
    with pytest.raises(InvalidNotificationChannelError):
        await err_dispatcher.dispatch(
            DispatchPayload(
                user_id=uid,
                channel="in_app",
                event_type="password.reset",
                event_class=EventClass.TRANSACTIONAL,
                recipient="user@example.com",
                content=NotificationContent(body="Reset"),
            )
        )
    assert err_dispatcher._wrap_provider_error("email", RuntimeError("x")).status_code == 502
    assert err_dispatcher._wrap_provider_error("other", RuntimeError("x")).status_code == 502


@pytest.mark.asyncio
async def test_inline_dispatcher_preferential_background_and_fallback_with_sentry() -> None:
    from unittest.mock import patch

    from app.core.exceptions import InvalidNotificationChannelError
    from app.modules.notifications.dispatcher import DispatchPayload, InlineDispatcher
    from app.modules.notifications.push import MockPushProvider
    from app.modules.notifications.registry import EventClass
    from app.modules.notifications.schemas import NotificationContent
    from fastapi import BackgroundTasks

    uid = uuid.uuid4()
    payload = DispatchPayload(
        user_id=uid,
        channel="email",
        event_type="booking.matched",
        event_class=EventClass.PREFERENTIAL,
        recipient="user@example.com",
        content=NotificationContent(subject="Match", body="Helper matched"),
    )

    # BackgroundTasks queued mode rejects invalid channel before enqueueing
    bg = BackgroundTasks()
    mock_email = MockEmailProvider()
    queued_dispatcher = InlineDispatcher(
        sms_provider=MockSMSProvider(),
        email_provider=mock_email,
        push_provider=MockPushProvider(),
        background_tasks=bg,
    )
    with pytest.raises(InvalidNotificationChannelError):
        await queued_dispatcher.dispatch(
            DispatchPayload(
                user_id=uid,
                channel="in_app",
                event_type="booking.matched",
                event_class=EventClass.PREFERENTIAL,
                recipient="user@example.com",
                content=NotificationContent(body="Invalid channel"),
            )
        )
    assert len(bg.tasks) == 0

    queued_res = await queued_dispatcher.dispatch(payload)
    assert queued_res.status == "queued"
    assert len(bg.tasks) == 1
    await bg()
    assert len(mock_email.sent_emails) == 1

    # Fallback mode (background_tasks=None) succeeds
    fallback_ok = InlineDispatcher(
        sms_provider=MockSMSProvider(),
        email_provider=MockEmailProvider(),
        push_provider=MockPushProvider(),
        background_tasks=None,
    )
    ok_res = await fallback_ok.dispatch(payload)
    assert ok_res.status == "sent"

    # Fallback mode swallows exception, returns DeliveryResult(status="failed"),
    # and calls sentry_sdk.capture_exception only when is_initialized() is True.
    failing_email = AsyncMock()
    failing_email.send_email.side_effect = RuntimeError("SMTP down")
    fallback_fail = InlineDispatcher(
        sms_provider=MockSMSProvider(),
        email_provider=failing_email,
        push_provider=MockPushProvider(),
        background_tasks=None,
    )

    with (
        patch("app.modules.notifications.dispatcher.sentry_sdk.is_initialized", return_value=False),
        patch("app.modules.notifications.dispatcher.sentry_sdk.capture_exception") as mock_cap,
    ):
        fail_res = await fallback_fail.dispatch(payload)
        assert fail_res.status == "failed"
        mock_cap.assert_not_called()

    with (
        patch("app.modules.notifications.dispatcher.sentry_sdk.is_initialized", return_value=True),
        patch("app.modules.notifications.dispatcher.sentry_sdk.capture_exception") as mock_cap,
    ):
        fail_res_2 = await fallback_fail.dispatch(payload)
        assert fail_res_2.status == "failed"
        mock_cap.assert_called_once()


@pytest.mark.asyncio
async def test_notification_service_get_and_upsert_preferences() -> None:
    from app.core.exceptions import (
        InactiveUserError,
        InvalidNotificationChannelError,
        InvalidNotificationEventError,
        TransactionalOptOutError,
        UrgentHelpError,
        UserNotFoundError,
    )
    from app.modules.notifications.model import NotificationPreference
    from app.modules.notifications.registry import EVENT_REGISTRY, VALID_CHANNELS, EventClass
    from app.modules.notifications.schemas import PreferenceItem, UpdatePreferencesRequest

    uid = uuid.uuid4()

    # Missing DB raises UrgentHelpError
    no_db_service = NotificationService()
    with pytest.raises(UrgentHelpError) as exc_info:
        await no_db_service.get_preferences(uid)
    assert exc_info.value.code == "NOTIFICATION_DB_REQUIRED"

    # Missing user -> 404; inactive user -> 403
    db = _make_mock_db()
    service = NotificationService(db=db)

    db.get.return_value = None
    with pytest.raises(UserNotFoundError):
        await service.get_preferences(uid)

    db.get.return_value = _make_user(uid, is_active=False)
    with pytest.raises(InactiveUserError):
        await service.get_preferences(uid)

    # Empty state -> 30 defaults, 0 writes, and SELECT uses populate_existing=True
    db.get.return_value = _make_user(uid, is_active=True)
    db.execute.return_value = _scalars_result([])
    empty_prefs = await service.get_preferences(uid)
    assert len(empty_prefs.preferences) == len(VALID_CHANNELS) * len(EVENT_REGISTRY)
    executed_stmt = db.execute.call_args.args[0]
    assert executed_stmt.get_execution_options().get("populate_existing") is True
    db.commit.assert_not_awaited()
    sms_match = next(
        p
        for p in empty_prefs.preferences
        if p.channel == "sms" and p.event_type == "booking.matched"
    )
    assert sms_match.enabled is False
    email_match = next(
        p
        for p in empty_prefs.preferences
        if p.channel == "email" and p.event_type == "booking.matched"
    )
    assert email_match.enabled is True

    # Overrides applied
    override_row = NotificationPreference(
        id=uuid.uuid4(),
        user_id=uid,
        channel="email",
        event_type="booking.matched",
        enabled=False,
    )
    db.execute.return_value = _scalars_result([override_row])
    overridden = await service.get_preferences(uid)
    overridden_item = next(
        p
        for p in overridden.preferences
        if p.channel == "email" and p.event_type == "booking.matched"
    )
    assert overridden_item.enabled is False

    # Validation errors on upsert: zero writes
    db.execute.reset_mock()
    db.commit.reset_mock()
    with pytest.raises(InvalidNotificationChannelError):
        await service.upsert_preferences(
            uid,
            UpdatePreferencesRequest(
                preferences=[
                    PreferenceItem(channel="email", event_type="booking.matched", enabled=False),
                    PreferenceItem(channel="in_app", event_type="booking.matched", enabled=True),
                ]
            ),
        )
    db.execute.assert_not_awaited()
    db.commit.assert_not_awaited()

    with pytest.raises(InvalidNotificationEventError):
        await service.upsert_preferences(
            uid,
            UpdatePreferencesRequest(
                preferences=[PreferenceItem(channel="email", event_type="bad.event", enabled=False)]
            ),
        )
    db.execute.assert_not_awaited()

    for critical_event in ("password.reset", "account.deleted"):
        with pytest.raises(TransactionalOptOutError):
            await service.upsert_preferences(
                uid,
                UpdatePreferencesRequest(
                    preferences=[
                        PreferenceItem(channel="email", event_type=critical_event, enabled=False)
                    ]
                ),
            )
    db.execute.assert_not_awaited()

    # Transactional enabled=True is a no-op (zero writes)
    db.execute.return_value = _scalars_result([])
    noop_res = await service.upsert_preferences(
        uid,
        UpdatePreferencesRequest(
            preferences=[
                PreferenceItem(channel="email", event_type="password.reset", enabled=True),
                PreferenceItem(channel="push", event_type="terms.updated", enabled=True),
            ]
        ),
    )
    assert len(noop_res.preferences) == len(VALID_CHANNELS) * len(EVENT_REGISTRY)
    db.commit.assert_not_awaited()

    # Duplicate items resolve last-write-wins and commit once
    db.execute.reset_mock()
    db.execute.side_effect = [MagicMock(), _scalars_result([])]
    await service.upsert_preferences(
        uid,
        UpdatePreferencesRequest(
            preferences=[
                PreferenceItem(channel="sms", event_type="booking.matched", enabled=True),
                PreferenceItem(channel="sms", event_type="booking.matched", enabled=False),
            ]
        ),
    )
    assert db.execute.await_count == 2
    db.commit.assert_awaited_once()

    # DB failure during upsert rolls back
    db.execute.side_effect = RuntimeError("DB write error")
    with pytest.raises(RuntimeError):
        await service.upsert_preferences(
            uid,
            UpdatePreferencesRequest(
                preferences=[
                    PreferenceItem(channel="email", event_type="booking.matched", enabled=False)
                ]
            ),
        )
    db.rollback.assert_awaited_once()
    assert EventClass.PREFERENTIAL.value == "preferential"


@pytest.mark.asyncio
async def test_notification_service_check_preference_savepoint_and_degradation() -> None:
    uid = uuid.uuid4()

    # Without DB: transactional fails open, preferential fails closed
    no_db = NotificationService()
    assert await no_db._check_preference(uid, "email", "password.reset") is True
    assert await no_db._check_preference(uid, "email", "booking.matched") is False

    # With DB: stored override & default fallback
    db = _make_mock_db()
    service = NotificationService(db=db)

    db.execute.return_value = _scalar_one_or_none_result(False)
    assert await service._check_preference(uid, "email", "booking.matched") is False
    db.begin_nested.assert_called()

    db.execute.return_value = _scalar_one_or_none_result(None)
    assert await service._check_preference(uid, "sms", "booking.matched") is False
    assert await service._check_preference(uid, "email", "booking.matched") is True
    assert await service._check_preference(uid, "email", "password.reset") is True

    # Savepoint DB error: preferential fails closed, transactional/system_critical fail open
    db.execute.side_effect = RuntimeError("connection dropped")
    assert await service._check_preference(uid, "email", "booking.matched") is False
    assert await service._check_preference(uid, "email", "password.reset") is True
    assert await service._check_preference(uid, "sms", "account.deleted") is True


@pytest.mark.asyncio
async def test_notification_service_resolve_contact_and_send_notification() -> None:
    from app.modules.notifications.dispatcher import InlineDispatcher
    from app.modules.notifications.push import MockPushProvider
    from app.modules.notifications.schemas import NotificationContent
    from app.modules.notifications.service import NoOpPreferenceSink, get_notification_service
    from fastapi import BackgroundTasks

    uid = uuid.uuid4()
    content = NotificationContent(subject="Update", title="Update", body="Body text")

    # NoOpPreferenceSink
    sink = NoOpPreferenceSink()
    await sink.mark_channel_suppressed(uid, "email", "hard_bounce")

    # DI helper works without args and with explicit args
    di_service = get_notification_service()
    assert isinstance(di_service, NotificationService)

    # No DB resolve_contact -> None
    assert await NotificationService().resolve_contact(uid, "email") is None

    db = _make_mock_db()
    mock_email = MockEmailProvider()
    mock_sms = MockSMSProvider()
    mock_push = MockPushProvider()
    bg = BackgroundTasks()
    dispatcher = InlineDispatcher(
        sms_provider=mock_sms,
        email_provider=mock_email,
        push_provider=mock_push,
        background_tasks=bg,
    )
    service = NotificationService(
        sms_provider=mock_sms,
        email_provider=mock_email,
        push_provider=mock_push,
        db=db,
        dispatcher=dispatcher,
    )

    # 1. Opted out preferential -> suppressed
    db.execute.return_value = _scalar_one_or_none_result(False)
    res_opt_out = await service.send_notification(uid, "email", "booking.matched", content)
    assert res_opt_out.status == "suppressed"
    assert res_opt_out.reason == "preference_disabled"

    # 2. Missing / inactive / unverified / no_device_token -> suppressed
    db.execute.return_value = _scalar_one_or_none_result(True)
    db.get.return_value = None
    assert (await service.send_notification(uid, "email", "booking.matched", content)).status == (
        "suppressed"
    )

    db.get.return_value = _make_user(uid, is_active=False)
    assert (await service.send_notification(uid, "email", "booking.matched", content)).status == (
        "suppressed"
    )

    db.get.return_value = _make_user(uid, email=None, email_verified_at=None)
    assert await service.resolve_contact(uid, "email") is None

    db.get.return_value = _make_user(
        uid, email="", email_verified_at=datetime(2026, 1, 1, tzinfo=UTC)
    )
    res_empty_email = await service.send_notification(uid, "email", "booking.matched", content)
    assert res_empty_email.status == "suppressed"
    assert res_empty_email.reason == "missing_email"

    db.get.side_effect = RuntimeError("User DB failure")
    res_user_lookup_err = await service.send_notification(uid, "email", "booking.matched", content)
    assert res_user_lookup_err.status == "suppressed"
    assert res_user_lookup_err.reason == "db_lookup_failed"
    db.get.side_effect = None

    db.get.return_value = _make_user(uid, email="u@example.com", email_verified_at=None)
    res_unverified_email = await service.send_notification(uid, "email", "booking.matched", content)
    assert res_unverified_email.status == "suppressed"
    assert res_unverified_email.reason == "email_unverified"

    db.get.return_value = _make_user(uid, phone="", phone_verified_at=None)
    assert await service.resolve_contact(uid, "sms") is None

    db.get.return_value = _make_user(uid, phone_verified_at=None)
    res_unverified_sms = await service.send_notification(uid, "sms", "booking.matched", content)
    assert res_unverified_sms.status == "suppressed"
    assert res_unverified_sms.reason == "phone_unverified"

    db.get.return_value = _make_user(uid, fcm_token=None)
    res_no_push = await service.send_notification(uid, "push", "booking.matched", content)
    assert res_no_push.status == "suppressed"
    assert res_no_push.reason == "no_device_token"

    # 3. Preferential enabled + verified -> queued
    db.get.return_value = _make_user(uid, fcm_token="fcm_device_token_123456")
    assert await service.resolve_contact(uid, "sms") == "2348012345678"
    res_queued = await service.send_notification(uid, "email", "booking.matched", content)
    assert res_queued.status == "queued"
    await bg()
    bg.tasks.clear()
    assert len(mock_email.sent_emails) == 1

    res_push_queued = await service.send_notification(uid, "push", "booking.offer", content)
    assert res_push_queued.status == "queued"
    await bg()
    bg.tasks.clear()
    assert len(mock_push.sent_pushes) == 1

    # 4. Transactional / system_critical bypass readiness and send inline
    db.get.return_value = _make_user(
        uid,
        is_active=False,
        email="u@example.com",
        email_verified_at=None,
        phone_verified_at=None,
    )
    res_tx = await service.send_notification(uid, "email", "password.reset", content)
    assert res_tx.status == "sent"
    assert len(mock_email.sent_emails) == 2

    res_sys = await service.send_notification(uid, "sms", "account.deleted", content)
    assert res_sys.status == "sent"
    assert len(mock_sms.sent_messages) == 1

    # 5. Savepoint failure & no-db during send_notification: distinct reasons
    res_no_db_pref = await NotificationService().send_notification(
        uid, "email", "booking.matched", content
    )
    assert res_no_db_pref.status == "suppressed"
    assert res_no_db_pref.reason == "no_db_session"

    db.execute.side_effect = RuntimeError("DB timeout")
    res_db_fail_pref = await service.send_notification(uid, "email", "booking.matched", content)
    assert res_db_fail_pref.status == "suppressed"
    assert res_db_fail_pref.reason == "preference_lookup_failed"

    res_db_fail_tx = await service.send_notification(uid, "email", "password.reset", content)
    assert res_db_fail_tx.status == "sent"

    # 6. Default dispatcher forwards injected providers
    fallback_service = NotificationService(
        sms_provider=mock_sms,
        email_provider=mock_email,
        push_provider=mock_push,
        db=db,
    )
    db.execute.side_effect = None
    db.execute.return_value = _scalar_one_or_none_result(True)
    db.get.return_value = _make_user(uid)
    res_fallback = await fallback_service.send_notification(
        uid, "email", "booking.matched", content
    )
    assert res_fallback.status == "sent"


def test_notification_schemas_validation_bounds() -> None:
    from app.modules.notifications.schemas import (
        NotificationContent,
        PreferenceItem,
        UpdatePreferencesRequest,
    )
    from pydantic import ValidationError

    for blank in ("", "   ", "\n\t"):
        with pytest.raises(ValidationError):
            NotificationContent(body=blank)

    too_many = [
        PreferenceItem(channel="email", event_type="booking.matched", enabled=True)
        for _ in range(101)
    ]
    with pytest.raises(ValidationError):
        UpdatePreferencesRequest(preferences=too_many)

    exact_max = UpdatePreferencesRequest(preferences=too_many[:100])
    assert len(exact_max.preferences) == 100


# ─── TwilioVerifyProvider Tests ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_twilio_verify_start_sms_success() -> None:
    from urllib.parse import parse_qs

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v2/Services/VA123/Verifications"
        assert "Authorization" in request.headers
        assert request.headers["Authorization"].startswith("Basic ")
        body = parse_qs(request.content.decode("utf-8"))
        assert body["To"] == ["+2348153551975"]
        assert body["Channel"] == ["sms"]
        return httpx.Response(201, json={"sid": "VE123", "status": "pending"})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        provider = TwilioVerifyProvider(
            account_sid="AC123",
            auth_token="auth_secret",
            verify_service_sid="VA123",
            client=client,
        )
        await provider.start_verification(to=CANONICAL_PHONE, channel="sms")


@pytest.mark.asyncio
async def test_twilio_verify_start_whatsapp_success() -> None:
    from urllib.parse import parse_qs

    def handler(request: httpx.Request) -> httpx.Response:
        body = parse_qs(request.content.decode("utf-8"))
        assert body["To"] == ["+2348153551975"]
        assert body["Channel"] == ["whatsapp"]
        return httpx.Response(201, json={"sid": "VE124", "status": "pending"})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        provider = TwilioVerifyProvider(
            account_sid="AC123",
            auth_token="auth_secret",
            verify_service_sid="VA123",
            client=client,
        )
        await provider.start_verification(to=CANONICAL_PHONE, channel="whatsapp")


@pytest.mark.asyncio
async def test_twilio_verify_start_email_success() -> None:
    from urllib.parse import parse_qs

    def handler(request: httpx.Request) -> httpx.Response:
        body = parse_qs(request.content.decode("utf-8"))
        assert body["To"] == ["ada@example.com"]
        assert body["Channel"] == ["email"]
        return httpx.Response(201, json={"sid": "VE125", "status": "pending"})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        provider = TwilioVerifyProvider(
            account_sid="AC123",
            auth_token="auth_secret",
            verify_service_sid="VA123",
            client=client,
        )
        await provider.start_verification(to=" Ada@Example.com ", channel="email")


@pytest.mark.asyncio
async def test_twilio_verify_start_rate_limit_raises_otp_rate_limit() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            json={"code": 60203, "message": "Max send attempts reached"},
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        provider = TwilioVerifyProvider(
            account_sid="AC123",
            auth_token="auth_secret",
            verify_service_sid="VA123",
            client=client,
        )
        with pytest.raises(OTPRateLimitError):
            await provider.start_verification(to=CANONICAL_PHONE, channel="sms")

        with pytest.raises(EmailRateLimitError):
            await provider.start_verification(to="user@example.com", channel="email")


@pytest.mark.asyncio
async def test_twilio_verify_start_http_failure_raises_dispatch_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"code": 60200, "message": "Invalid parameter"},
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        provider = TwilioVerifyProvider(
            account_sid="AC123",
            auth_token="auth_secret",
            verify_service_sid="VA123",
            client=client,
        )
        with pytest.raises(SMSDispatchError) as sms_exc:
            await provider.start_verification(to=CANONICAL_PHONE, channel="whatsapp")
        assert sms_exc.value.context.get("status_code") == 400
        assert sms_exc.value.context.get("twilio_code") == 60200

        with pytest.raises(EmailDispatchError) as email_exc:
            await provider.start_verification(to="user@example.com", channel="email")
        assert email_exc.value.context.get("twilio_code") == 60200


@pytest.mark.asyncio
async def test_twilio_verify_start_timeout_raises_dispatch_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.TimeoutException("Twilio Verify timed out")

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        provider = TwilioVerifyProvider(
            account_sid="AC123",
            auth_token="auth_secret",
            verify_service_sid="VA123",
            client=client,
        )
        with pytest.raises(SMSDispatchError) as exc_info:
            await provider.start_verification(to=CANONICAL_PHONE, channel="sms")
        assert exc_info.value.context.get("error") == "timeout"


@pytest.mark.asyncio
async def test_twilio_verify_check_approved_returns_true() -> None:
    from urllib.parse import parse_qs

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v2/Services/VA123/VerificationCheck"
        body = parse_qs(request.content.decode("utf-8"))
        assert body["To"] == ["+2348153551975"]
        assert body["Code"] == ["123456"]
        assert "Channel" not in body
        return httpx.Response(200, json={"sid": "VE123", "status": "approved", "valid": True})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        provider = TwilioVerifyProvider(
            account_sid="AC123",
            auth_token="auth_secret",
            verify_service_sid="VA123",
            client=client,
        )
        assert (
            await provider.check_verification(to=CANONICAL_PHONE, code="123456", channel="sms")
            is True
        )


@pytest.mark.asyncio
async def test_twilio_verify_check_pending_returns_false() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"sid": "VE123", "status": "pending", "valid": False})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        provider = TwilioVerifyProvider(
            account_sid="AC123",
            auth_token="auth_secret",
            verify_service_sid="VA123",
            client=client,
        )
        assert (
            await provider.check_verification(to=CANONICAL_PHONE, code="000000", channel="sms")
            is False
        )


@pytest.mark.asyncio
async def test_twilio_verify_check_404_raises_otp_expired() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            404,
            json={"code": 20404, "message": "The requested resource was not found"},
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        provider = TwilioVerifyProvider(
            account_sid="AC123",
            auth_token="auth_secret",
            verify_service_sid="VA123",
            client=client,
        )
        with pytest.raises(OTPExpiredError) as sms_exc:
            await provider.check_verification(to=CANONICAL_PHONE, code="123456", channel="sms")
        assert sms_exc.value.context == {"phone": "1975"}

        with pytest.raises(EmailOTPExpiredError):
            await provider.check_verification(to="user@example.com", code="123456", channel="email")


@pytest.mark.asyncio
async def test_twilio_verify_check_429_raises_rate_limit() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            json={"code": 60202, "message": "Max check attempts reached"},
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        provider = TwilioVerifyProvider(
            account_sid="AC123",
            auth_token="auth_secret",
            verify_service_sid="VA123",
            client=client,
        )
        with pytest.raises(OTPRateLimitError):
            await provider.check_verification(to=CANONICAL_PHONE, code="123456", channel="sms")

        with pytest.raises(EmailOTPExpiredError):
            await provider.check_verification(to="user@example.com", code="123456", channel="email")


@pytest.mark.asyncio
async def test_twilio_verify_check_timeout_raises_dispatch_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.TimeoutException("Twilio Verify check timed out")

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        provider = TwilioVerifyProvider(
            account_sid="AC123",
            auth_token="auth_secret",
            verify_service_sid="VA123",
            client=client,
        )
        with pytest.raises(SMSDispatchError) as exc_info:
            await provider.check_verification(to=CANONICAL_PHONE, code="123456", channel="sms")
        assert exc_info.value.context.get("error") == "timeout"


def test_get_twilio_verify_provider_configured_and_unconfigured(settings: Settings) -> None:
    configured = settings.model_copy(
        update={
            "TWILIO_ACCOUNT_SID": "AC123",
            "TWILIO_AUTH_TOKEN": "token123",
            "TWILIO_VERIFY_SERVICE_SID": "VA123",
        }
    )
    provider = get_twilio_verify_provider(configured)
    assert isinstance(provider, TwilioVerifyProvider)

    unconfigured = settings.model_copy(
        update={
            "TWILIO_ACCOUNT_SID": "AC123",
            "TWILIO_AUTH_TOKEN": "token123",
            "TWILIO_VERIFY_SERVICE_SID": None,
        }
    )
    assert get_twilio_verify_provider(unconfigured) is None


def test_settings_production_requires_twilio_verify_creds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("OTP_PROVIDER", "twilio_verify")
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", "AC123")
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "token123")
    monkeypatch.setenv("TWILIO_API_KEY_SID", "")
    monkeypatch.setenv("TWILIO_API_KEY_SECRET", "")
    monkeypatch.setenv("TWILIO_VERIFY_SERVICE_SID", "   ")
    monkeypatch.setenv("DEV_STATIC_OTP", "")
    monkeypatch.setenv("STORAGE_PROVIDER", "local")

    with pytest.raises(ValidationError, match="TWILIO_VERIFY_SERVICE_SID"):
        Settings()

    monkeypatch.setenv("TWILIO_VERIFY_SERVICE_SID", "VA123")
    prod_settings = Settings()
    assert prod_settings.TWILIO_VERIFY_SERVICE_SID == "VA123"

    # Mismatched partial API key fails in any environment
    monkeypatch.setenv("TWILIO_API_KEY_SID", "SK123")
    monkeypatch.setenv("TWILIO_API_KEY_SECRET", "")
    with pytest.raises(ValidationError, match="TWILIO_API_KEY_SECRET"):
        Settings()

    # API Key + Verify SID succeeds in production without Account SID or Auth Token
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", "")
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "")
    monkeypatch.setenv("TWILIO_API_KEY_SID", "SK123")
    monkeypatch.setenv("TWILIO_API_KEY_SECRET", "secret123")
    api_key_prod = Settings()
    assert api_key_prod.TWILIO_API_KEY_SID == "SK123"


@pytest.mark.asyncio
async def test_twilio_verify_provider_uses_api_key_basic_auth() -> None:
    import base64

    seen_auth_headers: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth_headers.append(request.headers["Authorization"])
        if request.url.path.endswith("/Verifications"):
            return httpx.Response(201, json={"sid": "VE123", "status": "pending"})
        return httpx.Response(200, json={"sid": "VE123", "status": "approved", "valid": True})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        provider = TwilioVerifyProvider(
            verify_service_sid="VA123",
            api_key_sid="SK123",
            api_key_secret="secret123",
            client=client,
        )
        await provider.start_verification(to=CANONICAL_PHONE, channel="whatsapp")
        assert await provider.check_verification(to=CANONICAL_PHONE, code="123456") is True

    assert len(seen_auth_headers) == 2
    for header in seen_auth_headers:
        assert header.startswith("Basic ")
        decoded = base64.b64decode(header.removeprefix("Basic ")).decode("utf-8")
        assert decoded == "SK123:secret123"


def test_get_twilio_verify_provider_prefers_api_key_over_auth_token(settings: Settings) -> None:
    s = settings.model_copy(
        update={
            "TWILIO_VERIFY_SERVICE_SID": "VA123",
            "TWILIO_ACCOUNT_SID": "AC_OLD",
            "TWILIO_AUTH_TOKEN": "old_token",
            "TWILIO_API_KEY_SID": "SK_NEW",
            "TWILIO_API_KEY_SECRET": "new_secret",
        }
    )
    provider = get_twilio_verify_provider(s)
    assert isinstance(provider, TwilioVerifyProvider)
    assert provider._auth == ("SK_NEW", "new_secret")

    s_only_api_key = settings.model_copy(
        update={
            "TWILIO_VERIFY_SERVICE_SID": "VA123",
            "TWILIO_ACCOUNT_SID": None,
            "TWILIO_AUTH_TOKEN": None,
            "TWILIO_API_KEY_SID": "SK_ONLY",
            "TWILIO_API_KEY_SECRET": "only_secret",
        }
    )
    provider_only_key = get_twilio_verify_provider(s_only_api_key)
    assert isinstance(provider_only_key, TwilioVerifyProvider)
    assert provider_only_key._auth == ("SK_ONLY", "only_secret")


@pytest.mark.asyncio
async def test_twilio_sms_provider_uses_api_key_basic_auth_with_account_sid_url() -> None:
    import base64

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/2010-04-01/Accounts/AC123/Messages.json"
        decoded = base64.b64decode(request.headers["Authorization"].removeprefix("Basic ")).decode(
            "utf-8"
        )
        assert decoded == "SK123:secret123"
        return httpx.Response(201, json={"sid": "SM123"})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        provider = TwilioSMSProvider(
            account_sid="AC123",
            from_number="+1234567890",
            api_key_sid="SK123",
            api_key_secret="secret123",
            client=client,
        )
        await provider.send_sms(CANONICAL_PHONE, "Hello via API key")


def test_get_sms_provider_twilio_with_api_key_without_auth_token(settings: Settings) -> None:
    s = settings.model_copy(
        update={
            "SMS_PROVIDER": "twilio",
            "TWILIO_ACCOUNT_SID": "AC123",
            "TWILIO_AUTH_TOKEN": None,
            "TWILIO_FROM_NUMBER": "+1234567890",
            "TWILIO_API_KEY_SID": "SK123",
            "TWILIO_API_KEY_SECRET": "secret123",
        }
    )
    provider = get_sms_provider(s)
    assert isinstance(provider, TwilioSMSProvider)
    assert provider._auth == ("SK123", "secret123")


# ─── Week 7: Firebase FCM, Push Tokens, In-App Store, SSE & Triggers ──────────


@pytest.mark.asyncio
async def test_fcm_push_provider_success_and_error_mapping(
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
) -> None:
    from app.core.exceptions import PushDispatchError
    from app.modules.notifications.push import (
        FCMPushProvider,
        UnregisteredPushTokenError,
        get_push_provider,
    )
    from firebase_admin import exceptions as firebase_exceptions
    from firebase_admin import messaging as firebase_messaging

    with pytest.raises(PushDispatchError):
        FCMPushProvider(credentials_path="   ")

    fake_app = object()
    monkeypatch.setattr(
        "app.modules.notifications.push._get_or_init_firebase_app",
        lambda _path: fake_app,
    )

    captured: list[tuple[object, bool, object]] = []

    def fake_send(msg: object, dry_run: bool = False, app: object = None) -> str:
        captured.append((msg, dry_run, app))
        return "projects/test/messages/123"

    monkeypatch.setattr(firebase_messaging, "send", fake_send)

    fcm_settings = settings.model_copy(
        update={"PUSH_PROVIDER": "fcm", "FIREBASE_CREDENTIALS_JSON": "/tmp/fake-sa.json"}
    )
    provider = get_push_provider(fcm_settings)
    assert isinstance(provider, FCMPushProvider)

    await provider.send_push(
        token="fcm_token_abcdef123456",
        title="Job Offer",
        body="New urgent plumbing job",
        data={"booking_id": "abc"},
    )
    assert len(captured) == 1
    assert captured[0][1] is False
    assert captured[0][2] is fake_app

    # UnregisteredError -> UnregisteredPushTokenError
    def raise_unregistered(*_args: object, **_kwargs: object) -> str:
        raise firebase_messaging.UnregisteredError("Requested entity was not found.")

    monkeypatch.setattr(firebase_messaging, "send", raise_unregistered)
    with pytest.raises(UnregisteredPushTokenError):
        await provider.send_push(token="fcm_token_dead_12345", title="T", body="B")

    # SenderIdMismatchError -> UnregisteredPushTokenError
    def raise_mismatch(*_args: object, **_kwargs: object) -> str:
        raise firebase_messaging.SenderIdMismatchError("Mismatched sender")

    monkeypatch.setattr(firebase_messaging, "send", raise_mismatch)
    with pytest.raises(UnregisteredPushTokenError):
        await provider.send_push(token="fcm_token_mismatch_12", title="T", body="B")

    # Generic FirebaseError -> PushDispatchError
    def raise_generic(*_args: object, **_kwargs: object) -> str:
        raise firebase_exceptions.InternalError("FCM internal 500")

    monkeypatch.setattr(firebase_messaging, "send", raise_generic)
    with pytest.raises(PushDispatchError):
        await provider.send_push(token="fcm_token_err_123456", title="T", body="B")


@pytest.mark.asyncio
async def test_inline_dispatcher_prunes_unregistered_push_token() -> None:
    from app.modules.notifications.dispatcher import DispatchPayload, InlineDispatcher
    from app.modules.notifications.push import UnregisteredPushTokenError
    from app.modules.notifications.registry import EventClass
    from app.modules.notifications.schemas import NotificationContent
    from fastapi import BackgroundTasks

    class DeadTokenPushProvider:
        async def send_push(
            self,
            token: str,
            title: str,
            body: str,
            data: dict[str, str] | None = None,
        ) -> None:
            raise UnregisteredPushTokenError(context={"token": token})

    pruned: list[str] = []

    async def on_unregistered(token: str) -> None:
        pruned.append(token)

    bg = BackgroundTasks()
    dispatcher = InlineDispatcher(
        sms_provider=MockSMSProvider(),
        email_provider=MockEmailProvider(),
        push_provider=DeadTokenPushProvider(),
        background_tasks=bg,
        on_unregistered_token=on_unregistered,
    )

    payload = DispatchPayload(
        user_id=uuid.uuid4(),
        channel="push",
        event_type="booking.offer",
        event_class=EventClass.PREFERENTIAL,
        recipient="dead_fcm_token_999999",
        content=NotificationContent(title="Offer", body="Job nearby"),
    )
    res = await dispatcher.dispatch(payload)
    assert res.status == "queued"
    await bg()
    assert pruned == ["dead_fcm_token_999999"]

    # Inline strict mode also invokes callback before re-raising
    strict_payload = DispatchPayload(
        user_id=uuid.uuid4(),
        channel="push",
        event_type="payment.received",
        event_class=EventClass.TRANSACTIONAL,
        recipient="dead_fcm_token_strict",
        content=NotificationContent(title="Paid", body="Confirmed"),
    )
    with pytest.raises(UnregisteredPushTokenError):
        await dispatcher.dispatch(strict_payload)
    assert pruned == ["dead_fcm_token_999999", "dead_fcm_token_strict"]


@pytest.mark.asyncio
async def test_push_token_crud_and_in_app_inbox_methods() -> None:
    from app.core.exceptions import NotificationNotFoundError
    from app.modules.notifications.model import Notification, PushToken
    from app.modules.notifications.schemas import (
        RegisterPushTokenRequest,
        UnregisterPushTokenRequest,
    )

    uid = uuid.uuid4()
    now = datetime.now(UTC)
    db = _make_mock_db()
    db.get.return_value = _make_user(uid)

    service = NotificationService(db=db)

    # Register push token (upsert returning PushToken)
    token_row = PushToken(
        id=uuid.uuid4(),
        user_id=uid,
        token="fcm_web_token_1234567890",
        platform="web",
        is_active=True,
        last_seen_at=now,
        created_at=now,
        updated_at=now,
    )
    upsert_result = MagicMock()
    upsert_result.scalar_one.return_value = token_row
    db.execute.return_value = upsert_result

    reg = await service.register_push_token(
        uid,
        RegisterPushTokenRequest(token="fcm_web_token_1234567890", platform="web"),
    )
    assert reg.user_id == uid
    assert reg.platform == "web"
    assert reg.is_active is True
    db.commit.assert_awaited()

    # List push tokens
    list_tokens_res = MagicMock()
    list_tokens_res.scalars.return_value.all.return_value = [token_row]
    db.execute.return_value = list_tokens_res
    tokens = await service.list_push_tokens(uid)
    assert len(tokens) == 1
    assert tokens[0].id == token_row.id

    # Unregister push token
    from sqlalchemy import CursorResult

    unreg_res = MagicMock(spec=CursorResult)
    unreg_res.rowcount = 1
    db.execute.return_value = unreg_res
    unreg = await service.unregister_push_token(
        uid,
        UnregisterPushTokenRequest(token="fcm_web_token_1234567890"),
    )
    assert unreg.removed is True

    # List notifications with unread_count
    notif_row = Notification(
        id=uuid.uuid4(),
        user_id=uid,
        event_type="booking.accepted",
        title="Helper Accepted",
        body="Your helper is confirmed.",
        data={"booking_id": str(uuid.uuid4())},
        read_at=None,
        created_at=now,
        updated_at=now,
    )
    unread_count_res = MagicMock()
    unread_count_res.scalar_one.return_value = 3
    total_res = MagicMock()
    total_res.scalar_one.return_value = 3
    items_res = MagicMock()
    items_res.scalars.return_value.all.return_value = [notif_row]
    db.execute.side_effect = [unread_count_res, total_res, items_res]

    inbox = await service.list_notifications(uid, unread_only=True, page=1, page_size=10)
    assert inbox.unread_count == 3
    assert inbox.total == 3
    assert len(inbox.items) == 1
    assert inbox.items[0].event_type == "booking.accepted"

    # Mark single notification read
    db.execute.side_effect = None
    db.execute.return_value = _scalar_one_or_none_result(notif_row)
    marked = await service.mark_notification_read(uid, notif_row.id)
    assert marked.read_at is not None

    # Mark missing notification -> NotificationNotFoundError
    db.execute.return_value = _scalar_one_or_none_result(None)
    with pytest.raises(NotificationNotFoundError):
        await service.mark_notification_read(uid, uuid.uuid4())

    # Mark all read
    mark_all_res = MagicMock(spec=CursorResult)
    mark_all_res.rowcount = 5
    db.execute.return_value = mark_all_res
    bulk = await service.mark_all_read(uid)
    assert bulk.marked_count == 5


@pytest.mark.asyncio
async def test_notify_user_persists_publishes_sse_and_fans_out_multi_device_push() -> None:
    import asyncio
    import json

    import fakeredis.aioredis as fakeredis
    from app.modules.notifications.push import MockPushProvider
    from app.modules.notifications.stream import (
        consume_stream_ticket,
        issue_stream_ticket,
        notification_event_generator,
    )

    uid = uuid.uuid4()
    db = _make_mock_db()
    redis_client = fakeredis.FakeRedis(decode_responses=False)
    mock_push = MockPushProvider()

    # 1. Preference enabled (None -> default True) + 2 active push tokens
    pref_res = _scalar_one_or_none_result(None)
    tokens_res = MagicMock()
    tokens_res.scalars.return_value.all.return_value = [
        "fcm_web_device_token_1111",
        "fcm_ios_device_token_2222",
    ]
    db.execute.side_effect = [pref_res, tokens_res]

    service = NotificationService(
        push_provider=mock_push,
        db=db,
        redis_client=redis_client,
    )

    # Single-use SSE ticket
    ticket, ttl = await issue_stream_ticket(redis_client, uid)
    assert ttl == 30
    resolved_uid = await consume_stream_ticket(redis_client, ticket)
    assert resolved_uid == uid

    # Second consume must fail
    from app.core.exceptions import InvalidNotificationStreamTicketError

    with pytest.raises(InvalidNotificationStreamTicketError):
        await consume_stream_ticket(redis_client, ticket)

    # Subscribe SSE generator and publish via notify_user
    disconnected = False

    async def is_disconnected() -> bool:
        return disconnected

    gen = notification_event_generator(
        redis_client=redis_client,
        user_id=uid,
        is_disconnected=is_disconnected,
        heartbeat_seconds=60.0,
        poll_timeout_seconds=0.05,
    )
    first_chunk = await anext(gen)
    assert first_chunk == ": connected\n\n"

    persisted = await service.notify_user(
        user_id=uid,
        event_type="booking.accepted",
        title="Helper Accepted",
        body="A helper accepted your booking.",
        data={"booking_id": "b-123"},
        send_push=True,
        commit=True,
    )
    assert persisted is not None
    assert persisted.title == "Helper Accepted"
    assert len(mock_push.sent_pushes) == 2
    assert {p["token"] for p in mock_push.sent_pushes} == {
        "fcm_web_device_token_1111",
        "fcm_ios_device_token_2222",
    }

    sse_frame = await asyncio.wait_for(anext(gen), timeout=2.0)
    assert "event: notification\n" in sse_frame
    assert f"id: {persisted.id}\n" in sse_frame
    data_line = next(line for line in sse_frame.splitlines() if line.startswith("data: "))
    decoded = json.loads(data_line.removeprefix("data: "))
    assert decoded["event_type"] == "booking.accepted"

    disconnected = True
    await gen.aclose()
    await redis_client.aclose()


@pytest.mark.asyncio
async def test_notify_user_send_push_false_skips_push_for_online_chat() -> None:
    from app.modules.notifications.push import MockPushProvider

    uid = uuid.uuid4()
    db = _make_mock_db()
    mock_push = MockPushProvider()
    service = NotificationService(push_provider=mock_push, db=db)

    persisted = await service.notify_user(
        user_id=uid,
        event_type="message.received",
        title="New Message",
        body="On my way!",
        send_push=False,
        commit=True,
    )
    assert persisted is not None
    assert mock_push.sent_pushes == []


@pytest.mark.asyncio
async def test_messaging_service_triggers_push_only_when_recipient_offline() -> None:
    import fakeredis.aioredis as fakeredis
    from app.modules.bookings.model import Booking
    from app.modules.messaging.manager import presence_key, presence_set_key
    from app.modules.messaging.service import MessagingService

    customer_id = uuid.uuid4()
    helper_id = uuid.uuid4()
    booking_id = uuid.uuid4()
    booking = Booking(
        id=booking_id,
        customer_id=customer_id,
        helper_id=helper_id,
        category_id=uuid.uuid4(),
        status="accepted",
        address="12 Admiralty Way, Lekki",
        latitude=6.44,
        longitude=3.47,
    )

    redis_client = fakeredis.FakeRedis(decode_responses=False)
    notif_mock = MagicMock()
    notif_mock.notify_user = AsyncMock()

    service = MessagingService(
        db=_make_mock_db(),
        redis_client=redis_client,
        notification_service=notif_mock,
    )

    # Recipient offline -> send_push=True
    await service._notify_message_received(
        booking=booking,
        sender_id=customer_id,
        message_id=uuid.uuid4(),
        preview="Hello, are you close?",
    )
    notif_mock.notify_user.assert_awaited_once()
    first_call_args = notif_mock.notify_user.await_args
    assert first_call_args is not None
    assert first_call_args.kwargs["user_id"] == helper_id
    assert first_call_args.kwargs["send_push"] is True

    # Mark helper online in Redis -> send_push=False
    notif_mock.notify_user.reset_mock()
    await redis_client.set(presence_key(helper_id, "conn-1"), "1", ex=60)
    await redis_client.sadd(presence_set_key(helper_id), "conn-1")

    await service._notify_message_received(
        booking=booking,
        sender_id=customer_id,
        message_id=uuid.uuid4(),
        preview="See you soon!",
    )
    notif_mock.notify_user.assert_awaited_once()
    call_args = notif_mock.notify_user.await_args
    assert call_args is not None
    assert call_args.kwargs["send_push"] is False
    await redis_client.aclose()


@pytest.mark.asyncio
async def test_notifications_http_endpoints_and_sse_headers() -> None:
    import fakeredis.aioredis as fakeredis
    from app.core.exceptions import register_exception_handlers
    from app.core.security import TokenPayload, get_current_user
    from app.db.redis import get_redis
    from app.modules.notifications.router import router as notifications_router
    from app.modules.notifications.schemas import (
        MarkAllReadResponse,
        NotificationItemResponse,
        NotificationStreamTicketResponse,
        PaginatedNotificationsResponse,
        PushTokenResponse,
        UnregisterPushTokenResponse,
    )
    from app.modules.notifications.service import get_notification_service
    from app.modules.users.router import _get_notification_service as users_get_notif
    from app.modules.users.router import router as users_router
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    uid = uuid.uuid4()
    now = datetime.now(UTC)
    notif_id = uuid.uuid4()
    redis_client = fakeredis.FakeRedis(decode_responses=False)

    mock_service = MagicMock()
    mock_service.register_push_token = AsyncMock(
        return_value=PushTokenResponse(
            id=uuid.uuid4(),
            user_id=uid,
            platform="web",
            is_active=True,
            last_seen_at=now,
            created_at=now,
        )
    )
    mock_service.unregister_push_token = AsyncMock(
        return_value=UnregisterPushTokenResponse(removed=True)
    )
    mock_service.list_notifications = AsyncMock(
        return_value=PaginatedNotificationsResponse(
            items=[],
            total=0,
            unread_count=2,
            page=1,
            page_size=20,
        )
    )
    mock_service.mark_notification_read = AsyncMock(
        return_value=NotificationItemResponse(
            id=notif_id,
            user_id=uid,
            event_type="booking.completed",
            title="Done",
            body="Rate helper",
            read_at=now,
            created_at=now,
        )
    )
    mock_service.mark_all_read = AsyncMock(return_value=MarkAllReadResponse(marked_count=2))
    mock_service.issue_stream_ticket = AsyncMock(
        return_value=NotificationStreamTicketResponse(ticket="tok123", expires_in_seconds=30)
    )

    test_app = FastAPI()
    register_exception_handlers(test_app)
    test_app.include_router(notifications_router, prefix="/api/v1/notifications")
    test_app.include_router(users_router, prefix="/api/v1/users")
    test_app.dependency_overrides[get_current_user] = lambda: TokenPayload(
        sub=str(uid),
        role="customer",
        type="access",
        exp=now + timedelta(hours=1),
        iat=now,
    )
    test_app.dependency_overrides[get_notification_service] = lambda: mock_service
    test_app.dependency_overrides[users_get_notif] = lambda: mock_service
    test_app.dependency_overrides[get_redis] = lambda: redis_client

    async with AsyncClient(transport=ASGITransport(app=test_app), base_url="http://test") as ac:
        put_res = await ac.put(
            "/api/v1/users/me/fcm-token",
            json={"token": "fcm_pwa_token_12345678", "platform": "web"},
        )
        assert put_res.status_code == 200
        assert put_res.json()["platform"] == "web"

        del_res = await ac.request(
            "DELETE",
            "/api/v1/users/me/fcm-token",
            json={"token": "fcm_pwa_token_12345678"},
        )
        assert del_res.status_code == 200
        assert del_res.json() == {"removed": True}

        list_res = await ac.get("/api/v1/notifications?unread_only=true")
        assert list_res.status_code == 200
        assert list_res.json()["unread_count"] == 2

        read_res = await ac.post(f"/api/v1/notifications/{notif_id}/read")
        assert read_res.status_code == 200

        read_all_res = await ac.post("/api/v1/notifications/read-all")
        assert read_all_res.status_code == 200
        assert read_all_res.json() == {"marked_count": 2}

        ticket_res = await ac.post("/api/v1/notifications/stream-ticket")
        assert ticket_res.status_code == 200
        assert ticket_res.json()["ticket"] == "tok123"

    await redis_client.aclose()
