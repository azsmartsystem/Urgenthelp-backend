"""API tests for Geo reverse-geocoding preview endpoint."""

import uuid
from collections.abc import AsyncGenerator

import fakeredis.aioredis
import pytest
from app.core.config import Settings, get_settings
from app.core.geocoding import GeocodingService, MockGeocodingProvider
from app.core.routing import MockRoutingProvider, RouteResult, RoutingService
from app.core.security import create_access_token
from app.db.redis import get_redis
from app.main import app
from app.modules.geo.router import _get_geocoding_service, _get_routing_service
from httpx import ASGITransport, AsyncClient


@pytest.fixture
def fake_redis_instance() -> fakeredis.aioredis.FakeRedis:
    return fakeredis.aioredis.FakeRedis(decode_responses=True)


@pytest.fixture
def test_settings() -> Settings:
    return get_settings()


@pytest.fixture
def mock_geocoding_provider() -> MockGeocodingProvider:
    return MockGeocodingProvider(
        responses={(12.0123, 8.5321): "Burma Road, Sabon Gari, Kano"},
    )


@pytest.fixture
async def geo_client(
    fake_redis_instance: fakeredis.aioredis.FakeRedis,
    test_settings: Settings,
    mock_geocoding_provider: MockGeocodingProvider,
) -> AsyncGenerator[
    tuple[AsyncClient, fakeredis.aioredis.FakeRedis, MockGeocodingProvider],
    None,
]:
    async def override_get_redis() -> AsyncGenerator[fakeredis.aioredis.FakeRedis, None]:
        yield fake_redis_instance

    def override_get_settings() -> Settings:
        return test_settings

    def override_get_geocoding_service() -> GeocodingService:
        return GeocodingService(
            provider=mock_geocoding_provider,
            redis_client=fake_redis_instance,
            cache_ttl_seconds=test_settings.GEOCODING_CACHE_TTL_SECONDS,
        )

    app.dependency_overrides[get_redis] = override_get_redis
    app.dependency_overrides[get_settings] = override_get_settings
    app.dependency_overrides[_get_geocoding_service] = override_get_geocoding_service

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client, fake_redis_instance, mock_geocoding_provider

    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_api_geo_reverse_requires_auth_and_validates_coords(
    geo_client: tuple[AsyncClient, fakeredis.aioredis.FakeRedis, MockGeocodingProvider],
    test_settings: Settings,
) -> None:
    client, _, _ = geo_client

    unauth = await client.get("/api/v1/geo/reverse?latitude=12.0123&longitude=8.5321")
    assert unauth.status_code == 401

    token = create_access_token(user_id=uuid.uuid4(), role="customer", settings=test_settings)
    headers = {"Authorization": f"Bearer {token}"}

    null_island = await client.get(
        "/api/v1/geo/reverse?latitude=0.0&longitude=0.0",
        headers=headers,
    )
    assert null_island.status_code == 422
    assert null_island.json()["code"] == "GEO_INVALID_COORDINATES"

    out_of_bounds = await client.get(
        "/api/v1/geo/reverse?latitude=91.0&longitude=8.5321",
        headers=headers,
    )
    assert out_of_bounds.status_code == 422


@pytest.mark.asyncio
async def test_api_geo_reverse_success_failure_and_rate_limit(
    geo_client: tuple[AsyncClient, fakeredis.aioredis.FakeRedis, MockGeocodingProvider],
    test_settings: Settings,
) -> None:
    client, redis, provider = geo_client
    user_id = uuid.uuid4()
    token = create_access_token(user_id=user_id, role="customer", settings=test_settings)
    headers = {"Authorization": f"Bearer {token}"}

    ok_resp = await client.get(
        "/api/v1/geo/reverse?latitude=12.0123&longitude=8.5321",
        headers=headers,
    )
    assert ok_resp.status_code == 200
    assert ok_resp.json() == {
        "latitude": 12.0123,
        "longitude": 8.5321,
        "address": "Burma Road, Sabon Gari, Kano",
    }

    # Lookup failure returns 200 with address: null
    fail_resp = await client.get(
        "/api/v1/geo/reverse?latitude=6.5&longitude=3.3",
        headers=headers,
    )
    assert fail_resp.status_code == 200
    assert fail_resp.json() == {
        "latitude": 6.5,
        "longitude": 3.3,
        "address": None,
    }
    assert len(provider.calls) == 2

    # Exceeding GEOCODING_RATE_LIMIT_PER_MINUTE returns 429 with Retry-After header
    await redis.set(
        f"geo:rate:{user_id}",
        str(test_settings.GEOCODING_RATE_LIMIT_PER_MINUTE),
        ex=45,
    )
    limited_resp = await client.get(
        "/api/v1/geo/reverse?latitude=12.0123&longitude=8.5321",
        headers=headers,
    )
    assert limited_resp.status_code == 429
    assert limited_resp.json()["code"] == "GEO_RATE_LIMITED"
    assert int(limited_resp.headers["Retry-After"]) >= 1


@pytest.fixture
def mock_routing_provider() -> MockRoutingProvider:
    return MockRoutingProvider(
        responses={
            (6.5244, 3.3792, 6.5400, 3.4000): RouteResult(
                distance_meters=3120.0,
                duration_seconds=450.0,
                geometry=[(3.3792, 6.5244), (3.3890, 6.5320), (3.4000, 6.5400)],
                is_fallback=False,
            ),
            (12.0123, 8.5321, 12.0500, 8.5600): None,
        },
    )


@pytest.fixture
async def route_client(
    fake_redis_instance: fakeredis.aioredis.FakeRedis,
    test_settings: Settings,
    mock_routing_provider: MockRoutingProvider,
) -> AsyncGenerator[
    tuple[AsyncClient, fakeredis.aioredis.FakeRedis, MockRoutingProvider],
    None,
]:
    async def override_get_redis() -> AsyncGenerator[fakeredis.aioredis.FakeRedis, None]:
        yield fake_redis_instance

    def override_get_settings() -> Settings:
        return test_settings

    def override_get_routing_service() -> RoutingService:
        return RoutingService(
            provider=mock_routing_provider,
            redis_client=fake_redis_instance,
            cache_ttl_seconds=test_settings.ROUTING_CACHE_TTL_SECONDS,
        )

    app.dependency_overrides[get_redis] = override_get_redis
    app.dependency_overrides[get_settings] = override_get_settings
    app.dependency_overrides[_get_routing_service] = override_get_routing_service

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client, fake_redis_instance, mock_routing_provider

    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_api_geo_route_requires_auth_and_validates_coords(
    route_client: tuple[AsyncClient, fakeredis.aioredis.FakeRedis, MockRoutingProvider],
    test_settings: Settings,
) -> None:
    client, _, _ = route_client

    unauth = await client.get(
        "/api/v1/geo/route?origin_lat=6.5244&origin_lng=3.3792&dest_lat=6.5400&dest_lng=3.4000",
    )
    assert unauth.status_code == 401

    token = create_access_token(user_id=uuid.uuid4(), role="customer", settings=test_settings)
    headers = {"Authorization": f"Bearer {token}"}

    null_origin = await client.get(
        "/api/v1/geo/route?origin_lat=0.0&origin_lng=0.0&dest_lat=6.5400&dest_lng=3.4000",
        headers=headers,
    )
    assert null_origin.status_code == 422
    assert null_origin.json()["code"] == "GEO_INVALID_COORDINATES"

    null_dest = await client.get(
        "/api/v1/geo/route?origin_lat=6.5244&origin_lng=3.3792&dest_lat=0.0&dest_lng=0.0",
        headers=headers,
    )
    assert null_dest.status_code == 422
    assert null_dest.json()["code"] == "GEO_INVALID_COORDINATES"

    out_of_bounds = await client.get(
        "/api/v1/geo/route?origin_lat=91.0&origin_lng=3.3792&dest_lat=6.5400&dest_lng=3.4000",
        headers=headers,
    )
    assert out_of_bounds.status_code == 422


@pytest.mark.asyncio
async def test_api_geo_route_success_cache_fallback_and_rate_limit(
    route_client: tuple[AsyncClient, fakeredis.aioredis.FakeRedis, MockRoutingProvider],
    test_settings: Settings,
) -> None:
    client, redis, provider = route_client
    user_id = uuid.uuid4()
    token = create_access_token(user_id=user_id, role="customer", settings=test_settings)
    headers = {"Authorization": f"Bearer {token}"}

    ok_resp = await client.get(
        "/api/v1/geo/route?origin_lat=6.52444&origin_lng=3.37921&dest_lat=6.54001&dest_lng=3.40004",
        headers=headers,
    )
    assert ok_resp.status_code == 200
    assert ok_resp.json() == {
        "distance_meters": 3120.0,
        "duration_seconds": 450.0,
        "geometry": [[3.3792, 6.5244], [3.3890, 6.5320], [3.4000, 6.5400]],
        "is_fallback": False,
    }
    assert len(provider.calls) == 1

    # Second call matching at 4 decimals hits Redis cache without invoking provider
    cached_resp = await client.get(
        "/api/v1/geo/route?origin_lat=6.52441&origin_lng=3.37924&dest_lat=6.54004&dest_lng=3.40001",
        headers=headers,
    )
    assert cached_resp.status_code == 200
    assert cached_resp.json() == ok_resp.json()
    assert len(provider.calls) == 1

    # Same origin & dest returns 0 distance/duration and 2-point geometry
    same_resp = await client.get(
        "/api/v1/geo/route?origin_lat=6.5244&origin_lng=3.3792&dest_lat=6.5244&dest_lng=3.3792",
        headers=headers,
    )
    assert same_resp.status_code == 200
    assert same_resp.json() == {
        "distance_meters": 0.0,
        "duration_seconds": 0.0,
        "geometry": [[3.3792, 6.5244], [3.3792, 6.5244]],
        "is_fallback": False,
    }

    # Provider failure returns 200 with Haversine fallback and is_fallback=True
    fb_resp = await client.get(
        "/api/v1/geo/route?origin_lat=12.0123&origin_lng=8.5321&dest_lat=12.0500&dest_lng=8.5600",
        headers=headers,
    )
    assert fb_resp.status_code == 200
    fb_data = fb_resp.json()
    assert fb_data["is_fallback"] is True
    assert fb_data["geometry"] == [[8.5321, 12.0123], [8.5600, 12.0500]]
    assert fb_data["distance_meters"] > 0.0
    assert fb_data["duration_seconds"] > 0.0

    # Exceeding ROUTING_RATE_LIMIT_PER_MINUTE returns 429 with Retry-After header
    await redis.set(
        f"geo:route:rate:{user_id}",
        str(test_settings.ROUTING_RATE_LIMIT_PER_MINUTE),
        ex=45,
    )
    limited_resp = await client.get(
        "/api/v1/geo/route?origin_lat=6.5244&origin_lng=3.3792&dest_lat=6.5400&dest_lng=3.4000",
        headers=headers,
    )
    assert limited_resp.status_code == 429
    assert limited_resp.json()["code"] == "GEO_ROUTE_RATE_LIMITED"
    assert int(limited_resp.headers["Retry-After"]) >= 1
