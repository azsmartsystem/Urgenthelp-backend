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
