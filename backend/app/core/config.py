"""Application settings — validated at startup via Pydantic Settings.

All environment variables are typed and required. The app will refuse to start
if any required variable is missing or malformed. No silent failures.
"""

from functools import lru_cache
from pathlib import Path
from typing import Literal, Self

from pydantic import AnyHttpUrl, Field, PostgresDsn, RedisDsn, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Resolve .env relative to this file (backend/.env), not the process CWD, so the
# app starts correctly whether uvicorn is launched from the repo root or backend/.
_BACKEND_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(_BACKEND_ROOT / ".env", Path(".env")),
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="forbid",  # crash if unknown env vars are passed — no silent misconfig
    )

    # ── Runtime ──────────────────────────────────────────────────────────────
    ENVIRONMENT: Literal["development", "staging", "production", "test"] = "development"
    PORT: int = Field(default=8000, ge=1, le=65535)
    DEBUG: bool = False

    # ── Database ─────────────────────────────────────────────────────────────
    DATABASE_URL: PostgresDsn
    DATABASE_POOL_SIZE: int = Field(default=10, ge=1, le=100)
    DATABASE_MAX_OVERFLOW: int = Field(default=20, ge=0, le=100)

    # ── Redis ─────────────────────────────────────────────────────────────────
    REDIS_URL: RedisDsn

    # ── Auth / JWT ────────────────────────────────────────────────────────────
    JWT_ACCESS_SECRET: str = Field(min_length=32)
    JWT_REFRESH_SECRET: str = Field(min_length=32)
    JWT_ACCESS_EXPIRE_MINUTES: int = Field(default=30, ge=5)
    JWT_REFRESH_EXPIRE_DAYS: int = Field(default=30, ge=1)
    OTP_EXPIRE_MINUTES: int = Field(default=10, ge=1)
    OTP_COOLDOWN_SECONDS: int = Field(default=60, ge=1)
    OTP_MAX_REQUESTS_PER_WINDOW: int = Field(default=3, ge=1)
    OTP_RATE_LIMIT_WINDOW_MINUTES: int = Field(default=10, ge=1)
    DEV_STATIC_OTP: str | None = Field(default=None, pattern=r"^\d{6}$")

    # ── CORS / Hosts ──────────────────────────────────────────────────────────
    CORS_ORIGINS: list[str] | str = []
    ALLOWED_HOSTS: list[str] | str = ["*"]

    # ── Paystack ──────────────────────────────────────────────────────────────
    PAYMENT_PROVIDER: Literal["mock", "paystack"] = "mock"
    PAYSTACK_SECRET_KEY: str
    PAYSTACK_PUBLIC_KEY: str | None = None
    PAYSTACK_WEBHOOK_SECRET: str | None = None
    PAYSTACK_BASE_URL: AnyHttpUrl = AnyHttpUrl("https://api.paystack.co")
    PAYSTACK_BANKS_CACHE_TTL_SECONDS: int = Field(default=86_400, ge=60)
    # Dev/staging only: keep real Paystack checkout while simulating outbound Transfers
    # (useful on Starter Business test accounts where Paystack blocks /transfer).
    PAYSTACK_MOCK_TRANSFERS: bool = False

    # ── AWS S3 / Object Storage ───────────────────────────────────────────────
    STORAGE_PROVIDER: Literal["s3", "local", "memory"] = "local"
    LOCAL_STORAGE_DIR: str = "./storage"
    AWS_ACCESS_KEY_ID: str | None = None
    AWS_SECRET_ACCESS_KEY: str | None = None
    AWS_S3_BUCKET: str | None = None
    AWS_S3_REGION: str = "us-east-1"
    AWS_S3_ENDPOINT_URL: AnyHttpUrl | None = None  # set for Cloudflare R2
    S3_PRESIGNED_URL_EXPIRE_SECONDS: int = Field(default=900, ge=60, le=86400)

    # ── Firebase (Push Notifications) ─────────────────────────────────────────
    PUSH_PROVIDER: Literal["mock", "fcm"] = "mock"
    FIREBASE_CREDENTIALS_JSON: str  # path to service account JSON file

    # ── Geocoding / Google Maps ──────────────────────────────────────────────
    GEOCODING_PROVIDER: Literal["nominatim", "google", "mock"] = "nominatim"
    GEOCODING_TIMEOUT_SECONDS: float = Field(default=6.0, gt=0.1, le=30.0)
    GEOCODING_USER_AGENT: str = "UrgentHelp/0.1 (support@urgenthelp.com)"
    GEOCODING_CACHE_TTL_SECONDS: int = Field(default=2_592_000, ge=60)
    GEOCODING_RATE_LIMIT_PER_MINUTE: int = Field(default=15, ge=1)
    GOOGLE_MAPS_API_KEY: str | None = None

    # ── Routing (OSRM) ───────────────────────────────────────────────────────
    ROUTING_PROVIDER: Literal["osrm", "mock"] = "osrm"
    OSRM_BASE_URL: AnyHttpUrl = AnyHttpUrl("https://router.project-osrm.org")
    ROUTING_TIMEOUT_SECONDS: float = Field(default=5.0, gt=0.1, le=30.0)
    ROUTING_CACHE_TTL_SECONDS: int = Field(default=300, ge=5)
    ROUTING_RATE_LIMIT_PER_MINUTE: int = Field(default=30, ge=1)

    # ── Email (transactional: password reset, verification, receipts) ─────────
    EMAIL_PROVIDER_API_KEY: str | None = None  # Resend / SendGrid / SES key
    EMAIL_FROM_ADDRESS: str = "no-reply@UrgentHelp.com"
    EMAIL_VERIFICATION_EXPIRE_HOURS: int = Field(default=24, ge=1)
    PASSWORD_RESET_EXPIRE_MINUTES: int = Field(default=30, ge=5, le=120)
    EMAIL_COOLDOWN_SECONDS: int = Field(default=60, ge=1)
    EMAIL_MAX_REQUESTS_PER_WINDOW: int = Field(default=3, ge=1)
    EMAIL_RATE_LIMIT_WINDOW_MINUTES: int = Field(default=10, ge=1)

    # ── SMS / Multi-Provider (Termii, Twilio, Mock) ───────────────────────────
    SMS_PROVIDER: Literal["termii", "twilio", "mock"] = "termii"
    # Termii
    TERMII_API_KEY: str | None = None
    TERMII_SENDER_ID: str = "UrgentHelp"
    TERMII_BASE_URL: AnyHttpUrl = AnyHttpUrl("https://api.ng.termii.com")
    TERMII_CHANNEL: Literal["generic", "dnd", "whatsapp"] = "dnd"
    # Twilio
    TWILIO_ACCOUNT_SID: str | None = None
    TWILIO_AUTH_TOKEN: str | None = None
    TWILIO_API_KEY_SID: str | None = None
    TWILIO_API_KEY_SECRET: str | None = None
    TWILIO_FROM_NUMBER: str | None = None

    # ── OTP Verification (Redis / Twilio Verify v2) ───────────────────────────
    OTP_PROVIDER: Literal["redis", "twilio_verify"] = "redis"
    EMAIL_OTP_PROVIDER: Literal["redis", "twilio_verify"] = "redis"
    TWILIO_VERIFY_SERVICE_SID: str | None = None
    TWILIO_VERIFY_DEFAULT_CHANNEL: Literal["sms", "whatsapp"] = "sms"

    # ── Sentry ────────────────────────────────────────────────────────────────
    SENTRY_DSN: str | None = None

    # ── Platform Config ───────────────────────────────────────────────────────
    COMMISSION_RATE: float = Field(default=0.10, ge=0.0, le=1.0)  # 10%
    MAX_HELPER_MATCH_RADIUS_KM: float = Field(default=20.0, ge=1.0)
    DEFAULT_MATCH_RADIUS_KM: float = Field(default=5.0, ge=1.0)
    BOOKING_CONFLICT_BUFFER_MINUTES: int = Field(default=30, ge=0)
    BOOKING_AUTO_SETTLE_HOURS: int = Field(default=12, ge=1, le=168)
    BOOKING_UNPAID_EXPIRY_MINUTES: int = Field(default=30, ge=1, le=1440)
    BOOKING_NO_SHOW_GRACE_MINUTES: int = Field(default=30, ge=1, le=240)
    BOOKING_STALE_ACCEPTED_NUDGE_MINUTES: int = Field(default=20, ge=1, le=240)
    BOOKING_STALE_IN_PROGRESS_EXTRA_HOURS: float = Field(default=2.0, gt=0.0, le=24.0)
    BOOKING_ON_TIME_GRACE_MINUTES: int = Field(default=15, ge=0, le=120)
    REVIEW_WINDOW_DAYS: int = Field(default=14, ge=1, le=365)

    # ── En-Route Cancellation & Anti-Gaming Policy ────────────────────────────
    EN_ROUTE_CANCEL_HELPER_RATE: float = Field(default=0.20, ge=0.0, le=1.0)
    EN_ROUTE_CANCEL_PLATFORM_RATE: float = Field(default=0.10, ge=0.0, le=1.0)
    EN_ROUTE_CANCEL_GRACE_MINUTES: int = Field(default=3, ge=0, le=60)
    EN_ROUTE_CANCEL_ETA_BUFFER_MINUTES: int = Field(default=15, ge=0, le=180)
    EN_ROUTE_CANCEL_FALLBACK_ETA_MINUTES: int = Field(default=40, ge=5, le=240)
    EN_ROUTE_COMPENSATION_DELAY_HOURS: int = Field(default=2, ge=0, le=168)
    EN_ROUTE_COMPENSATION_MONTHLY_CAP: int = Field(default=2, ge=1, le=50)

    @field_validator("DEV_STATIC_OTP", mode="before")
    @classmethod
    def normalize_dev_static_otp(cls, v: object) -> object:
        if isinstance(v, str) and not v.strip():
            return None
        return v

    @field_validator(
        "TWILIO_ACCOUNT_SID",
        "TWILIO_AUTH_TOKEN",
        "TWILIO_API_KEY_SID",
        "TWILIO_API_KEY_SECRET",
        "TWILIO_FROM_NUMBER",
        "TWILIO_VERIFY_SERVICE_SID",
        "GOOGLE_MAPS_API_KEY",
        "PAYSTACK_PUBLIC_KEY",
        "PAYSTACK_WEBHOOK_SECRET",
        mode="before",
    )
    @classmethod
    def normalize_optional_twilio_strings(cls, v: object) -> object:
        if isinstance(v, str) and not v.strip():
            return None
        return v

    @model_validator(mode="after")
    def validate_dev_static_otp(self) -> Self:
        if self.DEV_STATIC_OTP is not None and self.ENVIRONMENT == "production":
            raise ValueError("DEV_STATIC_OTP cannot be set when ENVIRONMENT is 'production'.")
        return self

    @model_validator(mode="after")
    def validate_twilio_verify_settings(self) -> Self:
        if bool(self.TWILIO_API_KEY_SID) != bool(self.TWILIO_API_KEY_SECRET):
            raise ValueError(
                "Both TWILIO_API_KEY_SID and TWILIO_API_KEY_SECRET must be set together."
            )

        if self.ENVIRONMENT == "production" and (
            self.OTP_PROVIDER == "twilio_verify" or self.EMAIL_OTP_PROVIDER == "twilio_verify"
        ):
            if not self.TWILIO_VERIFY_SERVICE_SID:
                raise ValueError(
                    "TWILIO_VERIFY_SERVICE_SID must be non-empty when Twilio Verify is enabled "
                    "in production."
                )
            has_api_key = bool(self.TWILIO_API_KEY_SID and self.TWILIO_API_KEY_SECRET)
            has_auth_token = bool(self.TWILIO_ACCOUNT_SID and self.TWILIO_AUTH_TOKEN)
            if not has_api_key and not has_auth_token:
                raise ValueError(
                    "Either (TWILIO_API_KEY_SID + TWILIO_API_KEY_SECRET) or "
                    "(TWILIO_ACCOUNT_SID + TWILIO_AUTH_TOKEN) must be set when Twilio Verify "
                    "is enabled in production."
                )
        return self

    @model_validator(mode="after")
    def validate_storage_settings(self) -> Self:
        if self.STORAGE_PROVIDER == "s3":
            missing = [
                name
                for name, val in (
                    ("AWS_ACCESS_KEY_ID", self.AWS_ACCESS_KEY_ID),
                    ("AWS_SECRET_ACCESS_KEY", self.AWS_SECRET_ACCESS_KEY),
                    ("AWS_S3_BUCKET", self.AWS_S3_BUCKET),
                )
                if not isinstance(val, str) or not val.strip()
            ]
            if missing:
                joined = ", ".join(missing)
                raise ValueError(f"{joined} must be non-empty when STORAGE_PROVIDER is 's3'.")
        elif self.STORAGE_PROVIDER == "local" and not self.LOCAL_STORAGE_DIR.strip():
            raise ValueError(
                "LOCAL_STORAGE_DIR must be non-empty when STORAGE_PROVIDER is 'local'."
            )
        elif self.STORAGE_PROVIDER == "memory" and self.ENVIRONMENT == "production":
            raise ValueError(
                "STORAGE_PROVIDER cannot be 'memory' when ENVIRONMENT is 'production'."
            )
        return self

    @model_validator(mode="after")
    def validate_payment_settings(self) -> Self:
        if self.PAYSTACK_MOCK_TRANSFERS and self.ENVIRONMENT == "production":
            raise ValueError(
                "PAYSTACK_MOCK_TRANSFERS cannot be enabled when ENVIRONMENT is 'production'."
            )
        if self.PAYMENT_PROVIDER == "paystack":
            key = self.PAYSTACK_SECRET_KEY.strip()
            if not key or "CHANGE_ME" in key:
                raise ValueError(
                    "PAYSTACK_SECRET_KEY must be set to a real key when "
                    "PAYMENT_PROVIDER is 'paystack'."
                )
        return self

    @model_validator(mode="after")
    def validate_push_settings(self) -> Self:
        if self.PUSH_PROVIDER == "fcm" and not self.FIREBASE_CREDENTIALS_JSON.strip():
            raise ValueError(
                "FIREBASE_CREDENTIALS_JSON must be non-empty when PUSH_PROVIDER is 'fcm'."
            )
        return self

    @model_validator(mode="after")
    def validate_geocoding_settings(self) -> Self:
        if self.GEOCODING_PROVIDER == "google" and not self.GOOGLE_MAPS_API_KEY:
            raise ValueError("GOOGLE_MAPS_API_KEY must be set when GEOCODING_PROVIDER is 'google'.")
        if self.GEOCODING_PROVIDER == "nominatim" and not self.GEOCODING_USER_AGENT.strip():
            raise ValueError(
                "GEOCODING_USER_AGENT must be non-empty when GEOCODING_PROVIDER is 'nominatim'."
            )
        return self

    @model_validator(mode="after")
    def validate_routing_settings(self) -> Self:
        if self.ENVIRONMENT in ("staging", "production"):
            if self.ROUTING_PROVIDER == "mock":
                raise ValueError(
                    "ROUTING_PROVIDER cannot be 'mock' when ENVIRONMENT is 'staging' or "
                    "'production'."
                )
            osrm_host = (self.OSRM_BASE_URL.host or "").rstrip(".").lower()
            if osrm_host == "router.project-osrm.org":
                raise ValueError(
                    "OSRM_BASE_URL cannot point to the public demo server "
                    "'router.project-osrm.org' when ENVIRONMENT is 'staging' or 'production'."
                )
        return self

    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def parse_cors_origins(cls, v: str | list[str]) -> list[str]:
        if isinstance(v, str):
            return [origin.strip() for origin in v.split(",")]
        return v

    @field_validator("ALLOWED_HOSTS", mode="before")
    @classmethod
    def parse_allowed_hosts(cls, v: str | list[str]) -> list[str]:
        if isinstance(v, str):
            return [host.strip() for host in v.split(",")]
        return v

    @property
    def is_production(self) -> bool:
        return self.ENVIRONMENT == "production"

    @property
    def is_testing(self) -> bool:
        return self.ENVIRONMENT == "test"


@lru_cache
def get_settings() -> Settings:
    """Return cached settings instance. Use as a FastAPI dependency."""
    return Settings()
