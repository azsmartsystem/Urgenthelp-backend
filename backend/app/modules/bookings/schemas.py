"""Pydantic schemas for the bookings module."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal, Self

from app.schemas.base import AppBaseModel
from pydantic import ConfigDict, Field, Strict, field_validator, model_validator

BookingStatus = Literal[
    "requested",
    "matched",
    "accepted",
    "en_route",
    "in_progress",
    "awaiting_confirmation",
    "completed",
    "cancelled",
    "disputed",
]
BookingUrgency = Literal["standard", "urgent"]
MatchingMode = Literal["auto", "manual"]
OfferStatus = Literal[
    "pending",
    "countered",
    "accepted",
    "declined",
    "superseded",
    "expired",
    "no_show",
]
DisputeStatus = Literal["open", "resolved_completed", "resolved_cancelled"]
CancelPolicyReason = Literal[
    "not_en_route",
    "helper_cancelled",
    "within_grace_window",
    "eta_breached",
    "en_route_cancellation_fee",
    "unpaid",
]
PriceConfidence = Literal["high", "medium", "low"]
BookingSortBy = Literal["scheduled_at", "created_at"]
SortOrder = Literal["asc", "desc"]

SCHEDULED_AT_PAST_GRACE_MINUTES = 5


def _validate_future_scheduled_at(v: datetime) -> datetime:
    """Require timezone-aware scheduled_at, normalize to UTC, and reject past timestamps."""
    if v.tzinfo is None or v.utcoffset() is None:
        raise ValueError("scheduled_at must be timezone-aware (ISO-8601 with offset or 'Z').")
    normalized = v.astimezone(UTC)
    earliest_allowed = datetime.now(UTC) - timedelta(minutes=SCHEDULED_AT_PAST_GRACE_MINUTES)
    if normalized < earliest_allowed:
        raise ValueError("scheduled_at cannot be in the past.")
    return normalized


class EstimateBookingPriceRequest(AppBaseModel):
    """Payload to preview recommended pricing and ±30% offer bounds before booking."""

    model_config = ConfigDict(
        from_attributes=True,
        strict=True,
        populate_by_name=True,
        extra="forbid",
    )

    category_id: Annotated[uuid.UUID, Strict(False)]
    urgency: BookingUrgency = "standard"
    duration_hours: float = Field(default=1.0, gt=0.0, le=24.0)
    scheduled_at: Annotated[datetime | None, Strict(False)] = None

    @field_validator("scheduled_at")
    @classmethod
    def validate_scheduled_at(cls, v: datetime | None) -> datetime | None:
        if v is None:
            return None
        return _validate_future_scheduled_at(v)


class CreateBookingRequest(AppBaseModel):
    """Payload to create a new service booking."""

    model_config = ConfigDict(
        from_attributes=True,
        strict=True,
        populate_by_name=True,
        extra="forbid",
        json_schema_extra={
            "examples": [
                {
                    "category_id": "00000000-0000-0000-0000-000000000000",
                    "address": "14 Admiralty Way, Lekki Phase 1, Lagos",
                    "latitude": 6.4474,
                    "longitude": 3.4723,
                    "urgency": "urgent",
                    "duration_hours": 2.0,
                    "matching_mode": "auto",
                    "notes": "Burst kitchen sink pipe, please bring wrench and sealant.",
                }
            ]
        },
    )

    category_id: Annotated[uuid.UUID, Strict(False)]
    address: str = Field(min_length=5, max_length=500)
    latitude: float = Field(ge=-90.0, le=90.0)
    longitude: float = Field(ge=-180.0, le=180.0)
    urgency: BookingUrgency = "standard"
    duration_hours: float = Field(default=1.0, gt=0.0, le=24.0)
    scheduled_at: Annotated[datetime | None, Strict(False)] = None
    matching_mode: MatchingMode = "auto"
    notes: str | None = Field(default=None, max_length=1000)
    customer_offer_price: float | None = Field(default=None, gt=0.0)

    @field_validator("scheduled_at")
    @classmethod
    def validate_scheduled_at(cls, v: datetime | None) -> datetime | None:
        if v is None:
            return None
        return _validate_future_scheduled_at(v)

    @field_validator("address")
    @classmethod
    def normalize_address(cls, v: str) -> str:
        stripped = v.strip()
        if len(stripped) < 5:
            raise ValueError("address must be at least 5 non-whitespace characters.")
        return stripped

    @field_validator("notes")
    @classmethod
    def normalize_notes(cls, v: str | None) -> str | None:
        if v is None:
            return None
        stripped = v.strip()
        return stripped or None

    @model_validator(mode="after")
    def validate_coordinates(self) -> Self:
        if self.latitude == 0.0 and self.longitude == 0.0:
            raise ValueError("Coordinates (0.0, 0.0) are not allowed.")
        return self


class SelectHelperRequest(AppBaseModel):
    """Customer manual selection of a specific ranked helper."""

    model_config = ConfigDict(
        from_attributes=True,
        strict=True,
        populate_by_name=True,
        extra="forbid",
    )

    helper_id: Annotated[uuid.UUID, Strict(False)]


class RescheduleBookingRequest(AppBaseModel):
    """Payload to reschedule a booking to a concrete future appointment time."""

    model_config = ConfigDict(
        from_attributes=True,
        strict=True,
        populate_by_name=True,
        extra="forbid",
    )

    scheduled_at: Annotated[datetime, Strict(False)]

    @field_validator("scheduled_at")
    @classmethod
    def validate_scheduled_at(cls, v: datetime) -> datetime:
        return _validate_future_scheduled_at(v)


class CancelBookingRequest(AppBaseModel):
    """Optional reason when cancelling a booking."""

    model_config = ConfigDict(
        from_attributes=True,
        strict=True,
        populate_by_name=True,
        extra="forbid",
    )

    reason: str | None = Field(
        default=None,
        max_length=500,
        examples=["Issue resolved before helper arrived."],
    )

    @field_validator("reason")
    @classmethod
    def normalize_reason(cls, v: str | None) -> str | None:
        if v is None:
            return None
        stripped = v.strip()
        return stripped or None


class CounterOfferRequest(AppBaseModel):
    """Payload for a helper to submit a counter-offer price."""

    model_config = ConfigDict(
        from_attributes=True,
        strict=True,
        populate_by_name=True,
        extra="forbid",
    )

    proposed_price: float = Field(gt=0.0, examples=[12500.0])


class BookingLocationUpdateRequest(AppBaseModel):
    """Optional GPS coordinates attached when transitioning to en_route or in_progress."""

    model_config = ConfigDict(
        from_attributes=True,
        strict=True,
        populate_by_name=True,
        extra="forbid",
        json_schema_extra={"examples": [{"latitude": 6.4474, "longitude": 3.4723}]},
    )

    latitude: float = Field(ge=-90.0, le=90.0)
    longitude: float = Field(ge=-180.0, le=180.0)
    accuracy_m: float | None = Field(
        default=None,
        ge=0.0,
        allow_inf_nan=False,
        description="Optional GPS accuracy radius in meters.",
    )

    @model_validator(mode="after")
    def validate_coordinates(self) -> Self:
        if self.latitude == 0.0 and self.longitude == 0.0:
            raise ValueError("Coordinates (0.0, 0.0) are not allowed.")
        return self


class OpenDisputeRequest(AppBaseModel):
    """Payload to open a formal dispute on an in-progress or awaiting-confirmation booking."""

    model_config = ConfigDict(
        from_attributes=True,
        strict=True,
        populate_by_name=True,
        extra="forbid",
        json_schema_extra={
            "examples": [
                {
                    "reason": "Poor quality of work",
                    "details": "The kitchen sink pipe is still leaking after the repair.",
                }
            ]
        },
    )

    reason: str = Field(min_length=3, max_length=100)
    details: str = Field(min_length=5, max_length=2000)

    @field_validator("reason")
    @classmethod
    def normalize_reason(cls, v: str) -> str:
        stripped = v.strip()
        if len(stripped) < 3:
            raise ValueError("reason must be at least 3 non-whitespace characters.")
        return stripped

    @field_validator("details")
    @classmethod
    def normalize_details(cls, v: str) -> str:
        stripped = v.strip()
        if len(stripped) < 5:
            raise ValueError("details must be at least 5 non-whitespace characters.")
        return stripped


class BookingDisputeResponse(AppBaseModel):
    """Formal dispute record attached to a booking."""

    id: uuid.UUID
    booking_id: uuid.UUID
    opened_by: uuid.UUID
    reason: str
    details: str
    evidence_photo_urls: list[str] = Field(default_factory=list)
    status: DisputeStatus
    resolved_by: uuid.UUID | None = None
    resolution_notes: str | None = None
    resolved_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class PriceRangeSchema(AppBaseModel):
    """Recommended price range returned by the pricing engine."""

    minimum: float
    recommended: float
    maximum: float
    currency: str = "NGN"
    confidence: PriceConfidence = "high"


class BookingOfferSummary(AppBaseModel):
    """Summary of an offer sent to a matched helper."""

    id: uuid.UUID
    helper_id: uuid.UUID
    match_score: float
    rank: int
    status: OfferStatus
    proposed_price: float | None = None
    responded_at: datetime | None = None


class BookingResponse(AppBaseModel):
    """Full booking representation."""

    id: uuid.UUID
    customer_id: uuid.UUID
    helper_id: uuid.UUID | None = None
    category_id: uuid.UUID
    category_name: str | None = None
    category_slug: str | None = None
    status: BookingStatus
    urgency: BookingUrgency
    duration_hours: float
    scheduled_at: datetime | None = None
    matching_mode: MatchingMode
    address: str
    latitude: float
    longitude: float
    notes: str | None = None
    min_price: float | None = None
    recommended_price: float | None = None
    max_price: float | None = None
    customer_offer_price: float | None = None
    agreed_price: float | None = None
    cancellation_reason: str | None = None
    cancelled_by: uuid.UUID | None = None
    accepted_at: datetime | None = None
    en_route_at: datetime | None = None
    en_route_eta_seconds: float | None = None
    started_at: datetime | None = None
    helper_completed_at: datetime | None = None
    completed_at: datetime | None = None
    auto_confirmed: bool = False
    offers: list[BookingOfferSummary] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


class CreateBookingResponse(BookingResponse):
    """Booking creation response including structured price recommendation."""

    price_range: PriceRangeSchema


class EstimateBookingPriceResponse(AppBaseModel):
    """Estimated fair price range and allowed ±30% customer offer bounds."""

    price_range: PriceRangeSchema
    offer_min: float
    offer_max: float


class MatchCandidateSchema(AppBaseModel):
    """Helper candidate returned from matching (with busy indicator for manual mode)."""

    helper_id: uuid.UUID
    full_name: str
    profile_photo_url: str | None = None
    is_id_verified: bool
    avg_rating: float
    trust_score: float
    completed_jobs_count: int
    nearest_landmark: str | None = None
    distance_km: float
    match_score: float
    is_busy: bool = False


class MatchBookingResponse(AppBaseModel):
    """Result of running the matching engine for a booking."""

    booking_id: uuid.UUID
    status: BookingStatus
    matching_mode: MatchingMode
    notified_count: int
    candidates: list[MatchCandidateSchema]
    offers: list[BookingOfferSummary] = Field(default_factory=list)


class CancellationPreviewResponse(AppBaseModel):
    """Server-authoritative cancellation fee and refund preview for a booking."""

    booking_id: uuid.UUID
    status: BookingStatus
    cancellable: bool
    fee_applies: bool
    policy_reason: CancelPolicyReason
    agreed_amount_kobo: int
    agreed_amount_ngn: float
    refund_kobo: int
    refund_ngn: float
    cancellation_fee_kobo: int
    cancellation_fee_ngn: float
    helper_compensation_kobo: int
    helper_compensation_ngn: float
    platform_fee_kobo: int
    platform_fee_ngn: float
    helper_rate: float
    platform_rate: float
    grace_ends_at: datetime | None = None
    free_cancel_at: datetime | None = None
    message: str


class PaginatedBookingsResponse(AppBaseModel):
    """Paginated list of bookings."""

    items: list[BookingResponse]
    total: int
    page: int
    page_size: int
