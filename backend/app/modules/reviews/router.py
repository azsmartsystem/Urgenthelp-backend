"""Reviews module router — HTTP endpoint for submitting post-booking reviews."""

import uuid
from typing import Annotated

from app.core.config import Settings, get_settings
from app.core.exceptions import InvalidTokenError
from app.core.security import TokenPayload, get_current_user
from app.db.session import get_db
from app.modules.notifications.service import NotificationService, get_notification_service
from app.modules.reviews.schemas import CreateReviewRequest, ReviewResponse
from app.modules.reviews.service import ReviewService
from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter()


def _get_service(
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    notification_service: Annotated[NotificationService, Depends(get_notification_service)],
) -> ReviewService:
    return ReviewService(
        db=db,
        review_window_days=settings.REVIEW_WINDOW_DAYS,
        notification_service=notification_service,
    )


def _parse_user_id(current_user: TokenPayload) -> uuid.UUID:
    try:
        return uuid.UUID(current_user.sub)
    except ValueError as exc:
        raise InvalidTokenError(detail="Token subject is not a valid UUID.") from exc


@router.post("", response_model=ReviewResponse, status_code=201)
async def create_review(
    payload: CreateReviewRequest,
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
    service: Annotated[ReviewService, Depends(_get_service)],
) -> ReviewResponse:
    """Submit a 1-5 star rating and optional comment for a completed booking."""
    return await service.create_review(
        reviewer_id=_parse_user_id(current_user),
        payload=payload,
    )
