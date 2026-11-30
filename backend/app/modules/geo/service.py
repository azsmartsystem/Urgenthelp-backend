"""Geo service — rate-limited reverse-geocoding preview business logic."""

import uuid

import redis.asyncio as aioredis
import structlog
from app.core.config import Settings, get_settings
from app.core.exceptions import GeocodingRateLimitError, InvalidCoordinatesError
from app.core.geocoding import GeocodingService, get_geocoding_service
from app.modules.geo.schemas import ReverseGeocodeResponse

logger = structlog.get_logger(__name__)

_RATE_LIMIT_WINDOW_SECONDS = 60


class GeoService:
    """Encapsulates rate-limited reverse-geocoding preview lookups."""

    def __init__(
        self,
        redis_client: aioredis.Redis,
        settings: Settings | None = None,
        geocoding_service: GeocodingService | None = None,
    ) -> None:
        self._redis = redis_client
        self._settings = settings or get_settings()
        self._geocoding_service = geocoding_service or get_geocoding_service(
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
