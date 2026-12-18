"""Unit and router tests for the Reviews module and trust score recalculation."""

import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from app.core.exceptions import (
    BookingNotFoundError,
    InactiveUserError,
    ReviewAlreadyExistsError,
    ReviewBookingNotCompletedError,
    ReviewNotAllowedError,
    ReviewWindowExpiredError,
    UserNotFoundError,
    register_exception_handlers,
)
from app.core.security import TokenPayload, get_current_user
from app.modules.bookings.model import Booking
from app.modules.helpers.model import HelperProfile
from app.modules.helpers.router import _get_review_service as helpers_get_review_service
from app.modules.helpers.router import router as helpers_router
from app.modules.reviews.model import Review
from app.modules.reviews.router import _get_service as reviews_get_service
from app.modules.reviews.router import router as reviews_router
from app.modules.reviews.schemas import (
    CreateReviewRequest,
    PaginatedHelperReviewsResponse,
    ReviewResponse,
)
from app.modules.reviews.service import ReviewService
from app.modules.users.model import User
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import IntegrityError


def _make_mock_db() -> MagicMock:
    db = MagicMock()
    db.get = AsyncMock()
    db.execute = AsyncMock()
    db.add = MagicMock()
    db.flush = AsyncMock()
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    db.refresh = AsyncMock()
    return db


def _make_user(
    user_id: uuid.UUID,
    *,
    full_name: str = "Ada Okafor",
    role: str = "customer",
    is_active: bool = True,
    is_id_verified: bool = True,
    trust_score: float = 50.0,
) -> User:
    return User(
        id=user_id,
        phone="2348012345678",
        full_name=full_name,
        hashed_password="hashed_password",
        role=role,
        is_active=is_active,
        is_id_verified=is_id_verified,
        trust_score=trust_score,
    )


def _make_booking(
    booking_id: uuid.UUID,
    *,
    customer_id: uuid.UUID,
    helper_id: uuid.UUID | None,
    status: str = "completed",
    completed_at: datetime | None = None,
) -> Booking:
    now = datetime.now(UTC)
    return Booking(
        id=booking_id,
        customer_id=customer_id,
        helper_id=helper_id,
        category_id=uuid.uuid4(),
        status=status,
        address="15 Victoria Island, Lagos",
        latitude=6.43,
        longitude=3.42,
        completed_at=completed_at if completed_at is not None else now - timedelta(hours=2),
        created_at=now - timedelta(hours=5),
        updated_at=now - timedelta(hours=2),
    )


def _scalar_result(value: object) -> MagicMock:
    res = MagicMock()
    res.scalar_one_or_none.return_value = value
    return res


def _stats_result(
    *,
    total_accepted: int,
    completed_count: int,
    helper_cancelled_count: int = 0,
    open_disputes: int = 0,
) -> MagicMock:
    row = MagicMock()
    row.total_accepted = total_accepted
    row.completed_count = completed_count
    row.helper_cancelled_count = helper_cancelled_count
    row.open_disputes = open_disputes
    res = MagicMock()
    res.one.return_value = row
    return res


@pytest.mark.asyncio
async def test_create_review_updates_avg_rating_trust_score_and_notifies_helper() -> None:
    customer_id = uuid.uuid4()
    helper_id = uuid.uuid4()
    booking_id = uuid.uuid4()
    now = datetime.now(UTC)

    customer = _make_user(customer_id, full_name="Chidi Customer", role="customer")
    helper = _make_user(
        helper_id,
        full_name="Tunde Helper",
        role="helper",
        is_id_verified=True,
        trust_score=50.0,
    )
    helper_profile = HelperProfile(
        id=uuid.uuid4(),
        user_id=helper_id,
        service_radius_km=10.0,
        is_available=True,
        avg_rating=0.0,
        completed_jobs_count=4,
    )
    booking = _make_booking(
        booking_id,
        customer_id=customer_id,
        helper_id=helper_id,
        status="completed",
        completed_at=now - timedelta(days=1),
    )

    db = _make_mock_db()
    db.get.side_effect = [customer, helper]
    db.execute.side_effect = [
        _scalar_result(booking),  # SELECT booking FOR UPDATE
        _scalar_result(None),  # existing review check
        _scalar_result(4.5),  # AVG(rating)
        _stats_result(total_accepted=5, completed_count=4, helper_cancelled_count=1),
        _scalar_result(helper_profile),  # SELECT helper_profile
    ]

    async def populate_review(obj: object) -> None:
        if isinstance(obj, Review):
            obj.id = uuid.uuid4()
            obj.created_at = now

    db.refresh.side_effect = populate_review

    notif_mock = MagicMock()
    notif_mock.notify_user = AsyncMock()

    service = ReviewService(db=db, review_window_days=14, notification_service=notif_mock)
    resp = await service.create_review(
        reviewer_id=customer_id,
        payload=CreateReviewRequest(
            booking_id=booking_id,
            rating=5,
            comment="  Arrived on time and fixed everything cleanly!  ",
        ),
    )

    assert resp.booking_id == booking_id
    assert resp.reviewer_id == customer_id
    assert resp.reviewer_name == "Chidi Customer"
    assert resp.reviewee_id == helper_id
    assert resp.rating == 5
    assert resp.comment == "Arrived on time and fixed everything cleanly!"

    # avg_rating=4.5 -> 45 pts; completion=4/5 -> 24 pts; verified -> 15 pts; cancel=1/5 -> -2 pts
    # Total = 82.0
    assert helper_profile.avg_rating == 4.5
    assert helper.trust_score == 82.0

    notif_mock.notify_user.assert_awaited_once()
    call_args = notif_mock.notify_user.await_args
    assert call_args is not None
    assert call_args.kwargs["user_id"] == helper_id
    assert call_args.kwargs["event_type"] == "review.received"


@pytest.mark.asyncio
async def test_create_review_guards_status_ownership_window_and_duplicates() -> None:
    customer_id = uuid.uuid4()
    helper_id = uuid.uuid4()
    stranger_id = uuid.uuid4()
    booking_id = uuid.uuid4()
    now = datetime.now(UTC)

    customer = _make_user(customer_id, role="customer")
    inactive = _make_user(customer_id, role="customer", is_active=False)

    # Inactive reviewer
    db = _make_mock_db()
    db.get.return_value = inactive
    service = ReviewService(db=db)
    with pytest.raises(InactiveUserError):
        await service.create_review(
            customer_id, CreateReviewRequest(booking_id=booking_id, rating=5)
        )

    # Missing booking
    db.get.return_value = customer
    db.execute.return_value = _scalar_result(None)
    with pytest.raises(BookingNotFoundError):
        await service.create_review(
            customer_id, CreateReviewRequest(booking_id=booking_id, rating=5)
        )

    # Non-customer trying to review
    booking = _make_booking(booking_id, customer_id=customer_id, helper_id=helper_id)
    db.get.return_value = _make_user(stranger_id)
    db.execute.return_value = _scalar_result(booking)
    with pytest.raises(ReviewNotAllowedError):
        await service.create_review(
            stranger_id, CreateReviewRequest(booking_id=booking_id, rating=4)
        )

    # Booking not completed
    in_progress_booking = _make_booking(
        booking_id, customer_id=customer_id, helper_id=helper_id, status="in_progress"
    )
    db.get.return_value = customer
    db.execute.return_value = _scalar_result(in_progress_booking)
    with pytest.raises(ReviewBookingNotCompletedError):
        await service.create_review(
            customer_id, CreateReviewRequest(booking_id=booking_id, rating=4)
        )

    # 14-day review window expired
    old_booking = _make_booking(
        booking_id,
        customer_id=customer_id,
        helper_id=helper_id,
        status="completed",
        completed_at=now - timedelta(days=15),
    )
    db.execute.return_value = _scalar_result(old_booking)
    with pytest.raises(ReviewWindowExpiredError):
        await service.create_review(
            customer_id, CreateReviewRequest(booking_id=booking_id, rating=5)
        )

    # Duplicate review (pre-check)
    fresh_booking = _make_booking(
        booking_id,
        customer_id=customer_id,
        helper_id=helper_id,
        status="completed",
        completed_at=now - timedelta(days=2),
    )
    db.execute.side_effect = [_scalar_result(fresh_booking), _scalar_result(uuid.uuid4())]
    with pytest.raises(ReviewAlreadyExistsError):
        await service.create_review(
            customer_id, CreateReviewRequest(booking_id=booking_id, rating=5)
        )

    # Duplicate review (DB unique constraint race)
    db.execute.side_effect = [_scalar_result(fresh_booking), _scalar_result(None)]
    db.flush.side_effect = IntegrityError("INSERT", {}, Exception("uq_reviews_booking_reviewer"))
    with pytest.raises(ReviewAlreadyExistsError):
        await service.create_review(
            customer_id, CreateReviewRequest(booking_id=booking_id, rating=5)
        )
    db.rollback.assert_awaited()


@pytest.mark.asyncio
async def test_list_helper_reviews_and_missing_helper() -> None:
    helper_id = uuid.uuid4()
    reviewer_id = uuid.uuid4()
    now = datetime.now(UTC)

    db = _make_mock_db()
    service = ReviewService(db=db)

    # Missing helper -> UserNotFoundError
    db.get.return_value = None
    with pytest.raises(UserNotFoundError):
        await service.list_helper_reviews(helper_id)

    # Populated list
    helper = _make_user(helper_id, full_name="Tunde Helper", role="helper")
    reviewer = _make_user(reviewer_id, full_name="Ngozi Customer", role="customer")
    review = Review(
        id=uuid.uuid4(),
        booking_id=uuid.uuid4(),
        reviewer_id=reviewer_id,
        reviewee_id=helper_id,
        rating=5,
        comment="Fast and professional.",
        created_at=now,
        updated_at=now,
    )
    review.reviewer = reviewer

    agg_res = MagicMock()
    agg_res.one.return_value = (2, 4.5)
    rows_res = MagicMock()
    rows_res.scalars.return_value.all.return_value = [review]

    db.get.return_value = helper
    db.execute.side_effect = [agg_res, rows_res]

    res = await service.list_helper_reviews(helper_id, page=1, page_size=10)
    assert res.helper_id == helper_id
    assert res.avg_rating == 4.5
    assert res.total_reviews == 2
    assert len(res.items) == 1
    assert res.items[0].reviewer_name == "Ngozi Customer"


@pytest.mark.asyncio
async def test_reviews_http_endpoints() -> None:
    customer_id = uuid.uuid4()
    helper_id = uuid.uuid4()
    booking_id = uuid.uuid4()
    now = datetime.now(UTC)

    review_dto = ReviewResponse(
        id=uuid.uuid4(),
        booking_id=booking_id,
        reviewer_id=customer_id,
        reviewer_name="Ada",
        reviewee_id=helper_id,
        rating=5,
        comment="Great work!",
        created_at=now,
    )
    mock_service = MagicMock()
    mock_service.create_review = AsyncMock(return_value=review_dto)
    mock_service.list_helper_reviews = AsyncMock(
        return_value=PaginatedHelperReviewsResponse(
            helper_id=helper_id,
            avg_rating=5.0,
            total_reviews=1,
            items=[review_dto],
            page=1,
            page_size=20,
        )
    )

    test_app = FastAPI()
    register_exception_handlers(test_app)
    test_app.include_router(reviews_router, prefix="/api/v1/reviews")
    test_app.include_router(helpers_router, prefix="/api/v1/helpers")
    test_app.dependency_overrides[get_current_user] = lambda: TokenPayload(
        sub=str(customer_id),
        role="customer",
        type="access",
        exp=now + timedelta(hours=1),
        iat=now,
    )
    test_app.dependency_overrides[reviews_get_service] = lambda: mock_service
    test_app.dependency_overrides[helpers_get_review_service] = lambda: mock_service

    async with AsyncClient(transport=ASGITransport(app=test_app), base_url="http://test") as ac:
        post_res = await ac.post(
            "/api/v1/reviews",
            json={"booking_id": str(booking_id), "rating": 5, "comment": "Great work!"},
        )
        assert post_res.status_code == 201
        assert post_res.json()["rating"] == 5

        bad_res = await ac.post(
            "/api/v1/reviews",
            json={"booking_id": str(booking_id), "rating": 6},
        )
        assert bad_res.status_code == 422

        get_res = await ac.get(f"/api/v1/helpers/{helper_id}/reviews")
        assert get_res.status_code == 200
        assert get_res.json()["total_reviews"] == 1
        assert get_res.json()["avg_rating"] == 5.0
