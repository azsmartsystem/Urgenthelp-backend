"""Unit & router tests for BookingService, state machine, dual-mode matching, and endpoints."""

import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from app.core.exceptions import (
    BookingAlreadyAcceptedError,
    BookingNotFoundError,
    BookingOfferNotFoundError,
    BookingPriceLockedError,
    BookingStateError,
    CategoryNotFoundError,
    DisputeAlreadyExistsError,
    ForbiddenError,
    HelperBusyError,
    HelperNotFoundError,
    HelperPayoutAccountRequiredError,
    InactiveUserError,
    NoAvailableHelpersError,
    NoShowGraceNotElapsedError,
    PaymentRequiredError,
    PriceOutOfRangeError,
)
from app.core.security import TokenPayload, get_current_user
from app.core.storage import InMemoryStorageBackend
from app.main import app
from app.modules.bookings.model import Booking, BookingDispute, BookingOffer
from app.modules.bookings.router import _get_service as _get_booking_service
from app.modules.bookings.schemas import (
    BookingLocationUpdateRequest,
    CounterOfferRequest,
    CreateBookingRequest,
    OpenDisputeRequest,
    PaginatedBookingsResponse,
    RescheduleBookingRequest,
)
from app.modules.bookings.service import (
    BookingService,
    booking_time_window,
    windows_overlap,
)
from app.modules.categories.model import ServiceCategory
from app.modules.helpers.model import HelperProfile
from app.modules.helpers.router import _get_booking_service as _get_helper_booking_service
from app.modules.notifications.push import MockPushProvider
from app.modules.payments.model import Payment
from app.modules.users.model import User
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError


def _make_user(
    *,
    user_id: uuid.UUID | None = None,
    role: str = "customer",
    is_active: bool = True,
    latitude: float | None = 6.5244,
    longitude: float | None = 3.3792,
    full_name: str = "Adaeze Obi",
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
        address="Lekki Phase 1, Lagos",
        latitude=latitude,
        longitude=longitude,
        profile_photo_url=None,
    )


def _make_category(
    *,
    name: str = "Plumbing",
    slug: str = "plumbing",
    base_price_ngn: float = 8000.0,
) -> ServiceCategory:
    return ServiceCategory(
        id=uuid.uuid4(),
        name=name,
        slug=slug,
        description="Pipe repairs",
        base_price_ngn=base_price_ngn,
        is_active=True,
    )


def _make_profile(
    user: User,
    *,
    service_radius_km: float = 15.0,
    is_available: bool = True,
    categories: list[ServiceCategory] | None = None,
    avg_rating: float = 4.7,
    completed_jobs_count: int = 5,
    paystack_recipient_code: str | None = "RCP_mock_058_1234",
) -> HelperProfile:
    profile = HelperProfile(
        id=uuid.uuid4(),
        user_id=user.id,
        bio="Reliable Lagos technician",
        nearest_landmark="Lekki Toll Gate",
        service_radius_km=service_radius_km,
        is_available=is_available,
        certifications=["NABTEB"],
        avg_rating=avg_rating,
        completed_jobs_count=completed_jobs_count,
        paystack_recipient_code=paystack_recipient_code,
    )
    profile.categories = categories or []
    return profile


def _make_booking(
    customer: User,
    category: ServiceCategory,
    *,
    status: str = "requested",
    matching_mode: str = "auto",
    helper_id: uuid.UUID | None = None,
    offers: list[BookingOffer] | None = None,
    scheduled_at: datetime | None = None,
    duration_hours: float = 1.0,
    created_at: datetime | None = None,
    customer_offer_price: float | None = None,
) -> Booking:
    now = created_at or datetime.now(UTC)
    booking = Booking(
        id=uuid.uuid4(),
        customer_id=customer.id,
        helper_id=helper_id,
        category_id=category.id,
        status=status,
        urgency="standard",
        duration_hours=duration_hours,
        scheduled_at=scheduled_at,
        matching_mode=matching_mode,
        address="14 Admiralty Way, Lekki Phase 1, Lagos",
        latitude=6.4474,
        longitude=3.4723,
        notes="Kitchen sink leak",
        min_price=6800.0,
        recommended_price=8000.0,
        max_price=9600.0,
        customer_offer_price=customer_offer_price,
        agreed_price=None,
        created_at=now,
        updated_at=now,
    )
    booking.category = category
    booking.offers = offers if offers is not None else []
    return booking


def _make_offer(
    booking: Booking,
    helper_id: uuid.UUID,
    *,
    rank: int = 1,
    match_score: float = 0.85,
    status: str = "pending",
    proposed_price: float | None = None,
) -> BookingOffer:
    return BookingOffer(
        id=uuid.uuid4(),
        booking_id=booking.id,
        helper_id=helper_id,
        match_score=match_score,
        rank=rank,
        status=status,
        proposed_price=proposed_price,
        responded_at=None,
    )


def _scalar_result(value: object) -> MagicMock:
    res = MagicMock()
    res.scalar_one_or_none.return_value = value
    return res


def _scalar_one_result(value: object) -> MagicMock:
    res = MagicMock()
    res.scalar_one.return_value = value
    return res


def _scalars_all_result(values: list[object]) -> MagicMock:
    res = MagicMock()
    res.scalars.return_value.all.return_value = values
    return res


def _rows_all_result(rows: list[tuple[object, ...]]) -> MagicMock:
    res = MagicMock()
    res.all.return_value = rows
    return res


def _first_row_result(row: tuple[object, ...] | None) -> MagicMock:
    res = MagicMock()
    res.first.return_value = row
    return res


# ─── Schema & State Machine Tests ────────────────────────────────────────────


def test_create_booking_request_rejects_null_island() -> None:
    with pytest.raises(ValidationError, match=r"0\.0, 0\.0"):
        CreateBookingRequest(
            category_id=uuid.uuid4(),
            address="14 Admiralty Way, Lekki",
            latitude=0.0,
            longitude=0.0,
        )


def test_booking_state_machine_transitions() -> None:
    customer = _make_user(role="customer")
    cat = _make_category()
    b = _make_booking(customer, cat, status="requested")

    assert b.can_transition_to("matched")
    assert b.can_transition_to("cancelled")
    assert not b.can_transition_to("completed")

    b.status = "matched"
    assert b.can_transition_to("accepted")
    assert b.can_transition_to("requested")
    assert b.can_transition_to("cancelled")

    b.status = "accepted"
    assert b.can_transition_to("en_route")
    assert b.can_transition_to("requested")
    assert b.can_transition_to("cancelled")
    assert not b.can_transition_to("in_progress")

    b.status = "en_route"
    assert b.can_transition_to("in_progress")
    assert b.can_transition_to("cancelled")

    b.status = "in_progress"
    assert b.can_transition_to("awaiting_confirmation")
    assert b.can_transition_to("disputed")
    assert not b.can_transition_to("completed")
    assert not b.can_transition_to("cancelled")

    b.status = "awaiting_confirmation"
    assert b.can_transition_to("completed")
    assert b.can_transition_to("disputed")
    assert not b.can_transition_to("cancelled")


# ─── Create Booking Tests ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_create_booking_uses_db_category_price_and_returns_range() -> None:
    customer = _make_user(role="customer")
    cat = _make_category(name="AC Repair", slug="ac_repair", base_price_ngn=11000.0)

    db = AsyncMock()
    db.add = MagicMock()
    db.execute = AsyncMock(side_effect=[_scalar_result(customer), _scalar_result(cat)])

    def _populate_timestamps(obj: object) -> None:
        if isinstance(obj, Booking):
            now = datetime.now(UTC)
            obj.id = uuid.uuid4()
            obj.created_at = now
            obj.updated_at = now

    db.refresh = AsyncMock(side_effect=_populate_timestamps)
    push = MockPushProvider()
    service = BookingService(db=db, push_provider=push)

    payload = CreateBookingRequest(
        category_id=cat.id,
        address="14 Admiralty Way, Lekki Phase 1",
        latitude=6.4474,
        longitude=3.4723,
        urgency="standard",
        duration_hours=2.0,
        matching_mode="manual",
        notes="  Split unit leaking  ",
    )
    res = await service.create_booking(customer.id, payload)

    db.commit.assert_awaited_once()
    assert res.status == "requested"
    assert res.matching_mode == "manual"
    assert res.notes == "Split unit leaking"
    assert res.price_range.currency == "NGN"
    assert res.price_range.confidence == "high"
    assert res.recommended_price is not None
    assert res.recommended_price >= 22000.0  # base 11k * 2h (may have peak multiplier)


@pytest.mark.asyncio
async def test_create_booking_raises_for_missing_category() -> None:
    customer = _make_user(role="customer")
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[_scalar_result(customer), _scalar_result(None)])
    service = BookingService(db=db, push_provider=MockPushProvider())

    with pytest.raises(CategoryNotFoundError):
        await service.create_booking(
            customer.id,
            CreateBookingRequest(
                category_id=uuid.uuid4(),
                address="14 Admiralty Way, Lekki Phase 1",
                latitude=6.4474,
                longitude=3.4723,
            ),
        )


@pytest.mark.asyncio
async def test_create_booking_allows_helper_role_and_forbids_admin() -> None:
    admin = _make_user(role="admin")
    db_admin = AsyncMock()
    db_admin.execute = AsyncMock(return_value=_scalar_result(admin))
    service_admin = BookingService(db=db_admin, push_provider=MockPushProvider())

    with pytest.raises(ForbiddenError):
        await service_admin.create_booking(
            admin.id,
            CreateBookingRequest(
                category_id=uuid.uuid4(),
                address="14 Admiralty Way, Lekki Phase 1",
                latitude=6.4474,
                longitude=3.4723,
            ),
        )

    helper = _make_user(role="helper")
    cat = _make_category(name="Plumbing", slug="plumbing", base_price_ngn=8000.0)
    db_helper = AsyncMock()
    db_helper.add = MagicMock()
    db_helper.execute = AsyncMock(side_effect=[_scalar_result(helper), _scalar_result(cat)])

    def _populate_timestamps(obj: object) -> None:
        if isinstance(obj, Booking):
            now = datetime.now(UTC)
            obj.id = uuid.uuid4()
            obj.created_at = now
            obj.updated_at = now

    db_helper.refresh = AsyncMock(side_effect=_populate_timestamps)
    service_helper = BookingService(db=db_helper, push_provider=MockPushProvider())

    res = await service_helper.create_booking(
        helper.id,
        CreateBookingRequest(
            category_id=cat.id,
            address="14 Admiralty Way, Lekki Phase 1",
            latitude=6.4474,
            longitude=3.4723,
        ),
    )
    assert res.customer_id == helper.id
    assert res.status == "requested"


# ─── Matching Tests (Auto + Manual + Busy Exclusion) ─────────────────────────


@pytest.mark.asyncio
async def test_match_helpers_auto_broadcasts_top_3_and_excludes_busy() -> None:
    customer = _make_user(role="customer")
    cat = _make_category()
    booking = _make_booking(customer, cat, status="requested", matching_mode="auto")

    helpers = [
        _make_user(
            role="helper", full_name=f"Helper {i}", latitude=6.448 + i * 0.005, longitude=3.472
        )
        for i in range(5)
    ]
    profiles = [
        _make_profile(h, categories=[cat], avg_rating=5.0 - i * 0.2) for i, h in enumerate(helpers)
    ]
    busy_helper = helpers[0]  # Closest helper is busy -> must be excluded from matching!
    busy_booking = _make_booking(customer, cat, status="accepted", helper_id=busy_helper.id)

    db = AsyncMock()
    db.add = MagicMock()
    db.execute = AsyncMock(
        side_effect=[
            _scalar_result(customer),
            _scalar_result(booking),
            _rows_all_result(list(zip(profiles, helpers, strict=True))),
            _scalars_all_result([busy_booking]),
        ]
    )

    def _assign_offer_ids(obj: object) -> None:
        if isinstance(obj, Booking):
            for offer in obj.offers:
                offer.id = uuid.uuid4()

    db.refresh = AsyncMock(side_effect=_assign_offer_ids)
    push = MockPushProvider()
    service = BookingService(db=db, push_provider=push)

    res = await service.match_helpers(booking.id, customer.id)

    assert res.status == "matched"
    assert res.matching_mode == "auto"
    assert res.notified_count == 3
    assert len(res.offers) == 3
    assert len(push.sent_pushes) == 3
    notified_ids = {o.helper_id for o in res.offers}
    assert busy_helper.id not in notified_ids
    assert all(c.is_busy is False for c in res.candidates)


@pytest.mark.asyncio
async def test_match_helpers_raises_when_all_helpers_busy() -> None:
    customer = _make_user(role="customer")
    cat = _make_category()
    booking = _make_booking(customer, cat, status="requested", matching_mode="auto")

    busy_helper = _make_user(role="helper", latitude=6.448, longitude=3.472)
    busy_profile = _make_profile(busy_helper, categories=[cat])
    busy_booking = _make_booking(customer, cat, status="accepted", helper_id=busy_helper.id)

    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[
            _scalar_result(customer),
            _scalar_result(booking),
            _rows_all_result([(busy_profile, busy_helper)]),
            _scalars_all_result([busy_booking]),
        ]
    )
    service = BookingService(db=db, push_provider=MockPushProvider())

    with pytest.raises(NoAvailableHelpersError):
        await service.match_helpers(booking.id, customer.id)


@pytest.mark.asyncio
async def test_match_helpers_manual_returns_candidates_with_optional_busy_last() -> None:
    customer = _make_user(role="customer")
    cat = _make_category()
    booking = _make_booking(customer, cat, status="requested", matching_mode="manual")

    busy_helper = _make_user(
        role="helper", full_name="Busy Star", latitude=6.4475, longitude=3.4723
    )
    free_helper = _make_user(
        role="helper", full_name="Free Helper", latitude=6.4600, longitude=3.4723
    )
    busy_profile = _make_profile(busy_helper, categories=[cat])
    free_profile = _make_profile(free_helper, categories=[cat])
    busy_booking = _make_booking(customer, cat, status="accepted", helper_id=busy_helper.id)

    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[
            _scalar_result(customer),
            _scalar_result(booking),
            _rows_all_result([(busy_profile, busy_helper), (free_profile, free_helper)]),
            _scalars_all_result([busy_booking]),
        ]
    )
    push = MockPushProvider()
    service = BookingService(db=db, push_provider=push)

    res = await service.match_helpers(booking.id, customer.id, include_busy=True)

    assert res.status == "requested"  # Does not transition until select_helper
    assert res.notified_count == 0
    assert len(push.sent_pushes) == 0
    assert [c.full_name for c in res.candidates] == ["Free Helper", "Busy Star"]
    assert res.candidates[0].is_busy is False
    assert res.candidates[1].is_busy is True


@pytest.mark.asyncio
async def test_select_helper_dispatches_single_offer_and_rejects_busy() -> None:
    customer = _make_user(role="customer")
    helper = _make_user(role="helper", latitude=6.448, longitude=3.472)
    cat = _make_category()
    profile = _make_profile(helper, categories=[cat])
    booking = _make_booking(customer, cat, status="requested", matching_mode="manual")

    # Busy case
    busy_booking = _make_booking(customer, cat, status="accepted", helper_id=helper.id)
    db_busy = AsyncMock()
    db_busy.execute = AsyncMock(
        side_effect=[
            _scalar_result(customer),
            _scalar_result(booking),
            _first_row_result((profile, helper)),
            _scalars_all_result([busy_booking]),
        ]
    )
    with pytest.raises(HelperBusyError):
        await BookingService(db=db_busy, push_provider=MockPushProvider()).select_helper(
            booking.id, customer.id, helper.id
        )

    # Happy path
    db = AsyncMock()
    db.add = MagicMock()
    db.execute = AsyncMock(
        side_effect=[
            _scalar_result(customer),
            _scalar_result(booking),
            _first_row_result((profile, helper)),
            _scalars_all_result([]),
        ]
    )

    def _assign_ids(obj: object) -> None:
        if isinstance(obj, Booking):
            for o in obj.offers:
                o.id = uuid.uuid4()

    db.refresh = AsyncMock(side_effect=_assign_ids)
    push = MockPushProvider()
    res = await BookingService(db=db, push_provider=push).select_helper(
        booking.id, customer.id, helper.id
    )
    assert res.status == "matched"
    assert len(res.offers) == 1
    assert res.offers[0].helper_id == helper.id
    assert len(push.sent_pushes) == 1


@pytest.mark.asyncio
async def test_select_helper_raises_when_helper_not_found() -> None:
    customer = _make_user(role="customer")
    cat = _make_category()
    booking = _make_booking(customer, cat, status="requested", matching_mode="manual")

    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[
            _scalar_result(customer),
            _scalar_result(booking),
            _first_row_result(None),
        ]
    )
    with pytest.raises(HelperNotFoundError):
        await BookingService(db=db, push_provider=MockPushProvider()).select_helper(
            booking.id, customer.id, uuid.uuid4()
        )


# ─── Accept, Decline & Lifecycle Transition Tests ────────────────────────────


@pytest.mark.asyncio
async def test_accept_booking_assigns_helper_and_supersedes_other_offers() -> None:
    customer = _make_user(role="customer")
    h1 = _make_user(role="helper", full_name="Winner")
    h2 = _make_user(role="helper", full_name="Runner Up")
    cat = _make_category()
    booking = _make_booking(customer, cat, status="matched")
    o1 = _make_offer(booking, h1.id, rank=1)
    o2 = _make_offer(booking, h2.id, rank=2)
    booking.offers = [o1, o2]
    h1_profile = _make_profile(h1)

    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[
            _scalar_result(h1),
            _scalar_result(booking),
            _scalar_result(h1_profile),  # HelperProfile FOR UPDATE lock + recipient check
            _scalars_all_result([]),
        ]
    )
    service = BookingService(db=db, push_provider=MockPushProvider())
    res = await service.accept_booking(booking.id, h1.id)

    assert res.status == "accepted"
    assert res.helper_id == h1.id
    assert res.agreed_price == booking.recommended_price
    assert o1.status == "accepted"
    assert o2.status == "superseded"


@pytest.mark.asyncio
async def test_accept_booking_rejects_already_accepted_and_unoffered_and_busy_race() -> None:
    customer = _make_user(role="customer")
    h1 = _make_user(role="helper")
    h2 = _make_user(role="helper")
    cat = _make_category()

    # Already accepted -> 409
    accepted_booking = _make_booking(customer, cat, status="accepted", helper_id=h1.id)
    db1 = AsyncMock()
    db1.execute = AsyncMock(side_effect=[_scalar_result(h2), _scalar_result(accepted_booking)])
    with pytest.raises(BookingAlreadyAcceptedError):
        await BookingService(db=db1, push_provider=MockPushProvider()).accept_booking(
            accepted_booking.id, h2.id
        )

    # Unoffered helper -> 404
    matched_booking = _make_booking(customer, cat, status="matched")
    matched_booking.offers = [_make_offer(matched_booking, h1.id)]
    db2 = AsyncMock()
    db2.execute = AsyncMock(side_effect=[_scalar_result(h2), _scalar_result(matched_booking)])
    with pytest.raises(BookingOfferNotFoundError):
        await BookingService(db=db2, push_provider=MockPushProvider()).accept_booking(
            matched_booking.id, h2.id
        )

    # DB partial unique index IntegrityError race -> HelperBusyError (409)
    db3 = AsyncMock()
    db3.execute = AsyncMock(
        side_effect=[
            _scalar_result(h1),
            _scalar_result(matched_booking),
            _scalar_result(_make_profile(h1)),  # HelperProfile FOR UPDATE lock
            _scalars_all_result([]),
        ]
    )
    db3.commit = AsyncMock(
        side_effect=IntegrityError("stmt", {}, Exception("uq_bookings_active_helper"))
    )
    with pytest.raises(HelperBusyError):
        await BookingService(db=db3, push_provider=MockPushProvider()).accept_booking(
            matched_booking.id, h1.id
        )
    db3.rollback.assert_awaited_once()

    # Missing verified bank account -> HelperPayoutAccountRequiredError (422)
    unverified_booking = _make_booking(customer, cat, status="matched")
    unverified_booking.offers = [_make_offer(unverified_booking, h1.id)]
    db4 = AsyncMock()
    db4.execute = AsyncMock(
        side_effect=[
            _scalar_result(h1),
            _scalar_result(unverified_booking),
            _scalar_result(_make_profile(h1, paystack_recipient_code=None)),
        ]
    )
    with pytest.raises(HelperPayoutAccountRequiredError):
        await BookingService(db=db4, push_provider=MockPushProvider()).accept_booking(
            unverified_booking.id, h1.id
        )


@pytest.mark.asyncio
async def test_decline_booking_reverts_to_requested_when_last_pending_declined() -> None:
    customer = _make_user(role="customer")
    h1 = _make_user(role="helper")
    h2 = _make_user(role="helper")
    cat = _make_category()
    booking = _make_booking(customer, cat, status="matched")
    o1 = _make_offer(booking, h1.id, rank=1)
    o2 = _make_offer(booking, h2.id, rank=2)
    booking.offers = [o1, o2]

    # First helper declines -> stays matched because o2 is still pending
    db1 = AsyncMock()
    db1.execute = AsyncMock(side_effect=[_scalar_result(h1), _scalar_result(booking)])
    res1 = await BookingService(db=db1, push_provider=MockPushProvider()).decline_booking(
        booking.id, h1.id
    )
    assert res1.status == "matched"
    assert o1.status == "declined"

    # Second helper declines -> reverts to requested
    db2 = AsyncMock()
    db2.execute = AsyncMock(side_effect=[_scalar_result(h2), _scalar_result(booking)])
    res2 = await BookingService(db=db2, push_provider=MockPushProvider()).decline_booking(
        booking.id, h2.id
    )
    assert res2.status == "requested"
    assert o2.status == "declined"


@pytest.mark.asyncio
async def test_en_route_start_and_complete_lifecycle_increments_completed_jobs() -> None:
    customer = _make_user(role="customer")
    helper = _make_user(role="helper")
    cat = _make_category()
    profile = _make_profile(helper, completed_jobs_count=4)
    booking = _make_booking(customer, cat, status="accepted", helper_id=helper.id)
    service_db = AsyncMock()

    # Unpaid accepted booking cannot transition to en_route -> PaymentRequiredError (402)
    service_db.execute = AsyncMock(
        side_effect=[
            _scalar_result(helper),
            _scalar_result(booking),
            _scalar_result(None),
        ]
    )
    with pytest.raises(PaymentRequiredError):
        await BookingService(db=service_db, push_provider=MockPushProvider()).mark_en_route(
            booking.id, helper.id
        )

    paid_payment = Payment(
        id=uuid.uuid4(),
        booking_id=booking.id,
        customer_id=customer.id,
        reference="UH-test-ref",
        amount_kobo=800_000,
        customer_fee_kobo=22_335,
        total_charged_kobo=822_335,
        platform_commission_kobo=80_000,
        helper_payout_kobo=720_000,
        status="paid",
    )

    # accepted -> en_route (paid + optional coords seeds tracking hook)
    tracking_hook = AsyncMock()
    service_db.execute = AsyncMock(
        side_effect=[
            _scalar_result(helper),
            _scalar_result(booking),
            _scalar_result(paid_payment.id),
        ]
    )
    res = await BookingService(
        db=service_db,
        push_provider=MockPushProvider(),
        tracking_lifecycle=tracking_hook,
    ).mark_en_route(booking.id, helper.id, latitude=6.4474, longitude=3.4723)
    assert res.status == "en_route"
    assert res.en_route_at is not None
    tracking_hook.on_booking_entered_en_route.assert_awaited_once_with(
        booking.id,
        latitude=6.4474,
        longitude=3.4723,
        accuracy_m=None,
        dest_latitude=booking.latitude,
        dest_longitude=booking.longitude,
    )

    # en_route -> in_progress
    service_db.execute = AsyncMock(side_effect=[_scalar_result(helper), _scalar_result(booking)])
    res = await BookingService(db=service_db, push_provider=MockPushProvider()).start_booking(
        booking.id, helper.id
    )
    assert res.status == "in_progress"
    assert res.started_at is not None

    # in_progress -> awaiting_confirmation (helper mark-done)
    service_db.execute = AsyncMock(
        side_effect=[
            _scalar_result(helper),
            _scalar_result(booking),
            _scalar_result(paid_payment.id),
        ]
    )
    res = await BookingService(db=service_db, push_provider=MockPushProvider()).mark_done(
        booking.id, helper.id
    )
    assert res.status == "awaiting_confirmation"
    assert res.helper_completed_at is not None

    # awaiting_confirmation -> completed (customer confirm triggers payout & increments count)
    mock_payment_service = AsyncMock()
    service_db.execute = AsyncMock(
        side_effect=[
            _scalar_result(customer),
            _scalar_result(booking),
            _scalar_result(paid_payment.id),
            _scalar_result(profile),
        ]
    )
    res = await BookingService(
        db=service_db,
        push_provider=MockPushProvider(),
        payment_service=mock_payment_service,
    ).confirm_completion(booking.id, customer.id)
    assert res.status == "completed"
    assert res.auto_confirmed is False
    assert profile.completed_jobs_count == 5
    mock_payment_service.trigger_booking_payout.assert_awaited_once_with(booking)


@pytest.mark.asyncio
async def test_invalid_state_transition_raises_booking_state_error() -> None:
    customer = _make_user(role="customer")
    helper = _make_user(role="helper")
    cat = _make_category()
    # Skipping en_route -> cannot start from accepted
    booking = _make_booking(customer, cat, status="accepted", helper_id=helper.id)

    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[_scalar_result(helper), _scalar_result(booking)])
    with pytest.raises(BookingStateError):
        await BookingService(db=db, push_provider=MockPushProvider()).start_booking(
            booking.id, helper.id
        )


@pytest.mark.asyncio
async def test_cancel_booking_expires_pending_offers_and_blocks_in_progress() -> None:
    customer = _make_user(role="customer")
    helper = _make_user(role="helper")
    cat = _make_category()
    booking = _make_booking(customer, cat, status="matched")
    offer = _make_offer(booking, helper.id)
    booking.offers = [offer]

    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[_scalar_result(customer), _scalar_result(booking)])
    res = await BookingService(db=db, push_provider=MockPushProvider()).cancel_booking(
        booking.id, customer.id, reason="Found another date"
    )
    assert res.status == "cancelled"
    assert res.cancellation_reason == "Found another date"
    assert res.cancelled_by == customer.id
    assert offer.status == "expired"

    # Cannot cancel in_progress
    in_prog = _make_booking(customer, cat, status="in_progress", helper_id=helper.id)
    db2 = AsyncMock()
    db2.execute = AsyncMock(side_effect=[_scalar_result(customer), _scalar_result(in_prog)])
    with pytest.raises(BookingStateError):
        await BookingService(db=db2, push_provider=MockPushProvider()).cancel_booking(
            in_prog.id, customer.id
        )


# ─── Read / List Tests ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_booking_authorizes_owner_and_blocks_stranger() -> None:
    customer = _make_user(role="customer")
    stranger = _make_user(role="customer")
    cat = _make_category()
    booking = _make_booking(customer, cat)

    db_ok = AsyncMock()
    db_ok.execute = AsyncMock(side_effect=[_scalar_result(customer), _scalar_result(booking)])
    res = await BookingService(db=db_ok, push_provider=MockPushProvider()).get_booking(
        booking.id, customer.id
    )
    assert res.id == booking.id

    db_forbidden = AsyncMock()
    db_forbidden.execute = AsyncMock(
        side_effect=[_scalar_result(stranger), _scalar_result(booking)]
    )
    with pytest.raises(ForbiddenError):
        await BookingService(db=db_forbidden, push_provider=MockPushProvider()).get_booking(
            booking.id, stranger.id
        )

    db_missing = AsyncMock()
    db_missing.execute = AsyncMock(side_effect=[_scalar_result(customer), _scalar_result(None)])
    with pytest.raises(BookingNotFoundError):
        await BookingService(db=db_missing, push_provider=MockPushProvider()).get_booking(
            uuid.uuid4(), customer.id
        )


@pytest.mark.asyncio
async def test_list_customer_and_helper_bookings_paginated() -> None:
    customer = _make_user(role="customer")
    helper = _make_user(role="helper")
    cat = _make_category()
    booking = _make_booking(customer, cat, status="accepted", helper_id=helper.id)

    db_cust = AsyncMock()
    db_cust.execute = AsyncMock(
        side_effect=[
            _scalar_result(customer),
            _scalar_one_result(1),
            _scalars_all_result([booking]),
        ]
    )
    cust_res = await BookingService(
        db=db_cust, push_provider=MockPushProvider()
    ).list_customer_bookings(customer.id, status="accepted", page=1, page_size=10)
    assert cust_res.total == 1
    assert cust_res.items[0].id == booking.id

    db_helper = AsyncMock()
    db_helper.execute = AsyncMock(
        side_effect=[
            _scalar_result(helper),
            _scalar_one_result(1),
            _scalars_all_result([booking]),
        ]
    )
    helper_res = await BookingService(
        db=db_helper, push_provider=MockPushProvider()
    ).list_helper_bookings(helper.id, page=1, page_size=10)
    assert helper_res.total == 1
    assert helper_res.items[0].id == booking.id


# ─── Router Tests ────────────────────────────────────────────────────────────


def test_bookings_and_helper_queue_routers() -> None:
    customer = _make_user(role="customer")
    helper = _make_user(role="helper")
    cat = _make_category()
    booking = _make_booking(customer, cat, status="accepted", helper_id=helper.id)
    booking_resp = BookingService._to_booking_response(booking)
    paginated = PaginatedBookingsResponse(items=[booking_resp], total=1, page=1, page_size=20)

    mock_service = AsyncMock(spec=BookingService)
    mock_service.list_customer_bookings = AsyncMock(return_value=paginated)
    mock_service.get_booking = AsyncMock(return_value=booking_resp)
    mock_service.mark_en_route = AsyncMock(return_value=booking_resp)
    mock_service.list_helper_bookings = AsyncMock(return_value=paginated)

    now = datetime.now(UTC)
    app.dependency_overrides[get_current_user] = lambda: TokenPayload(
        sub=str(customer.id),
        role="customer",
        iat=now,
        exp=now + timedelta(hours=1),
        type="access",
    )
    app.dependency_overrides[_get_booking_service] = lambda: mock_service
    app.dependency_overrides[_get_helper_booking_service] = lambda: mock_service
    try:
        client = TestClient(app)
        assert client.get("/api/v1/bookings").status_code == 200
        assert client.get(f"/api/v1/bookings/{booking.id}").status_code == 200
        assert client.post(f"/api/v1/bookings/{booking.id}/en-route").status_code == 200
        assert client.get("/api/v1/helpers/me/bookings").status_code == 200
    finally:
        app.dependency_overrides.clear()


# ─── Scheduling, Slot Overlap & Reschedule Tests ─────────────────────────────


def test_scheduled_at_schema_validation_and_utc_normalization() -> None:
    # Aware +01:00 converts to UTC
    future_lagos = (datetime.now(UTC) + timedelta(hours=3)).isoformat().replace("+00:00", "+01:00")
    req = CreateBookingRequest.model_validate(
        {
            "category_id": str(uuid.uuid4()),
            "address": "14 Admiralty Way, Lekki",
            "latitude": 6.4474,
            "longitude": 3.4723,
            "scheduled_at": future_lagos,
        }
    )
    assert req.scheduled_at is not None
    assert req.scheduled_at.tzinfo == UTC

    # Within 5-minute grace window is accepted
    within_grace = (datetime.now(UTC) - timedelta(minutes=2)).isoformat()
    req_grace = CreateBookingRequest.model_validate(
        {
            "category_id": str(uuid.uuid4()),
            "address": "14 Admiralty Way, Lekki",
            "latitude": 6.4474,
            "longitude": 3.4723,
            "scheduled_at": within_grace,
        }
    )
    assert req_grace.scheduled_at is not None

    # Naive datetime rejected
    with pytest.raises(ValidationError, match="timezone-aware"):
        CreateBookingRequest(
            category_id=uuid.uuid4(),
            address="14 Admiralty Way, Lekki",
            latitude=6.4474,
            longitude=3.4723,
            scheduled_at=datetime(2027, 1, 10, 9, 0),
        )

    # Past > 5 min rejected
    with pytest.raises(ValidationError, match="in the past"):
        CreateBookingRequest(
            category_id=uuid.uuid4(),
            address="14 Admiralty Way, Lekki",
            latitude=6.4474,
            longitude=3.4723,
            scheduled_at=datetime.now(UTC) - timedelta(minutes=10),
        )

    # RescheduleBookingRequest requires concrete future scheduled_at
    with pytest.raises(ValidationError):
        RescheduleBookingRequest.model_validate({"scheduled_at": None})
    with pytest.raises(ValidationError, match="in the past"):
        RescheduleBookingRequest(scheduled_at=datetime.now(UTC) - timedelta(minutes=10))


def test_booking_time_window_and_windows_overlap_with_buffer() -> None:
    now = datetime(2026, 11, 27, 10, 0, tzinfo=UTC)
    start_a, end_a = booking_time_window(
        scheduled_at=datetime(2026, 11, 28, 9, 0, tzinfo=UTC),
        created_at=now,
        duration_hours=2.0,
        now=now,
        status="accepted",
    )
    # 09:00-11:00 vs 11:15-12:15 -> overlaps with 30m buffer (11:15 < 11:30)
    start_b, end_b = booking_time_window(
        scheduled_at=datetime(2026, 11, 28, 11, 15, tzinfo=UTC),
        created_at=now,
        duration_hours=1.0,
        now=now,
        status="requested",
    )
    assert windows_overlap(start_a, end_a, start_b, end_b, buffer_minutes=30) is True
    assert windows_overlap(start_a, end_a, start_b, end_b, buffer_minutes=10) is False

    # Boundary: exactly 30m gap (11:30 start) does NOT overlap with 30m buffer
    start_c, end_c = booking_time_window(
        scheduled_at=datetime(2026, 11, 28, 11, 30, tzinfo=UTC),
        created_at=now,
        duration_hours=1.0,
        now=now,
        status="requested",
    )
    assert windows_overlap(start_a, end_a, start_c, end_c, buffer_minutes=30) is False

    # Overrunning in_progress job clamps end to now so immediate ASAP jobs still conflict
    in_prog_start, in_prog_end = booking_time_window(
        scheduled_at=None,
        created_at=now - timedelta(hours=3),
        duration_hours=1.0,
        now=now,
        status="in_progress",
    )
    assert in_prog_start == now - timedelta(hours=3)
    assert in_prog_end == now


@pytest.mark.asyncio
async def test_create_booking_uses_scheduled_at_for_lagos_peak_pricing() -> None:
    customer = _make_user(role="customer")
    cat = _make_category(name="Cleaning", slug="cleaning", base_price_ngn=5000.0)

    def _populate(obj: object) -> None:
        if isinstance(obj, Booking):
            now = datetime.now(UTC)
            obj.id = uuid.uuid4()
            obj.created_at = now
            obj.updated_at = now

    # Future Monday 07:00 UTC == 08:00 WAT (peak) vs Monday 10:00 UTC == 11:00 WAT (off-peak)
    days_ahead = (7 - datetime.now(UTC).weekday()) % 7 or 7
    next_monday = (datetime.now(UTC) + timedelta(days=days_ahead)).replace(
        hour=7, minute=0, second=0, microsecond=0
    )
    peak_slot = next_monday
    off_peak_slot = next_monday.replace(hour=10)

    db_peak = AsyncMock()
    db_peak.add = MagicMock()
    db_peak.execute = AsyncMock(side_effect=[_scalar_result(customer), _scalar_result(cat)])
    db_peak.refresh = AsyncMock(side_effect=_populate)
    peak_res = await BookingService(db=db_peak, push_provider=MockPushProvider()).create_booking(
        customer.id,
        CreateBookingRequest(
            category_id=cat.id,
            address="14 Admiralty Way, Lekki Phase 1",
            latitude=6.4474,
            longitude=3.4723,
            scheduled_at=peak_slot,
        ),
    )

    db_off = AsyncMock()
    db_off.add = MagicMock()
    db_off.execute = AsyncMock(side_effect=[_scalar_result(customer), _scalar_result(cat)])
    db_off.refresh = AsyncMock(side_effect=_populate)
    off_res = await BookingService(db=db_off, push_provider=MockPushProvider()).create_booking(
        customer.id,
        CreateBookingRequest(
            category_id=cat.id,
            address="14 Admiralty Way, Lekki Phase 1",
            latitude=6.4474,
            longitude=3.4723,
            scheduled_at=off_peak_slot,
        ),
    )

    assert peak_res.scheduled_at == peak_slot
    assert off_res.recommended_price == 5000.0
    assert peak_res.recommended_price == 6000.0  # 1.2x peak multiplier


@pytest.mark.asyncio
async def test_reschedule_booking_transitions_clears_offers_notifies_and_reprices() -> None:
    customer = _make_user(role="customer")
    stranger = _make_user(role="customer")
    helper = _make_user(role="helper")
    cat = _make_category(name="Cleaning", slug="cleaning", base_price_ngn=5000.0)

    days_ahead = (7 - datetime.now(UTC).weekday()) % 7 or 7
    next_monday = (datetime.now(UTC) + timedelta(days=days_ahead)).replace(
        hour=7, minute=0, second=0, microsecond=0
    )

    # 1. Accepted booking -> reverts to requested, releases helper, clears offers, notifies helper
    accepted = _make_booking(customer, cat, status="accepted", helper_id=helper.id)
    accepted.agreed_price = 5000.0
    accepted.offers = [_make_offer(accepted, helper.id, status="accepted")]
    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[_scalar_result(customer), _scalar_result(accepted), _scalar_result(None)]
    )
    push = MockPushProvider()
    res = await BookingService(db=db, push_provider=push).reschedule_booking(
        accepted.id, customer.id, next_monday
    )
    assert res.status == "requested"
    assert res.helper_id is None
    assert res.agreed_price is None
    assert res.offers == []
    assert res.scheduled_at == next_monday
    assert res.recommended_price == 6000.0
    assert len(push.sent_pushes) == 1
    assert push.sent_pushes[0]["data"] == {
        "event": "booking.rescheduled",
        "booking_id": str(accepted.id),
    }

    # 2. Requested booking -> stays requested, no push notification
    requested = _make_booking(customer, cat, status="requested")
    db_req = AsyncMock()
    db_req.execute = AsyncMock(side_effect=[_scalar_result(customer), _scalar_result(requested)])
    push_req = MockPushProvider()
    res_req = await BookingService(db=db_req, push_provider=push_req).reschedule_booking(
        requested.id, customer.id, next_monday.replace(hour=10)
    )
    assert res_req.status == "requested"
    assert res_req.recommended_price == 5000.0
    assert len(push_req.sent_pushes) == 0

    # 3. Non-owner forbidden
    db_forb = AsyncMock()
    db_forb.execute = AsyncMock(side_effect=[_scalar_result(stranger), _scalar_result(requested)])
    with pytest.raises(ForbiddenError):
        await BookingService(db=db_forb, push_provider=MockPushProvider()).reschedule_booking(
            requested.id, stranger.id, next_monday
        )

    # 4. Disallowed status (en_route) -> BookingStateError
    en_route = _make_booking(customer, cat, status="en_route", helper_id=helper.id)
    db_state = AsyncMock()
    db_state.execute = AsyncMock(side_effect=[_scalar_result(customer), _scalar_result(en_route)])
    with pytest.raises(BookingStateError):
        await BookingService(db=db_state, push_provider=MockPushProvider()).reschedule_booking(
            en_route.id, customer.id, next_monday
        )


def test_bookings_list_filter_validation_and_reschedule_router() -> None:
    customer = _make_user(role="customer")
    cat = _make_category()
    target_slot = datetime.now(UTC) + timedelta(days=1)
    booking = _make_booking(customer, cat, status="requested", scheduled_at=target_slot)
    booking_resp = BookingService._to_booking_response(booking)
    paginated = PaginatedBookingsResponse(items=[booking_resp], total=1, page=1, page_size=20)

    mock_service = AsyncMock(spec=BookingService)
    mock_service.list_customer_bookings = AsyncMock(return_value=paginated)
    mock_service.list_helper_bookings = AsyncMock(return_value=paginated)
    mock_service.reschedule_booking = AsyncMock(return_value=booking_resp)

    now = datetime.now(UTC)
    app.dependency_overrides[get_current_user] = lambda: TokenPayload(
        sub=str(customer.id),
        role="customer",
        iat=now,
        exp=now + timedelta(hours=1),
        type="access",
    )
    app.dependency_overrides[_get_booking_service] = lambda: mock_service
    app.dependency_overrides[_get_helper_booking_service] = lambda: mock_service
    try:
        client = TestClient(app)

        # Valid query params forwarded
        ok = client.get(
            "/api/v1/bookings",
            params={
                "scheduled_from": now.isoformat(),
                "scheduled_to": (now + timedelta(days=7)).isoformat(),
                "sort_by": "created_at",
                "sort_order": "asc",
            },
        )
        assert ok.status_code == 200
        mock_service.list_customer_bookings.assert_awaited_once()

        # Inverted range -> 422 on both customer and helper endpoints
        bad_range = {
            "scheduled_from": (now + timedelta(days=5)).isoformat(),
            "scheduled_to": now.isoformat(),
        }
        assert client.get("/api/v1/bookings", params=bad_range).status_code == 422
        assert client.get("/api/v1/helpers/me/bookings", params=bad_range).status_code == 422

        # Reschedule endpoint
        resched = client.patch(
            f"/api/v1/bookings/{booking.id}/reschedule",
            json={"scheduled_at": target_slot.isoformat()},
        )
        assert resched.status_code == 200
        assert resched.json()["id"] == str(booking.id)
        mock_service.reschedule_booking.assert_awaited_once()
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_suspended_helper_can_drain_assigned_booking_but_cannot_accept_offers() -> None:
    customer = _make_user(role="customer")
    suspended_helper = _make_user(role="helper", is_active=False, full_name="Suspended Helper")
    cat = _make_category()
    profile = _make_profile(suspended_helper, completed_jobs_count=2)

    assigned = _make_booking(
        customer,
        cat,
        status="accepted",
        helper_id=suspended_helper.id,
    )

    # 1. Suspended helper can transition accepted -> en_route -> in_progress -> completed
    paid_payment = Payment(
        id=uuid.uuid4(),
        booking_id=assigned.id,
        customer_id=customer.id,
        reference="UH-drain-ref",
        amount_kobo=800_000,
        customer_fee_kobo=22_335,
        total_charged_kobo=822_335,
        platform_commission_kobo=80_000,
        helper_payout_kobo=720_000,
        status="paid",
    )
    db_drain = AsyncMock()
    db_drain.execute = AsyncMock(
        side_effect=[
            _scalar_result(suspended_helper),
            _scalar_result(assigned),
            _scalar_result(paid_payment.id),
            _scalar_result(suspended_helper),
            _scalar_result(assigned),
            _scalar_result(suspended_helper),
            _scalar_result(assigned),
            _scalar_result(paid_payment.id),
            _scalar_result(customer),
            _scalar_result(assigned),
            _scalar_result(paid_payment.id),
            _scalar_result(profile),
        ]
    )
    svc_drain = BookingService(db=db_drain, push_provider=MockPushProvider())
    res_en_route = await svc_drain.mark_en_route(assigned.id, suspended_helper.id)
    assert res_en_route.status == "en_route"
    res_started = await svc_drain.start_booking(assigned.id, suspended_helper.id)
    assert res_started.status == "in_progress"
    res_done = await svc_drain.mark_done(assigned.id, suspended_helper.id)
    assert res_done.status == "awaiting_confirmation"
    res_completed = await svc_drain.confirm_completion(assigned.id, customer.id)
    assert res_completed.status == "completed"
    assert profile.completed_jobs_count == 3

    # 2. Suspended helper can view their assigned booking and list their queue
    db_read = AsyncMock()
    db_read.execute = AsyncMock(
        side_effect=[
            _scalar_result(suspended_helper),
            _scalar_result(assigned),
            _scalar_result(suspended_helper),
            _scalar_one_result(1),
            _scalars_all_result([assigned]),
        ]
    )
    svc_read = BookingService(db=db_read, push_provider=MockPushProvider())
    detail = await svc_read.get_booking(assigned.id, suspended_helper.id)
    assert detail.id == assigned.id
    queue = await svc_read.list_helper_bookings(suspended_helper.id)
    assert queue.total == 1

    # 3. Suspended helper CANNOT view a booking where they only have a pending offer
    offer_only_booking = _make_booking(
        customer,
        cat,
        status="matched",
        offers=[
            BookingOffer(
                id=uuid.uuid4(),
                booking_id=uuid.uuid4(),
                helper_id=suspended_helper.id,
                match_score=0.9,
                rank=1,
                status="pending",
            )
        ],
    )
    db_offer_view = AsyncMock()
    db_offer_view.execute = AsyncMock(
        side_effect=[_scalar_result(suspended_helper), _scalar_result(offer_only_booking)]
    )
    with pytest.raises(InactiveUserError):
        await BookingService(db=db_offer_view, push_provider=MockPushProvider()).get_booking(
            offer_only_booking.id, suspended_helper.id
        )

    # 4. Suspended helper CANNOT accept a pending offer
    db_accept = AsyncMock()
    db_accept.execute = AsyncMock(return_value=_scalar_result(suspended_helper))
    with pytest.raises(InactiveUserError):
        await BookingService(db=db_accept, push_provider=MockPushProvider()).accept_booking(
            offer_only_booking.id, suspended_helper.id
        )


# ─── Dual-Role & Self-Booking Guard Tests ────────────────────────────────────


@pytest.mark.asyncio
async def test_dual_role_customer_with_helper_profile_can_accept_booking() -> None:
    customer = _make_user(role="customer", full_name="Booker")
    dual_helper = _make_user(role="customer", full_name="Dual Helper")
    cat = _make_category()
    dual_profile = _make_profile(dual_helper, categories=[cat])
    booking = _make_booking(customer, cat, status="matched")
    offer = _make_offer(booking, dual_helper.id, status="pending")
    booking.offers = [offer]

    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[
            _scalar_result(dual_helper),  # _get_user
            _scalar_result(dual_profile.id),  # HelperProfile.id check
            _scalar_result(booking),  # _get_booking
            _scalar_result(dual_profile),  # HelperProfile lock + payout check
            _scalars_all_result([]),  # _get_busy_helper_ids
        ]
    )
    service = BookingService(db=db, push_provider=MockPushProvider())

    res = await service.accept_booking(booking.id, dual_helper.id)
    assert res.status == "accepted"
    assert res.helper_id == dual_helper.id


@pytest.mark.asyncio
async def test_match_helpers_excludes_self_booking() -> None:
    dual_user = _make_user(role="customer", latitude=6.4474, longitude=3.4723)
    other_helper = _make_user(role="helper", latitude=6.4480, longitude=3.4725)
    cat = _make_category()
    booking = _make_booking(dual_user, cat, status="requested", matching_mode="manual")

    own_profile = _make_profile(dual_user, categories=[cat])
    other_profile = _make_profile(other_helper, categories=[cat])

    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[
            _scalar_result(dual_user),
            _scalar_result(booking),
            _rows_all_result([(own_profile, dual_user), (other_profile, other_helper)]),
            _scalars_all_result([]),
        ]
    )
    service = BookingService(db=db, push_provider=MockPushProvider())

    res = await service.match_helpers(booking.id, dual_user.id)
    candidate_ids = [c.helper_id for c in res.candidates]
    assert dual_user.id not in candidate_ids
    assert other_helper.id in candidate_ids


@pytest.mark.asyncio
async def test_select_helper_rejects_self_booking() -> None:
    dual_user = _make_user(role="customer")
    cat = _make_category()
    booking = _make_booking(dual_user, cat, status="requested", matching_mode="manual")

    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[_scalar_result(dual_user), _scalar_result(booking)])
    service = BookingService(db=db, push_provider=MockPushProvider())

    with pytest.raises(ForbiddenError, match="cannot book yourself"):
        await service.select_helper(booking.id, dual_user.id, dual_user.id)


@pytest.mark.asyncio
async def test_accept_booking_rejects_self_booking() -> None:
    dual_user = _make_user(role="helper")
    cat = _make_category()
    booking = _make_booking(dual_user, cat, status="matched")
    booking.offers = [_make_offer(booking, dual_user.id, status="pending")]

    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[_scalar_result(dual_user), _scalar_result(booking)])
    service = BookingService(db=db, push_provider=MockPushProvider())

    with pytest.raises(ForbiddenError, match="cannot accept your own booking"):
        await service.accept_booking(booking.id, dual_user.id)


@pytest.mark.asyncio
async def test_suspended_dual_role_helper_can_view_assigned_booking() -> None:
    customer = _make_user(role="customer")
    suspended_dual = _make_user(role="customer", is_active=False)
    cat = _make_category()
    assigned = _make_booking(customer, cat, status="in_progress", helper_id=suspended_dual.id)

    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[_scalar_result(suspended_dual), _scalar_result(assigned)])
    service = BookingService(db=db, push_provider=MockPushProvider())

    detail = await service.get_booking(assigned.id, suspended_dual.id)
    assert detail.id == assigned.id


# ─── Price Haggling (InDrive-lite Model A, ±30%, 1 Round) Tests ──────────────


@pytest.mark.asyncio
async def test_create_booking_customer_offer_price_valid_and_out_of_bounds() -> None:
    customer = _make_user(role="customer")
    cat = _make_category(name="Plumbing", slug="plumbing", base_price_ngn=10000.0)
    # Use a fixed non-peak UTC time (Tuesday 12:00 UTC) so recommended == 10000.0 deterministically
    non_peak_future = (datetime.now(UTC) + timedelta(days=2)).replace(
        hour=12, minute=0, second=0, microsecond=0
    )
    # Ensure weekday (Mon-Fri) so no weekend multiplier applies
    while non_peak_future.weekday() >= 5:
        non_peak_future += timedelta(days=1)

    def _populate_timestamps(obj: object) -> None:
        if isinstance(obj, Booking):
            now = datetime.now(UTC)
            obj.id = uuid.uuid4()
            obj.created_at = now
            obj.updated_at = now

    # Valid at exact -30% lower bound (7000.0)
    db_ok = AsyncMock()
    db_ok.add = MagicMock()
    db_ok.execute = AsyncMock(side_effect=[_scalar_result(customer), _scalar_result(cat)])
    db_ok.refresh = AsyncMock(side_effect=_populate_timestamps)
    svc_ok = BookingService(db=db_ok, push_provider=MockPushProvider())

    res = await svc_ok.create_booking(
        customer.id,
        CreateBookingRequest(
            category_id=cat.id,
            address="14 Admiralty Way, Lekki Phase 1",
            latitude=6.4474,
            longitude=3.4723,
            scheduled_at=non_peak_future,
            customer_offer_price=7000.0,
        ),
    )
    assert res.recommended_price == 10000.0
    assert res.customer_offer_price == 7000.0

    # Below -30% (6999.99) -> PriceOutOfRangeError (422)
    db_low = AsyncMock()
    db_low.execute = AsyncMock(side_effect=[_scalar_result(customer), _scalar_result(cat)])
    with pytest.raises(PriceOutOfRangeError):
        await BookingService(db=db_low, push_provider=MockPushProvider()).create_booking(
            customer.id,
            CreateBookingRequest(
                category_id=cat.id,
                address="14 Admiralty Way, Lekki Phase 1",
                latitude=6.4474,
                longitude=3.4723,
                scheduled_at=non_peak_future,
                customer_offer_price=6999.99,
            ),
        )

    # Above +30% (13000.01) -> PriceOutOfRangeError (422)
    db_high = AsyncMock()
    db_high.execute = AsyncMock(side_effect=[_scalar_result(customer), _scalar_result(cat)])
    with pytest.raises(PriceOutOfRangeError):
        await BookingService(db=db_high, push_provider=MockPushProvider()).create_booking(
            customer.id,
            CreateBookingRequest(
                category_id=cat.id,
                address="14 Admiralty Way, Lekki Phase 1",
                latitude=6.4474,
                longitude=3.4723,
                scheduled_at=non_peak_future,
                customer_offer_price=13000.01,
            ),
        )


@pytest.mark.asyncio
async def test_accept_booking_locks_customer_offer_price_and_supersedes_countered() -> None:
    customer = _make_user(role="customer")
    h1 = _make_user(role="helper", full_name="Acceptor")
    h2 = _make_user(role="helper", full_name="Counterer")
    cat = _make_category()
    booking = _make_booking(customer, cat, status="matched", customer_offer_price=7200.0)
    o1 = _make_offer(booking, h1.id, rank=1, status="pending")
    o2 = _make_offer(booking, h2.id, rank=2, status="countered", proposed_price=9200.0)
    booking.offers = [o1, o2]

    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[
            _scalar_result(h1),
            _scalar_result(booking),
            _scalar_result(_make_profile(h1)),
            _scalars_all_result([]),
        ]
    )
    res = await BookingService(db=db, push_provider=MockPushProvider()).accept_booking(
        booking.id, h1.id
    )

    assert res.status == "accepted"
    assert res.agreed_price == 7200.0
    assert o1.proposed_price == 7200.0
    assert o1.status == "accepted"
    assert o2.status == "superseded"


@pytest.mark.asyncio
async def test_counter_offer_valid_notifies_customer_and_enforces_rules() -> None:
    customer = _make_user(role="customer")
    helper = _make_user(role="helper")
    cat = _make_category()
    booking = _make_booking(customer, cat, status="matched", customer_offer_price=7200.0)
    offer = _make_offer(booking, helper.id, rank=1, status="pending")
    booking.offers = [offer]

    # 1. Happy path: 9600 is within ±30% of 8000 (5600..10400)
    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[
            _scalar_result(helper),
            _scalar_result(booking),
            _scalar_result(_make_profile(helper)),
            _scalar_result(None),
        ]
    )
    push = MockPushProvider()
    res = await BookingService(db=db, push_provider=push).counter_offer(
        booking.id, helper.id, CounterOfferRequest(proposed_price=9600.0)
    )
    assert res.status == "matched"
    assert offer.status == "countered"
    assert offer.proposed_price == 9600.0
    assert res.offers[0].status == "countered"
    assert res.offers[0].proposed_price == 9600.0
    assert len(push.sent_pushes) == 1
    assert push.sent_pushes[0]["token"] == f"customer:{customer.id}"

    # 2. Second counter-offer rejected (strictly 1 round) -> BookingStateError
    db_second = AsyncMock()
    db_second.execute = AsyncMock(side_effect=[_scalar_result(helper), _scalar_result(booking)])
    with pytest.raises(BookingStateError, match="already submitted"):
        await BookingService(db=db_second, push_provider=MockPushProvider()).counter_offer(
            booking.id, helper.id, CounterOfferRequest(proposed_price=9000.0)
        )

    # 3. Out-of-bounds (> +30% of 8000 = 10400) -> PriceOutOfRangeError
    booking_oob = _make_booking(customer, cat, status="matched")
    booking_oob.offers = [_make_offer(booking_oob, helper.id, status="pending")]
    db_oob = AsyncMock()
    db_oob.execute = AsyncMock(
        side_effect=[
            _scalar_result(helper),
            _scalar_result(booking_oob),
            _scalar_result(_make_profile(helper)),
            _scalar_result(None),
        ]
    )
    with pytest.raises(PriceOutOfRangeError):
        await BookingService(db=db_oob, push_provider=MockPushProvider()).counter_offer(
            booking_oob.id, helper.id, CounterOfferRequest(proposed_price=10500.0)
        )

    # 4. Missing payout bank account -> HelperPayoutAccountRequiredError
    db_bank = AsyncMock()
    db_bank.execute = AsyncMock(
        side_effect=[
            _scalar_result(helper),
            _scalar_result(booking_oob),
            _scalar_result(_make_profile(helper, paystack_recipient_code=None)),
        ]
    )
    with pytest.raises(HelperPayoutAccountRequiredError):
        await BookingService(db=db_bank, push_provider=MockPushProvider()).counter_offer(
            booking_oob.id, helper.id, CounterOfferRequest(proposed_price=9000.0)
        )

    # 5. Declined offer cannot counter -> BookingOfferNotFoundError
    booking_declined = _make_booking(customer, cat, status="matched")
    booking_declined.offers = [_make_offer(booking_declined, helper.id, status="declined")]
    db_declined = AsyncMock()
    db_declined.execute = AsyncMock(
        side_effect=[_scalar_result(helper), _scalar_result(booking_declined)]
    )
    with pytest.raises(BookingOfferNotFoundError):
        await BookingService(db=db_declined, push_provider=MockPushProvider()).counter_offer(
            booking_declined.id, helper.id, CounterOfferRequest(proposed_price=9000.0)
        )


@pytest.mark.asyncio
async def test_accept_counter_offer_locks_price_supersedes_others_and_rejects_busy() -> None:
    customer = _make_user(role="customer")
    h1 = _make_user(role="helper", full_name="Helper 1")
    h2 = _make_user(role="helper", full_name="Helper 2")
    h3 = _make_user(role="helper", full_name="Helper 3")
    cat = _make_category()

    booking = _make_booking(customer, cat, status="matched")
    o1 = _make_offer(booking, h1.id, rank=1, status="countered", proposed_price=9500.0)
    o2 = _make_offer(booking, h2.id, rank=2, status="pending")
    o3 = _make_offer(booking, h3.id, rank=3, status="countered", proposed_price=10000.0)
    booking.offers = [o1, o2, o3]

    # Busy helper -> HelperBusyError
    busy_booking = _make_booking(customer, cat, status="accepted", helper_id=h1.id)
    db_busy = AsyncMock()
    db_busy.execute = AsyncMock(
        side_effect=[
            _scalar_result(customer),
            _scalar_result(booking),
            _scalar_result(_make_profile(h1)),
            _scalars_all_result([busy_booking]),
        ]
    )
    with pytest.raises(HelperBusyError):
        await BookingService(db=db_busy, push_provider=MockPushProvider()).accept_counter_offer(
            booking.id, o1.id, customer.id
        )

    # Happy path
    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[
            _scalar_result(customer),
            _scalar_result(booking),
            _scalar_result(_make_profile(h1)),
            _scalars_all_result([]),
        ]
    )
    push = MockPushProvider()
    res = await BookingService(db=db, push_provider=push).accept_counter_offer(
        booking.id, o1.id, customer.id
    )
    assert res.status == "accepted"
    assert res.helper_id == h1.id
    assert res.agreed_price == 9500.0
    assert o1.status == "accepted"
    assert o2.status == "superseded"
    assert o3.status == "superseded"
    assert len(push.sent_pushes) == 1
    assert push.sent_pushes[0]["token"] == f"helper:{h1.id}"


@pytest.mark.asyncio
async def test_decline_counter_offer_reverts_when_last_active_and_cancel_expires_countered() -> (
    None
):
    customer = _make_user(role="customer")
    h1 = _make_user(role="helper")
    h2 = _make_user(role="helper")
    cat = _make_category()

    booking = _make_booking(customer, cat, status="matched")
    o1 = _make_offer(booking, h1.id, rank=1, status="countered", proposed_price=9500.0)
    o2 = _make_offer(booking, h2.id, rank=2, status="pending")
    booking.offers = [o1, o2]

    # Decline o1 -> stays matched because o2 is still pending
    db1 = AsyncMock()
    db1.execute = AsyncMock(side_effect=[_scalar_result(customer), _scalar_result(booking)])
    res1 = await BookingService(db=db1, push_provider=MockPushProvider()).decline_counter_offer(
        booking.id, o1.id, customer.id
    )
    assert res1.status == "matched"
    assert o1.status == "declined"

    # Now make o2 countered and decline it -> reverts to requested
    o2.status = "countered"
    o2.proposed_price = 9800.0
    db2 = AsyncMock()
    db2.execute = AsyncMock(side_effect=[_scalar_result(customer), _scalar_result(booking)])
    res2 = await BookingService(db=db2, push_provider=MockPushProvider()).decline_counter_offer(
        booking.id, o2.id, customer.id
    )
    assert res2.status == "requested"
    assert o2.status == "declined"

    # Helper declining pending offer does NOT revert booking if another offer is countered
    booking_mixed = _make_booking(customer, cat, status="matched")
    om1 = _make_offer(booking_mixed, h1.id, rank=1, status="pending")
    om2 = _make_offer(booking_mixed, h2.id, rank=2, status="countered", proposed_price=9000.0)
    booking_mixed.offers = [om1, om2]
    db_mixed = AsyncMock()
    db_mixed.execute = AsyncMock(side_effect=[_scalar_result(h1), _scalar_result(booking_mixed)])
    res_mixed = await BookingService(db=db_mixed, push_provider=MockPushProvider()).decline_booking(
        booking_mixed.id, h1.id
    )
    assert res_mixed.status == "matched"
    assert om1.status == "declined"

    # Cancelling booking expires countered offers too
    db_cancel = AsyncMock()
    db_cancel.execute = AsyncMock(
        side_effect=[_scalar_result(customer), _scalar_result(booking_mixed)]
    )
    res_cancel = await BookingService(
        db=db_cancel, push_provider=MockPushProvider()
    ).cancel_booking(booking_mixed.id, customer.id, reason="Changed plans")
    assert res_cancel.status == "cancelled"
    assert om2.status == "expired"


def test_haggling_router_endpoints_dispatch_to_service() -> None:
    customer = _make_user(role="customer")
    helper = _make_user(role="helper")
    cat = _make_category()
    booking = _make_booking(customer, cat, status="matched")
    offer = _make_offer(booking, helper.id, status="countered", proposed_price=9200.0)
    booking.offers = [offer]
    fake_response = BookingService._to_booking_response(booking)

    mock_svc = AsyncMock(spec=BookingService)
    mock_svc.counter_offer = AsyncMock(return_value=fake_response)
    mock_svc.accept_counter_offer = AsyncMock(return_value=fake_response)
    mock_svc.decline_counter_offer = AsyncMock(return_value=fake_response)

    now = datetime.now(UTC)
    app.dependency_overrides[_get_booking_service] = lambda: mock_svc
    app.dependency_overrides[get_current_user] = lambda: TokenPayload(
        sub=str(helper.id),
        role="helper",
        type="access",
        iat=now,
        exp=now + timedelta(minutes=30),
    )
    try:
        client = TestClient(app)
        r1 = client.post(
            f"/api/v1/bookings/{booking.id}/counter-offer",
            json={"proposed_price": 9200.0},
        )
        assert r1.status_code == 200
        mock_svc.counter_offer.assert_awaited_once()

        app.dependency_overrides[get_current_user] = lambda: TokenPayload(
            sub=str(customer.id),
            role="customer",
            type="access",
            iat=now,
            exp=now + timedelta(minutes=30),
        )
        r2 = client.post(f"/api/v1/bookings/{booking.id}/offers/{offer.id}/accept")
        assert r2.status_code == 200
        mock_svc.accept_counter_offer.assert_awaited_once_with(
            booking_id=booking.id, offer_id=offer.id, customer_id=customer.id
        )

        r3 = client.post(f"/api/v1/bookings/{booking.id}/offers/{offer.id}/decline")
        assert r3.status_code == 200
        mock_svc.decline_counter_offer.assert_awaited_once_with(
            booking_id=booking.id, offer_id=offer.id, customer_id=customer.id
        )
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_estimate_booking_price_returns_bounds_without_persisting() -> None:
    from app.modules.bookings.schemas import EstimateBookingPriceRequest

    customer = _make_user(role="customer")
    cat = _make_category(base_price_ngn=10000.0)

    db = AsyncMock()
    db.add = MagicMock()
    db.execute = AsyncMock(side_effect=[_scalar_result(customer), _scalar_result(cat)])

    svc = BookingService(db=db, push_provider=MockPushProvider())
    result = await svc.estimate_booking_price(
        customer_id=customer.id,
        payload=EstimateBookingPriceRequest(
            category_id=cat.id,
            urgency="standard",
            duration_hours=2.0,
        ),
    )

    assert result.price_range.recommended > 0
    assert result.offer_min == round(result.price_range.recommended * 0.70, 2)
    assert result.offer_max == round(result.price_range.recommended * 1.30, 2)
    db.add.assert_not_called()
    db.commit.assert_not_awaited()

    db_missing = AsyncMock()
    db_missing.execute = AsyncMock(side_effect=[_scalar_result(customer), _scalar_result(None)])
    missing_svc = BookingService(db=db_missing, push_provider=MockPushProvider())
    with pytest.raises(CategoryNotFoundError):
        await missing_svc.estimate_booking_price(
            customer_id=customer.id,
            payload=EstimateBookingPriceRequest(category_id=uuid.uuid4()),
        )


# ─── Week 9: No-Show Rematch, Price Lock & Disputes Tests ────────────────────


@pytest.mark.asyncio
async def test_no_show_rematch_enforces_grace_carries_escrow_and_locks_counter_offers() -> None:
    customer = _make_user(role="customer")
    absent_helper = _make_user(role="helper", full_name="NoShow Helper")
    new_helper = _make_user(role="helper", full_name="Replacement Helper")
    cat = _make_category()
    now = datetime.now(UTC)

    booking = _make_booking(customer, cat, status="accepted", helper_id=absent_helper.id)
    booking.agreed_price = 9500.0
    booking.accepted_at = now - timedelta(minutes=10)
    offer = _make_offer(booking, absent_helper.id, status="accepted", proposed_price=9500.0)
    booking.offers = [offer]

    paid_recent = Payment(
        id=uuid.uuid4(),
        booking_id=booking.id,
        customer_id=customer.id,
        reference="UH-paid-1",
        amount_kobo=950_000,
        customer_fee_kobo=25_000,
        total_charged_kobo=975_000,
        platform_commission_kobo=95_000,
        helper_payout_kobo=855_000,
        status="paid",
        paid_at=now - timedelta(minutes=10),
    )

    # 1. Within 30-min grace window -> NoShowGraceNotElapsedError
    db_early = AsyncMock()
    db_early.execute = AsyncMock(
        side_effect=[
            _scalar_result(customer),
            _scalar_result(booking),
            _scalar_result(paid_recent),
        ]
    )
    with pytest.raises(NoShowGraceNotElapsedError):
        await BookingService(db=db_early, push_provider=MockPushProvider()).no_show_rematch(
            booking.id, customer.id
        )

    # 2. Past 30-min grace window -> reverts to requested, marks offer no_show, keeps agreed_price
    paid_old = Payment(
        id=paid_recent.id,
        booking_id=booking.id,
        customer_id=customer.id,
        reference="UH-paid-1",
        amount_kobo=950_000,
        customer_fee_kobo=25_000,
        total_charged_kobo=975_000,
        platform_commission_kobo=95_000,
        helper_payout_kobo=855_000,
        status="paid",
        paid_at=now - timedelta(minutes=45),
    )
    db_rematch = AsyncMock()
    db_rematch.execute = AsyncMock(
        side_effect=[
            _scalar_result(customer),
            _scalar_result(booking),
            _scalar_result(paid_old),
        ]
    )
    res = await BookingService(db=db_rematch, push_provider=MockPushProvider()).no_show_rematch(
        booking.id, customer.id
    )
    assert res.status == "requested"
    assert res.helper_id is None
    assert res.agreed_price == 9500.0  # price-locked escrow carryover!
    assert offer.status == "no_show"

    # 3. Replacement helper CANNOT counter-offer on a paid booking -> BookingPriceLockedError
    booking.status = "matched"
    new_offer = _make_offer(booking, new_helper.id, rank=1, status="pending")
    booking.offers.append(new_offer)
    db_locked = AsyncMock()
    db_locked.execute = AsyncMock(
        side_effect=[
            _scalar_result(new_helper),
            _scalar_result(booking),
            _scalar_result(_make_profile(new_helper)),
            _scalar_result(paid_old.id),
        ]
    )
    with pytest.raises(BookingPriceLockedError):
        await BookingService(db=db_locked, push_provider=MockPushProvider()).counter_offer(
            booking.id, new_helper.id, CounterOfferRequest(proposed_price=10000.0)
        )


@pytest.mark.asyncio
async def test_open_dispute_upload_evidence_and_get_dispute() -> None:
    customer = _make_user(role="customer")
    helper = _make_user(role="helper")
    cat = _make_category()
    booking = _make_booking(customer, cat, status="awaiting_confirmation", helper_id=helper.id)
    storage = InMemoryStorageBackend()

    def _populate_dispute(obj: object) -> None:
        if isinstance(obj, BookingDispute):
            now = datetime.now(UTC)
            obj.id = uuid.uuid4()
            obj.created_at = now
            obj.updated_at = now

    db = AsyncMock()
    db.add = MagicMock()
    db.refresh = AsyncMock(side_effect=_populate_dispute)
    db.execute = AsyncMock(
        side_effect=[
            _scalar_result(customer),
            _scalar_result(booking),
            _scalar_result(None),
        ]
    )

    svc = BookingService(
        db=db,
        push_provider=MockPushProvider(),
        storage_backend=storage,
    )
    dispute_resp = await svc.open_dispute(
        booking.id,
        customer.id,
        OpenDisputeRequest(
            reason="Poor quality of work",
            details="The sink pipe still leaks heavily when the tap runs.",
        ),
    )
    assert dispute_resp.status == "open"
    assert dispute_resp.reason == "Poor quality of work"
    assert booking.status == "disputed"

    # Duplicate dispute blocked
    existing_dispute = BookingDispute(
        id=dispute_resp.id,
        booking_id=booking.id,
        opened_by=customer.id,
        reason=dispute_resp.reason,
        details=dispute_resp.details,
        evidence_photo_keys=[],
        status="open",
        created_at=dispute_resp.created_at,
        updated_at=dispute_resp.updated_at,
    )
    booking.status = "awaiting_confirmation"
    db_dup = AsyncMock()
    db_dup.execute = AsyncMock(
        side_effect=[
            _scalar_result(customer),
            _scalar_result(booking),
            _scalar_result(existing_dispute),
        ]
    )
    with pytest.raises(DisputeAlreadyExistsError):
        await BookingService(db=db_dup, push_provider=MockPushProvider()).open_dispute(
            booking.id,
            customer.id,
            OpenDisputeRequest(reason="Other", details="Duplicate dispute attempt."),
        )

    # Upload PNG evidence photo
    png_bytes = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
        b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
    )

    class _FakeUpload:
        def __init__(self, payload: bytes) -> None:
            self._payload = payload
            self._offset = 0

        async def read(self, size: int = -1) -> bytes:
            if self._offset >= len(self._payload):
                return b""
            chunk = (
                self._payload[self._offset :]
                if size < 0
                else self._payload[self._offset : self._offset + size]
            )
            self._offset += len(chunk)
            return chunk

    db_ev = AsyncMock()
    db_ev.execute = AsyncMock(
        side_effect=[_scalar_result(customer), _scalar_result(existing_dispute)]
    )
    ev_resp = await BookingService(
        db=db_ev,
        push_provider=MockPushProvider(),
        storage_backend=storage,
    ).upload_dispute_evidence(booking.id, customer.id, _FakeUpload(png_bytes))
    assert len(ev_resp.evidence_photo_urls) == 1
    assert len(existing_dispute.evidence_photo_keys) == 1


def test_location_update_request_rejects_null_island() -> None:
    with pytest.raises(ValidationError, match=r"0\.0, 0\.0"):
        BookingLocationUpdateRequest(latitude=0.0, longitude=0.0)
    ok = BookingLocationUpdateRequest(latitude=6.4474, longitude=3.4723)
    assert ok.latitude == 6.4474


@pytest.mark.asyncio
async def test_mark_en_route_is_idempotent_when_already_en_route_and_rejects_other_states() -> None:
    customer = _make_user(role="customer")
    helper = _make_user(role="helper")
    cat = _make_category()
    original_en_route_at = datetime(2026, 12, 23, 10, 0, 0, tzinfo=UTC)
    booking = _make_booking(customer, cat, status="en_route", helper_id=helper.id)
    booking.en_route_at = original_en_route_at

    service_db = AsyncMock()
    service_db.execute = AsyncMock(side_effect=[_scalar_result(helper), _scalar_result(booking)])
    tracking_hook = AsyncMock()
    push_provider = MockPushProvider()

    res = await BookingService(
        db=service_db,
        push_provider=push_provider,
        tracking_lifecycle=tracking_hook,
    ).mark_en_route(
        booking.id,
        helper.id,
        latitude=12.0123,
        longitude=8.5321,
        accuracy_m=15.0,
    )
    assert res.status == "en_route"
    assert res.en_route_at == original_en_route_at
    service_db.commit.assert_not_awaited()
    assert push_provider.sent_pushes == []
    tracking_hook.on_booking_entered_en_route.assert_awaited_once_with(
        booking.id,
        latitude=12.0123,
        longitude=8.5321,
        accuracy_m=15.0,
        dest_latitude=booking.latitude,
        dest_longitude=booking.longitude,
    )

    # Other invalid states (e.g. in_progress -> en_route) still raise BookingStateError
    in_progress = _make_booking(customer, cat, status="in_progress", helper_id=helper.id)
    db_invalid = AsyncMock()
    db_invalid.execute = AsyncMock(
        side_effect=[_scalar_result(helper), _scalar_result(in_progress)]
    )
    with pytest.raises(BookingStateError):
        await BookingService(
            db=db_invalid,
            push_provider=MockPushProvider(),
        ).mark_en_route(in_progress.id, helper.id)


# ─── En-Route Cancellation & Anti-Gaming Triad Tests ─────────────────────────


def test_evaluate_en_route_cancellation_triad_rules() -> None:
    from app.modules.bookings.service import evaluate_en_route_cancellation

    en_route_at = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)
    amount_kobo = 1_500_000  # ₦15,000

    # 1. Non-en_route booking -> free 100% refund
    non_en_route = evaluate_en_route_cancellation(
        booking_status="accepted",
        actor_is_customer=True,
        agreed_amount_kobo=amount_kobo,
        en_route_at=None,
        en_route_eta_seconds=None,
        now_utc=en_route_at,
    )
    assert non_en_route.fee_applies is False
    assert non_en_route.policy_reason == "not_en_route"
    assert non_en_route.refund_kobo == amount_kobo

    # 2. Helper cancels while en_route -> free 100% refund, ₦0 compensation
    helper_cancel = evaluate_en_route_cancellation(
        booking_status="en_route",
        actor_is_customer=False,
        agreed_amount_kobo=amount_kobo,
        en_route_at=en_route_at,
        en_route_eta_seconds=1200.0,
        now_utc=en_route_at + timedelta(minutes=10),
    )
    assert helper_cancel.fee_applies is False
    assert helper_cancel.policy_reason == "helper_cancelled"
    assert helper_cancel.helper_compensation_kobo == 0
    assert helper_cancel.refund_kobo == amount_kobo

    # 3. Within 3-minute grace window -> free 100% refund
    in_grace = evaluate_en_route_cancellation(
        booking_status="en_route",
        actor_is_customer=True,
        agreed_amount_kobo=amount_kobo,
        en_route_at=en_route_at,
        en_route_eta_seconds=1200.0,
        now_utc=en_route_at + timedelta(minutes=2, seconds=30),
    )
    assert in_grace.fee_applies is False
    assert in_grace.policy_reason == "within_grace_window"
    assert in_grace.refund_kobo == amount_kobo

    # 4. Active en-route window -> 70% refund / 20% helper / 10% platform
    active = evaluate_en_route_cancellation(
        booking_status="en_route",
        actor_is_customer=True,
        agreed_amount_kobo=amount_kobo,
        en_route_at=en_route_at,
        en_route_eta_seconds=1200.0,  # 20m ETA -> deadline 35m
        now_utc=en_route_at + timedelta(minutes=10),
    )
    assert active.fee_applies is True
    assert active.policy_reason == "en_route_cancellation_fee"
    assert active.refund_kobo == 1_050_000  # ₦10,500
    assert active.helper_compensation_kobo == 300_000  # ₦3,000
    assert active.platform_fee_kobo == 150_000  # ₦1,500
    assert active.cancellation_fee_kobo == 450_000  # ₦4,500

    # 5. ETA breached (20m ETA + 15m buffer = 35m; at 36m) -> free 100%, ₦0 helper
    breached = evaluate_en_route_cancellation(
        booking_status="en_route",
        actor_is_customer=True,
        agreed_amount_kobo=amount_kobo,
        en_route_at=en_route_at,
        en_route_eta_seconds=1200.0,
        now_utc=en_route_at + timedelta(minutes=36),
    )
    assert breached.fee_applies is False
    assert breached.policy_reason == "eta_breached"
    assert breached.helper_compensation_kobo == 0
    assert breached.refund_kobo == amount_kobo

    # 6. Fallback 40m ETA breach when no OSRM ETA was recorded
    fallback_breached = evaluate_en_route_cancellation(
        booking_status="en_route",
        actor_is_customer=True,
        agreed_amount_kobo=amount_kobo,
        en_route_at=en_route_at,
        en_route_eta_seconds=None,
        now_utc=en_route_at + timedelta(minutes=41),
    )
    assert fallback_breached.fee_applies is False
    assert fallback_breached.policy_reason == "eta_breached"


@pytest.mark.asyncio
async def test_preview_and_cancel_en_route_booking_70_20_10_split() -> None:
    customer = _make_user(role="customer")
    helper = _make_user(role="helper")
    cat = _make_category(name="Plumbing", slug="plumbing")
    en_route_at = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)
    now = en_route_at + timedelta(minutes=12)

    booking = _make_booking(
        customer,
        cat,
        status="en_route",
        helper_id=helper.id,
    )
    booking.agreed_price = 15_000.0
    booking.en_route_at = en_route_at
    booking.en_route_eta_seconds = 1200.0  # 20m

    # 1. Server-authoritative preview shows 70/20/10 breakdown
    db_preview = AsyncMock()
    db_preview.execute = AsyncMock(
        side_effect=[
            _scalar_result(customer),
            _scalar_result(booking),
            _scalar_result(1_500_000),
        ]
    )
    preview = await BookingService(
        db=db_preview,
        push_provider=MockPushProvider(),
    ).preview_cancellation(booking.id, customer.id, now_utc=now)
    assert preview.cancellable is True
    assert preview.fee_applies is True
    assert preview.policy_reason == "en_route_cancellation_fee"
    assert preview.refund_ngn == 10_500.0
    assert preview.helper_compensation_ngn == 3_000.0
    assert preview.platform_fee_ngn == 1_500.0
    assert preview.cancellation_fee_ngn == 4_500.0

    # 2. Executing cancel tears down tracking, settles 70/20/10, notifies both parties
    db_cancel = AsyncMock()
    db_cancel.execute = AsyncMock(
        side_effect=[
            _scalar_result(customer),
            _scalar_result(booking),
            _scalar_result(1_500_000),
        ]
    )
    payment_svc = AsyncMock()
    payment_svc.settle_en_route_cancellation = AsyncMock(return_value=(MagicMock(), MagicMock()))
    tracking_hook = AsyncMock()
    notif_svc = AsyncMock()

    res = await BookingService(
        db=db_cancel,
        push_provider=MockPushProvider(),
        payment_service=payment_svc,
        tracking_lifecycle=tracking_hook,
        notification_service=notif_svc,
    ).cancel_booking(booking.id, customer.id, reason="Change of plans", now_utc=now)

    assert res.status == "cancelled"
    assert res.cancelled_by == customer.id
    tracking_hook.on_booking_left_en_route.assert_awaited_once_with(
        booking.id,
        reason="cancelled",
    )
    payment_svc.settle_en_route_cancellation.assert_awaited_once_with(
        booking,
        refund_kobo=1_050_000,
        helper_compensation_kobo=300_000,
        platform_fee_kobo=150_000,
        now_utc=now,
    )
    payment_svc.refund_booking_payment_if_paid.assert_not_awaited()
    assert notif_svc.notify_user.await_count == 2
    helper_call = notif_svc.notify_user.await_args_list[0].kwargs
    assert helper_call["user_id"] == helper.id
    assert "3,000.00" in helper_call["body"]
    customer_call = notif_svc.notify_user.await_args_list[1].kwargs
    assert customer_call["user_id"] == customer.id
    assert "10,500.00" in customer_call["body"]


@pytest.mark.asyncio
async def test_cancel_en_route_free_on_eta_breach_or_helper_cancel() -> None:
    customer = _make_user(role="customer")
    helper = _make_user(role="helper")
    cat = _make_category(name="Electrical", slug="electrical")
    en_route_at = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)

    # 1. Customer cancels after ETA + 15m -> 100% refund, no compensation
    booking_late = _make_booking(
        customer,
        cat,
        status="en_route",
        helper_id=helper.id,
    )
    booking_late.agreed_price = 15_000.0
    booking_late.en_route_at = en_route_at
    booking_late.en_route_eta_seconds = 900.0  # 15m ETA -> free after 30m

    db_late = AsyncMock()
    db_late.execute = AsyncMock(
        side_effect=[
            _scalar_result(customer),
            _scalar_result(booking_late),
            _scalar_result(1_500_000),
        ]
    )
    pay_late = AsyncMock()
    await BookingService(
        db=db_late,
        push_provider=MockPushProvider(),
        payment_service=pay_late,
    ).cancel_booking(
        booking_late.id,
        customer.id,
        now_utc=en_route_at + timedelta(minutes=35),
    )
    pay_late.settle_en_route_cancellation.assert_not_awaited()
    pay_late.refund_booking_payment_if_paid.assert_awaited_once_with(booking_late.id)

    # 2. Helper cancels while en_route -> 100% refund to customer, no compensation
    booking_helper_cancel = _make_booking(
        customer,
        cat,
        status="en_route",
        helper_id=helper.id,
    )
    booking_helper_cancel.agreed_price = 15_000.0
    booking_helper_cancel.en_route_at = en_route_at
    booking_helper_cancel.en_route_eta_seconds = 1200.0

    db_helper = AsyncMock()
    db_helper.execute = AsyncMock(
        side_effect=[
            _scalar_result(helper),
            _scalar_result(booking_helper_cancel),
            _scalar_result(1_500_000),
        ]
    )
    pay_helper = AsyncMock()
    await BookingService(
        db=db_helper,
        push_provider=MockPushProvider(),
        payment_service=pay_helper,
    ).cancel_booking(
        booking_helper_cancel.id,
        helper.id,
        now_utc=en_route_at + timedelta(minutes=10),
    )
    pay_helper.settle_en_route_cancellation.assert_not_awaited()
    pay_helper.refund_booking_payment_if_paid.assert_awaited_once_with(booking_helper_cancel.id)
