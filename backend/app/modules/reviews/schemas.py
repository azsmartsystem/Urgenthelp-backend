"""Pydantic request and response schemas for the Reviews module."""

import uuid
from datetime import datetime
from typing import Annotated

from app.schemas.base import AppBaseModel
from pydantic import Field, Strict, field_validator


class CreateReviewRequest(AppBaseModel):
    """Customer submission payload for rating and reviewing a completed booking."""

    booking_id: Annotated[uuid.UUID, Strict(False)]
    rating: int = Field(ge=1, le=5, examples=[5])
    comment: str | None = Field(
        default=None,
        max_length=1000,
        examples=["Arrived in 20 minutes and fixed the kitchen leak cleanly."],
    )

    @field_validator("comment")
    @classmethod
    def normalize_comment(cls, v: str | None) -> str | None:
        if v is None:
            return None
        stripped = v.strip()
        return stripped if stripped else None


class ReviewResponse(AppBaseModel):
    """Public representation of a persisted immutable review."""

    id: uuid.UUID
    booking_id: uuid.UUID
    reviewer_id: uuid.UUID
    reviewer_name: str | None = None
    reviewee_id: uuid.UUID
    rating: int
    comment: str | None = None
    created_at: datetime


class PaginatedHelperReviewsResponse(AppBaseModel):
    """Paginated public review list and aggregate rating for a helper."""

    helper_id: uuid.UUID
    avg_rating: float
    total_reviews: int
    items: list[ReviewResponse]
    page: int
    page_size: int
