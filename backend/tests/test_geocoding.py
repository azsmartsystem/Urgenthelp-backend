"""Unit tests for pluggable reverse-geocoding providers, caching, and settings."""

from unittest.mock import AsyncMock

import fakeredis.aioredis
import httpx
import pytest
from app.core.config import Settings
from app.core.geocoding import (
    MAX_RESOLVED_ADDRESS_LENGTH,
    GeocodingService,
    GoogleMapsGeocodingProvider,
    MockGeocodingProvider,
    NominatimGeocodingProvider,
    format_address_parts,
    get_geocoding_provider,
)
from pydantic import ValidationError


def test_format_address_parts_deduplicates_and_bounds() -> None:
    parts: list[str | None] = ["  Egbe Road ", "Sabon Gari", "sabon gari", "Kano", "Nigeria"]
    assert format_address_parts(parts) == "Egbe Road, Sabon Gari, Kano"
    assert format_address_parts([None, "   ", ""]) is None
    long_road = "A" * 600
    formatted = format_address_parts([long_road, "Kano"])
    assert formatted is not None
    assert len(formatted) == MAX_RESOLVED_ADDRESS_LENGTH


@pytest.mark.asyncio
async def test_nominatim_provider_parses_structured_address_and_sends_user_agent() -> None:
    seen_headers: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.update(dict(request.headers))
        assert request.url.params["format"] == "jsonv2"
        assert request.url.params["addressdetails"] == "1"
        return httpx.Response(
            200,
            json={
                "display_name": "14, Egbe Road, Sabon Gari, Fagge, Kano, 700211, Nigeria",
                "address": {
                    "house_number": "14",
                    "road": "Egbe Road",
                    "suburb": "Sabon Gari",
                    "city": "Kano",
                    "postcode": "700211",
                    "country": "Nigeria",
                },
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        provider = NominatimGeocodingProvider(
            user_agent="UrgentHelp-Test/1.0",
            http_client=client,
        )
        result = await provider.reverse_geocode(12.0123, 8.5321)

    assert result == "Egbe Road, Sabon Gari, Kano"
    assert seen_headers.get("user-agent") == "UrgentHelp-Test/1.0"


@pytest.mark.asyncio
async def test_nominatim_provider_falls_back_without_road_and_handles_failures() -> None:
    def area_only_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "address": {
                    "neighbourhood": "Lekki Phase 1",
                    "state": "Lagos",
                }
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(area_only_handler)) as client:
        provider = NominatimGeocodingProvider(http_client=client)
        assert await provider.reverse_geocode(6.4474, 3.4723) == "Lekki Phase 1, Lagos"

    def state_district_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "address": {
                    "locality": "Tarauni",
                    "state_district": "Kano",
                }
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(state_district_handler)) as client:
        provider = NominatimGeocodingProvider(http_client=client)
        assert await provider.reverse_geocode(12.0195, 8.5274) == "Tarauni, Kano"

    def display_name_only_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "display_name": "Nassarawa, 700213, Kano, Nigeria",
                "address": {"country": "Nigeria"},
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(display_name_only_handler)
    ) as client:
        provider = NominatimGeocodingProvider(http_client=client)
        assert await provider.reverse_geocode(12.0195, 8.5274) == "Nassarawa, Kano, Nigeria"

    def rate_limited_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, text="Too Many Requests")

    async with httpx.AsyncClient(transport=httpx.MockTransport(rate_limited_handler)) as client:
        provider = NominatimGeocodingProvider(http_client=client)
        assert await provider.reverse_geocode(6.4474, 3.4723) is None

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(timeout_handler)) as client:
        provider = NominatimGeocodingProvider(http_client=client)
        assert await provider.reverse_geocode(6.4474, 3.4723) is None

    def bad_json_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="not-json")

    async with httpx.AsyncClient(transport=httpx.MockTransport(bad_json_handler)) as client:
        provider = NominatimGeocodingProvider(http_client=client)
        assert await provider.reverse_geocode(6.4474, 3.4723) is None


@pytest.mark.asyncio
async def test_google_maps_provider_parses_components_and_handles_errors() -> None:
    def ok_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["key"] == "test-google-key"
        return httpx.Response(
            200,
            json={
                "status": "OK",
                "results": [
                    {
                        "address_components": [
                            {"long_name": "14", "types": ["street_number"]},
                            {"long_name": "2G5J+X8", "types": ["plus_code"]},
                            {"long_name": "Burma Road", "types": ["route"]},
                            {"long_name": "Sabon Gari", "types": ["sublocality_level_1"]},
                            {"long_name": "Kano", "types": ["locality"]},
                        ]
                    }
                ],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(ok_handler)) as client:
        provider = GoogleMapsGeocodingProvider(api_key="test-google-key", http_client=client)
        assert await provider.reverse_geocode(12.0123, 8.5321) == "Burma Road, Sabon Gari, Kano"

    def zero_results_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "ZERO_RESULTS", "results": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(zero_results_handler)) as client:
        provider = GoogleMapsGeocodingProvider(api_key="test-google-key", http_client=client)
        assert await provider.reverse_geocode(12.0123, 8.5321) is None

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("timeout", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(timeout_handler)) as client:
        provider = GoogleMapsGeocodingProvider(api_key="test-google-key", http_client=client)
        assert await provider.reverse_geocode(12.0123, 8.5321) is None


@pytest.mark.asyncio
async def test_geocoding_service_caches_success_and_skips_caching_failures() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    mock_provider = MockGeocodingProvider(
        responses={(12.0123, 8.5321): "Egbe Road, Sabon Gari, Kano"},
    )
    service = GeocodingService(provider=mock_provider, redis_client=redis, cache_ttl_seconds=3600)

    first = await service.reverse_geocode(12.01234, 8.53211)
    second = await service.reverse_geocode(12.01231, 8.53214)

    assert first == "Egbe Road, Sabon Gari, Kano"
    assert second == "Egbe Road, Sabon Gari, Kano"
    assert len(mock_provider.calls) == 1
    assert await redis.get("geo:rev:12.0123:8.5321") == "Egbe Road, Sabon Gari, Kano"

    # Failures (None) must NOT be cached so subsequent lookups retry
    fail_provider = MockGeocodingProvider(should_fail=True)
    fail_service = GeocodingService(provider=fail_provider, redis_client=redis)
    assert await fail_service.reverse_geocode(6.4474, 3.4723) is None
    assert await fail_service.reverse_geocode(6.4474, 3.4723) is None
    assert len(fail_provider.calls) == 2
    assert await redis.get("geo:rev:6.4474:3.4723") is None


@pytest.mark.asyncio
async def test_geocoding_service_survives_redis_errors() -> None:
    broken_redis = AsyncMock()
    broken_redis.get.side_effect = RuntimeError("redis down")
    broken_redis.set.side_effect = RuntimeError("redis down")

    provider = MockGeocodingProvider(default_address="Admiralty Way, Lekki Phase 1, Lagos")
    service = GeocodingService(provider=provider, redis_client=broken_redis)

    assert await service.reverse_geocode(6.4474, 3.4723) == "Admiralty Way, Lekki Phase 1, Lagos"
    assert len(provider.calls) == 1


def test_geocoding_settings_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEOCODING_PROVIDER", "nominatim")
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", "   ")
    cfg = Settings()
    assert cfg.GOOGLE_MAPS_API_KEY is None
    assert isinstance(get_geocoding_provider(cfg), NominatimGeocodingProvider)

    monkeypatch.setenv("GEOCODING_USER_AGENT", "   ")
    with pytest.raises(ValidationError, match="GEOCODING_USER_AGENT"):
        Settings()

    monkeypatch.setenv("GEOCODING_USER_AGENT", "UrgentHelp/0.1 (support@urgenthelp.com)")
    monkeypatch.setenv("GEOCODING_PROVIDER", "google")
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", "")
    with pytest.raises(ValidationError, match="GOOGLE_MAPS_API_KEY"):
        Settings()

    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", "AIzaSyTestKey123")
    google_cfg = Settings()
    assert isinstance(get_geocoding_provider(google_cfg), GoogleMapsGeocodingProvider)
