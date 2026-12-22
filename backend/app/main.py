"""UrgentHelp FastAPI application entry point."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware

from app.core.config import get_settings
from app.core.exceptions import register_exception_handlers
from app.core.logging import configure_logging
from app.core.middleware import RequestTimingMiddleware
from app.db.redis import close_redis
from app.db.session import close_db, init_db
from app.modules.admin.router import router as admin_router

# --- Module routers (import as each module is built) ---
from app.modules.auth.router import router as auth_router
from app.modules.bookings.router import router as bookings_router
from app.modules.categories.router import router as categories_router
from app.modules.geo.router import router as geo_router
from app.modules.helpers.router import router as helpers_router
from app.modules.messaging.manager import get_connection_manager
from app.modules.messaging.router import router as messaging_router
from app.modules.notifications.router import router as notifications_router
from app.modules.payments.router import router as payments_router
from app.modules.reviews.router import router as reviews_router
from app.modules.tracking.manager import get_tracking_manager
from app.modules.tracking.router import router as tracking_router
from app.modules.tracking.router import ws_router as tracking_ws_router
from app.modules.users.router import router as users_router

settings = get_settings()
logger = structlog.get_logger(__name__)

OPENAPI_TAGS: list[dict[str, str]] = [
    {
        "name": "Auth",
        "description": (
            "Phone validation, customer/helper registration, password login, OTP/email "
            "verification, JWT refresh/logout, and verified-email password recovery."
        ),
    },
    {
        "name": "Users",
        "description": (
            "Authenticated user profile management, profile photo upload, email verification, "
            "FCM push token registration, and government ID KYC submission."
        ),
    },
    {
        "name": "Helpers",
        "description": (
            "Dual-role helper activation, skills/radius/availability management, NUBAN payout "
            "bank verification, helper job queue, nearby discovery, and public helper reviews."
        ),
    },
    {
        "name": "Categories",
        "description": "Public catalog of active local-service categories and base NGN pricing.",
    },
    {
        "name": "Bookings",
        "description": (
            "Full booking lifecycle: create with AI price recommendation, auto/manual AI matching, "
            "InDrive 1-round ±30% counter-offer negotiation, accept/decline, escrow-gated en-route "
            "and start, two-step completion (helper mark-done -> customer confirm or 12h "
            "auto-settle), price-locked no-show rematch, disputes, reschedule, and cancellation."
        ),
    },
    {
        "name": "Payments",
        "description": (
            "Direct per-booking Paystack escrow checkout (customer-borne checkout fee in integer "
            "kobo), HMAC-SHA512 webhook handler, 90/10 split payouts, and automatic refunds."
        ),
    },
    {
        "name": "Messaging",
        "description": (
            "Per-booking real-time chat via WebSocket (single-use 30s Redis ticket) and REST "
            "fallbacks, private image attachments, read receipts, and 7-day post-close archiving."
        ),
    },
    {
        "name": "Tracking",
        "description": (
            "Live helper GPS tracking and route/ETA streaming via WebSocket (single-use 30s "
            "ticket), active while a booking is in `en_route` status."
        ),
    },
    {
        "name": "Geo",
        "description": "Stateless reverse-geocoding preview and road-route/ETA computation.",
    },
    {
        "name": "Notifications",
        "description": (
            "In-app notification inbox, read markers, live SSE stream (single-use 30s ticket), "
            "FCM push token listing, and per-channel notification preferences."
        ),
    },
    {
        "name": "Reviews",
        "description": (
            "Post-completion customer-to-helper 1-5 star ratings (14-day window) that "
            "automatically recalculate helper average ratings and trust scores."
        ),
    },
    {
        "name": "Admin",
        "description": (
            "Admin-only dashboard APIs for user suspension/activation, KYC verification review, "
            "service category CRUD, dispute resolution, and booking overview/stats."
        ),
    },
    {
        "name": "Health",
        "description": "Liveness probe and API version metadata.",
    },
]

API_DESCRIPTION = (
    "Backend REST, WebSocket, and Server-Sent Events (SSE) API for the **UrgentHelp** "
    "local-services marketplace.\n\n"
    "### Conventions\n"
    "- **Authentication:** Pass `Authorization: Bearer <access_token>` on protected routes. "
    "WebSockets (`/messages/ws/{booking_id}`, `/ws/tracking/{booking_id}`) and SSE "
    "(`/notifications/stream`) use single-use 30-second Redis tickets minted via their "
    "respective `POST .../ticket` endpoints.\n"
    "- **Phone Numbers:** Nigerian phone numbers (`080...`, `+234...`, `234...`) are "
    "normalized automatically to canonical `234XXXXXXXXXX`.\n"
    "- **Payments & Escrow:** Direct per-booking Paystack checkout with integer kobo "
    "precision (`amount_kobo`, `customer_fee_kobo`, `total_charged_kobo`). Helpers require "
    "escrow payment (`402 PAYMENT_REQUIRED`) before heading `en_route`; payout releases when "
    "the customer confirms completion (or automatically after 12h).\n"
    '- **Errors:** All domain errors return a uniform JSON envelope: `{"code": "...", '
    '"detail": "...", "path": "..."}`.'
)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Manage application startup and shutdown lifecycle."""
    configure_logging()
    logger.info("UrgentHelp_api_starting", environment=settings.ENVIRONMENT)
    await init_db()
    yield
    await get_connection_manager().shutdown()
    await get_tracking_manager().shutdown()
    await close_db()
    await close_redis()
    logger.info("UrgentHelp_api_shutdown")


def create_application() -> FastAPI:
    """Application factory — creates and configures the FastAPI app."""
    # Explicit type annotation so Pyright strict mode can fully resolve all
    # downstream calls (register_exception_handlers, include_router, etc.)
    application: FastAPI = FastAPI(
        title="UrgentHelp API",
        description=API_DESCRIPTION,
        version="0.1.0",
        openapi_tags=OPENAPI_TAGS,
        # Disable docs in production
        docs_url="/docs" if settings.ENVIRONMENT != "production" else None,
        redoc_url="/redoc" if settings.ENVIRONMENT != "production" else None,
        openapi_url="/openapi.json" if settings.ENVIRONMENT != "production" else None,
        lifespan=lifespan,
    )

    # --- Middleware (order matters: outermost = last added) ---
    application.add_middleware(
        CORSMiddleware,
        allow_origins=(
            settings.CORS_ORIGINS
            if isinstance(settings.CORS_ORIGINS, list)
            else [settings.CORS_ORIGINS]
        ),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    application.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=(
            settings.ALLOWED_HOSTS
            if isinstance(settings.ALLOWED_HOSTS, list)
            else [settings.ALLOWED_HOSTS]
        ),
    )
    # Added last so it wraps the whole stack and measures end-to-end duration.
    application.add_middleware(RequestTimingMiddleware)

    # --- Exception handlers ---
    register_exception_handlers(application)

    # --- API Routers ---
    api_prefix = "/api/v1"
    application.include_router(auth_router, prefix=f"{api_prefix}/auth", tags=["Auth"])
    application.include_router(users_router, prefix=f"{api_prefix}/users", tags=["Users"])
    application.include_router(geo_router, prefix=f"{api_prefix}/geo", tags=["Geo"])
    application.include_router(helpers_router, prefix=f"{api_prefix}/helpers", tags=["Helpers"])
    application.include_router(bookings_router, prefix=f"{api_prefix}/bookings", tags=["Bookings"])
    application.include_router(
        categories_router, prefix=f"{api_prefix}/categories", tags=["Categories"]
    )
    application.include_router(payments_router, prefix=f"{api_prefix}/payments", tags=["Payments"])
    application.include_router(
        messaging_router, prefix=f"{api_prefix}/messages", tags=["Messaging"]
    )
    application.include_router(tracking_router, prefix=f"{api_prefix}/tracking", tags=["Tracking"])
    application.include_router(
        tracking_ws_router, prefix=f"{api_prefix}/ws/tracking", tags=["Tracking"]
    )
    application.include_router(reviews_router, prefix=f"{api_prefix}/reviews", tags=["Reviews"])
    application.include_router(
        notifications_router,
        prefix=f"{api_prefix}/notifications",
        tags=["Notifications"],
    )
    application.include_router(admin_router, prefix=f"{api_prefix}/admin", tags=["Admin"])

    @application.get("/health", tags=["Health"])
    async def health_check() -> dict[str, str]:
        return {"status": "ok", "version": "0.1.0"}

    return application


app = create_application()
