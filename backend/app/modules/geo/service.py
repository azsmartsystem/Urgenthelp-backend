"""Geo service — stateless reverse-geocoding preview and road-routing business logic."""

import uuid

import redis.asyncio as aioredis
import structlog
from app.core.config import Settings, get_settings
from app.core.exceptions import (
    GeocodingRateLimitError,
    InvalidCoordinatesError,
    RoutingRateLimitError,
)
from app.core.geocoding import GeocodingService, get_geocoding_service
from app.core.routing import RoutingService, get_routing_service
from app.modules.geo.schemas import ReverseGeocodeResponse, RouteResponse

logger = structlog.get_logger(__name__)

_RATE_LIMIT_WINDOW_SECONDS = 60


class GeoService:
    """Encapsulates rate-limited reverse-geocoding preview and routing lookups."""

    def __init__(
        self,
        redis_client: aioredis.Redis,
        settings: Settings | None = None,
        geocoding_service: GeocodingService | None = None,
        routing_service: RoutingService | None = None,
    ) -> None:
        self._redis = redis_client
        self._settings = settings or get_settings()
        self._geocoding_service = geocoding_service or get_geocoding_service(
            settings=self._settings,
            redis_client=self._redis,
        )
        self._routing_service = routing_service or get_routing_service(
            settings=self._settings,
            redis_client=self._redis,
        )

    async def reverse_geocode_preview(
        self,
        *,
        user_id: uuid.UUID,
        latitude: float,
        longitude: float,
    ) -> ReverseGeocodeResponse:
        """Resolve a human-readable street/area preview for authenticated clients."""
        if latitude == 0.0 and longitude == 0.0:
            raise InvalidCoordinatesError(
                context={"latitude": latitude, "longitude": longitude},
            )

        rate_key = f"geo:rate:{user_id}"
        count = int(await self._redis.incr(rate_key))
        if count == 1:
            await self._redis.expire(rate_key, _RATE_LIMIT_WINDOW_SECONDS)

        if count > self._settings.GEOCODING_RATE_LIMIT_PER_MINUTE:
            ttl = await self._redis.ttl(rate_key)
            retry_after = max(int(ttl), 1)
            raise GeocodingRateLimitError(
                context={"user_id": str(user_id), "retry_after": retry_after},
            )

        address = await self._geocoding_service.reverse_geocode(latitude, longitude)
        logger.info(
            "geo_reverse_preview",
            user_id=str(user_id),
            resolved=address is not None,
        )
        return ReverseGeocodeResponse(
            latitude=latitude,
            longitude=longitude,
            address=address,
        )

    async def get_route(
        self,
        *,
        user_id: uuid.UUID,
        origin_lat: float,
        origin_lng: float,
        dest_lat: float,
        dest_lng: float,
    ) -> RouteResponse:
        """Compute a road route and ETA between two WGS84 coordinates for authenticated clients."""
        if (origin_lat == 0.0 and origin_lng == 0.0) or (dest_lat == 0.0 and dest_lng == 0.0):
            raise InvalidCoordinatesError(
                context={
                    "origin_lat": origin_lat,
                    "origin_lng": origin_lng,
                    "dest_lat": dest_lat,
                    "dest_lng": dest_lng,
                },
            )

        rate_key = f"geo:route:rate:{user_id}"
        count = int(await self._redis.incr(rate_key))
        if count == 1 or await self._redis.ttl(rate_key) == -1:
            await self._redis.expire(rate_key, _RATE_LIMIT_WINDOW_SECONDS)

        if count > self._settings.ROUTING_RATE_LIMIT_PER_MINUTE:
            ttl = await self._redis.ttl(rate_key)
            retry_after = max(int(ttl), 1)
            raise RoutingRateLimitError(
                context={"user_id": str(user_id), "retry_after": retry_after},
            )

        route = await self._routing_service.get_route(
            origin_lat=origin_lat,
            origin_lng=origin_lng,
            dest_lat=dest_lat,
            dest_lng=dest_lng,
        )
        logger.info(
            "geo_route_computed",
            user_id=str(user_id)[:8] + "...",
            distance_meters=route.distance_meters,
            duration_seconds=route.duration_seconds,
            is_fallback=route.is_fallback,
        )
        return RouteResponse(
            distance_meters=route.distance_meters,
            duration_seconds=route.duration_seconds,
            geometry=route.geometry,
            is_fallback=route.is_fallback,
        )
