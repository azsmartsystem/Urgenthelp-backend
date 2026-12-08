"""Pydantic schemas for the geo module."""

from app.schemas.base import AppBaseModel
from pydantic import Field


class ReverseGeocodeResponse(AppBaseModel):
    """Reverse-geocoding preview response for GPS coordinates."""

    latitude: float = Field(ge=-90.0, le=90.0, description="Queried WGS84 latitude.")
    longitude: float = Field(ge=-180.0, le=180.0, description="Queried WGS84 longitude.")
    address: str | None = Field(
        default=None,
        description=(
            "Human-readable street/area resolved from coordinates, or null if lookup failed."
        ),
    )


class RouteResponse(AppBaseModel):
    """Road-routing polyline and ETA response between origin and destination coordinates."""

    distance_meters: float = Field(ge=0.0, description="Total route distance in meters.")
    duration_seconds: float = Field(ge=0.0, description="Estimated travel duration in seconds.")
    geometry: list[tuple[float, float]] = Field(
        description="Ordered route coordinates as [longitude, latitude] pairs.",
    )
    is_fallback: bool = Field(
        default=False,
        description="True when a straight-line Haversine fallback was returned instead of OSRM.",
    )
