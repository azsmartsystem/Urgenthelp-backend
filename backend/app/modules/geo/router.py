"""Geo module router — reverse-geocoding preview endpoints."""

import uuid
from typing import Annotated

import redis.asyncio as aioredis
from app.core.config import Settings, get_settings
from app.core.exceptions import InvalidTokenError
from app.core.geocoding import GeocodingService, get_geocoding_service
from app.core.security import TokenPayload, get_current_user
from app.db.redis import get_redis
from app.modules.geo.schemas import ReverseGeocodeResponse
from app.modules.geo.service import GeoService
from fastapi import APIRouter, Depends, Query

router = APIRouter()


def _get_geocoding_service(
    settings: Annotated[Settings, Depends(get_settings)],
    redis_client: Annotated[aioredis.Redis, Depends(get_redis)],
) -> GeocodingService:
    return get_geocoding_service(settings=settings, redis_client=redis_client)


def _get_service(
    redis_client: Annotated[aioredis.Redis, Depends(get_redis)],
    settings: Annotated[Settings, Depends(get_settings)],
    geocoding_service: Annotated[GeocodingService | None, Depends(_get_geocoding_service)] = None,
) -> GeoService:
    return GeoService(
        redis_client=redis_client,
        settings=settings,
        geocoding_service=geocoding_service,
    )


def _parse_user_id(current_user: TokenPayload) -> uuid.UUID:
    try:
        return uuid.UUID(current_user.sub)
    except ValueError as exc:
        raise InvalidTokenError(detail="Token subject is not a valid UUID.") from exc


@router.get(
    "/reverse",
    response_model=ReverseGeocodeResponse,
    status_code=200,
    summary="Preview reverse-geocoded area/street from coordinates",
)
async def reverse_geocode_preview(
    latitude: Annotated[float, Query(ge=-90.0, le=90.0, description="WGS84 latitude.")],
    longitude: Annotated[float, Query(ge=-180.0, le=180.0, description="WGS84 longitude.")],
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[GeoService, Depends(_get_service)],
) -> ReverseGeocodeResponse:
    """Resolve coordinates into a human-readable street/area preview without saving.

    Intended for prompting users who already have a saved manual address before replacing it
    via `PUT /api/v1/users/me`. Protected by authentication and per-user rate limiting; returns
    `address: null` when the upstream geocoding lookup fails or yields no area label.
    """
    return await service.reverse_geocode_preview(
        user_id=_parse_user_id(current_user),
        latitude=latitude,
        longitude=longitude,
    )
