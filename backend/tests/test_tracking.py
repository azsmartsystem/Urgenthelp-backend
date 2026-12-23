"""End-to-end REST + WebSocket tests for live helper tracking and booking teardown."""

import asyncio
import contextlib
import json
import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import fakeredis.aioredis
import pytest
from app.core.config import Settings, get_settings
from app.core.routing import MockRoutingProvider, RouteResult, RoutingService
from app.core.security import create_access_token
from app.db.redis import get_redis
from app.db.session import get_db
from app.main import app
from app.modules.bookings.model import Booking
from app.modules.tracking import router as tracking_router_mod
from app.modules.tracking.manager import (
    TRACKING_STATE_TTL_SECONDS,
    TrackingManager,
    get_tracking_manager,
    tracking_location_key,
    tracking_route_key,
)
from app.modules.tracking.router import _get_routing_service
from app.modules.tracking.schemas import CachedLocationState, CachedRouteState
from httpx import ASGITransport, AsyncClient
from starlette.types import ASGIApp
from starlette.types import Message as ASGIMessage
from starlette.websockets import WebSocketDisconnect


class _ASGIWebSocketClient:
    """Async in-process ASGI WebSocket client sharing the pytest event loop."""

    def __init__(self, asgi_app: ASGIApp, path: str, query_string: str = "") -> None:
        self._app = asgi_app
        self._path = path
        self._query_string = query_string.encode("utf-8")
        self._recv_queue: asyncio.Queue[ASGIMessage] = asyncio.Queue()
        self._send_queue: asyncio.Queue[ASGIMessage] = asyncio.Queue()
        self._task: asyncio.Task[None] | None = None

    async def __aenter__(self) -> "_ASGIWebSocketClient":
        scope = {
            "type": "websocket",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "scheme": "ws",
            "path": self._path,
            "raw_path": self._path.encode("utf-8"),
            "query_string": self._query_string,
            "headers": [(b"host", b"test")],
            "client": ("127.0.0.1", 50000),
            "server": ("test", 80),
        }

        async def receive() -> ASGIMessage:
            return await self._recv_queue.get()

        async def send(message: ASGIMessage) -> None:
            await self._send_queue.put(message)

        async def _run_app() -> None:
            await self._app(scope, receive, send)

        self._task = asyncio.create_task(_run_app())
        await self._recv_queue.put({"type": "websocket.connect"})

        first = await asyncio.wait_for(self._send_queue.get(), timeout=3.0)
        if first["type"] == "websocket.close":
            code = int(first.get("code", 1000))
            await self._task
            raise WebSocketDisconnect(code=code)
        assert first["type"] == "websocket.accept"
        return self

    async def __aexit__(self, *_args: object) -> None:
        await self.close()

    async def send_json(self, payload: dict[str, object]) -> None:
        await self._recv_queue.put({"type": "websocket.receive", "text": json.dumps(payload)})

    async def receive_json(self, timeout: float = 3.0) -> dict[str, object]:
        msg = await asyncio.wait_for(self._send_queue.get(), timeout=timeout)
        if msg["type"] == "websocket.close":
            raise WebSocketDisconnect(code=int(msg.get("code", 1000)))
        text = msg.get("text")
        assert isinstance(text, str)
        parsed = json.loads(text)
        assert isinstance(parsed, dict)
        return parsed

    async def receive_close(self, timeout: float = 3.0) -> int:
        msg = await asyncio.wait_for(self._send_queue.get(), timeout=timeout)
        assert msg["type"] == "websocket.close", f"Expected websocket.close, got {msg}"
        return int(msg.get("code", 1000))

    async def close(self) -> None:
        if self._task is None:
            return
        if not self._task.done():
            await self._recv_queue.put({"type": "websocket.disconnect", "code": 1000})
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._task, timeout=3.0)
        self._task = None


class _TrackingTestEnv:
    """In-memory DB + FakeRedis + MockRoutingProvider environment for tracking API/WS tests."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
        self.manager = TrackingManager()
        self.routing_provider = MockRoutingProvider(
            default_route=RouteResult(
                distance_meters=1450.0,
                duration_seconds=310.0,
                geometry=[(3.3792, 6.5244), (3.3796, 6.5270), (3.3800, 6.5300)],
                is_fallback=False,
            )
        )
        self.routing_service = RoutingService(
            provider=self.routing_provider,
            redis_client=None,
        )
        self.users: dict[uuid.UUID, SimpleNamespace] = {}
        self.bookings: dict[uuid.UUID, SimpleNamespace] = {}
        self.active_booking_id: uuid.UUID | None = None

    def add_user(self, *, role: str, is_active: bool = True) -> uuid.UUID:
        uid = uuid.uuid4()
        self.users[uid] = SimpleNamespace(id=uid, role=role, is_active=is_active)
        return uid

    def add_booking(
        self,
        *,
        customer_id: uuid.UUID,
        helper_id: uuid.UUID | None,
        status: str = "en_route",
        latitude: float = 6.5300,
        longitude: float = 3.3800,
    ) -> SimpleNamespace:
        bid = uuid.uuid4()
        now = datetime.now(UTC)

        def _can_transition(new_status: str) -> bool:
            return new_status in Booking.VALID_TRANSITIONS.get(booking.status, [])

        booking = SimpleNamespace(
            id=bid,
            customer_id=customer_id,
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
            can_transition_to=_can_transition,
        )
        self.bookings[bid] = booking
        self.active_booking_id = bid
        return booking

    def auth_headers(self, user_id: uuid.UUID, role: str) -> dict[str, str]:
        token = create_access_token(user_id=user_id, role=role, settings=self.settings)
        return {"Authorization": f"Bearer {token}"}

    def make_db_session(self) -> AsyncMock:
        db = AsyncMock()
        db.get = AsyncMock(side_effect=lambda _model, uid: self.users.get(uid))

        async def _execute(stmt: object) -> MagicMock:
            result = MagicMock()
            compiled = stmt.compile()  # type: ignore[attr-defined]  # SQLAlchemy Executable.compile() is dynamic in mock helper
            target_id: uuid.UUID | None = None
            for val in compiled.params.values():
                if isinstance(val, uuid.UUID):
                    target_id = val
                    break
            if "FROM users" in str(stmt):
                result.scalar_one_or_none.return_value = (
                    self.users.get(target_id) if target_id is not None else None
                )
            else:
                result.scalar_one_or_none.return_value = (
                    self.bookings.get(target_id) if target_id is not None else None
                )
            return result

        db.execute = AsyncMock(side_effect=_execute)
        db.commit = AsyncMock()
        db.refresh = AsyncMock()
        return db


@pytest.fixture
async def tracking_env() -> AsyncGenerator[tuple[AsyncClient, _TrackingTestEnv], None]:
    settings = get_settings()
    env = _TrackingTestEnv(settings)

    async def override_get_db() -> AsyncGenerator[AsyncMock, None]:
        yield env.make_db_session()

    async def override_get_redis() -> AsyncGenerator[fakeredis.aioredis.FakeRedis, None]:
        yield env.redis

    def override_get_settings() -> Settings:
        return settings

    def override_get_manager() -> TrackingManager:
        return env.manager

    def override_get_routing() -> RoutingService:
        return env.routing_service

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_redis] = override_get_redis
    app.dependency_overrides[get_settings] = override_get_settings
    app.dependency_overrides[get_tracking_manager] = override_get_manager
    app.dependency_overrides[_get_routing_service] = override_get_routing

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client, env

    await env.manager.shutdown()
    app.dependency_overrides.clear()


async def _issue_ticket(client: AsyncClient, headers: dict[str, str]) -> str:
    resp = await client.post("/api/v1/tracking/ws-ticket", headers=headers)
    assert resp.status_code in (200, 201)
    body = resp.json()
    assert body["expires_in_seconds"] == 30
    ticket = body["ticket"]
    assert isinstance(ticket, str) and len(ticket) > 0
    return ticket


@pytest.mark.asyncio
async def test_ws_ticket_auth_and_close_codes(
    tracking_env: tuple[AsyncClient, _TrackingTestEnv],
) -> None:
    client, env = tracking_env
    customer_id = env.add_user(role="customer")
    helper_id = env.add_user(role="helper")
    outsider_id = env.add_user(role="customer")
    en_route_booking = env.add_booking(
        customer_id=customer_id,
        helper_id=helper_id,
        status="en_route",
    )
    accepted_booking = env.add_booking(
        customer_id=customer_id,
        helper_id=helper_id,
        status="accepted",
    )

    # Unauthenticated ticket request -> 401
    unauth = await client.post("/api/v1/tracking/ws-ticket")
    assert unauth.status_code == 401

    # Missing / invalid ticket -> 4401
    with pytest.raises(WebSocketDisconnect) as exc_missing:
        async with _ASGIWebSocketClient(app, f"/api/v1/ws/tracking/{en_route_booking.id}"):
            pass
    assert exc_missing.value.code == 4401

    with pytest.raises(WebSocketDisconnect) as exc_invalid:
        async with _ASGIWebSocketClient(
            app,
            f"/api/v1/ws/tracking/{en_route_booking.id}",
            "ticket=invalid-ticket",
        ):
            pass
    assert exc_invalid.value.code == 4401

    # Unknown booking -> 4404
    t_missing = await _issue_ticket(client, env.auth_headers(customer_id, "customer"))
    with pytest.raises(WebSocketDisconnect) as exc_404:
        async with _ASGIWebSocketClient(
            app,
            f"/api/v1/ws/tracking/{uuid.uuid4()}",
            f"ticket={t_missing}",
        ):
            pass
    assert exc_404.value.code == 4404

    # Reused ticket -> 4401
    with pytest.raises(WebSocketDisconnect) as exc_reused:
        async with _ASGIWebSocketClient(
            app,
            f"/api/v1/ws/tracking/{en_route_booking.id}",
            f"ticket={t_missing}",
        ):
            pass
    assert exc_reused.value.code == 4401

    # Non-participant -> 4403
    t_outsider = await _issue_ticket(client, env.auth_headers(outsider_id, "customer"))
    with pytest.raises(WebSocketDisconnect) as exc_403:
        async with _ASGIWebSocketClient(
            app,
            f"/api/v1/ws/tracking/{en_route_booking.id}",
            f"ticket={t_outsider}",
        ):
            pass
    assert exc_403.value.code == 4403

    # Booking not en_route -> 4409
    t_not_en_route = await _issue_ticket(client, env.auth_headers(customer_id, "customer"))
    with pytest.raises(WebSocketDisconnect) as exc_409:
        async with _ASGIWebSocketClient(
            app,
            f"/api/v1/ws/tracking/{accepted_booking.id}",
            f"ticket={t_not_en_route}",
        ):
            pass
    assert exc_409.value.code == 4409


@pytest.mark.asyncio
async def test_initial_snapshot_on_connect(
    tracking_env: tuple[AsyncClient, _TrackingTestEnv],
) -> None:
    client, env = tracking_env
    customer_id = env.add_user(role="customer")
    helper_id = env.add_user(role="helper")
    booking = env.add_booking(
        customer_id=customer_id,
        helper_id=helper_id,
        status="en_route",
    )
    now = datetime.now(UTC)

    await env.manager.set_location(
        booking.id,
        CachedLocationState(
            latitude=6.5244,
            longitude=3.3792,
            heading=90.0,
            speed_mps=6.5,
            updated_at=now,
        ),
        redis_client=env.redis,
    )
    await env.manager.set_route(
        booking.id,
        CachedRouteState(
            geometry=[(3.3792, 6.5244), (3.3800, 6.5300)],
            distance_meters=850.0,
            duration_seconds=175.0,
            is_fallback=False,
            refreshed_at=now,
        ),
        redis_client=env.redis,
    )

    ticket = await _issue_ticket(client, env.auth_headers(customer_id, "customer"))
    async with _ASGIWebSocketClient(
        app,
        f"/api/v1/ws/tracking/{booking.id}",
        f"ticket={ticket}",
    ) as customer_ws:
        first = await customer_ws.receive_json()
        second = await customer_ws.receive_json()

    assert first["type"] == "location_update"
    assert first["booking_id"] == str(booking.id)
    assert first["latitude"] == 6.5244
    assert first["longitude"] == 3.3792

    assert second["type"] == "route_update"
    assert second["booking_id"] == str(booking.id)
    assert second["distance_meters"] == 850.0
    assert second["duration_seconds"] == 175.0
    assert second["geometry"] == [[3.3792, 6.5244], [3.3800, 6.5300]]

    # Reconnecting helper receives cached route_update ONLY (no location_update self-echo)
    helper_ticket = await _issue_ticket(client, env.auth_headers(helper_id, "helper"))
    async with _ASGIWebSocketClient(
        app,
        f"/api/v1/ws/tracking/{booking.id}",
        f"ticket={helper_ticket}",
    ) as helper_ws:
        helper_first = await helper_ws.receive_json()
        await helper_ws.send_json({"type": "ping"})
        helper_second = await helper_ws.receive_json()

    assert helper_first["type"] == "route_update"
    assert helper_first["distance_meters"] == 850.0
    assert helper_second == {"type": "pong"}


@pytest.mark.asyncio
async def test_live_gps_ping_fanout_echo_suppression_validation_and_keepalive(
    tracking_env: tuple[AsyncClient, _TrackingTestEnv],
) -> None:
    client, env = tracking_env
    customer_id = env.add_user(role="customer")
    helper_id = env.add_user(role="helper")
    booking = env.add_booking(
        customer_id=customer_id,
        helper_id=helper_id,
        status="en_route",
    )

    helper_ticket = await _issue_ticket(client, env.auth_headers(helper_id, "helper"))
    customer_ticket = await _issue_ticket(client, env.auth_headers(customer_id, "customer"))

    async with (
        _ASGIWebSocketClient(
            app, f"/api/v1/ws/tracking/{booking.id}", f"ticket={helper_ticket}"
        ) as helper_ws,
        _ASGIWebSocketClient(
            app, f"/api/v1/ws/tracking/{booking.id}", f"ticket={customer_ticket}"
        ) as customer_ws,
    ):
        # 1. Keepalive ping/pong works for both roles
        await customer_ws.send_json({"type": "ping"})
        assert await customer_ws.receive_json() == {"type": "pong"}

        await helper_ws.send_json({"type": "ping"})
        assert await helper_ws.receive_json() == {"type": "pong"}

        # 2. Customer sending gps_ping -> TRACKING_FORBIDDEN_FRAME, Redis untouched, socket open
        await customer_ws.send_json({"type": "gps_ping", "latitude": 6.5244, "longitude": 3.3792})
        cust_err = await customer_ws.receive_json()
        assert cust_err["type"] == "error"
        assert cust_err["code"] == "TRACKING_FORBIDDEN_FRAME"
        assert await env.redis.get(tracking_location_key(booking.id)) is None

        # 3. Null Island from helper -> TRACKING_INVALID_FRAME, socket stays open
        await helper_ws.send_json({"type": "gps_ping", "latitude": 0.0, "longitude": 0.0})
        null_err = await helper_ws.receive_json()
        assert null_err["type"] == "error"
        assert null_err["code"] == "TRACKING_INVALID_FRAME"

        # 4. Valid helper gps_ping -> Redis updated (7200s TTL), customer gets location_update +
        #    route_update, helper gets route_update ONLY (no location_update echo)
        await helper_ws.send_json(
            {
                "type": "gps_ping",
                "latitude": 6.5244,
                "longitude": 3.3792,
                "heading": 45.0,
                "speed_mps": 7.2,
                "accuracy_m": 5.0,
            }
        )

        cust_loc = await customer_ws.receive_json()
        cust_route = await customer_ws.receive_json()
        helper_route = await helper_ws.receive_json()

        assert cust_loc["type"] == "location_update"
        assert cust_loc["latitude"] == 6.5244
        assert cust_loc["longitude"] == 3.3792
        assert cust_loc["accuracy_m"] == 5.0

        assert cust_route["type"] == "route_update"
        assert helper_route["type"] == "route_update"
        assert cust_route["distance_meters"] == helper_route["distance_meters"] == 1450.0
        assert cust_route["duration_seconds"] == helper_route["duration_seconds"] == 310.0
        assert cust_route["is_nearby"] is False
        assert helper_route["is_nearby"] is False
        assert (
            cust_route["geometry"]
            == helper_route["geometry"]
            == [
                [3.3792, 6.5244],
                [3.3796, 6.527],
                [3.38, 6.53],
            ]
        )

        assert (
            7000
            <= await env.redis.ttl(tracking_location_key(booking.id))
            <= TRACKING_STATE_TTL_SECONDS
        )
        route_ttl = await env.redis.ttl(tracking_route_key(booking.id))
        assert 7000 <= route_ttl <= TRACKING_STATE_TTL_SECONDS

        # 5. Immediate second gps_ping (< 2s) -> TRACKING_RATE_LIMITED, socket stays open
        await helper_ws.send_json({"type": "gps_ping", "latitude": 6.5250, "longitude": 3.3793})
        flood_err = await helper_ws.receive_json()
        assert flood_err["type"] == "error"
        assert flood_err["code"] == "TRACKING_RATE_LIMITED"
        assert len(env.routing_provider.calls) == 1

        # Socket still open after rate-limit error
        await helper_ws.send_json({"type": "ping"})
        assert await helper_ws.receive_json() == {"type": "pong"}


@pytest.mark.asyncio
async def test_booking_start_teardown_closes_both_sockets_with_1000(
    tracking_env: tuple[AsyncClient, _TrackingTestEnv],
) -> None:
    client, env = tracking_env
    customer_id = env.add_user(role="customer")
    helper_id = env.add_user(role="helper")
    booking = env.add_booking(
        customer_id=customer_id,
        helper_id=helper_id,
        status="en_route",
    )

    helper_ticket = await _issue_ticket(client, env.auth_headers(helper_id, "helper"))
    customer_ticket = await _issue_ticket(client, env.auth_headers(customer_id, "customer"))

    async with (
        _ASGIWebSocketClient(
            app, f"/api/v1/ws/tracking/{booking.id}", f"ticket={helper_ticket}"
        ) as helper_ws,
        _ASGIWebSocketClient(
            app, f"/api/v1/ws/tracking/{booking.id}", f"ticket={customer_ticket}"
        ) as customer_ws,
    ):
        # Seed live state via one helper ping
        await helper_ws.send_json({"type": "gps_ping", "latitude": 6.5244, "longitude": 3.3792})
        _ = await customer_ws.receive_json()  # location_update
        _ = await customer_ws.receive_json()  # route_update
        _ = await helper_ws.receive_json()  # route_update

        assert await env.redis.get(tracking_location_key(booking.id)) is not None
        assert await env.redis.get(tracking_route_key(booking.id)) is not None

        # Transition booking to in_progress via HTTP router (exercises bookings/router DI hook)
        start_resp = await client.post(
            f"/api/v1/bookings/{booking.id}/start",
            headers=env.auth_headers(helper_id, "helper"),
        )
        assert start_resp.status_code == 200
        assert start_resp.json()["status"] == "in_progress"

        # Both Redis keys deleted
        assert await env.redis.get(tracking_location_key(booking.id)) is None
        assert await env.redis.get(tracking_route_key(booking.id)) is None

        # Both sockets receive tracking_ended and are closed with 1000
        helper_end = await helper_ws.receive_json()
        customer_end = await customer_ws.receive_json()
        assert helper_end == {
            "type": "tracking_ended",
            "booking_id": str(booking.id),
            "reason": "booking_started",
        }
        assert customer_end == {
            "type": "tracking_ended",
            "booking_id": str(booking.id),
            "reason": "booking_started",
        }

        assert await helper_ws.receive_close() == 1000
        assert await customer_ws.receive_close() == 1000


@pytest.mark.asyncio
async def test_idle_timeout_recheck_closes_socket_with_4409_when_booking_leaves_en_route(
    tracking_env: tuple[AsyncClient, _TrackingTestEnv],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, env = tracking_env
    monkeypatch.setattr(tracking_router_mod, "WS_RECEIVE_TIMEOUT_SECONDS", 0.05)

    customer_id = env.add_user(role="customer")
    helper_id = env.add_user(role="helper")
    booking = env.add_booking(
        customer_id=customer_id,
        helper_id=helper_id,
        status="en_route",
    )

    ticket = await _issue_ticket(client, env.auth_headers(customer_id, "customer"))
    async with _ASGIWebSocketClient(
        app,
        f"/api/v1/ws/tracking/{booking.id}",
        f"ticket={ticket}",
    ) as customer_ws:
        booking.status = "in_progress"
        assert await customer_ws.receive_close(timeout=2.0) == 4409


@pytest.mark.asyncio
async def test_live_gps_ping_sets_is_nearby_true_within_proximity_threshold(
    tracking_env: tuple[AsyncClient, _TrackingTestEnv],
) -> None:
    client, env = tracking_env
    env.routing_provider._default_route = RouteResult(
        distance_meters=54.0,
        duration_seconds=8.0,
        geometry=[(8.5321, 12.0123), (8.5326, 12.0124)],
        is_fallback=False,
    )
    customer_id = env.add_user(role="customer")
    helper_id = env.add_user(role="helper")
    booking = env.add_booking(
        customer_id=customer_id,
        helper_id=helper_id,
        status="en_route",
    )

    helper_ticket = await _issue_ticket(client, env.auth_headers(helper_id, "helper"))
    customer_ticket = await _issue_ticket(client, env.auth_headers(customer_id, "customer"))

    async with (
        _ASGIWebSocketClient(
            app, f"/api/v1/ws/tracking/{booking.id}", f"ticket={helper_ticket}"
        ) as helper_ws,
        _ASGIWebSocketClient(
            app, f"/api/v1/ws/tracking/{booking.id}", f"ticket={customer_ticket}"
        ) as customer_ws,
    ):
        await helper_ws.send_json(
            {
                "type": "gps_ping",
                "latitude": 12.0123,
                "longitude": 8.5321,
                "accuracy_m": 15.0,
            }
        )
        cust_loc = await customer_ws.receive_json()
        cust_route = await customer_ws.receive_json()
        helper_route = await helper_ws.receive_json()

        assert cust_loc["accuracy_m"] == 15.0
        assert cust_route["distance_meters"] == 54.0
        assert cust_route["is_nearby"] is True
        assert helper_route["is_nearby"] is True
