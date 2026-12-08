"""Pluggable road-routing providers and Redis-cached routing/ETA service."""

import json
import math
from dataclasses import dataclass
from typing import Protocol, TypeGuard

import httpx
import redis.asyncio as aioredis
import structlog
from app.core.config import Settings
from app.core.geo import haversine_km

logger = structlog.get_logger(__name__)

FALLBACK_SPEED_KMH: float = 25.0


@dataclass(frozen=True, slots=True)
class RouteResult:
    """Computed route polyline and travel estimates.

    ``geometry`` is strictly a list of ``(longitude, latitude)`` pairs in WGS84.
    """

    distance_meters: float
    duration_seconds: float
    geometry: list[tuple[float, float]]
    is_fallback: bool = False


class RoutingProvider(Protocol):
    """Protocol implemented by all road-routing backends."""

    async def get_route(
        self,
        origin_lat: float,
        origin_lng: float,
        dest_lat: float,
        dest_lng: float,
    ) -> RouteResult | None:
        """Resolve road route and ETA between two WGS84 coordinates, or ``None``."""
        ...


def _is_finite_number(value: object) -> TypeGuard[int | float]:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(float(value))
    except OverflowError:
        return False


def _parse_coordinate_pairs(raw_coords: object) -> list[tuple[float, float]] | None:
    if not isinstance(raw_coords, list) or len(raw_coords) < 2:
        return None
    parsed: list[tuple[float, float]] = []
    for item in raw_coords:
        if not isinstance(item, (list, tuple)) or len(item) < 2:
            return None
        lng_raw = item[0]
        lat_raw = item[1]
        if not _is_finite_number(lng_raw) or not _is_finite_number(lat_raw):
            return None
        lng = float(lng_raw)
        lat = float(lat_raw)
        if not (-180.0 <= lng <= 180.0 and -90.0 <= lat <= 90.0):
            return None
        parsed.append((lng, lat))
    return parsed


def _parse_osrm_response(raw: object) -> RouteResult | None:
    """Narrow and validate an OSRM `/route/v1/driving` JSON payload."""
    if not isinstance(raw, dict):
        return None
    if raw.get("code") != "Ok":
        return None

    routes = raw.get("routes")
    if not isinstance(routes, list) or not routes:
        return None

    first_route = routes[0]
    if not isinstance(first_route, dict):
        return None

    distance = first_route.get("distance")
    duration = first_route.get("duration")
    if not _is_finite_number(distance) or not _is_finite_number(duration):
        return None
    if float(distance) < 0.0 or float(duration) < 0.0:
        return None

    geometry_obj = first_route.get("geometry")
    if not isinstance(geometry_obj, dict) or geometry_obj.get("type") != "LineString":
        return None

    coordinates = _parse_coordinate_pairs(geometry_obj.get("coordinates"))
    if coordinates is None:
        return None

    return RouteResult(
        distance_meters=float(distance),
        duration_seconds=float(duration),
        geometry=coordinates,
        is_fallback=False,
    )


def _serialize_route(route: RouteResult) -> str:
    payload: dict[str, object] = {
        "distance_meters": route.distance_meters,
        "duration_seconds": route.duration_seconds,
        "geometry": [[lng, lat] for lng, lat in route.geometry],
        "is_fallback": route.is_fallback,
    }
    return json.dumps(payload)


def _deserialize_route(raw_str: str) -> RouteResult | None:
    try:
        raw: object = json.loads(raw_str)
    except ValueError:
        return None

    if not isinstance(raw, dict):
        return None

    distance = raw.get("distance_meters")
    duration = raw.get("duration_seconds")
    is_fallback = raw.get("is_fallback")
    if (
        not _is_finite_number(distance)
        or not _is_finite_number(duration)
        or not isinstance(is_fallback, bool)
    ):
        return None
    if float(distance) < 0.0 or float(duration) < 0.0:
        return None

    coordinates = _parse_coordinate_pairs(raw.get("geometry"))
    if coordinates is None:
        return None

    return RouteResult(
        distance_meters=float(distance),
        duration_seconds=float(duration),
        geometry=coordinates,
        is_fallback=is_fallback,
    )


def haversine_fallback_route(
    origin_lat: float,
    origin_lng: float,
    dest_lat: float,
    dest_lng: float,
) -> RouteResult:
    """Compute a deterministic straight-line fallback route using 25 km/h urban speed."""
    distance_km = haversine_km(origin_lat, origin_lng, dest_lat, dest_lng)
    distance_meters = round(distance_km * 1000.0, 2)
    duration_seconds = round((distance_km / FALLBACK_SPEED_KMH) * 3600.0, 2)
    return RouteResult(
        distance_meters=distance_meters,
        duration_seconds=duration_seconds,
        geometry=[(origin_lng, origin_lat), (dest_lng, dest_lat)],
        is_fallback=True,
    )


class OSRMRoutingProvider:
    """OSRM HTTP routing provider (`/route/v1/driving`)."""

    def __init__(
        self,
        *,
        base_url: str = "https://router.project-osrm.org",
        timeout_seconds: float = 5.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout_seconds = timeout_seconds
        self._http_client = http_client

    async def get_route(
        self,
        origin_lat: float,
        origin_lng: float,
        dest_lat: float,
        dest_lng: float,
    ) -> RouteResult | None:
        """Query OSRM driving route and return parsed ``RouteResult`` or ``None``."""
        url = (
            f"{self._base_url}/route/v1/driving/"
            f"{origin_lng:.6f},{origin_lat:.6f};{dest_lng:.6f},{dest_lat:.6f}"
        )
        params = {
            "overview": "full",
            "geometries": "geojson",
            "steps": "false",
        }

        try:
            if self._http_client is not None:
                response = await self._http_client.get(
                    url,
                    params=params,
                    timeout=self._timeout_seconds,
                )
            else:
                async with httpx.AsyncClient(timeout=self._timeout_seconds) as client:
                    response = await client.get(url, params=params)
        except httpx.HTTPError as exc:
            logger.warning(
                "routing_lookup_failed",
                provider="osrm",
                error_type=type(exc).__name__,
            )
            return None

        if response.status_code != 200:
            logger.warning(
                "routing_lookup_failed",
                provider="osrm",
                status_code=response.status_code,
            )
            return None

        try:
            raw: object = response.json()
        except ValueError as exc:
            logger.warning(
                "routing_lookup_failed",
                provider="osrm",
                error_type=type(exc).__name__,
            )
            return None

        parsed = _parse_osrm_response(raw)
        if parsed is None:
            logger.warning(
                "routing_lookup_failed",
                provider="osrm",
                reason="invalid_or_empty_route",
            )
        return parsed


class MockRoutingProvider:
    """In-memory mock routing provider for unit tests, API tests, and local dev."""

    def __init__(
        self,
        *,
        default_route: RouteResult | None = None,
        responses: dict[tuple[float, float, float, float], RouteResult | None] | None = None,
        should_fail: bool = False,
    ) -> None:
        self._default_route = default_route
        self._responses: dict[tuple[float, float, float, float], RouteResult | None] = {
            (round(o_lat, 4), round(o_lng, 4), round(d_lat, 4), round(d_lng, 4)): value
            for (o_lat, o_lng, d_lat, d_lng), value in (responses or {}).items()
        }
        self._should_fail = should_fail
        self.calls: list[tuple[float, float, float, float]] = []

    async def get_route(
        self,
        origin_lat: float,
        origin_lng: float,
        dest_lat: float,
        dest_lng: float,
    ) -> RouteResult | None:
        """Record call and return configured mock route, synthetic road route, or ``None``."""
        self.calls.append((origin_lat, origin_lng, dest_lat, dest_lng))
        if self._should_fail:
            return None
        key = (
            round(origin_lat, 4),
            round(origin_lng, 4),
            round(dest_lat, 4),
            round(dest_lng, 4),
        )
        if key in self._responses:
            return self._responses[key]
        if self._default_route is not None:
            return self._default_route
        distance_km = haversine_km(origin_lat, origin_lng, dest_lat, dest_lng)
        return RouteResult(
            distance_meters=round(distance_km * 1000.0, 2),
            duration_seconds=round((distance_km / FALLBACK_SPEED_KMH) * 3600.0, 2),
            geometry=[(origin_lng, origin_lat), (dest_lng, dest_lat)],
            is_fallback=False,
        )


class RoutingService:
    """Coordinates road-routing lookups with a shared Redis cache and Haversine fallback."""

    def __init__(
        self,
        *,
        provider: RoutingProvider,
        redis_client: aioredis.Redis | None = None,
        cache_ttl_seconds: int = 300,
    ) -> None:
        self._provider = provider
        self._redis = redis_client
        self._cache_ttl_seconds = cache_ttl_seconds

    @staticmethod
    def _cache_key(
        origin_lat: float,
        origin_lng: float,
        dest_lat: float,
        dest_lng: float,
    ) -> str:
        return f"route:{origin_lat:.4f},{origin_lng:.4f}:{dest_lat:.4f},{dest_lng:.4f}"

    async def get_route(
        self,
        origin_lat: float,
        origin_lng: float,
        dest_lat: float,
        dest_lng: float,
    ) -> RouteResult:
        """Resolve a road route using Redis cache when available, falling back to Haversine."""
        if origin_lat == dest_lat and origin_lng == dest_lng:
            return RouteResult(
                distance_meters=0.0,
                duration_seconds=0.0,
                geometry=[(origin_lng, origin_lat), (dest_lng, dest_lat)],
                is_fallback=False,
            )

        cache_key = self._cache_key(origin_lat, origin_lng, dest_lat, dest_lng)

        if self._redis is not None:
            try:
                cached_raw: object = await self._redis.get(cache_key)
                if isinstance(cached_raw, bytes):
                    cached_str: str | None = cached_raw.decode("utf-8")
                elif isinstance(cached_raw, str):
                    cached_str = cached_raw
                else:
                    cached_str = None
                if cached_str is not None:
                    deserialized = _deserialize_route(cached_str)
                    if deserialized is not None:
                        return deserialized
            except Exception as exc:
                logger.warning(
                    "routing_cache_read_failed",
                    error_type=type(exc).__name__,
                )

        result: RouteResult | None
        try:
            result = await self._provider.get_route(
                origin_lat,
                origin_lng,
                dest_lat,
                dest_lng,
            )
        except Exception as exc:
            logger.warning(
                "routing_provider_error",
                error_type=type(exc).__name__,
            )
            result = None

        if result is None:
            fallback = haversine_fallback_route(origin_lat, origin_lng, dest_lat, dest_lng)
            logger.warning(
                "routing_fallback_used",
                origin_lat=round(origin_lat, 4),
                origin_lng=round(origin_lng, 4),
                dest_lat=round(dest_lat, 4),
                dest_lng=round(dest_lng, 4),
                distance_meters=fallback.distance_meters,
                duration_seconds=fallback.duration_seconds,
            )
            return fallback

        if not result.is_fallback and self._redis is not None:
            try:
                await self._redis.set(
                    cache_key,
                    _serialize_route(result),
                    ex=self._cache_ttl_seconds,
                )
            except Exception as exc:
                logger.warning(
                    "routing_cache_write_failed",
                    error_type=type(exc).__name__,
                )

        return result


def get_routing_provider(settings: Settings) -> RoutingProvider:
    """Instantiate the configured ``RoutingProvider``."""
    if settings.ROUTING_PROVIDER == "mock":
        return MockRoutingProvider()
    return OSRMRoutingProvider(
        base_url=str(settings.OSRM_BASE_URL),
        timeout_seconds=settings.ROUTING_TIMEOUT_SECONDS,
    )


def get_routing_service(
    settings: Settings,
    redis_client: aioredis.Redis | None = None,
) -> RoutingService:
    """Build a ``RoutingService`` wired to the active provider and Redis cache."""
    return RoutingService(
        provider=get_routing_provider(settings),
        redis_client=redis_client,
        cache_ttl_seconds=settings.ROUTING_CACHE_TTL_SECONDS,
    )
