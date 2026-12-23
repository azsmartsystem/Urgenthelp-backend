"""Unit tests for TrackingService, polyline deviation math, and BookingService teardown hook."""

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import fakeredis.aioredis
import pytest
from app.core.exceptions import (
    ForbiddenError,
    InactiveUserError,
    InvalidTrackingTicketError,
    TrackingForbiddenFrameError,
    TrackingNotFoundError,
    TrackingRateLimitError,
    TrackingUnavailableError,
    UserNotFoundError,
)
from app.core.routing import MockRoutingProvider, RouteResult, RoutingService
from app.modules.bookings.model import Booking
from app.modules.bookings.service import BookingService
from app.modules.notifications.push import MockPushProvider
from app.modules.tracking.manager import (
    TRACKING_STATE_TTL_SECONDS,
    TrackingManager,
    tracking_location_key,
    tracking_route_key,
)
from app.modules.tracking.schemas import (
    CachedLocationState,
    CachedRouteState,
    WsGpsPingFrame,
)
from app.modules.tracking.service import (
    RedisTrackingLifecycleHook,
    TrackingService,
    distance_to_polyline_meters,
)
from pydantic import ValidationError


def _make_user(
    *,
    user_id: uuid.UUID | None = None,
    role: str = "customer",
    is_active: bool = True,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=user_id or uuid.uuid4(),
        role=role,
        is_active=is_active,
    )


def _make_booking(
    *,
    booking_id: uuid.UUID | None = None,
    customer_id: uuid.UUID | None = None,
    helper_id: uuid.UUID | None = None,
    status: str = "en_route",
    latitude: float = 6.5300,
    longitude: float = 3.3800,
) -> SimpleNamespace:
    now = datetime.now(UTC)
    return SimpleNamespace(
        id=booking_id or uuid.uuid4(),
        customer_id=customer_id or uuid.uuid4(),
        helper_id=helper_id,
        category_id=uuid.uuid4(),
        status=status,
        urgency="standard",
        duration_hours=1.0,
        scheduled_at=None,
        matching_mode="auto",
        address="12 Allen Avenue, Ikeja",
        latitude=latitude,
        longitude=longitude,
        notes=None,
        min_price=5000.0,
        recommended_price=6000.0,
        max_price=8000.0,
        agreed_price=6000.0,
        customer_offer_price=None,
        cancellation_reason=None,
        cancelled_by=None,
        accepted_at=None,
        en_route_at=None,
        started_at=None,
        helper_completed_at=None,
        completed_at=None,
        auto_confirmed=False,
        stale_accepted_nudge_sent_at=None,
        stale_in_progress_nudge_sent_at=None,
        created_at=now,
        updated_at=now,
        offers=[],
        category=SimpleNamespace(name="Plumbing", slug="plumbing"),
        can_transition_to=lambda new_status: (
            new_status in Booking.VALID_TRANSITIONS.get(status, [])
        ),
    )


def _mock_db(
    *,
    users: dict[uuid.UUID, SimpleNamespace] | None = None,
    booking: SimpleNamespace | None = None,
) -> AsyncMock:
    user_map = users or {}
    db = AsyncMock()
    db.get = AsyncMock(side_effect=lambda _model, uid: user_map.get(uid))

    async def _execute(stmt: object) -> MagicMock:
        result = MagicMock()
        sql_text = str(stmt)
        if "FROM users" in sql_text:
            compiled = stmt.compile()  # type: ignore[attr-defined]  # SQLAlchemy Executable.compile() is dynamic in mock helper
            target_id: uuid.UUID | None = None
            for val in compiled.params.values():
                if isinstance(val, uuid.UUID):
                    target_id = val
                    break
            result.scalar_one_or_none.return_value = (
                user_map.get(target_id) if target_id is not None else None
            )
        else:
            result.scalar_one_or_none.return_value = booking
        return result

    db.execute = AsyncMock(side_effect=_execute)
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    return db


# ─── Polyline Deviation Math ──────────────────────────────────────────────────


def test_distance_to_polyline_meters_on_and_off_route() -> None:
    # Straight north-south segment along lng=3.3792 from lat=6.5200 to lat=6.5300
    polyline: list[tuple[float, float]] = [(3.3792, 6.5200), (3.3792, 6.5300)]

    assert distance_to_polyline_meters(6.5250, 3.3792, polyline) == pytest.approx(0.0, abs=1e-6)

    # ~30m east of the segment (~0.00027 deg lng at lat 6.525)
    near_dist = distance_to_polyline_meters(6.5250, 3.37947, polyline)
    assert 20.0 < near_dist < 40.0

    # ~100m east of the segment (~0.0009 deg lng at lat 6.525)
    far_dist = distance_to_polyline_meters(6.5250, 3.3801, polyline)
    assert far_dist > 80.0

    assert distance_to_polyline_meters(6.5250, 3.3792, []) == float("inf")
    assert distance_to_polyline_meters(6.5200, 3.3792, [(3.3792, 6.5200)]) == pytest.approx(
        0.0, abs=1e-3
    )


def test_gps_ping_frame_rejects_null_island() -> None:
    with pytest.raises(ValidationError):
        WsGpsPingFrame(type="gps_ping", latitude=0.0, longitude=0.0)


# ─── Ticket Lifecycle ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_issue_and_consume_ws_ticket_single_use() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    manager = TrackingManager()
    user_id = uuid.uuid4()
    db = _mock_db(users={user_id: _make_user(user_id=user_id, role="helper")})

    service = TrackingService(db=db, redis_client=redis, manager=manager)
    issued = await service.issue_ws_ticket(user_id)

    assert issued.expires_in_seconds == 30
    assert len(issued.ticket) >= 20

    ttl = await redis.ttl(f"tracking:ws_ticket:{issued.ticket}")
    assert 1 <= ttl <= 30

    consumed_user_id = await service.consume_ws_ticket(issued.ticket)
    assert consumed_user_id == user_id

    # Second consumption must fail (single-use GETDEL)
    with pytest.raises(InvalidTrackingTicketError):
        await service.consume_ws_ticket(issued.ticket)

    with pytest.raises(InvalidTrackingTicketError):
        await service.consume_ws_ticket("   ")

    # Inactive and missing users are rejected without writing a ticket to Redis
    inactive_id = uuid.uuid4()
    missing_id = uuid.uuid4()
    db_users = _mock_db(users={inactive_id: _make_user(user_id=inactive_id, is_active=False)})
    service_users = TrackingService(db=db_users, redis_client=redis, manager=manager)

    with pytest.raises(InactiveUserError):
        await service_users.issue_ws_ticket(inactive_id)
    with pytest.raises(UserNotFoundError):
        await service_users.issue_ws_ticket(missing_id)
    assert await redis.keys("tracking:ws_ticket:*") == []


# ─── Access Verification ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_verify_ws_access_roles_and_error_cases() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    manager = TrackingManager()
    customer_id = uuid.uuid4()
    helper_id = uuid.uuid4()
    outsider_id = uuid.uuid4()
    inactive_id = uuid.uuid4()
    booking_id = uuid.uuid4()

    users = {
        customer_id: _make_user(user_id=customer_id, role="customer"),
        helper_id: _make_user(user_id=helper_id, role="helper"),
        outsider_id: _make_user(user_id=outsider_id, role="customer"),
        inactive_id: _make_user(user_id=inactive_id, role="customer", is_active=False),
    }

    en_route_booking = _make_booking(
        booking_id=booking_id,
        customer_id=customer_id,
        helper_id=helper_id,
        status="en_route",
    )
    service = TrackingService(
        db=_mock_db(users=users, booking=en_route_booking),
        redis_client=redis,
        manager=manager,
    )

    _, helper_role = await service.verify_ws_access(booking_id, helper_id)
    assert helper_role == "helper"

    _, customer_role = await service.verify_ws_access(booking_id, customer_id)
    assert customer_role == "customer"

    with pytest.raises(UserNotFoundError):
        await service.verify_ws_access(booking_id, uuid.uuid4())

    with pytest.raises(InactiveUserError):
        await service.verify_ws_access(booking_id, inactive_id)

    with pytest.raises(ForbiddenError):
        await service.verify_ws_access(booking_id, outsider_id)

    # Missing booking -> TrackingNotFoundError
    missing_service = TrackingService(
        db=_mock_db(users=users, booking=None),
        redis_client=redis,
        manager=manager,
    )
    with pytest.raises(TrackingNotFoundError):
        await missing_service.verify_ws_access(booking_id, customer_id)

    # Non-en_route statuses -> TrackingUnavailableError
    for bad_status in ("accepted", "in_progress", "completed", "cancelled"):
        bad_booking = _make_booking(
            booking_id=booking_id,
            customer_id=customer_id,
            helper_id=helper_id,
            status=bad_status,
        )
        bad_service = TrackingService(
            db=_mock_db(users=users, booking=bad_booking),
            redis_client=redis,
            manager=manager,
        )
        with pytest.raises(TrackingUnavailableError):
            await bad_service.verify_ws_access(booking_id, customer_id)


# ─── GPS Ping, Throttling, and Route Refresh Triggers ─────────────────────────


@pytest.mark.asyncio
async def test_handle_gps_ping_rejects_customer_and_rate_limits_flood() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    manager = TrackingManager()
    provider = MockRoutingProvider()
    routing = RoutingService(provider=provider, redis_client=redis)
    service = TrackingService(
        db=None,
        redis_client=redis,
        manager=manager,
        routing_service=routing,
    )
    booking_id = uuid.uuid4()
    frame = WsGpsPingFrame(type="gps_ping", latitude=6.5244, longitude=3.3792)

    with pytest.raises(TrackingForbiddenFrameError):
        await service.handle_gps_ping(
            booking_id=booking_id,
            user_id=uuid.uuid4(),
            role="customer",
            frame=frame,
            dest_latitude=6.5300,
            dest_longitude=3.3800,
            last_ping_monotonic=None,
            now_monotonic=10.0,
        )
    assert await redis.get(tracking_location_key(booking_id)) is None
    assert len(provider.calls) == 0

    with pytest.raises(TrackingRateLimitError):
        await service.handle_gps_ping(
            booking_id=booking_id,
            user_id=uuid.uuid4(),
            role="helper",
            frame=frame,
            dest_latitude=6.5300,
            dest_longitude=3.3800,
            last_ping_monotonic=10.0,
            now_monotonic=11.5,
        )
    assert await redis.get(tracking_location_key(booking_id)) is None
    assert len(provider.calls) == 0


@pytest.mark.asyncio
async def test_handle_gps_ping_refresh_triggers_first_onroute_30s_and_offroute() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    manager = TrackingManager()
    route_geometry: list[tuple[float, float]] = [(3.3792, 6.5200), (3.3792, 6.5300)]
    provider = MockRoutingProvider(
        default_route=RouteResult(
            distance_meters=1200.0,
            duration_seconds=240.0,
            geometry=route_geometry,
            is_fallback=False,
        )
    )
    # Disable RoutingService's own cache so we observe every provider call directly
    routing = RoutingService(provider=provider, redis_client=None)
    service = TrackingService(
        db=None,
        redis_client=redis,
        manager=manager,
        routing_service=routing,
    )
    booking_id = uuid.uuid4()
    helper_id = uuid.uuid4()
    t0 = datetime(2026, 12, 8, 12, 0, 0, tzinfo=UTC)

    # 1. First ping (no cached route) -> refreshes route and stores both keys with 7200s TTL
    mono_1, refreshed_1 = await service.handle_gps_ping(
        booking_id=booking_id,
        user_id=helper_id,
        role="helper",
        frame=WsGpsPingFrame(
            type="gps_ping",
            latitude=6.5210,
            longitude=3.3792,
            heading=15.0,
            speed_mps=8.5,
        ),
        dest_latitude=6.5300,
        dest_longitude=3.3792,
        last_ping_monotonic=None,
        now_monotonic=100.0,
        now_utc=t0,
    )
    assert mono_1 == 100.0
    assert refreshed_1 is True
    assert len(provider.calls) == 1
    assert 7000 <= await redis.ttl(tracking_location_key(booking_id)) <= TRACKING_STATE_TTL_SECONDS
    assert 7000 <= await redis.ttl(tracking_route_key(booking_id)) <= TRACKING_STATE_TTL_SECONDS

    # 2. Second ping (+5s, on-route <= 50m) -> updates location only, does NOT call RoutingService
    mono_2, refreshed_2 = await service.handle_gps_ping(
        booking_id=booking_id,
        user_id=helper_id,
        role="helper",
        frame=WsGpsPingFrame(type="gps_ping", latitude=6.5220, longitude=3.3792),
        dest_latitude=6.5300,
        dest_longitude=3.3792,
        last_ping_monotonic=mono_1,
        now_monotonic=105.0,
        now_utc=t0 + timedelta(seconds=5),
    )
    assert mono_2 == 105.0
    assert refreshed_2 is False
    assert len(provider.calls) == 1

    # 3. Third ping (+30s since Redis refreshed_at, still on-route) -> refreshes route
    mono_3, refreshed_3 = await service.handle_gps_ping(
        booking_id=booking_id,
        user_id=helper_id,
        role="helper",
        frame=WsGpsPingFrame(type="gps_ping", latitude=6.5240, longitude=3.3792),
        dest_latitude=6.5300,
        dest_longitude=3.3792,
        last_ping_monotonic=mono_2,
        now_monotonic=130.0,
        now_utc=t0 + timedelta(seconds=30),
    )
    assert refreshed_3 is True
    assert len(provider.calls) == 2

    # 4. Fourth ping (+5s after refresh, > 50m off-route east) -> refreshes route
    _, refreshed_4 = await service.handle_gps_ping(
        booking_id=booking_id,
        user_id=helper_id,
        role="helper",
        frame=WsGpsPingFrame(type="gps_ping", latitude=6.5240, longitude=3.3805),
        dest_latitude=6.5300,
        dest_longitude=3.3792,
        last_ping_monotonic=mono_3,
        now_monotonic=135.0,
        now_utc=t0 + timedelta(seconds=35),
    )
    assert refreshed_4 is True
    assert len(provider.calls) == 3

    # 5. Cached fallback route must NOT trigger off-route refresh within 30s even > 50m away
    t_fallback = t0 + timedelta(seconds=60)
    await manager.set_route(
        booking_id,
        CachedRouteState(
            geometry=[(3.3792, 6.5200), (3.3792, 6.5300)],
            distance_meters=1110.0,
            duration_seconds=160.0,
            is_fallback=True,
            refreshed_at=t_fallback,
        ),
        redis_client=redis,
    )
    _, refreshed_fallback = await service.handle_gps_ping(
        booking_id=booking_id,
        user_id=helper_id,
        role="helper",
        frame=WsGpsPingFrame(type="gps_ping", latitude=6.5240, longitude=3.3810),
        dest_latitude=6.5300,
        dest_longitude=3.3792,
        last_ping_monotonic=135.0,
        now_monotonic=165.0,
        now_utc=t_fallback + timedelta(seconds=5),
    )
    assert refreshed_fallback is False
    assert len(provider.calls) == 3


# ─── Snapshot & Teardown Hook ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_initial_snapshot_and_teardown_deletes_redis_keys() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    manager = TrackingManager()
    service = TrackingService(db=None, redis_client=redis, manager=manager)
    booking_id = uuid.uuid4()
    now = datetime.now(UTC)

    loc_empty, route_empty = await service.get_initial_snapshot(booking_id)
    assert loc_empty is None
    assert route_empty is None

    await manager.set_location(
        booking_id,
        CachedLocationState(latitude=6.5244, longitude=3.3792, updated_at=now),
        redis_client=redis,
    )
    await manager.set_route(
        booking_id,
        CachedRouteState(
            geometry=[(3.3792, 6.5244), (3.3800, 6.5300)],
            distance_meters=900.0,
            duration_seconds=180.0,
            is_fallback=False,
            refreshed_at=now,
        ),
        redis_client=redis,
    )

    loc_event, route_event = await service.get_initial_snapshot(booking_id)
    assert loc_event is not None and loc_event.type == "location_update"
    assert route_event is not None and route_event.type == "route_update"

    await service.on_booking_left_en_route(booking_id)
    assert await redis.get(tracking_location_key(booking_id)) is None
    assert await redis.get(tracking_route_key(booking_id)) is None


@pytest.mark.asyncio
async def test_booking_service_start_booking_invokes_tracking_hook_and_isolates_errors() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    manager = TrackingManager()
    booking_id = uuid.uuid4()
    customer_id = uuid.uuid4()
    helper_id = uuid.uuid4()
    now = datetime.now(UTC)

    await manager.set_location(
        booking_id,
        CachedLocationState(latitude=6.5244, longitude=3.3792, updated_at=now),
        redis_client=redis,
    )
    await manager.set_route(
        booking_id,
        CachedRouteState(
            geometry=[(3.3792, 6.5244), (3.3800, 6.5300)],
            distance_meters=900.0,
            duration_seconds=180.0,
            is_fallback=False,
            refreshed_at=now,
        ),
        redis_client=redis,
    )

    booking = _make_booking(
        booking_id=booking_id,
        customer_id=customer_id,
        helper_id=helper_id,
        status="en_route",
    )
    db = _mock_db(
        users={helper_id: _make_user(user_id=helper_id, role="helper")},
        booking=booking,
    )

    hook = RedisTrackingLifecycleHook(redis_client=redis, manager=manager)
    booking_service = BookingService(
        db=db,
        push_provider=MockPushProvider(),
        tracking_lifecycle=hook,
    )
    resp = await booking_service.start_booking(booking_id, helper_id)
    assert resp.status == "in_progress"
    assert await redis.get(tracking_location_key(booking_id)) is None
    assert await redis.get(tracking_route_key(booking_id)) is None

    # Hook failure must NOT roll back or fail start_booking
    class _FailingHook:
        async def on_booking_entered_en_route(
            self,
            _booking_id: uuid.UUID,
            *,
            latitude: float,
            longitude: float,
            accuracy_m: float | None = None,
            dest_latitude: float | None = None,
            dest_longitude: float | None = None,
        ) -> None:
            raise RuntimeError("Redis connection lost")

        async def on_booking_left_en_route(
            self,
            _booking_id: uuid.UUID,
            *,
            reason: str = "booking_started",
        ) -> None:
            raise RuntimeError("Redis connection lost")

    booking_2 = _make_booking(
        booking_id=uuid.uuid4(),
        customer_id=customer_id,
        helper_id=helper_id,
        status="en_route",
    )
    db_2 = _mock_db(
        users={helper_id: _make_user(user_id=helper_id, role="helper")},
        booking=booking_2,
    )
    booking_service_2 = BookingService(
        db=db_2,
        push_provider=MockPushProvider(),
        tracking_lifecycle=_FailingHook(),
    )
    resp_2 = await booking_service_2.start_booking(booking_2.id, helper_id)
    assert resp_2.status == "in_progress"
    db_2.commit.assert_awaited_once()


# ─── Accuracy Passthrough, Coarse Filter, Proximity & Initial Route Seed ──────


@pytest.mark.asyncio
async def test_handle_gps_ping_persists_accuracy_filters_coarse_outliers_and_sets_nearby() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    manager = TrackingManager()
    nearby_route = RouteResult(
        distance_meters=54.0,
        duration_seconds=8.0,
        geometry=[(8.5321, 12.0123), (8.5326, 12.0124)],
        is_fallback=False,
    )
    provider = MockRoutingProvider(default_route=nearby_route)
    routing = RoutingService(provider=provider, redis_client=None)
    service = TrackingService(
        db=None,
        redis_client=redis,
        manager=manager,
        routing_service=routing,
    )
    booking_id = uuid.uuid4()
    helper_id = uuid.uuid4()
    t0 = datetime(2026, 12, 23, 11, 0, 0, tzinfo=UTC)

    # 1. Accurate first ping persists accuracy_m and sets is_nearby=True (54m <= 75m)
    mono_1, refreshed_1 = await service.handle_gps_ping(
        booking_id=booking_id,
        user_id=helper_id,
        role="helper",
        frame=WsGpsPingFrame(
            type="gps_ping",
            latitude=12.0123,
            longitude=8.5321,
            accuracy_m=12.0,
        ),
        dest_latitude=12.0124,
        dest_longitude=8.5326,
        last_ping_monotonic=None,
        now_monotonic=100.0,
        now_utc=t0,
    )
    assert refreshed_1 is True
    loc_event, route_event = await service.get_initial_snapshot(booking_id)
    assert loc_event is not None and loc_event.accuracy_m == 12.0
    assert route_event is not None and route_event.is_nearby is True

    # 2. Coarse outlier (accuracy_m=250.0) within 30s of accurate ping is ignored
    mono_2, refreshed_2 = await service.handle_gps_ping(
        booking_id=booking_id,
        user_id=helper_id,
        role="helper",
        frame=WsGpsPingFrame(
            type="gps_ping",
            latitude=12.0200,
            longitude=8.5400,
            accuracy_m=250.0,
        ),
        dest_latitude=12.0124,
        dest_longitude=8.5326,
        last_ping_monotonic=mono_1,
        now_monotonic=110.0,
        now_utc=t0 + timedelta(seconds=10),
    )
    assert mono_2 == 110.0
    assert refreshed_2 is False
    kept_loc, _ = await service.get_initial_snapshot(booking_id)
    assert kept_loc is not None
    assert kept_loc.latitude == 12.0123
    assert kept_loc.accuracy_m == 12.0

    # 3. Once prior fix is >= 30s old, even a coarse fix is accepted so map never freezes
    _, _ = await service.handle_gps_ping(
        booking_id=booking_id,
        user_id=helper_id,
        role="helper",
        frame=WsGpsPingFrame(
            type="gps_ping",
            latitude=12.0130,
            longitude=8.5330,
            accuracy_m=220.0,
        ),
        dest_latitude=12.0124,
        dest_longitude=8.5326,
        last_ping_monotonic=mono_2,
        now_monotonic=145.0,
        now_utc=t0 + timedelta(seconds=45),
    )
    updated_loc, _ = await service.get_initial_snapshot(booking_id)
    assert updated_loc is not None
    assert updated_loc.latitude == 12.0130
    assert updated_loc.accuracy_m == 220.0


@pytest.mark.asyncio
async def test_en_route_hook_seeds_location_with_accuracy_and_initial_route() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    manager = TrackingManager()
    provider = MockRoutingProvider(
        default_route=RouteResult(
            distance_meters=60.0,
            duration_seconds=9.0,
            geometry=[(8.5321, 12.0123), (8.5326, 12.0124)],
            is_fallback=False,
        )
    )
    routing = RoutingService(provider=provider, redis_client=None)
    hook = RedisTrackingLifecycleHook(
        redis_client=redis,
        manager=manager,
        routing_service=routing,
    )
    booking_id = uuid.uuid4()

    await hook.on_booking_entered_en_route(
        booking_id,
        latitude=12.0123,
        longitude=8.5321,
        accuracy_m=18.5,
        dest_latitude=12.0124,
        dest_longitude=8.5326,
    )

    cached_loc = await manager.get_location(booking_id, redis_client=redis)
    cached_route = await manager.get_route(booking_id, redis_client=redis)
    assert cached_loc is not None
    assert cached_loc.accuracy_m == 18.5
    assert cached_route is not None
    assert cached_route.distance_meters == 60.0
    assert cached_route.is_nearby is True

    # Routing failure during initial seed must NOT prevent location seeding
    failing_routing = RoutingService(provider=MockRoutingProvider(should_fail=True))
    failing_routing.get_route = AsyncMock(side_effect=RuntimeError("routing boom"))  # type: ignore[method-assign]
    booking_id_2 = uuid.uuid4()
    resilient_hook = RedisTrackingLifecycleHook(
        redis_client=redis,
        manager=manager,
        routing_service=failing_routing,
    )
    await resilient_hook.on_booking_entered_en_route(
        booking_id_2,
        latitude=12.0123,
        longitude=8.5321,
        accuracy_m=20.0,
        dest_latitude=12.0124,
        dest_longitude=8.5326,
    )
    assert await manager.get_location(booking_id_2, redis_client=redis) is not None
    assert await manager.get_route(booking_id_2, redis_client=redis) is None
