"""Root pytest configuration — prevent tests from hitting live external providers."""

import os

from app.core.config import get_settings


def _force_mock_providers() -> None:
    os.environ["SMS_PROVIDER"] = "mock"
    os.environ["GEOCODING_PROVIDER"] = "mock"
    os.environ["PAYMENT_PROVIDER"] = "mock"
    os.environ["PAYSTACK_MOCK_TRANSFERS"] = "false"
    os.environ["PUSH_PROVIDER"] = "mock"
    os.environ["OTP_PROVIDER"] = "redis"
    os.environ["EMAIL_OTP_PROVIDER"] = "redis"
    os.environ["DEV_STATIC_OTP"] = ""
    os.environ["ENVIRONMENT"] = "test"
    get_settings.cache_clear()


_force_mock_providers()


def pytest_configure() -> None:
    """Force mock providers during test runs regardless of local .env."""
    _force_mock_providers()
