"""Pydantic schemas for the admin dashboard module."""

import re
import uuid
from datetime import datetime
from typing import Annotated, Literal, Self

from app.core.validators import NigerianPhone
from app.modules.bookings.schemas import BookingResponse, BookingStatus, DisputeStatus
from app.modules.categories.schemas import CategoryResponse
from app.modules.payments.schemas import PayoutResponse
from app.modules.users.schemas import AddressType, IdentityDocumentType, VerificationStatus
from app.schemas.base import AppBaseModel
from pydantic import ConfigDict, EmailStr, Field, Strict, field_validator, model_validator

UserRole = Literal["customer", "helper", "admin"]

_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def slugify_category_name(value: str) -> str:
    """Convert a category display name into a normalized URL-safe slug."""
    cleaned = re.sub(r"[^a-z0-9]+", "-", value.strip().lower()).strip("-")
    return cleaned[:50].strip("-")


def _normalize_slug(value: str) -> str:
    normalized = value.strip().lower()
    if len(normalized) < 2 or len(normalized) > 50 or not _SLUG_RE.match(normalized):
        raise ValueError(
            "Slug must be 2-50 lowercase alphanumeric characters separated by single hyphens."
        )
    return normalized


class AdminUserSummary(AppBaseModel):
    """Admin-facing summary of a user account."""

    id: uuid.UUID
    phone: NigerianPhone
    email: EmailStr | None = None
    full_name: str
    role: UserRole
    is_active: bool
    is_id_verified: bool
    is_phone_verified: bool
    email_verified_at: datetime | None = None
    phone_verified_at: datetime | None = None
    trust_score: float
    profile_photo_url: str | None = None
    created_at: datetime
    updated_at: datetime


class AdminHelperProfileSummary(AppBaseModel):
    """Helper profile details nested inside an admin user detail view."""

    id: uuid.UUID
    bio: str | None = None
    nearest_landmark: str | None = None
    service_radius_km: float
    is_available: bool
    certifications: list[str] = Field(default_factory=list)
    avg_rating: float
    completed_jobs_count: int
    categories: list[CategoryResponse] = Field(default_factory=list)


class AdminVerificationBrief(AppBaseModel):
    """Compact summary of a user's latest identity verification submission."""

    id: uuid.UUID
    document_type: IdentityDocumentType
    status: VerificationStatus
    rejection_reason: str | None = None
    reviewed_by: uuid.UUID | None = None
    reviewed_at: datetime | None = None
    created_at: datetime


class AdminUserDetailResponse(AdminUserSummary):
    """Full user detail for admin inspection, including helper & KYC metadata."""

    address: str | None = None
    address_type: AddressType | None = None
    latitude: float | None = None
    longitude: float | None = None
    helper_profile: AdminHelperProfileSummary | None = None
    latest_verification: AdminVerificationBrief | None = None
    active_bookings_count: int = 0


class PaginatedAdminUsersResponse(AppBaseModel):
    """Paginated list of users for the admin dashboard."""

    items: list[AdminUserSummary]
    total: int
    page: int
    page_size: int


class AdminUserActionResponse(AppBaseModel):
    """Result of suspending or activating a user account."""

    user: AdminUserSummary
    expired_offers_count: int = 0
    reverted_bookings_count: int = 0


class AdminVerificationItem(AppBaseModel):
    """Identity verification queue item with presigned document URL and applicant details."""

    id: uuid.UUID
    user_id: uuid.UUID
    user_full_name: str
    user_phone: NigerianPhone
    user_email: EmailStr | None = None
    user_email_verified: bool
    user_role: UserRole
    document_type: IdentityDocumentType
    document_url: str
    status: VerificationStatus
    rejection_reason: str | None = None
    reviewed_by: uuid.UUID | None = None
    reviewed_at: datetime | None = None
    created_at: datetime


class PaginatedAdminVerificationsResponse(AppBaseModel):
    """Paginated list of identity verification submissions."""

    items: list[AdminVerificationItem]
    total: int
    page: int
    page_size: int
    counts_by_status: dict[str, int] = Field(default_factory=dict)


class RejectVerificationRequest(AppBaseModel):
    """Payload requiring an explicit rejection reason for KYC rejection."""

    model_config = ConfigDict(
        from_attributes=True,
        strict=True,
        populate_by_name=True,
        extra="forbid",
    )

    rejection_reason: str = Field(min_length=5, max_length=500)

    @field_validator("rejection_reason")
    @classmethod
    def normalize_reason(cls, v: str) -> str:
        stripped = v.strip()
        if len(stripped) < 5:
            raise ValueError("rejection_reason must be at least 5 non-whitespace characters.")
        return stripped


class CreateCategoryRequest(AppBaseModel):
    """Admin payload to create a new service category."""

    model_config = ConfigDict(
        from_attributes=True,
        strict=True,
        populate_by_name=True,
        extra="forbid",
    )

    name: str = Field(min_length=2, max_length=50)
    slug: str | None = Field(default=None, min_length=2, max_length=50)
    description: str | None = Field(default=None, max_length=1000)
    base_price_ngn: Annotated[float, Strict(False)] = Field(gt=0.0)
    is_active: bool = True

    @field_validator("name")
    @classmethod
    def normalize_name(cls, v: str) -> str:
        stripped = v.strip()
        if len(stripped) < 2:
            raise ValueError("Category name must be at least 2 non-whitespace characters.")
        return stripped

    @field_validator("slug")
    @classmethod
    def validate_slug(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return _normalize_slug(v)

    @field_validator("description")
    @classmethod
    def normalize_description(cls, v: str | None) -> str | None:
        if v is None:
            return None
        stripped = v.strip()
        return stripped or None

    @model_validator(mode="after")
    def populate_slug(self) -> Self:
        if self.slug is None:
            generated = slugify_category_name(self.name)
            if len(generated) < 2 or not _SLUG_RE.match(generated):
                raise ValueError("Unable to derive a valid slug from category name.")
            self.slug = generated
        return self


class UpdateCategoryRequest(AppBaseModel):
    """Admin payload to update or reactivate an existing service category."""

    model_config = ConfigDict(
        from_attributes=True,
        strict=True,
        populate_by_name=True,
        extra="forbid",
    )

    name: str | None = Field(default=None, min_length=2, max_length=50)
    slug: str | None = Field(default=None, min_length=2, max_length=50)
    description: str | None = Field(default=None, max_length=1000)
    base_price_ngn: Annotated[float | None, Strict(False)] = Field(default=None, gt=0.0)
    is_active: bool | None = None

    @field_validator("name")
    @classmethod
    def normalize_name(cls, v: str | None) -> str | None:
        if v is None:
            return None
        stripped = v.strip()
        if len(stripped) < 2:
            raise ValueError("Category name must be at least 2 non-whitespace characters.")
        return stripped

    @field_validator("slug")
    @classmethod
    def validate_slug(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return _normalize_slug(v)

    @field_validator("description")
    @classmethod
    def normalize_description(cls, v: str | None) -> str | None:
        if v is None:
            return None
        stripped = v.strip()
        return stripped or None

    @model_validator(mode="after")
    def reject_null_required_fields(self) -> Self:
        for field_name in ("name", "slug", "base_price_ngn", "is_active"):
            if field_name in self.model_fields_set and getattr(self, field_name) is None:
                raise ValueError(f"{field_name} cannot be null.")
        return self


class AdminBookingItem(BookingResponse):
    """Booking record enriched with customer and helper names for admin overview."""

    customer_name: str | None = None
    helper_name: str | None = None


class PaginatedAdminBookingsResponse(AppBaseModel):
    """Paginated bookings list for admin oversight."""

    items: list[AdminBookingItem]
    total: int
    page: int
    page_size: int


class WeeklyComparisonStats(AppBaseModel):
    """Rolling 7-day booking volume comparison in UTC."""

    current_7d_count: int
    previous_7d_count: int
    delta: int
    percent_change: float | None = None


class BookingStatsResponse(AppBaseModel):
    """Aggregate booking counts by status and rolling 7-day trend."""

    total_bookings: int
    counts_by_status: dict[BookingStatus, int]
    weekly_comparison: WeeklyComparisonStats
    as_of: datetime


DisputeResolutionOutcome = Literal["release_to_helper", "refund_customer"]


class ResolveDisputeRequest(AppBaseModel):
    """Admin payload to resolve an open booking dispute."""

    model_config = ConfigDict(
        from_attributes=True,
        strict=True,
        populate_by_name=True,
        extra="forbid",
        json_schema_extra={
            "examples": [
                {
                    "outcome": "refund_customer",
                    "resolution_notes": "Verified photo evidence showing incomplete pipe repair.",
                }
            ]
        },
    )

    outcome: DisputeResolutionOutcome
    resolution_notes: str = Field(min_length=5, max_length=1000)

    @field_validator("resolution_notes")
    @classmethod
    def normalize_notes(cls, v: str) -> str:
        stripped = v.strip()
        if len(stripped) < 5:
            raise ValueError("resolution_notes must be at least 5 non-whitespace characters.")
        return stripped


class AdminDisputeItem(AppBaseModel):
    """Dispute queue item enriched with booking, participant, and presigned evidence URLs."""

    id: uuid.UUID
    booking_id: uuid.UUID
    booking_status: BookingStatus
    category_name: str | None = None
    agreed_price: float | None = None
    customer_id: uuid.UUID
    customer_name: str | None = None
    helper_id: uuid.UUID | None = None
    helper_name: str | None = None
    opened_by: uuid.UUID
    opener_name: str | None = None
    reason: str
    details: str
    evidence_photo_urls: list[str] = Field(default_factory=list)
    status: DisputeStatus
    resolved_by: uuid.UUID | None = None
    resolution_notes: str | None = None
    resolved_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class PaginatedAdminDisputesResponse(AppBaseModel):
    """Paginated list of booking disputes for admin resolution."""

    items: list[AdminDisputeItem]
    total: int
    page: int
    page_size: int
    counts_by_status: dict[str, int] = Field(default_factory=dict)


class AdminPayoutItem(PayoutResponse):
    """Payout record enriched with helper details for ops monitoring and retry."""

    helper_name: str | None = None
    helper_phone: str | None = None
    booking_status: BookingStatus | None = None


class PaginatedAdminPayoutsResponse(AppBaseModel):
    """Paginated list of helper payouts for admin recovery and reconciliation."""

    items: list[AdminPayoutItem]
    total: int
    page: int
    page_size: int
    counts_by_status: dict[str, int] = Field(default_factory=dict)
