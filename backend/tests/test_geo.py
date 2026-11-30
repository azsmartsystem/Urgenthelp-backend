"""API tests for Geo reverse-geocoding preview endpoint."""

import uuid
from collections.abc import AsyncGenerator

import fakeredis.aioredis
import pytest
from app.core.config import Settings, get_settings
from app.core.geocoding import GeocodingService, MockGeocodingProvider
from app.core.security import create_access_token
from app.db.redis import get_redis
from app.main import app
from app.modules.geo.router import _get_geocoding_service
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
