"""Unit & router tests for HelperService, geospatial helpers, and helper endpoints."""

import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from app.core.exceptions import (
    CategoryNotFoundError,
    ForbiddenError,
    InactiveUserError,
    UserNotFoundError,
)
from app.core.geo import bounding_box, haversine_km
from app.core.security import TokenPayload, get_current_user
from app.main import app
from app.modules.bookings.model import Booking
from app.modules.categories.model import ServiceCategory
from app.modules.helpers.model import HelperProfile
from app.modules.helpers.router import _get_service as _get_helper_service
from app.modules.helpers.schemas import DaySchedule, UpdateHelperProfileRequest
from app.modules.helpers.service import HelperService
from app.modules.users.model import User
from fastapi.testclient import TestClient
from pydantic import ValidationError


def _make_user(
    *,
    user_id: uuid.UUID | None = None,
    role: str = "helper",
    is_active: bool = True,
    latitude: float | None = 6.5244,
    longitude: float | None = 3.3792,
    full_name: str = "Tunde Bakare",
    address_type: str | None = "home",
) -> User:
    return User(
        id=user_id or uuid.uuid4(),
        phone="2348012345678",
        full_name=full_name,
        hashed_password="hash",
        role=role,
        is_active=is_active,
        is_id_verified=True,
        is_phone_verified=True,
        trust_score=85.0,
        address="Yaba, Lagos",
        address_type=address_type,
        latitude=latitude,
        longitude=longitude,
        profile_photo_url=None,
    )


def _make_category(name: str = "Plumbing", slug: str = "plumbing") -> ServiceCategory:
    return ServiceCategory(
        id=uuid.uuid4(),
        name=name,
        slug=slug,
        description="Pipe repairs",
        base_price_ngn=8000.0,
        is_active=True,
    )


def _make_profile(
    user: User,
    *,
    service_radius_km: float = 10.0,
    is_available: bool = True,
    categories: list[ServiceCategory] | None = None,
    nearest_landmark: str | None = None,
) -> HelperProfile:
    profile = HelperProfile(
        id=uuid.uuid4(),
        user_id=user.id,
        bio="Experienced Lagos plumber",
        nearest_landmark=nearest_landmark,
        service_radius_km=service_radius_km,
        is_available=is_available,
        availability_schedule={"mon": {"start": "08:00", "end": "18:00"}},
        certifications=["COREN Certified"],
        avg_rating=4.8,
        completed_jobs_count=12,
    )
    profile.categories = categories or []
    return profile


def _scalar_result(value: object) -> MagicMock:
    res = MagicMock()
    res.scalar_one_or_none.return_value = value
    return res


def _scalars_all_result(values: list[object]) -> MagicMock:
    res = MagicMock()
    res.scalars.return_value.all.return_value = values
    return res


def _rows_all_result(rows: list[tuple[object, ...]]) -> MagicMock:
    res = MagicMock()
    res.all.return_value = rows
    return res


# ─── Geospatial Utility Tests ───────────────────────────────────────────────


def test_haversine_km_lagos_landmarks() -> None:
    # Identical point -> 0 km
    assert haversine_km(6.5244, 3.3792, 6.5244, 3.3792) == pytest.approx(0.0, abs=1e-6)
    # Victoria Island (6.4281, 3.4219) to Ikeja (6.6018, 3.3515) ~ 20.8 km
    dist = haversine_km(6.4281, 3.4219, 6.6018, 3.3515)
    assert 19.5 < dist < 22.0


def test_bounding_box_bounds_and_validation() -> None:
    min_lat, max_lat, min_lon, max_lon = bounding_box(6.5244, 3.3792, 10.0)
    assert min_lat < 6.5244 < max_lat
    assert min_lon < 3.3792 < max_lon

    with pytest.raises(ValueError, match="non-negative"):
        bounding_box(6.5244, 3.3792, -1.0)


# ─── Schema Validation Tests ────────────────────────────────────────────────


def test_day_schedule_rejects_inverted_window() -> None:
    with pytest.raises(ValidationError):
        DaySchedule(start="18:00", end="08:00")


def test_update_helper_profile_rejects_null_required_and_blank_cert() -> None:
    with pytest.raises(ValidationError):
        UpdateHelperProfileRequest(service_radius_km=None)
    with pytest.raises(ValidationError):
        UpdateHelperProfileRequest(certifications=["   "])


def test_update_helper_profile_rejects_blank_nearest_landmark() -> None:
    with pytest.raises(ValidationError):
        UpdateHelperProfileRequest(nearest_landmark="   ")


def test_update_helper_profile_rejects_explicit_null_nearest_landmark() -> None:
    with pytest.raises(ValidationError):
        UpdateHelperProfileRequest(nearest_landmark=None)


def test_update_helper_profile_strips_nearest_landmark() -> None:
    req = UpdateHelperProfileRequest(nearest_landmark="  Ikeja Under-Bridge  ")
    assert req.nearest_landmark == "Ikeja Under-Bridge"


def test_update_helper_profile_nearest_landmark_absent_is_fine() -> None:
    # Omitting nearest_landmark entirely (e.g. user is editing bio only) is allowed.
    req = UpdateHelperProfileRequest(bio="Experienced plumber")
    assert req.nearest_landmark is None
    assert "nearest_landmark" not in req.model_fields_set


def test_update_helper_profile_address_type_normalization() -> None:
    req_home = UpdateHelperProfileRequest.model_validate({"address_type": "Home"})
    assert req_home.address_type == "home"

    req_work = UpdateHelperProfileRequest.model_validate({"address_type": "WORK"})
    assert req_work.address_type == "work"

    req_others = UpdateHelperProfileRequest.model_validate({"address_type": "Others"})
    assert req_others.address_type == "other"

    with pytest.raises(ValidationError):
        UpdateHelperProfileRequest.model_validate({"address_type": "invalid_type"})

    with pytest.raises(ValidationError):
        UpdateHelperProfileRequest.model_validate({"address_type": None})


# ─── HelperService Tests ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_my_profile_returns_existing() -> None:
    user = _make_user()
    cat = _make_category()
    profile = _make_profile(user, categories=[cat])

    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[_scalar_result(user), _scalar_result(profile)])
    service = HelperService(db=db)

    res = await service.get_my_profile(user.id)
    assert res.user_id == user.id
    assert res.service_radius_km == 10.0
    assert len(res.categories) == 1
    assert res.categories[0].slug == "plumbing"


@pytest.mark.asyncio
async def test_get_my_profile_lazily_creates_default_profile() -> None:
    user = _make_user()
    db = AsyncMock()
    db.add = MagicMock()
    db.execute = AsyncMock(side_effect=[_scalar_result(user), _scalar_result(None)])

    async def _fake_refresh(obj: HelperProfile) -> None:
        obj.id = uuid.uuid4()
        obj.service_radius_km = 10.0
        obj.is_available = False
        obj.certifications = []
        obj.avg_rating = 0.0
        obj.completed_jobs_count = 0
        obj.categories = []

    db.refresh = AsyncMock(side_effect=_fake_refresh)
    service = HelperService(db=db)

    res = await service.get_my_profile(user.id)
    db.add.assert_called_once()
    db.commit.assert_awaited_once()
    assert res.user_id == user.id
    assert res.is_available is False


@pytest.mark.asyncio
async def test_get_my_profile_role_and_status_guards() -> None:
    db = AsyncMock()
    service = HelperService(db=db)

    db.execute = AsyncMock(return_value=_scalar_result(None))
    with pytest.raises(UserNotFoundError):
        await service.get_my_profile(uuid.uuid4())

    inactive = _make_user(is_active=False)
    db.execute = AsyncMock(return_value=_scalar_result(inactive))
    with pytest.raises(InactiveUserError):
        await service.get_my_profile(inactive.id)

    customer = _make_user(role="customer")
    db.execute = AsyncMock(return_value=_scalar_result(customer))
    with pytest.raises(ForbiddenError):
        await service.get_my_profile(customer.id)


@pytest.mark.asyncio
async def test_update_helper_profile_saves_nearest_landmark() -> None:
    user = _make_user()
    profile = _make_profile(user)

    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[
            _scalar_result(user),
            _scalar_result(profile),
        ]
    )
    service = HelperService(db=db)

    payload = UpdateHelperProfileRequest(nearest_landmark="Ojuelegba Bus-Stop")
    res = await service.update_helper_profile(user.id, payload)

    db.commit.assert_awaited_once()
    assert profile.nearest_landmark == "Ojuelegba Bus-Stop"
    assert res.nearest_landmark == "Ojuelegba Bus-Stop"


@pytest.mark.asyncio
async def test_update_helper_profile_saves_address_type() -> None:
    user = _make_user(address_type="home")
    profile = _make_profile(user)

    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[
            _scalar_result(user),
            _scalar_result(profile),
        ]
    )
    service = HelperService(db=db)

    payload = UpdateHelperProfileRequest(address_type="work")
    res = await service.update_helper_profile(user.id, payload)

    db.commit.assert_awaited_once()
    assert user.address_type == "work"
    assert res.address_type == "work"


@pytest.mark.asyncio
async def test_update_helper_profile_updates_fields_and_categories() -> None:
    user = _make_user()
    profile = _make_profile(user)
    cat1 = _make_category("Plumbing", "plumbing")
    cat2 = _make_category("Cleaning", "cleaning")

    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[
            _scalar_result(user),
            _scalar_result(profile),
            _scalars_all_result([cat1, cat2]),
        ]
    )
    service = HelperService(db=db)

    payload = UpdateHelperProfileRequest(
        bio="  Master technician  ",
        service_radius_km=15.0,
        is_available=True,
        availability_schedule={"mon": DaySchedule(start="09:00", end="17:00")},
        certifications=["NABTEB Trade Test"],
        category_ids=[cat1.id, cat2.id, cat1.id],  # duplicate should be deduplicated
    )

    res = await service.update_helper_profile(user.id, payload)
    db.commit.assert_awaited_once()
    assert res.bio == "Master technician"
    assert res.service_radius_km == 15.0
    assert res.certifications == ["NABTEB Trade Test"]
    assert [c.slug for c in res.categories] == ["cleaning", "plumbing"]


@pytest.mark.asyncio
async def test_update_helper_profile_rejects_unknown_category() -> None:
    user = _make_user()
    profile = _make_profile(user)
    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[
            _scalar_result(user),
            _scalar_result(profile),
            _scalars_all_result([]),
        ]
    )
    service = HelperService(db=db)

    payload = UpdateHelperProfileRequest(category_ids=[uuid.uuid4()])
    with pytest.raises(CategoryNotFoundError):
        await service.update_helper_profile(user.id, payload)
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_helpers_nearby_filters_by_effective_radius_and_sorts() -> None:
    # Search origin: Yaba, Lagos (6.5158, 3.3898)
    close_user = _make_user(full_name="Close Helper", latitude=6.5200, longitude=3.3900)
    mid_user = _make_user(full_name="Mid Helper", latitude=6.5500, longitude=3.3900)
    short_radius_user = _make_user(full_name="Short Radius", latitude=6.5500, longitude=3.3900)

    close_profile = _make_profile(close_user, service_radius_km=10.0)
    mid_profile = _make_profile(mid_user, service_radius_km=10.0)
    # Within search radius (10km), but outside helper's own 2km service radius -> excluded
    short_radius_profile = _make_profile(short_radius_user, service_radius_km=2.0)

    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[
            _rows_all_result(
                [
                    (mid_profile, mid_user),
                    (short_radius_profile, short_radius_user),
                    (close_profile, close_user),
                ]
            ),
            _scalars_all_result([]),
        ]
    )
    service = HelperService(db=db)

    results = await service.get_helpers_nearby(
        latitude=6.5158,
        longitude=3.3898,
        radius_km=10.0,
    )
    assert [r.full_name for r in results] == ["Close Helper", "Mid Helper"]
    assert results[0].distance_km < results[1].distance_km
    assert all(r.is_busy is False for r in results)


@pytest.mark.asyncio
async def test_get_helpers_nearby_marks_busy_helpers_and_sorts_them_last() -> None:
    busy_close = _make_user(full_name="Busy Close Helper", latitude=6.5160, longitude=3.3900)
    free_farther = _make_user(full_name="Free Farther Helper", latitude=6.5400, longitude=3.3900)

    busy_profile = _make_profile(busy_close, service_radius_km=10.0)
    free_profile = _make_profile(free_farther, service_radius_km=10.0)

    busy_booking = Booking(
        id=uuid.uuid4(),
        customer_id=uuid.uuid4(),
        helper_id=busy_close.id,
        category_id=uuid.uuid4(),
        status="in_progress",
        urgency="standard",
        duration_hours=1.0,
        matching_mode="manual",
        address="Yaba, Lagos",
        latitude=6.5160,
        longitude=3.3900,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )

    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[
            _rows_all_result([(busy_profile, busy_close), (free_profile, free_farther)]),
            _scalars_all_result([busy_booking]),
        ]
    )
    service = HelperService(db=db)

    results = await service.get_helpers_nearby(latitude=6.5158, longitude=3.3898, radius_km=10.0)
    assert [r.full_name for r in results] == ["Free Farther Helper", "Busy Close Helper"]
    assert results[0].is_busy is False
    assert results[1].is_busy is True


@pytest.mark.asyncio
async def test_get_helpers_nearby_ignores_non_overlapping_future_accepted_booking() -> None:
    scheduled_helper = _make_user(
        full_name="Scheduled Later Helper", latitude=6.5160, longitude=3.3900
    )
    scheduled_profile = _make_profile(scheduled_helper, service_radius_km=10.0)
    future_booking = Booking(
        id=uuid.uuid4(),
        customer_id=uuid.uuid4(),
        helper_id=scheduled_helper.id,
        category_id=uuid.uuid4(),
        status="accepted",
        urgency="standard",
        duration_hours=2.0,
        scheduled_at=datetime.now(UTC) + timedelta(days=2),
        matching_mode="manual",
        address="Yaba, Lagos",
        latitude=6.5160,
        longitude=3.3900,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )

    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[
            _rows_all_result([(scheduled_profile, scheduled_helper)]),
            _scalars_all_result([future_booking]),
        ]
    )
    service = HelperService(db=db)

    results = await service.get_helpers_nearby(latitude=6.5158, longitude=3.3898, radius_km=10.0)
    assert len(results) == 1
    assert results[0].is_busy is False


# ─── Router Tests ───────────────────────────────────────────────────────────


def test_nearby_router_rejects_null_island() -> None:
    mock_service = AsyncMock(spec=HelperService)
    app.dependency_overrides[_get_helper_service] = lambda: mock_service
    try:
        client = TestClient(app)
        resp = client.get("/api/v1/helpers/nearby", params={"latitude": 0.0, "longitude": 0.0})
        assert resp.status_code == 422
    finally:
        app.dependency_overrides.clear()


def test_get_my_helper_profile_router() -> None:
    user = _make_user()
    profile = _make_profile(user)
    expected = HelperService._to_profile_response(user, profile)

    mock_service = AsyncMock(spec=HelperService)
    mock_service.get_my_profile = AsyncMock(return_value=expected)

    now = datetime.now(UTC)
    app.dependency_overrides[get_current_user] = lambda: TokenPayload(
        sub=str(user.id),
        role="helper",
        iat=now,
        exp=now + timedelta(hours=1),
        type="access",
    )
    app.dependency_overrides[_get_helper_service] = lambda: mock_service
    try:
        client = TestClient(app)
        resp = client.get("/api/v1/helpers/me")
        assert resp.status_code == 200
        assert resp.json()["user_id"] == str(user.id)
    finally:
        app.dependency_overrides.clear()


# ─── Dual-Role & Become Helper Tests ────────────────────────────────────────


@pytest.mark.asyncio
async def test_become_helper_creates_profile_and_is_idempotent() -> None:
    customer = _make_user(role="customer")
    existing_profile = _make_profile(customer)

    # First call: creates profile
    db_first = AsyncMock()
    db_first.add = MagicMock()
    db_first.execute = AsyncMock(side_effect=[_scalar_result(customer), _scalar_result(None)])

    async def _fake_refresh(obj: HelperProfile) -> None:
        obj.id = existing_profile.id
        obj.service_radius_km = 10.0
        obj.is_available = False
        obj.certifications = []
        obj.avg_rating = 0.0
        obj.completed_jobs_count = 0
        obj.categories = []

    db_first.refresh = AsyncMock(side_effect=_fake_refresh)
    res_first = await HelperService(db=db_first).become_helper(customer.id)
    db_first.add.assert_called_once()
    db_first.commit.assert_awaited_once()
    assert res_first.user_id == customer.id

    # Second call: returns existing profile idempotently
    db_second = AsyncMock()
    db_second.add = MagicMock()
    db_second.execute = AsyncMock(
        side_effect=[_scalar_result(customer), _scalar_result(existing_profile)]
    )
    res_second = await HelperService(db=db_second).become_helper(customer.id)
    db_second.add.assert_not_called()
    db_second.commit.assert_not_awaited()
    assert res_second.id == existing_profile.id


@pytest.mark.asyncio
async def test_become_helper_rejects_admin_inactive_and_missing_user() -> None:
    db = AsyncMock()
    service = HelperService(db=db)

    admin = _make_user(role="admin")
    db.execute = AsyncMock(return_value=_scalar_result(admin))
    with pytest.raises(ForbiddenError):
        await service.become_helper(admin.id)

    inactive = _make_user(role="customer", is_active=False)
    db.execute = AsyncMock(return_value=_scalar_result(inactive))
    with pytest.raises(InactiveUserError):
        await service.become_helper(inactive.id)

    db.execute = AsyncMock(return_value=_scalar_result(None))
    with pytest.raises(UserNotFoundError):
        await service.become_helper(uuid.uuid4())


@pytest.mark.asyncio
async def test_get_my_profile_allows_dual_role_customer_with_helper_profile() -> None:
    dual_user = _make_user(role="customer")
    profile = _make_profile(dual_user)

    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[
            _scalar_result(dual_user),
            _scalar_result(profile.id),
            _scalar_result(profile),
        ]
    )
    res = await HelperService(db=db).get_my_profile(dual_user.id)
    assert res.user_id == dual_user.id
    assert res.id == profile.id


def test_become_helper_router_endpoint() -> None:
    customer = _make_user(role="customer")
    profile = _make_profile(customer)
    expected = HelperService._to_profile_response(customer, profile)

    mock_service = AsyncMock(spec=HelperService)
    mock_service.become_helper = AsyncMock(return_value=expected)

    now = datetime.now(UTC)
    app.dependency_overrides[get_current_user] = lambda: TokenPayload(
        sub=str(customer.id),
        role="customer",
        iat=now,
        exp=now + timedelta(hours=1),
        type="access",
    )
    app.dependency_overrides[_get_helper_service] = lambda: mock_service
    try:
        client = TestClient(app)
        resp = client.post("/api/v1/helpers/become")
        assert resp.status_code == 200
        assert resp.json()["user_id"] == str(customer.id)
    finally:
        app.dependency_overrides.clear()


# ─── Week 9: Helper Dashboard APIs (Availability, WAT Earnings, Stats) ───────


@pytest.mark.asyncio
async def test_set_availability_and_wat_earnings_and_stats() -> None:
    from app.modules.payments.model import Payout

    helper = _make_user(role="helper")
    profile = _make_profile(helper, is_available=False)
    profile.avg_rating = 4.8
    profile.completed_jobs_count = 6

    # 1. Dedicated availability toggle
    db_avail = AsyncMock()
    db_avail.execute = AsyncMock(side_effect=[_scalar_result(helper), _scalar_result(profile)])
    avail = await HelperService(db=db_avail).set_availability(helper.id, is_available=True)
    assert avail.is_available is True
    assert profile.is_available is True

    # 2. WAT earnings breakdown (Mon 2026-12-21 23:30 UTC == Tue 2026-12-22 00:30 WAT!)
    now_utc = datetime(2026, 12, 22, 10, 0, tzinfo=UTC)  # Tue 11:00 WAT
    p_today = Payout(
        id=uuid.uuid4(),
        payment_id=uuid.uuid4(),
        booking_id=uuid.uuid4(),
        helper_id=helper.id,
        recipient_code="RCP_1",
        amount_kobo=900_000,
        transfer_reference="UHP-1",
        status="success",
        settled_at=datetime(2026, 12, 21, 23, 30, tzinfo=UTC),  # Tue 00:30 WAT -> TODAY!
        created_at=datetime(2026, 12, 21, 23, 25, tzinfo=UTC),
    )
    p_this_week = Payout(
        id=uuid.uuid4(),
        payment_id=uuid.uuid4(),
        booking_id=uuid.uuid4(),
        helper_id=helper.id,
        recipient_code="RCP_1",
        amount_kobo=450_000,
        transfer_reference="UHP-2",
        status="processing",
        settled_at=None,
        created_at=datetime(2026, 12, 21, 10, 0, tzinfo=UTC),  # Mon 11:00 WAT -> THIS WEEK!
    )
    p_this_month = Payout(
        id=uuid.uuid4(),
        payment_id=uuid.uuid4(),
        booking_id=uuid.uuid4(),
        helper_id=helper.id,
        recipient_code="RCP_1",
        amount_kobo=500_000,
        transfer_reference="UHP-3",
        status="success",
        settled_at=datetime(2026, 12, 5, 12, 0, tzinfo=UTC),
        created_at=datetime(2026, 12, 5, 11, 55, tzinfo=UTC),
    )
    p_older = Payout(
        id=uuid.uuid4(),
        payment_id=uuid.uuid4(),
        booking_id=uuid.uuid4(),
        helper_id=helper.id,
        payout_type="job_settlement",
        recipient_code="RCP_1",
        amount_kobo=300_000,
        transfer_reference="UHP-4",
        status="success",
        settled_at=datetime(2026, 11, 10, 12, 0, tzinfo=UTC),
        created_at=datetime(2026, 11, 10, 11, 55, tzinfo=UTC),
    )
    p_comp_today = Payout(
        id=uuid.uuid4(),
        payment_id=uuid.uuid4(),
        booking_id=uuid.uuid4(),
        helper_id=helper.id,
        payout_type="cancellation_compensation",
        recipient_code="RCP_1",
        amount_kobo=300_000,
        transfer_reference="UHC-1",
        status="pending",
        settled_at=None,
        created_at=datetime(2026, 12, 22, 9, 0, tzinfo=UTC),
    )

    escrow_res = MagicMock()
    escrow_res.one.return_value = (1_350_000, 2)

    db_earn = AsyncMock()
    db_earn.execute = AsyncMock(
        side_effect=[
            _scalar_result(helper),
            _scalar_result(profile),
            _scalars_all_result([p_today, p_this_week, p_this_month, p_older, p_comp_today]),
            escrow_res,
        ]
    )
    earnings = await HelperService(db=db_earn).get_my_earnings(helper.id, now_utc=now_utc)
    assert earnings.timezone == "Africa/Lagos"
    assert earnings.today.settled_kobo == 900_000
    assert earnings.today.pending_kobo == 300_000
    # Compensation adds to earnings money but MUST NOT inflate completed job counts!
    assert earnings.today.jobs_count == 1
    assert earnings.this_week.settled_kobo == 900_000
    assert earnings.this_week.pending_kobo == 750_000
    assert earnings.this_week.jobs_count == 2
    assert earnings.this_month.settled_kobo == 1_400_000
    assert earnings.this_month.jobs_count == 3
    assert earnings.all_time.settled_kobo == 1_700_000
    assert earnings.all_time.jobs_count == 4
    assert earnings.awaiting_confirmation_kobo == 1_350_000
    assert earnings.awaiting_confirmation_ngn == 13500.0
    assert earnings.awaiting_confirmation_count == 2

    # 3. Stats: cold-start returns on_time_rate=None; tracked jobs compute percentage
    reviews_res = MagicMock()
    reviews_res.scalar_one.return_value = 4
    db_stats_new = AsyncMock()
    db_stats_new.execute = AsyncMock(
        side_effect=[
            _scalar_result(helper),
            _scalar_result(profile),
            reviews_res,
            _rows_all_result([]),
        ]
    )
    stats_new = await HelperService(db=db_stats_new).get_my_stats(helper.id)
    assert stats_new.on_time_rate is None
    assert stats_new.on_time_jobs_sample == 0
    assert stats_new.reviews_count == 4

    base_t = datetime(2026, 12, 22, 9, 0, tzinfo=UTC)
    db_stats = AsyncMock()
    db_stats.execute = AsyncMock(
        side_effect=[
            _scalar_result(helper),
            _scalar_result(profile),
            reviews_res,
            _rows_all_result(
                [
                    # On time (+10m <= 15m grace)
                    (
                        base_t,
                        base_t - timedelta(hours=1),
                        base_t - timedelta(hours=2),
                        base_t + timedelta(minutes=10),
                        base_t - timedelta(minutes=30),
                    ),
                    # Late (+25m > 15m grace)
                    (
                        base_t,
                        base_t - timedelta(hours=1),
                        base_t - timedelta(hours=2),
                        base_t + timedelta(minutes=25),
                        base_t - timedelta(minutes=30),
                    ),
                ]
            ),
        ]
    )
    stats = await HelperService(db=db_stats).get_my_stats(helper.id)
    assert stats.on_time_rate == 50.0
    assert stats.on_time_jobs_sample == 2
    assert stats.completed_jobs_count == 6
