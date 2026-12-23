"""Pydantic v2 schemas for live helper tracking REST endpoints, Redis state, and WS frames."""

import uuid
from datetime import datetime
from typing import Annotated, Literal, Self

from app.schemas.base import AppBaseModel
from pydantic import ConfigDict, Field, Strict, model_validator

TrackingRole = Literal["customer", "helper"]
ARRIVAL_PROXIMITY_METERS: float = 75.0


class TrackingWsTicketResponse(AppBaseModel):
    """Short-lived single-use WebSocket authentication ticket for live tracking."""

    ticket: str
    expires_in_seconds: int = 30


# ─── WebSocket Inbound Frames ─────────────────────────────────────────────────


class WsGpsPingFrame(AppBaseModel):
    """Inbound WS frame sent by the assigned helper with live WGS84 GPS coordinates."""

    model_config = ConfigDict(
        from_attributes=True,
        strict=True,
        populate_by_name=True,
        extra="forbid",
    )

    type: Literal["gps_ping"]
    latitude: float = Field(ge=-90.0, le=90.0, allow_inf_nan=False)
    longitude: float = Field(ge=-180.0, le=180.0, allow_inf_nan=False)
    heading: float | None = Field(default=None, ge=0.0, le=360.0, allow_inf_nan=False)
    speed_mps: float | None = Field(default=None, ge=0.0, allow_inf_nan=False)
    accuracy_m: float | None = Field(default=None, ge=0.0, allow_inf_nan=False)

    @model_validator(mode="after")
    def reject_null_island(self) -> Self:
        if self.latitude == 0.0 and self.longitude == 0.0:
            raise ValueError("Coordinates (0.0, 0.0) are not allowed.")
        return self


class WsPingFrame(AppBaseModel):
    """Inbound WS keepalive heartbeat frame supported by both roles."""

    model_config = ConfigDict(
        from_attributes=True,
        strict=True,
        populate_by_name=True,
        extra="forbid",
    )

    type: Literal["ping"]


WsInboundFrame = Annotated[
    WsGpsPingFrame | WsPingFrame,
    Field(discriminator="type"),
]


# ─── WebSocket Outbound Frames ────────────────────────────────────────────────


class WsPongEvent(AppBaseModel):
    """Outbound WS keepalive response."""

    type: Literal["pong"] = "pong"


class WsLocationUpdateEvent(AppBaseModel):
    """Outbound WS event delivering the helper's latest coordinates to customer sockets."""

    type: Literal["location_update"] = "location_update"
    booking_id: Annotated[uuid.UUID, Strict(False)]
    latitude: float = Field(ge=-90.0, le=90.0)
    longitude: float = Field(ge=-180.0, le=180.0)
    heading: float | None = None
    speed_mps: float | None = None
    accuracy_m: float | None = Field(default=None, ge=0.0, allow_inf_nan=False)
    updated_at: Annotated[datetime, Strict(False)]


class WsRouteUpdateEvent(AppBaseModel):
    """Outbound WS event delivering backend-computed route polyline and ETA to both roles."""

    type: Literal["route_update"] = "route_update"
    booking_id: Annotated[uuid.UUID, Strict(False)]
    geometry: list[Annotated[tuple[float, float], Strict(False)]]
    distance_meters: float = Field(ge=0.0)
    duration_seconds: float = Field(ge=0.0)
    is_fallback: bool = False
    is_nearby: bool = False
    refreshed_at: Annotated[datetime, Strict(False)]


class WsTrackingEndedEvent(AppBaseModel):
    """Outbound WS event emitted when a booking leaves en_route before closing sockets (1000)."""

    type: Literal["tracking_ended"] = "tracking_ended"
    booking_id: Annotated[uuid.UUID, Strict(False)]
    reason: str = "booking_started"


class WsErrorEvent(AppBaseModel):
    """Outbound WS error frame emitted on invalid, rate-limited, or forbidden frames."""

    type: Literal["error"] = "error"
    code: str
    detail: str


WsOutboundFrame = Annotated[
    WsPongEvent | WsLocationUpdateEvent | WsRouteUpdateEvent | WsTrackingEndedEvent | WsErrorEvent,
    Field(discriminator="type"),
]


# ─── Ephemeral Redis State Payloads ───────────────────────────────────────────


class CachedLocationState(AppBaseModel):
    """Ephemeral helper GPS snapshot stored at ``tracking:booking:{id}:location``."""

    latitude: float = Field(ge=-90.0, le=90.0)
    longitude: float = Field(ge=-180.0, le=180.0)
    heading: float | None = None
    speed_mps: float | None = None
    accuracy_m: float | None = Field(default=None, ge=0.0, allow_inf_nan=False)
    updated_at: Annotated[datetime, Strict(False)]

    def to_event(self, booking_id: uuid.UUID) -> WsLocationUpdateEvent:
        """Convert cached Redis state into an outbound ``location_update`` frame."""
        return WsLocationUpdateEvent(
            booking_id=booking_id,
            latitude=self.latitude,
            longitude=self.longitude,
            heading=self.heading,
            speed_mps=self.speed_mps,
            accuracy_m=self.accuracy_m,
            updated_at=self.updated_at,
        )


class CachedRouteState(AppBaseModel):
    """Ephemeral route/ETA snapshot stored at ``tracking:booking:{id}:route``."""

    geometry: list[Annotated[tuple[float, float], Strict(False)]]
    distance_meters: float = Field(ge=0.0)
    duration_seconds: float = Field(ge=0.0)
    is_fallback: bool = False
    is_nearby: bool = False
    refreshed_at: Annotated[datetime, Strict(False)]

    def to_event(self, booking_id: uuid.UUID) -> WsRouteUpdateEvent:
        """Convert cached Redis state into an outbound ``route_update`` frame."""
        return WsRouteUpdateEvent(
            booking_id=booking_id,
            geometry=self.geometry,
            distance_meters=self.distance_meters,
            duration_seconds=self.duration_seconds,
            is_fallback=self.is_fallback,
            is_nearby=self.is_nearby,
            refreshed_at=self.refreshed_at,
        )
