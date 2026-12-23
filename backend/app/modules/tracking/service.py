"""Tracking business logic — WS tickets, en_route gating, GPS ingestion, route refresh, teardown."""

import math
import secrets
import time
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from itertools import pairwise
from typing import Protocol

import redis.asyncio as aioredis
import structlog
from app.core.exceptions import (
    ForbiddenError,
    InactiveUserError,
    InvalidCoordinatesError,
    InvalidTrackingTicketError,
    TrackingForbiddenFrameError,
    TrackingNotFoundError,
    TrackingRateLimitError,
    TrackingUnavailableError,
    UserNotFoundError,
)
from app.core.geo import haversine_km
from app.core.routing import RoutingService
from app.modules.bookings.model import Booking
from app.modules.tracking.manager import TrackingManager
from app.modules.tracking.schemas import (
    ARRIVAL_PROXIMITY_METERS,
    CachedLocationState,
    CachedRouteState,
    TrackingRole,
    TrackingWsTicketResponse,
    WsGpsPingFrame,
    WsLocationUpdateEvent,
    WsRouteUpdateEvent,
    WsTrackingEndedEvent,
)
from app.modules.users.model import User
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = structlog.get_logger(__name__)

WS_TICKET_TTL_SECONDS: int = 30
GPS_PING_MIN_INTERVAL_SECONDS: float = 2.0
ROUTE_REFRESH_INTERVAL_SECONDS: float = 30.0
OFF_ROUTE_THRESHOLD_METERS: float = 50.0
MAX_ACCEPTED_ACCURACY_METERS: float = 150.0
ACCURACY_DEGRADATION_WINDOW_SECONDS: float = 30.0
_METERS_PER_DEGREE_LAT: float = 111_320.0


def _tracking_ticket_key(ticket: str) -> str:
    return f"tracking:ws_ticket:{ticket}"


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None or dt.utcoffset() is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def distance_to_polyline_meters(
    lat: float,
    lng: float,
    geometry: Sequence[tuple[float, float]],
) -> float:
    """Compute shortest distance in meters from ``(lat, lng)`` to a ``[(lng, lat), ...]`` polyline.

    Uses a local tangent-plane projection centered on ``(lat, lng)`` for point-to-segment
    distances, which is accurate to < 0.01% over urban tracking scales.
    """
    if not geometry:
        return float("inf")
    if len(geometry) == 1:
        only_lng, only_lat = geometry[0]
        return haversine_km(lat, lng, only_lat, only_lng) * 1000.0

    meters_per_deg_lng = _METERS_PER_DEGREE_LAT * math.cos(math.radians(lat))
    min_dist = float("inf")

    for (a_lng, a_lat), (b_lng, b_lat) in pairwise(geometry):
        ax = (a_lng - lng) * meters_per_deg_lng
        ay = (a_lat - lat) * _METERS_PER_DEGREE_LAT
        bx = (b_lng - lng) * meters_per_deg_lng
        by = (b_lat - lat) * _METERS_PER_DEGREE_LAT

        dx = bx - ax
        dy = by - ay
        seg_len_sq = dx * dx + dy * dy
        if seg_len_sq == 0.0:
            dist = math.hypot(ax, ay)
        else:
            t = max(0.0, min(1.0, -(ax * dx + ay * dy) / seg_len_sq))
            cx = ax + t * dx
            cy = ay + t * dy
            dist = math.hypot(cx, cy)

        if dist < min_dist:
            min_dist = dist

    return min_dist


class TrackingLifecycleHook(Protocol):
    """Protocol invoked by BookingService during ``en_route`` entry and exit."""

    async def on_booking_entered_en_route(
        self,
        booking_id: uuid.UUID,
        *,
        latitude: float,
        longitude: float,
        accuracy_m: float | None = None,
        dest_latitude: float | None = None,
        dest_longitude: float | None = None,
    ) -> float | None:
        """Seed Redis location/route snapshot and return initial ETA in seconds if known."""
        ...

    async def on_booking_left_en_route(
        self,
        booking_id: uuid.UUID,
        *,
        reason: str = "booking_started",
    ) -> None:
        """Delete ephemeral tracking keys and publish ``tracking_ended`` to close sockets."""
        ...


async def teardown_booking_tracking(
    booking_id: uuid.UUID,
    *,
    redis_client: aioredis.Redis,
    manager: TrackingManager,
    reason: str = "booking_started",
) -> None:
    """Delete Redis tracking state and broadcast ``tracking_ended`` across all workers."""
    await manager.delete_booking_state(booking_id, redis_client=redis_client)
    await manager.publish_event(
        booking_id,
        WsTrackingEndedEvent(booking_id=booking_id, reason=reason),
        redis_client=redis_client,
    )
    logger.info(
        "tracking_ended",
        booking_id=str(booking_id),
        reason=reason,
    )


class RedisTrackingLifecycleHook:
    """Default ``TrackingLifecycleHook`` backed by Redis and ``TrackingManager``."""

    def __init__(
        self,
        *,
        redis_client: aioredis.Redis,
        manager: TrackingManager,
        routing_service: RoutingService | None = None,
    ) -> None:
        self._redis = redis_client
        self._manager = manager
        self._routing = routing_service

    async def on_booking_entered_en_route(
        self,
        booking_id: uuid.UUID,
        *,
        latitude: float,
        longitude: float,
        accuracy_m: float | None = None,
        dest_latitude: float | None = None,
        dest_longitude: float | None = None,
    ) -> float | None:
        """Seed Redis location (and initial route when available) on ``en_route`` entry."""
        now_utc = datetime.now(UTC)
        state = CachedLocationState(
            latitude=latitude,
            longitude=longitude,
            accuracy_m=accuracy_m,
            updated_at=now_utc,
        )
        await self._manager.set_location(booking_id, state, redis_client=self._redis)
        await self._manager.publish_event(
            booking_id,
            state.to_event(booking_id),
            redis_client=self._redis,
        )

        eta_seconds: float | None = None
        if self._routing is not None and dest_latitude is not None and dest_longitude is not None:
            try:
                route_result = await self._routing.get_route(
                    origin_lat=latitude,
                    origin_lng=longitude,
                    dest_lat=dest_latitude,
                    dest_lng=dest_longitude,
                )
                eta_seconds = route_result.duration_seconds
                route_state = CachedRouteState(
                    geometry=route_result.geometry,
                    distance_meters=route_result.distance_meters,
                    duration_seconds=route_result.duration_seconds,
                    is_fallback=route_result.is_fallback,
                    is_nearby=route_result.distance_meters <= ARRIVAL_PROXIMITY_METERS,
                    refreshed_at=now_utc,
                )
                await self._manager.set_route(booking_id, route_state, redis_client=self._redis)
                await self._manager.publish_event(
                    booking_id,
                    route_state.to_event(booking_id),
                    redis_client=self._redis,
                )
            except Exception as exc:
                logger.warning(
                    "tracking_initial_route_seed_failed",
                    booking_id=str(booking_id),
                    error=str(exc),
                )

        logger.info(
            "tracking_seeded_on_en_route",
            booking_id=str(booking_id),
            eta_seconds=eta_seconds,
        )
        return eta_seconds

    async def on_booking_left_en_route(
        self,
        booking_id: uuid.UUID,
        *,
        reason: str = "booking_started",
    ) -> None:
        """Clean up Redis keys and publish ``tracking_ended`` when leaving ``en_route``."""
        await teardown_booking_tracking(
            booking_id,
            redis_client=self._redis,
            manager=self._manager,
            reason=reason,
        )


class TrackingService:
    """Business logic for live helper GPS tracking with zero HTTP awareness."""

    def __init__(
        self,
        *,
        redis_client: aioredis.Redis,
        manager: TrackingManager,
        db: AsyncSession | None = None,
        routing_service: RoutingService | None = None,
    ) -> None:
        self._db = db
        self._redis = redis_client
        self._manager = manager
        self._routing = routing_service

    def _require_db(self) -> AsyncSession:
        if self._db is None:
            raise RuntimeError("AsyncSession is required for this tracking operation.")
        return self._db

    def _require_routing(self) -> RoutingService:
        if self._routing is None:
            raise RuntimeError("RoutingService is required for GPS ping route refreshes.")
        return self._routing

    async def _get_user(self, user_id: uuid.UUID) -> User:
        db = self._require_db()
        user = await db.get(User, user_id)
        if user is None:
            raise UserNotFoundError(context={"user_id": str(user_id)})
        return user

    async def _get_active_user(self, user_id: uuid.UUID) -> User:
        user = await self._get_user(user_id)
        if not user.is_active:
            raise InactiveUserError(context={"user_id": str(user_id)})
        return user

    async def _get_booking(self, booking_id: uuid.UUID) -> Booking:
        db = self._require_db()
        result = await db.execute(
            select(Booking)
            .where(Booking.id == booking_id)
            .execution_options(populate_existing=True)
        )
        booking = result.scalar_one_or_none()
        if booking is None:
            raise TrackingNotFoundError(context={"booking_id": str(booking_id)})
        return booking

    # ─── WebSocket Tickets & Access Verification ──────────────────────────────

    async def issue_ws_ticket(self, user_id: uuid.UUID) -> TrackingWsTicketResponse:
        """Issue a single-use 30-second tracking WebSocket ticket stored in Redis."""
        await self._get_active_user(user_id)
        ticket = secrets.token_urlsafe(32)
        await self._redis.set(
            _tracking_ticket_key(ticket),
            str(user_id),
            ex=WS_TICKET_TTL_SECONDS,
        )
        logger.info(
            "tracking_ws_ticket_issued",
            user_id=str(user_id)[:8] + "...",
            expires_in_seconds=WS_TICKET_TTL_SECONDS,
        )
        return TrackingWsTicketResponse(
            ticket=ticket,
            expires_in_seconds=WS_TICKET_TTL_SECONDS,
        )

    async def consume_ws_ticket(self, ticket: str) -> uuid.UUID:
        """Atomically consume a tracking WS ticket via Redis ``GETDEL`` and return ``user_id``."""
        cleaned = ticket.strip()
        if not cleaned:
            raise InvalidTrackingTicketError()
        raw_user_id: object = await self._redis.getdel(_tracking_ticket_key(cleaned))
        if raw_user_id is None:
            raise InvalidTrackingTicketError()
        raw_str = (
            raw_user_id.decode("utf-8") if isinstance(raw_user_id, bytes) else str(raw_user_id)
        )
        try:
            return uuid.UUID(raw_str)
        except ValueError as exc:
            raise InvalidTrackingTicketError() from exc

    async def verify_ws_access(
        self,
        booking_id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> tuple[Booking, TrackingRole]:
        """Verify user is active, a booking participant, and booking status is ``en_route``."""
        actor = await self._get_user(user_id)
        if not actor.is_active:
            raise InactiveUserError(context={"user_id": str(user_id)})

        booking = await self._get_booking(booking_id)

        role: TrackingRole
        if booking.helper_id == user_id:
            role = "helper"
        elif booking.customer_id == user_id:
            role = "customer"
        else:
            raise ForbiddenError(
                detail="Only the booking customer or assigned helper may connect to live tracking.",
                context={"booking_id": str(booking_id)},
            )

        if booking.status != "en_route":
            raise TrackingUnavailableError(
                context={"booking_id": str(booking_id), "status": booking.status}
            )

        return booking, role

    # ─── Snapshot, GPS Ingestion & Route Refresh ──────────────────────────────

    async def get_initial_snapshot(
        self,
        booking_id: uuid.UUID,
    ) -> tuple[WsLocationUpdateEvent | None, WsRouteUpdateEvent | None]:
        """Load cached location and route snapshots from Redis for initial WS connect emit."""
        cached_location = await self._manager.get_location(booking_id, redis_client=self._redis)
        cached_route = await self._manager.get_route(booking_id, redis_client=self._redis)
        return (
            cached_location.to_event(booking_id) if cached_location is not None else None,
            cached_route.to_event(booking_id) if cached_route is not None else None,
        )

    async def handle_gps_ping(
        self,
        *,
        booking_id: uuid.UUID,
        user_id: uuid.UUID,
        role: TrackingRole,
        frame: WsGpsPingFrame,
        dest_latitude: float,
        dest_longitude: float,
        last_ping_monotonic: float | None,
        now_monotonic: float | None = None,
        now_utc: datetime | None = None,
    ) -> tuple[float, bool]:
        """Validate, throttle, persist, and broadcast a helper ``gps_ping``.

        Returns ``(accepted_monotonic_timestamp, route_was_refreshed)``.
        """
        if role != "helper":
            raise TrackingForbiddenFrameError(context={"booking_id": str(booking_id), "role": role})

        if frame.latitude == 0.0 and frame.longitude == 0.0:
            raise InvalidCoordinatesError(context={"booking_id": str(booking_id)})

        current_mono = now_monotonic if now_monotonic is not None else time.monotonic()
        if (
            last_ping_monotonic is not None
            and (current_mono - last_ping_monotonic) < GPS_PING_MIN_INTERVAL_SECONDS
        ):
            raise TrackingRateLimitError(context={"booking_id": str(booking_id)})

        current_utc = _ensure_utc(now_utc) if now_utc is not None else datetime.now(UTC)

        prev_location = await self._manager.get_location(booking_id, redis_client=self._redis)
        if (
            prev_location is not None
            and frame.accuracy_m is not None
            and frame.accuracy_m > MAX_ACCEPTED_ACCURACY_METERS
        ):
            prev_age = (current_utc - _ensure_utc(prev_location.updated_at)).total_seconds()
            if prev_age < ACCURACY_DEGRADATION_WINDOW_SECONDS and (
                prev_location.accuracy_m is None
                or prev_location.accuracy_m <= MAX_ACCEPTED_ACCURACY_METERS
            ):
                logger.info(
                    "tracking_coarse_ping_ignored",
                    booking_id=str(booking_id),
                    accuracy_m=frame.accuracy_m,
                    prev_accuracy_m=prev_location.accuracy_m,
                )
                return current_mono, False

        location_state = CachedLocationState(
            latitude=frame.latitude,
            longitude=frame.longitude,
            heading=frame.heading,
            speed_mps=frame.speed_mps,
            accuracy_m=frame.accuracy_m,
            updated_at=current_utc,
        )
        await self._manager.set_location(booking_id, location_state, redis_client=self._redis)
        await self._manager.publish_event(
            booking_id,
            location_state.to_event(booking_id),
            redis_client=self._redis,
        )

        cached_route = await self._manager.get_route(booking_id, redis_client=self._redis)
        should_refresh = False
        refresh_reason = "none"

        if cached_route is None:
            should_refresh = True
            refresh_reason = "no_cached_route"
        else:
            elapsed_seconds = (current_utc - _ensure_utc(cached_route.refreshed_at)).total_seconds()
            if elapsed_seconds >= ROUTE_REFRESH_INTERVAL_SECONDS:
                should_refresh = True
                refresh_reason = "interval_elapsed"
            elif not cached_route.is_fallback:
                deviation_m = distance_to_polyline_meters(
                    frame.latitude,
                    frame.longitude,
                    cached_route.geometry,
                )
                if deviation_m > OFF_ROUTE_THRESHOLD_METERS:
                    should_refresh = True
                    refresh_reason = "off_route"

        if should_refresh:
            routing = self._require_routing()
            route_result = await routing.get_route(
                origin_lat=frame.latitude,
                origin_lng=frame.longitude,
                dest_lat=dest_latitude,
                dest_lng=dest_longitude,
            )
            if await self._manager.get_location(booking_id, redis_client=self._redis) is None:
                return current_mono, False
            new_route = CachedRouteState(
                geometry=route_result.geometry,
                distance_meters=route_result.distance_meters,
                duration_seconds=route_result.duration_seconds,
                is_fallback=route_result.is_fallback,
                is_nearby=route_result.distance_meters <= ARRIVAL_PROXIMITY_METERS,
                refreshed_at=current_utc,
            )
            await self._manager.set_route(booking_id, new_route, redis_client=self._redis)
            await self._manager.publish_event(
                booking_id,
                new_route.to_event(booking_id),
                redis_client=self._redis,
            )
            logger.info(
                "tracking_route_refreshed",
                booking_id=str(booking_id),
                user_id=str(user_id)[:8] + "...",
                reason=refresh_reason,
                distance_meters=route_result.distance_meters,
                duration_seconds=route_result.duration_seconds,
                is_fallback=route_result.is_fallback,
            )

        return current_mono, should_refresh

    # ─── Teardown Hook ────────────────────────────────────────────────────────

    async def on_booking_left_en_route(
        self,
        booking_id: uuid.UUID,
        *,
        reason: str = "booking_started",
    ) -> None:
        """Delete Redis tracking keys and publish ``tracking_ended`` across all workers."""
        await teardown_booking_tracking(
            booking_id,
            redis_client=self._redis,
            manager=self._manager,
            reason=reason,
        )
