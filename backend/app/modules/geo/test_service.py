"""Unit tests for GeoService reverse-geocoding preview and rate limiting."""

import uuid

import fakeredis.aioredis
import pytest
from app.core.config import Settings, get_settings
from app.core.exceptions import GeocodingRateLimitError, InvalidCoordinatesError
from app.core.geocoding import GeocodingService, MockGeocodingProvider
from app.modules.geo.service import GeoService


@pytest.fixture
def fake_redis() -> fakeredis.aioredis.FakeRedis:
    return fakeredis.aioredis.FakeRedis(decode_responses=True)


@pytest.fixture
def settings() -> Settings:
    return get_settings()


@pytest.mark.asyncio
async def test_reverse_geocode_preview_returns_resolved_address_and_null_on_failure(
    fake_redis: fakeredis.aioredis.FakeRedis,
    settings: Settings,
) -> None:
    user_id = uuid.uuid4()
    provider = MockGeocodingProvider(default_address="Burma Road, Sabon Gari, Kano")
    service = GeoService(
        redis_client=fake_redis,
        settings=settings,
        geocoding_service=GeocodingService(provider=provider, redis_client=fake_redis),
    )

    resp = await service.reverse_geocode_preview(
        user_id=user_id,
        latitude=12.0123,
        longitude=8.5321,
    )
    assert resp.latitude == 12.0123
    assert resp.longitude == 8.5321
    assert resp.address == "Burma Road, Sabon Gari, Kano"

    # Lookup failure yields address=None cleanly
    failing_service = GeoService(
        redis_client=fake_redis,
        settings=settings,
        geocoding_service=GeocodingService(
            provider=MockGeocodingProvider(should_fail=True),
            redis_client=fake_redis,
        ),
    )
    failed_resp = await failing_service.reverse_geocode_preview(
        user_id=user_id,
        latitude=6.5,
        longitude=3.3,
    )
    assert failed_resp.latitude == 6.5
    assert failed_resp.longitude == 3.3
    assert failed_resp.address is None


@pytest.mark.asyncio
async def test_reverse_geocode_preview_rejects_null_island_and_enforces_rate_limit(
    fake_redis: fakeredis.aioredis.FakeRedis,
    settings: Settings,
) -> None:
    user_id = uuid.uuid4()
    limited_settings = settings.model_copy(update={"GEOCODING_RATE_LIMIT_PER_MINUTE": 2})
    provider = MockGeocodingProvider(default_address="Egbe Road, Sabon Gari, Kano")
    service = GeoService(
        redis_client=fake_redis,
        settings=limited_settings,
        geocoding_service=GeocodingService(provider=provider, redis_client=fake_redis),
    )

    with pytest.raises(InvalidCoordinatesError):
        await service.reverse_geocode_preview(user_id=user_id, latitude=0.0, longitude=0.0)

    await service.reverse_geocode_preview(user_id=user_id, latitude=12.0123, longitude=8.5321)
    await service.reverse_geocode_preview(user_id=user_id, latitude=12.0124, longitude=8.5322)

    with pytest.raises(GeocodingRateLimitError) as exc_info:
        await service.reverse_geocode_preview(user_id=user_id, latitude=12.0125, longitude=8.5323)

    retry_after = exc_info.value.context.get("retry_after")
    assert isinstance(retry_after, int)
    assert retry_after >= 1
