"""Pluggable reverse-geocoding providers and Redis-cached lookup service."""

from typing import Protocol

import httpx
import redis.asyncio as aioredis
import structlog
from app.core.config import Settings

logger = structlog.get_logger(__name__)

MAX_RESOLVED_ADDRESS_LENGTH = 500

_NOMINATIM_ROAD_KEYS: tuple[str, ...] = (
    "road",
    "pedestrian",
    "footway",
    "residential",
    "cycleway",
    "path",
)
_NOMINATIM_AREA_KEYS: tuple[str, ...] = (
    "neighbourhood",
    "suburb",
    "quarter",
    "city_district",
    "locality",
    "residential",
    "hamlet",
    "village",
)
_NOMINATIM_CITY_KEYS: tuple[str, ...] = (
    "city",
    "town",
    "municipality",
    "state_district",
    "county",
    "state",
    "region",
)

_GOOGLE_AREA_TYPES: tuple[str, ...] = (
    "sublocality_level_1",
    "sublocality",
    "neighborhood",
)
_GOOGLE_CITY_TYPES: tuple[str, ...] = (
    "locality",
    "administrative_area_level_2",
    "administrative_area_level_1",
)


class GeocodingProvider(Protocol):
    """Protocol implemented by all reverse-geocoding backends."""

    async def reverse_geocode(self, latitude: float, longitude: float) -> str | None:
        """Resolve WGS84 coordinates into a human-readable street/area, or ``None``."""
        ...


def format_address_parts(parts: list[str | None], *, max_parts: int = 3) -> str | None:
    """Deduplicate, join, and bound structured address parts into a display string."""
    selected: list[str] = []
    seen_lower: set[str] = set()

    for part in parts:
        if not part:
            continue
        cleaned = " ".join(part.split()).strip()
        if not cleaned:
            continue
        key = cleaned.casefold()
        if key in seen_lower:
            continue
        seen_lower.add(key)
        selected.append(cleaned)
        if len(selected) >= max_parts:
            break

    if not selected:
        return None

    joined = ", ".join(selected)
    if len(joined) > MAX_RESOLVED_ADDRESS_LENGTH:
        return joined[:MAX_RESOLVED_ADDRESS_LENGTH].rstrip(" ,") or None
    return joined


def _first_non_empty_str(mapping: dict[object, object], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        value = mapping.get(key)
        if isinstance(value, str):
            stripped = value.strip()
            if stripped:
                return stripped
    return None


def _normalize_resolved_address(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = " ".join(value.split()).strip()
    if not stripped:
        return None
    if len(stripped) > MAX_RESOLVED_ADDRESS_LENGTH:
        return stripped[:MAX_RESOLVED_ADDRESS_LENGTH].rstrip(" ,") or None
    return stripped


class NominatimGeocodingProvider:
    """OpenStreetMap Nominatim reverse-geocoding provider."""

    def __init__(
        self,
        *,
        timeout_seconds: float = 6.0,
        user_agent: str = "UrgentHelp/0.1 (support@urgenthelp.com)",
        base_url: str = "https://nominatim.openstreetmap.org/reverse",
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._timeout_seconds = timeout_seconds
        self._user_agent = user_agent
        self._base_url = base_url
        self._http_client = http_client

    async def reverse_geocode(self, latitude: float, longitude: float) -> str | None:
        """Query Nominatim and format ``road, area, city`` without house numbers."""
        params = {
            "lat": f"{latitude:.6f}",
            "lon": f"{longitude:.6f}",
            "format": "jsonv2",
            "addressdetails": "1",
            "zoom": "16",
        }
        headers = {
            "User-Agent": self._user_agent,
            "Accept-Language": "en",
        }

        try:
            if self._http_client is not None:
                response = await self._http_client.get(
                    self._base_url,
                    params=params,
                    headers=headers,
                    timeout=self._timeout_seconds,
                )
            else:
                async with httpx.AsyncClient(timeout=self._timeout_seconds) as client:
                    response = await client.get(self._base_url, params=params, headers=headers)
        except httpx.HTTPError as exc:
            logger.warning(
                "geocoding_lookup_failed",
                provider="nominatim",
                error_type=type(exc).__name__,
            )
            return None

        if response.status_code != 200:
            logger.warning(
                "geocoding_lookup_failed",
                provider="nominatim",
                status_code=response.status_code,
            )
            return None

        try:
            raw: object = response.json()
        except ValueError as exc:
            logger.warning(
                "geocoding_lookup_failed",
                provider="nominatim",
                error_type=type(exc).__name__,
            )
            return None

        if not isinstance(raw, dict):
            return None
        address_obj = raw.get("address")
        if isinstance(address_obj, dict):
            road = _first_non_empty_str(address_obj, _NOMINATIM_ROAD_KEYS)
            area = _first_non_empty_str(address_obj, _NOMINATIM_AREA_KEYS)
            city = _first_non_empty_str(address_obj, _NOMINATIM_CITY_KEYS)
            structured = format_address_parts([road, area, city], max_parts=3)
            if structured is not None:
                return structured

        display_name = raw.get("display_name")
        if isinstance(display_name, str) and display_name.strip():
            raw_parts: list[str | None] = [
                part.strip()
                for part in display_name.split(",")
                if part.strip() and not part.strip().isdigit()
            ]
            return format_address_parts(raw_parts, max_parts=3)
        return None


class GoogleMapsGeocodingProvider:
    """Google Maps Geocoding API reverse-geocoding provider."""

    def __init__(
        self,
        *,
        api_key: str,
        timeout_seconds: float = 6.0,
        base_url: str = "https://maps.googleapis.com/maps/api/geocode/json",
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._api_key = api_key
        self._timeout_seconds = timeout_seconds
        self._base_url = base_url
        self._http_client = http_client

    async def reverse_geocode(self, latitude: float, longitude: float) -> str | None:
        """Query Google Geocoding API and extract ``route, area, city``."""
        params = {
            "latlng": f"{latitude:.6f},{longitude:.6f}",
            "key": self._api_key,
            "language": "en",
        }

        try:
            if self._http_client is not None:
                response = await self._http_client.get(
                    self._base_url,
                    params=params,
                    timeout=self._timeout_seconds,
                )
            else:
                async with httpx.AsyncClient(timeout=self._timeout_seconds) as client:
                    response = await client.get(self._base_url, params=params)
        except httpx.HTTPError as exc:
            # Never log str(exc) — httpx exceptions may include the full URL with API key.
            logger.warning(
                "geocoding_lookup_failed",
                provider="google",
                error_type=type(exc).__name__,
            )
            return None

        if response.status_code != 200:
            logger.warning(
                "geocoding_lookup_failed",
                provider="google",
                status_code=response.status_code,
            )
            return None

        try:
            raw: object = response.json()
        except ValueError as exc:
            logger.warning(
                "geocoding_lookup_failed",
                provider="google",
                error_type=type(exc).__name__,
            )
            return None

        if not isinstance(raw, dict):
            return None

        api_status = raw.get("status")
        if api_status != "OK":
            if api_status != "ZERO_RESULTS":
                logger.warning(
                    "geocoding_lookup_failed",
                    provider="google",
                    api_status=str(api_status),
                )
            return None

        results = raw.get("results")
        if not isinstance(results, list) or not results:
            return None

        route: str | None = None
        area: str | None = None
        city: str | None = None

        for result_item in results:
            if not isinstance(result_item, dict):
                continue
            components = result_item.get("address_components")
            if not isinstance(components, list):
                continue
            for comp in components:
                if not isinstance(comp, dict):
                    continue
                long_name = comp.get("long_name")
                comp_types = comp.get("types")
                if not isinstance(long_name, str) or not isinstance(comp_types, list):
                    continue
                stripped_name = long_name.strip()
                if not stripped_name:
                    continue
                type_set = {t for t in comp_types if isinstance(t, str)}
                if "street_number" in type_set or "plus_code" in type_set:
                    continue
                if route is None and "route" in type_set:
                    route = stripped_name
                if area is None and any(t in type_set for t in _GOOGLE_AREA_TYPES):
                    area = stripped_name
                if city is None and any(t in type_set for t in _GOOGLE_CITY_TYPES):
                    city = stripped_name
            if route is not None and area is not None and city is not None:
                break

        return format_address_parts([route, area, city], max_parts=3)


class MockGeocodingProvider:
    """In-memory mock reverse-geocoding provider for unit and API tests."""

    def __init__(
        self,
        *,
        default_address: str | None = None,
        responses: dict[tuple[float, float], str | None] | None = None,
        should_fail: bool = False,
    ) -> None:
        self._default_address = default_address
        self._responses: dict[tuple[float, float], str | None] = {
            (round(lat, 4), round(lon, 4)): value for (lat, lon), value in (responses or {}).items()
        }
        self._should_fail = should_fail
        self.calls: list[tuple[float, float]] = []

    async def reverse_geocode(self, latitude: float, longitude: float) -> str | None:
        """Record call and return configured mock address or ``None``."""
        self.calls.append((latitude, longitude))
        if self._should_fail:
            return None
        key = (round(latitude, 4), round(longitude, 4))
        if key in self._responses:
            return self._responses[key]
        return self._default_address


class GeocodingService:
    """Coordinates reverse-geocoding lookups with a shared Redis coordinate cache."""

    def __init__(
        self,
        *,
        provider: GeocodingProvider,
        redis_client: aioredis.Redis | None = None,
        cache_ttl_seconds: int = 2_592_000,
    ) -> None:
        self._provider = provider
        self._redis = redis_client
        self._cache_ttl_seconds = cache_ttl_seconds

    @staticmethod
    def _cache_key(latitude: float, longitude: float) -> str:
        return f"geo:rev:{latitude:.4f}:{longitude:.4f}"

    async def reverse_geocode(self, latitude: float, longitude: float) -> str | None:
        """Resolve coordinates to a street/area label using Redis cache when available."""
        cache_key = self._cache_key(latitude, longitude)

        if self._redis is not None:
            try:
                cached = await self._redis.get(cache_key)
                if isinstance(cached, str):
                    normalized_cached = _normalize_resolved_address(cached)
                    if normalized_cached is not None:
                        return normalized_cached
            except Exception as exc:
                logger.warning(
                    "geocoding_cache_read_failed",
                    error_type=type(exc).__name__,
                )

        resolved = _normalize_resolved_address(
            await self._provider.reverse_geocode(latitude, longitude)
        )

        if resolved is not None and self._redis is not None:
            try:
                await self._redis.set(cache_key, resolved, ex=self._cache_ttl_seconds)
            except Exception as exc:
                logger.warning(
                    "geocoding_cache_write_failed",
                    error_type=type(exc).__name__,
                )

        return resolved


def get_geocoding_provider(settings: Settings) -> GeocodingProvider:
    """Instantiate the configured ``GeocodingProvider``."""
    if settings.GEOCODING_PROVIDER == "google":
        if not settings.GOOGLE_MAPS_API_KEY:
            raise ValueError("GOOGLE_MAPS_API_KEY must be set when GEOCODING_PROVIDER is 'google'.")
        return GoogleMapsGeocodingProvider(
            api_key=settings.GOOGLE_MAPS_API_KEY,
            timeout_seconds=settings.GEOCODING_TIMEOUT_SECONDS,
        )
    if settings.GEOCODING_PROVIDER == "mock":
        return MockGeocodingProvider()
    return NominatimGeocodingProvider(
        timeout_seconds=settings.GEOCODING_TIMEOUT_SECONDS,
        user_agent=settings.GEOCODING_USER_AGENT,
    )


def get_geocoding_service(
    settings: Settings,
    redis_client: aioredis.Redis | None = None,
) -> GeocodingService:
    """Build a ``GeocodingService`` wired to the active provider and Redis cache."""
    return GeocodingService(
        provider=get_geocoding_provider(settings),
        redis_client=redis_client,
        cache_ttl_seconds=settings.GEOCODING_CACHE_TTL_SECONDS,
    )
