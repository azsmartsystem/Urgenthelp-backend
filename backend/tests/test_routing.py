"""Unit tests for pluggable road-routing providers, Redis caching, fallback, and settings."""

from unittest.mock import AsyncMock

import fakeredis.aioredis
import httpx
import pytest
from app.core.config import Settings
from app.core.geo import haversine_km
from app.core.routing import (
    FALLBACK_SPEED_KMH,
    MockRoutingProvider,
    OSRMRoutingProvider,
    RouteResult,
    RoutingService,
    get_routing_provider,
    get_routing_service,
    haversine_fallback_route,
)
from pydantic import ValidationError


@pytest.mark.asyncio
async def test_osrm_provider_parses_route_and_converts_lng_lat_order() -> None:
    seen_path: list[str] = []
    seen_params: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_path.append(request.url.path)
        seen_params.update(dict(request.url.params))
        return httpx.Response(
            200,
            json={
                "code": "Ok",
                "routes": [
                    {
                        "distance": 4250.5,
                        "duration": 612.3,
                        "geometry": {
                            "type": "LineString",
                            "coordinates": [
                                [3.3792, 6.5244],
                                [3.3850, 6.5300],
                                [3.4000, 6.5400],
                            ],
                        },
                    }
                ],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = OSRMRoutingProvider(
            base_url="http://osrm.internal:5000/",
            http_client=client,
        )
        result = await provider.get_route(6.5244, 3.3792, 6.5400, 3.4000)

    assert result == RouteResult(
        distance_meters=4250.5,
        duration_seconds=612.3,
        geometry=[(3.3792, 6.5244), (3.3850, 6.5300), (3.4000, 6.5400)],
        is_fallback=False,
    )
    assert seen_path == ["/route/v1/driving/3.379200,6.524400;3.400000,6.540000"]
    assert seen_params["overview"] == "full"
    assert seen_params["geometries"] == "geojson"
    assert seen_params["steps"] == "false"


@pytest.mark.asyncio
async def test_osrm_provider_returns_none_on_errors_and_malformed_payloads() -> None:
    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(timeout_handler)) as client:
        provider = OSRMRoutingProvider(http_client=client)
        assert await provider.get_route(6.5244, 3.3792, 6.5400, 3.4000) is None

    def server_error_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="Service Unavailable")

    async with httpx.AsyncClient(transport=httpx.MockTransport(server_error_handler)) as client:
        provider = OSRMRoutingProvider(http_client=client)
        assert await provider.get_route(6.5244, 3.3792, 6.5400, 3.4000) is None

    def bad_json_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="not-json")

    async with httpx.AsyncClient(transport=httpx.MockTransport(bad_json_handler)) as client:
        provider = OSRMRoutingProvider(http_client=client)
        assert await provider.get_route(6.5244, 3.3792, 6.5400, 3.4000) is None

    def no_route_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": "NoRoute", "routes": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(no_route_handler)) as client:
        provider = OSRMRoutingProvider(http_client=client)
        assert await provider.get_route(6.5244, 3.3792, 6.5400, 3.4000) is None

    def malformed_geom_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "code": "Ok",
                "routes": [
                    {
                        "distance": 100.0,
                        "duration": 20.0,
                        "geometry": {"type": "LineString", "coordinates": [[3.3792, 6.5244]]},
                    }
                ],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(malformed_geom_handler)) as client:
        provider = OSRMRoutingProvider(http_client=client)
        assert await provider.get_route(6.5244, 3.3792, 6.5400, 3.4000) is None

    def non_linestring_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "code": "Ok",
                "routes": [
                    {
                        "distance": 100.0,
                        "duration": 20.0,
                        "geometry": {
                            "type": "Polygon",
                            "coordinates": [[3.3792, 6.5244], [3.4000, 6.5400]],
                        },
                    }
                ],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(non_linestring_handler)) as client:
        provider = OSRMRoutingProvider(http_client=client)
        assert await provider.get_route(6.5244, 3.3792, 6.5400, 3.4000) is None

    def out_of_range_wgs84_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "code": "Ok",
                "routes": [
                    {
                        "distance": 100.0,
                        "duration": 20.0,
                        "geometry": {
                            "type": "LineString",
                            "coordinates": [[181.0, 6.5244], [3.4000, 95.0]],
                        },
                    }
                ],
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(out_of_range_wgs84_handler)
    ) as client:
        provider = OSRMRoutingProvider(http_client=client)
        assert await provider.get_route(6.5244, 3.3792, 6.5400, 3.4000) is None

    def huge_int_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "code": "Ok",
                "routes": [
                    {
                        "distance": 10**400,
                        "duration": 20.0,
                        "geometry": {
                            "type": "LineString",
                            "coordinates": [[3.3792, 6.5244], [3.4000, 6.5400]],
                        },
                    }
                ],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(huge_int_handler)) as client:
        provider = OSRMRoutingProvider(http_client=client)
        assert await provider.get_route(6.5244, 3.3792, 6.5400, 3.4000) is None


def test_haversine_fallback_route_computes_25kmh_eta_and_lng_lat_geometry() -> None:
    origin_lat, origin_lng = 6.5244, 3.3792
    dest_lat, dest_lng = 6.6018, 3.3515
    expected_km = haversine_km(origin_lat, origin_lng, dest_lat, dest_lng)

    result = haversine_fallback_route(origin_lat, origin_lng, dest_lat, dest_lng)
    assert result.is_fallback is True
    assert result.geometry == [(origin_lng, origin_lat), (dest_lng, dest_lat)]
    assert result.distance_meters == pytest.approx(round(expected_km * 1000.0, 2), abs=1e-2)
    assert result.duration_seconds == pytest.approx(
        round((expected_km / FALLBACK_SPEED_KMH) * 3600.0, 2),
        abs=1e-2,
    )

    same_point = haversine_fallback_route(6.5244, 3.3792, 6.5244, 3.3792)
    assert same_point.distance_meters == 0.0
    assert same_point.duration_seconds == 0.0
    assert same_point.geometry == [(3.3792, 6.5244), (3.3792, 6.5244)]


@pytest.mark.asyncio
async def test_routing_service_caches_quantized_road_route_and_skips_caching_fallback() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    road_route = RouteResult(
        distance_meters=3100.0,
        duration_seconds=420.0,
        geometry=[(3.3792, 6.5244), (3.3900, 6.5350), (3.4000, 6.5400)],
        is_fallback=False,
    )
    mock_provider = MockRoutingProvider(
        responses={(6.5244, 3.3792, 6.5400, 3.4000): road_route},
    )
    service = RoutingService(provider=mock_provider, redis_client=redis, cache_ttl_seconds=300)

    first = await service.get_route(6.52444, 3.37921, 6.54001, 3.40004)
    second = await service.get_route(6.52441, 3.37924, 6.54004, 3.40001)

    assert first == road_route
    assert second == road_route
    assert len(mock_provider.calls) == 1
    cache_key = "route:6.5244,3.3792:6.5400,3.4000"
    assert await redis.get(cache_key) is not None
    cached_ttl = await redis.ttl(cache_key)
    assert 0 < cached_ttl <= 300

    # Fallback routes must NOT be cached over road routes
    failing_provider = MockRoutingProvider(should_fail=True)
    failing_service = RoutingService(provider=failing_provider, redis_client=redis)
    fb_1 = await failing_service.get_route(12.0123, 8.5321, 12.0500, 8.5600)
    fb_2 = await failing_service.get_route(12.0123, 8.5321, 12.0500, 8.5600)

    assert fb_1.is_fallback is True
    assert fb_2.is_fallback is True
    assert fb_1.geometry == [(8.5321, 12.0123), (8.5600, 12.0500)]
    assert len(failing_provider.calls) == 2
    assert await redis.get("route:12.0123,8.5321:12.0500,8.5600") is None


@pytest.mark.asyncio
async def test_routing_service_same_origin_dest_and_provider_exception_fallback() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    provider = MockRoutingProvider()
    service = RoutingService(provider=provider, redis_client=redis)

    same = await service.get_route(6.5244, 3.3792, 6.5244, 3.3792)
    assert same == RouteResult(
        distance_meters=0.0,
        duration_seconds=0.0,
        geometry=[(3.3792, 6.5244), (3.3792, 6.5244)],
        is_fallback=False,
    )
    assert provider.calls == []

    # Provider raising an exception degrades gracefully to Haversine fallback
    exploding_provider = AsyncMock()
    exploding_provider.get_route.side_effect = httpx.ConnectTimeout("timeout")
    fallback_service = RoutingService(provider=exploding_provider, redis_client=redis)
    fb = await fallback_service.get_route(6.5244, 3.3792, 6.5400, 3.4000)
    assert fb.is_fallback is True
    assert fb.geometry == [(3.3792, 6.5244), (3.4000, 6.5400)]


@pytest.mark.asyncio
async def test_routing_service_survives_redis_errors_and_corrupt_cache() -> None:
    broken_redis = AsyncMock()
    broken_redis.get.side_effect = RuntimeError("redis down")
    broken_redis.set.side_effect = RuntimeError("redis down")

    road_route = RouteResult(
        distance_meters=1500.0,
        duration_seconds=210.0,
        geometry=[(3.3792, 6.5244), (3.3900, 6.5350)],
        is_fallback=False,
    )
    provider = MockRoutingProvider(default_route=road_route)
    service = RoutingService(provider=provider, redis_client=broken_redis)

    assert await service.get_route(6.5244, 3.3792, 6.5350, 3.3900) == road_route
    assert len(provider.calls) == 1

    # Corrupt cache entry is ignored and falls through to provider
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    await redis.set("route:6.5244,3.3792:6.5350,3.3900", "{not-valid-json")
    service_with_corrupt = RoutingService(provider=provider, redis_client=redis)
    assert await service_with_corrupt.get_route(6.5244, 3.3792, 6.5350, 3.3900) == road_route
    assert len(provider.calls) == 2

    # Negative cached distance/duration is rejected and falls through to provider
    await redis.set(
        "route:6.5244,3.3792:6.5350,3.3900",
        '{"distance_meters": -10.0, "duration_seconds": 50.0, '
        '"geometry": [[3.3792, 6.5244], [3.39, 6.535]], "is_fallback": false}',
    )
    assert await service_with_corrupt.get_route(6.5244, 3.3792, 6.5350, 3.3900) == road_route
    assert len(provider.calls) == 3

    # Bytes cache values (decode_responses=False) are decoded and returned cleanly
    raw_redis = fakeredis.aioredis.FakeRedis(decode_responses=False)
    await raw_redis.set(
        "route:6.5244,3.3792:6.5350,3.3900",
        b'{"distance_meters": 1500.0, "duration_seconds": 210.0, '
        b'"geometry": [[3.3792, 6.5244], [3.39, 6.535]], "is_fallback": false}',
    )
    service_with_bytes = RoutingService(provider=provider, redis_client=raw_redis)
    assert await service_with_bytes.get_route(6.5244, 3.3792, 6.5350, 3.3900) == road_route
    assert len(provider.calls) == 3


@pytest.mark.parametrize("env", ["staging", "production"])
def test_routing_settings_reject_mock_and_public_osrm_in_staging_and_production(
    monkeypatch: pytest.MonkeyPatch,
    env: str,
) -> None:
    monkeypatch.setenv("ENVIRONMENT", env)
    monkeypatch.setenv("DEV_STATIC_OTP", "")
    monkeypatch.setenv("STORAGE_PROVIDER", "local")

    # Reject ROUTING_PROVIDER="mock"
    monkeypatch.setenv("ROUTING_PROVIDER", "mock")
    monkeypatch.setenv("OSRM_BASE_URL", "http://osrm.internal:5000")
    with pytest.raises(ValidationError, match="ROUTING_PROVIDER"):
        Settings()

    # Reject public demo server router.project-osrm.org (with and without trailing DNS dot)
    monkeypatch.setenv("ROUTING_PROVIDER", "osrm")
    monkeypatch.setenv("OSRM_BASE_URL", "https://router.project-osrm.org")
    with pytest.raises(ValidationError, match=r"router\.project-osrm\.org"):
        Settings()

    monkeypatch.setenv("OSRM_BASE_URL", "https://router.project-osrm.org.")
    with pytest.raises(ValidationError, match=r"router\.project-osrm\.org"):
        Settings()

    # Accept self-hosted OSRM in staging/production and forward factory parameters
    monkeypatch.setenv("OSRM_BASE_URL", "http://osrm.internal:5000")
    monkeypatch.setenv("ROUTING_TIMEOUT_SECONDS", "7.5")
    monkeypatch.setenv("ROUTING_CACHE_TTL_SECONDS", "180")
    cfg = Settings()
    provider = get_routing_provider(cfg)
    assert isinstance(provider, OSRMRoutingProvider)
    assert provider._base_url == "http://osrm.internal:5000"
    assert provider._timeout_seconds == 7.5

    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    service = get_routing_service(cfg, redis_client=redis)
    assert isinstance(service, RoutingService)
    assert service._redis is redis
    assert service._cache_ttl_seconds == 180
    assert isinstance(service._provider, OSRMRoutingProvider)
    assert service._provider._base_url == "http://osrm.internal:5000"
    assert service._provider._timeout_seconds == 7.5


def test_routing_settings_allow_mock_in_development(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.setenv("ROUTING_PROVIDER", "mock")
    cfg = Settings()
    assert isinstance(get_routing_provider(cfg), MockRoutingProvider)
