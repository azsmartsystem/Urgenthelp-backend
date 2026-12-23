"""Unit tests for the idempotent DB-driven BookingSweepService."""

import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.modules.bookings.model import Booking, BookingOffer
from app.modules.categories.model import ServiceCategory
from app.modules.helpers.model import HelperProfile
from app.tasks.sweep import BookingSweepService


def _scalar_result(value: object) -> MagicMock:
    res = MagicMock()
    res.scalar_one_or_none.return_value = value
    return res


def _scalars_all(values: list[object]) -> MagicMock:
    res = MagicMock()
    res.scalars.return_value.all.return_value = values
    return res


def _rows_all(rows: list[tuple[object, ...]]) -> MagicMock:
    res = MagicMock()
    res.all.return_value = rows
    return res


def _make_booking(
    *,
    status: str,
    helper_id: uuid.UUID | None = None,
    accepted_at: datetime | None = None,
    scheduled_at: datetime | None = None,
    started_at: datetime | None = None,
    helper_completed_at: datetime | None = None,
    duration_hours: float = 2.0,
) -> Booking:
    now = datetime.now(UTC)
    cat = ServiceCategory(
        id=uuid.uuid4(),
        name="Plumbing",
        slug="plumbing",
        base_price_ngn=8000.0,
        is_active=True,
    )
    booking = Booking(
        id=uuid.uuid4(),
        customer_id=uuid.uuid4(),
        helper_id=helper_id or uuid.uuid4(),
        category_id=cat.id,
        status=status,
        urgency="standard",
        duration_hours=duration_hours,
        scheduled_at=scheduled_at,
        matching_mode="auto",
        address="14 Admiralty Way, Lekki",
        latitude=6.4474,
        longitude=3.4723,
        agreed_price=10000.0,
        accepted_at=accepted_at,
        started_at=started_at,
        helper_completed_at=helper_completed_at,
        auto_confirmed=False,
        created_at=now - timedelta(hours=20),
        updated_at=now - timedelta(hours=20),
    )
    booking.category = cat
    booking.offers = []
    return booking


@pytest.mark.asyncio
async def test_sweep_auto_settles_awaiting_confirmation_past_12_hours() -> None:
    now = datetime(2026, 12, 22, 14, 0, tzinfo=UTC)
    booking = _make_booking(
        status="awaiting_confirmation",
        helper_completed_at=now - timedelta(hours=13),
    )
    profile = HelperProfile(
        id=uuid.uuid4(),
        user_id=booking.helper_id,
        completed_jobs_count=3,
    )
    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[
            _scalars_all([booking]),
            _scalar_result(uuid.uuid4()),  # paid payment id
            _scalar_result(profile),
        ]
    )
    payment_service = AsyncMock()
    notification_service = AsyncMock()

    sweep = BookingSweepService(
        db=db,
        payment_service=payment_service,
        notification_service=notification_service,
        auto_settle_hours=12,
    )
    settled = await sweep.auto_settle_awaiting_confirmation(now)

    assert settled == 1
    assert booking.status == "completed"
    assert booking.auto_confirmed is True
    assert booking.completed_at == now
    assert profile.completed_jobs_count == 4
    payment_service.trigger_booking_payout.assert_awaited_once_with(booking)
    assert notification_service.notify_user.await_count == 2


@pytest.mark.asyncio
async def test_sweep_expires_unpaid_accepted_bookings_past_30_minutes() -> None:
    now = datetime(2026, 12, 22, 14, 0, tzinfo=UTC)
    booking = _make_booking(
        status="accepted",
        accepted_at=now - timedelta(minutes=35),
    )
    offer = BookingOffer(
        id=uuid.uuid4(),
        booking_id=booking.id,
        helper_id=uuid.uuid4(),
        match_score=0.8,
        rank=2,
        status="pending",
    )
    booking.offers = [offer]

    db = AsyncMock()
    db.execute = AsyncMock(return_value=_scalars_all([booking]))
    notification_service = AsyncMock()

    sweep = BookingSweepService(
        db=db,
        notification_service=notification_service,
        unpaid_expiry_minutes=30,
    )
    expired = await sweep.expire_unpaid_accepted_bookings(now)

    assert expired == 1
    assert booking.status == "cancelled"
    assert "30 minutes" in (booking.cancellation_reason or "")
    assert offer.status == "expired"
    assert notification_service.notify_user.await_count == 2


@pytest.mark.asyncio
async def test_sweep_nudges_stale_accepted_and_in_progress_bookings_once() -> None:
    now = datetime(2026, 12, 22, 14, 0, tzinfo=UTC)
    stale_accepted = _make_booking(
        status="accepted",
        accepted_at=now - timedelta(minutes=25),
    )
    fresh_accepted = _make_booking(
        status="accepted",
        accepted_at=now - timedelta(minutes=5),
    )
    stale_in_progress = _make_booking(
        status="in_progress",
        started_at=now - timedelta(hours=5),
        duration_hours=2.0,
    )
    fresh_in_progress = _make_booking(
        status="in_progress",
        started_at=now - timedelta(hours=1),
        duration_hours=2.0,
    )

    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[
            # auto_settle -> none
            _scalars_all([]),
            # unpaid_expiry -> none
            _scalars_all([]),
            # stale accepted rows (booking, paid_at)
            _rows_all(
                [
                    (stale_accepted, now - timedelta(minutes=22)),
                    (fresh_accepted, now - timedelta(minutes=4)),
                ]
            ),
            # stale in_progress rows
            _scalars_all([stale_in_progress, fresh_in_progress]),
        ]
    )
    notification_service = AsyncMock()

    sweep = BookingSweepService(
        db=db,
        notification_service=notification_service,
        stale_accepted_nudge_minutes=20,
        stale_in_progress_extra_hours=2.0,
    )
    summary = await sweep.run_all(now_utc=now)

    assert summary.auto_settled == 0
    assert summary.unpaid_expired == 0
    assert summary.stale_accepted_nudged == 1
    assert summary.stale_in_progress_nudged == 1
    assert stale_accepted.stale_accepted_nudge_sent_at == now
    assert fresh_accepted.stale_accepted_nudge_sent_at is None
    assert stale_in_progress.stale_in_progress_nudge_sent_at == now
    assert fresh_in_progress.stale_in_progress_nudge_sent_at is None
    assert notification_service.notify_user.await_count == 2


@pytest.mark.asyncio
async def test_sweep_releases_due_en_route_compensations() -> None:
    now = datetime(2026, 12, 23, 15, 0, tzinfo=UTC)
    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[
            _scalars_all([]),  # auto_settle
            _scalars_all([]),  # unpaid_expiry
            _rows_all([]),  # stale_accepted
            _scalars_all([]),  # stale_in_progress
        ]
    )
    payment_service = AsyncMock()
    payment_service.release_due_compensation_payouts = AsyncMock(return_value=2)

    sweep = BookingSweepService(db=db, payment_service=payment_service)
    summary = await sweep.run_all(now_utc=now)

    assert summary.compensations_released == 2
    payment_service.release_due_compensation_payouts.assert_awaited_once_with(now_utc=now)
