"""Unit tests for GeoService reverse-geocoding preview and rate limiting."""

import uuid

import fakeredis.aioredis
import pytest
from app.core.config import Settings, get_settings
from app.core.exceptions import (
    GeocodingRateLimitError,
    InvalidCoordinatesError,
    RoutingRateLimitError,
)
from app.core.geocoding import GeocodingService, MockGeocodingProvider
from app.core.routing import MockRoutingProvider, RouteResult, RoutingService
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


@pytest.mark.asyncio
async def test_get_route_returns_road_route_and_fallback_on_provider_failure(
    fake_redis: fakeredis.aioredis.FakeRedis,
    settings: Settings,
) -> None:
    user_id = uuid.uuid4()
    road_route = RouteResult(
        distance_meters=2450.0,
        duration_seconds=380.0,
        geometry=[(3.3792, 6.5244), (3.3900, 6.5350), (3.4000, 6.5400)],
        is_fallback=False,
    )
    provider = MockRoutingProvider(default_route=road_route)
    service = GeoService(
        redis_client=fake_redis,
        settings=settings,
        routing_service=RoutingService(provider=provider, redis_client=fake_redis),
    )

    resp = await service.get_route(
        user_id=user_id,
        origin_lat=6.5244,
        origin_lng=3.3792,
        dest_lat=6.5400,
        dest_lng=3.4000,
    )
    assert resp.distance_meters == 2450.0
    assert resp.duration_seconds == 380.0
    assert resp.geometry == [(3.3792, 6.5244), (3.3900, 6.5350), (3.4000, 6.5400)]
    assert resp.is_fallback is False

    # Provider failure degrades gracefully to Haversine fallback
    failing_service = GeoService(
        redis_client=fake_redis,
        settings=settings,
        routing_service=RoutingService(
            provider=MockRoutingProvider(should_fail=True),
            redis_client=fake_redis,
        ),
    )
    fallback_resp = await failing_service.get_route(
        user_id=user_id,
        origin_lat=12.0123,
        origin_lng=8.5321,
        dest_lat=12.0500,
        dest_lng=8.5600,
    )
    assert fallback_resp.is_fallback is True
    assert fallback_resp.geometry == [(8.5321, 12.0123), (8.5600, 12.0500)]
    assert fallback_resp.distance_meters > 0.0
    assert fallback_resp.duration_seconds > 0.0


@pytest.mark.asyncio
async def test_get_route_rejects_null_island_before_rate_limit_and_enforces_limit(
    fake_redis: fakeredis.aioredis.FakeRedis,
    settings: Settings,
) -> None:
    user_id = uuid.uuid4()
    limited_settings = settings.model_copy(update={"ROUTING_RATE_LIMIT_PER_MINUTE": 2})
    provider = MockRoutingProvider()
    service = GeoService(
        redis_client=fake_redis,
        settings=limited_settings,
        routing_service=RoutingService(provider=provider, redis_client=fake_redis),
    )

    with pytest.raises(InvalidCoordinatesError):
        await service.get_route(
            user_id=user_id,
            origin_lat=0.0,
            origin_lng=0.0,
            dest_lat=6.5400,
            dest_lng=3.4000,
        )

    with pytest.raises(InvalidCoordinatesError):
        await service.get_route(
            user_id=user_id,
            origin_lat=6.5244,
            origin_lng=3.3792,
            dest_lat=0.0,
            dest_lng=0.0,
        )

    # Null-island rejections must not have incremented the rate counter or called provider
    assert await fake_redis.get(f"geo:route:rate:{user_id}") is None
    assert provider.calls == []

    await service.get_route(
        user_id=user_id,
        origin_lat=6.5244,
        origin_lng=3.3792,
        dest_lat=6.5400,
        dest_lng=3.4000,
    )
    rate_ttl = await fake_redis.ttl(f"geo:route:rate:{user_id}")
    assert 0 < rate_ttl <= 60
    await service.get_route(
        user_id=user_id,
        origin_lat=6.5245,
        origin_lng=3.3793,
        dest_lat=6.5401,
        dest_lng=3.4001,
    )

    with pytest.raises(RoutingRateLimitError) as exc_info:
        await service.get_route(
            user_id=user_id,
            origin_lat=6.5246,
            origin_lng=3.3794,
            dest_lat=6.5402,
            dest_lng=3.4002,
        )

    retry_after = exc_info.value.context.get("retry_after")
    assert isinstance(retry_after, int)
    assert retry_after >= 1
