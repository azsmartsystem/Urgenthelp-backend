"""Unit and router tests for AdminService, schemas, and admin bootstrap CLI."""

import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from app.core.exceptions import (
    CategoryAlreadyExistsError,
    CategoryNotFoundError,
    EmailNotVerifiedError,
    ForbiddenError,
    UserNotFoundError,
    VerificationAlreadyReviewedError,
    VerificationNotFoundError,
)
from app.core.security import TokenPayload, get_current_user
from app.core.storage import InMemoryStorageBackend
from app.main import app
from app.modules.admin.router import _get_service as _get_admin_service
from app.modules.admin.schemas import (
    CreateCategoryRequest,
    RejectVerificationRequest,
    UpdateCategoryRequest,
)
from app.modules.admin.service import AdminService
from app.modules.bookings.model import Booking, BookingOffer
from app.modules.categories.model import ServiceCategory
from app.modules.helpers.model import HelperProfile
from app.modules.notifications.email import MockEmailProvider
from app.modules.notifications.service import NotificationService
from app.modules.users.model import IdentityVerification, User
from fastapi.testclient import TestClient
from pydantic import ValidationError
from scripts.create_admin import create_admin_user
from sqlalchemy.exc import IntegrityError


def _scalar_result(value: object) -> MagicMock:
    res = MagicMock()
    res.scalar_one_or_none.return_value = value
    res.scalar_one.return_value = value
    return res


def _scalars_result(values: list[object]) -> MagicMock:
    scalars = MagicMock()
    scalars.all.return_value = values
    res = MagicMock()
    res.scalars.return_value = scalars
    return res


def _rows_result(rows: list[tuple[object, ...]]) -> MagicMock:
    res = MagicMock()
    res.all.return_value = rows
    return res


def _make_user(
    *,
    user_id: uuid.UUID | None = None,
    role: str = "helper",
    phone: str = "2348012345678",
    email: str | None = "helper@example.com",
    email_verified: bool = True,
    is_active: bool = True,
    is_id_verified: bool = False,
    full_name: str = "Tunde Bakare",
) -> User:
    now = datetime.now(UTC)
    return User(
        id=user_id or uuid.uuid4(),
        phone=phone,
        email=email,
        email_verified_at=now if email_verified else None,
        full_name=full_name,
        hashed_password="hash",
        role=role,
        is_active=is_active,
        is_id_verified=is_id_verified,
        is_phone_verified=True,
        phone_verified_at=now,
        trust_score=75.0,
        profile_photo_url="public/profile-photos/u1/avatar.jpg",
        created_at=now,
        updated_at=now,
    )


def _make_category(
    *,
    name: str = "Plumbing",
    slug: str = "plumbing",
    base_price_ngn: float = 8000.0,
    is_active: bool = True,
) -> ServiceCategory:
    return ServiceCategory(
        id=uuid.uuid4(),
        name=name,
        slug=slug,
        description="Pipe repairs",
        base_price_ngn=base_price_ngn,
        is_active=is_active,
    )


def _make_verification(
    user: User,
    *,
    status: str = "pending",
    document_type: str = "nin",
) -> IdentityVerification:
    now = datetime.now(UTC)
    return IdentityVerification(
        id=uuid.uuid4(),
        user_id=user.id,
        document_type=document_type,
        document_url=f"identity-docs/{user.id}/doc.pdf",
        status=status,
        rejection_reason=None,
        reviewed_by=None,
        reviewed_at=None,
        created_at=now,
        updated_at=now,
    )


def _build_admin_service(
    db: AsyncMock,
    *,
    email_provider: MockEmailProvider | None = None,
) -> tuple[AdminService, InMemoryStorageBackend, MockEmailProvider]:
    db.begin_nested = MagicMock(return_value=AsyncMock())
    storage = InMemoryStorageBackend()
    email_prov = email_provider or MockEmailProvider()
    notif_service = NotificationService(email_provider=email_prov, db=db)
    service = AdminService(
        db=db,
        storage_backend=storage,
        notification_service=notif_service,
        presigned_url_expire_seconds=900,
    )
    return service, storage, email_prov


# ─── Schema Validation Tests ──────────────────────────────────────────────────


def test_admin_schemas_validation_and_slug_generation() -> None:
    cat_req = CreateCategoryRequest(name="Generator Repair", base_price_ngn=12000)
    assert cat_req.slug == "generator-repair"
    assert cat_req.base_price_ngn == 12000.0

    with pytest.raises(ValidationError):
        CreateCategoryRequest(name="A", base_price_ngn=5000)

    with pytest.raises(ValidationError):
        CreateCategoryRequest(name="Solar", slug="BAD SLUG!", base_price_ngn=5000)

    with pytest.raises(ValidationError):
        UpdateCategoryRequest(name=None)

    with pytest.raises(ValidationError):
        RejectVerificationRequest(rejection_reason="   no  ")

    ok_reject = RejectVerificationRequest(rejection_reason="  Document photo is blurry  ")
    assert ok_reject.rejection_reason == "Document photo is blurry"


# ─── User Management Tests ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_users_and_get_user_detail() -> None:
    user = _make_user(role="helper")
    cat = _make_category()
    profile = HelperProfile(
        id=uuid.uuid4(),
        user_id=user.id,
        bio="Experienced plumber",
        nearest_landmark="Lekki Phase 1",
        service_radius_km=10.0,
        is_available=True,
        certifications=["COREN"],
        avg_rating=4.8,
        completed_jobs_count=12,
    )
    profile.categories = [cat]
    verif = _make_verification(user, status="approved")

    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[
            _scalar_result(1),
            _scalars_result([user]),
            _scalar_result(user),
            _scalar_result(profile),
            _scalar_result(verif),
            _scalar_result(2),
        ]
    )
    svc, _, _ = _build_admin_service(db)

    listed = await svc.list_users(role="helper", is_active=True, search="Tunde%_")
    assert listed.total == 1
    assert listed.items[0].id == user.id
    assert (
        listed.items[0].profile_photo_url
        == "https://storage.test/public/profile-photos/u1/avatar.jpg"
    )

    detail = await svc.get_user_detail(user.id)
    assert detail.active_bookings_count == 2
    assert detail.helper_profile is not None
    assert detail.helper_profile.categories[0].slug == "plumbing"
    assert detail.latest_verification is not None
    assert detail.latest_verification.id == verif.id


@pytest.mark.asyncio
async def test_get_user_detail_not_found() -> None:
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_scalar_result(None))
    svc, _, _ = _build_admin_service(db)
    with pytest.raises(UserNotFoundError):
        await svc.get_user_detail(uuid.uuid4())


@pytest.mark.asyncio
async def test_suspend_and_activate_user_drains_pending_offers() -> None:
    admin_id = uuid.uuid4()
    customer = _make_user(role="customer", full_name="Adaeze")
    helper = _make_user(role="helper", is_active=True)
    other_helper = _make_user(role="helper", phone="2348099999999")
    cat = _make_category()

    # Booking 1: matched only to suspended helper -> reverts to requested
    booking_only_target = Booking(
        id=uuid.uuid4(),
        customer_id=customer.id,
        category_id=cat.id,
        status="matched",
        urgency="standard",
        duration_hours=1.0,
        matching_mode="auto",
        address="Ikoyi, Lagos",
        latitude=6.45,
        longitude=3.43,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    offer_1 = BookingOffer(
        id=uuid.uuid4(),
        booking_id=booking_only_target.id,
        helper_id=helper.id,
        match_score=0.9,
        rank=1,
        status="pending",
    )
    booking_only_target.offers = [offer_1]

    # Booking 2: matched with another pending offer -> stays matched
    booking_with_other = Booking(
        id=uuid.uuid4(),
        customer_id=customer.id,
        category_id=cat.id,
        status="matched",
        urgency="standard",
        duration_hours=1.0,
        matching_mode="auto",
        address="VI, Lagos",
        latitude=6.43,
        longitude=3.42,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    offer_2a = BookingOffer(
        id=uuid.uuid4(),
        booking_id=booking_with_other.id,
        helper_id=helper.id,
        match_score=0.85,
        rank=1,
        status="pending",
    )
    offer_2b = BookingOffer(
        id=uuid.uuid4(),
        booking_id=booking_with_other.id,
        helper_id=other_helper.id,
        match_score=0.80,
        rank=2,
        status="pending",
    )
    booking_with_other.offers = [offer_2a, offer_2b]

    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[
            _scalar_result(helper),
            _scalars_result([offer_1, offer_2a]),
            _scalars_result([booking_only_target, booking_with_other]),
            _scalar_result(helper),
        ]
    )
    svc, _, _ = _build_admin_service(db)

    with pytest.raises(ForbiddenError):
        await svc.suspend_user(admin_id, admin_id)

    suspend_res = await svc.suspend_user(admin_id, helper.id)
    assert suspend_res.user.is_active is False
    assert suspend_res.expired_offers_count == 2
    assert suspend_res.reverted_bookings_count == 1
    assert offer_1.status == "expired"
    assert offer_2a.status == "expired"
    assert offer_2b.status == "pending"
    assert booking_only_target.status == "requested"
    assert booking_with_other.status == "matched"

    activate_res = await svc.activate_user(admin_id, helper.id)
    assert activate_res.user.is_active is True


# ─── Identity Verification Queue Tests ────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_and_review_verifications_with_verified_email_gate() -> None:
    admin_id = uuid.uuid4()
    verified_user = _make_user(email="kyc@example.com", email_verified=True)
    reject_user = _make_user(
        phone="2348077777777",
        email="kyc-reject@example.com",
        email_verified=True,
        is_id_verified=True,
    )
    unverified_user = _make_user(
        phone="2348088888888",
        email="unverified@example.com",
        email_verified=False,
    )
    verif_ok = _make_verification(verified_user, status="pending")
    verif_reject = _make_verification(reject_user, status="pending")
    verif_unverified = _make_verification(unverified_user, status="pending")
    verif_already = _make_verification(verified_user, status="approved")

    db = AsyncMock()
    users_by_id = {
        verified_user.id: verified_user,
        reject_user.id: reject_user,
        unverified_user.id: unverified_user,
    }
    db.get = AsyncMock(
        side_effect=lambda model, uid: users_by_id.get(uid) if model is User else None
    )
    db.execute = AsyncMock(
        side_effect=[
            # list_verifications
            _rows_result([("pending", 1), ("approved", 2)]),
            _rows_result([(verif_ok, verified_user)]),
            # approve_verification (success) + NotificationPreference lookup
            _scalar_result(verif_ok),
            _scalar_result(verified_user),
            _scalar_result(None),
            # reject_verification (success) + NotificationPreference lookup
            _scalar_result(verif_reject),
            _scalar_result(reject_user),
            _scalar_result(None),
            # approve_verification (unverified email -> EmailNotVerifiedError)
            _scalar_result(verif_unverified),
            _scalar_result(unverified_user),
            # approve_verification (already reviewed -> VerificationAlreadyReviewedError)
            _scalar_result(verif_already),
            # approve_verification (missing -> VerificationNotFoundError)
            _scalar_result(None),
        ]
    )
    svc, _, email_prov = _build_admin_service(db)

    listed = await svc.list_verifications(status="pending")
    assert listed.total == 1
    assert listed.counts_by_status == {"pending": 1, "approved": 2, "rejected": 0, "all": 3}
    assert listed.items[0].document_url.endswith("?expires_in=900")
    assert listed.items[0].user_email_verified is True

    approved = await svc.approve_verification(admin_id, verif_ok.id)
    assert approved.status == "approved"
    assert verified_user.is_id_verified is True
    assert len(email_prov.sent_emails) == 1
    assert "approved" in str(email_prov.sent_emails[0]["subject"]).lower()

    rejected = await svc.reject_verification(
        admin_id,
        verif_reject.id,
        rejection_reason="Document text is unreadable.",
    )
    assert rejected.status == "rejected"
    assert rejected.rejection_reason == "Document text is unreadable."
    assert reject_user.is_id_verified is False
    assert len(email_prov.sent_emails) == 2
    assert "Document text is unreadable." in str(email_prov.sent_emails[1]["body"])

    with pytest.raises(EmailNotVerifiedError):
        await svc.approve_verification(admin_id, verif_unverified.id)

    with pytest.raises(VerificationAlreadyReviewedError):
        await svc.approve_verification(admin_id, verif_already.id)

    with pytest.raises(VerificationNotFoundError):
        await svc.approve_verification(admin_id, uuid.uuid4())


# ─── Category Management Tests ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_category_crud_and_conflicts() -> None:
    admin_id = uuid.uuid4()
    existing_cat = _make_category(name="Solar Maintenance", slug="solar-maintenance")

    def _assign_pk(obj: ServiceCategory) -> None:
        obj.id = uuid.uuid4()

    db = AsyncMock()
    db.add = MagicMock(side_effect=_assign_pk)
    db.execute = AsyncMock(
        side_effect=[
            _scalars_result([existing_cat]),
            # create success: uniqueness check returns None
            _scalar_result(None),
            # create conflict: uniqueness check returns existing_cat
            _scalar_result(existing_cat),
            # update not found
            _scalar_result(None),
            # update success + reactivate
            _scalar_result(existing_cat),
            _scalar_result(None),
            # soft delete
            _scalar_result(existing_cat),
        ]
    )
    db.refresh = AsyncMock()
    svc, _, _ = _build_admin_service(db)

    all_cats = await svc.list_categories()
    assert len(all_cats) == 1

    created = await svc.create_category(
        admin_id,
        CreateCategoryRequest(name="Pool Cleaning", base_price_ngn=15000),
    )
    assert created.slug == "pool-cleaning"

    with pytest.raises(CategoryAlreadyExistsError):
        await svc.create_category(
            admin_id,
            CreateCategoryRequest(name="Solar Maintenance", base_price_ngn=15000),
        )

    with pytest.raises(CategoryNotFoundError):
        await svc.update_category(
            admin_id, uuid.uuid4(), UpdateCategoryRequest(base_price_ngn=9000)
        )

    existing_cat.is_active = False
    updated = await svc.update_category(
        admin_id,
        existing_cat.id,
        UpdateCategoryRequest(name="Solar Care", base_price_ngn=18000, is_active=True),
    )
    assert updated.name == "Solar Care"
    assert updated.is_active is True

    deleted = await svc.soft_delete_category(admin_id, existing_cat.id)
    assert deleted.is_active is False


@pytest.mark.asyncio
async def test_create_category_wraps_integrity_error() -> None:
    admin_id = uuid.uuid4()
    db = AsyncMock()
    db.add = MagicMock()
    db.execute = AsyncMock(return_value=_scalar_result(None))
    db.commit = AsyncMock(side_effect=IntegrityError("dup", {}, Exception("unique")))
    svc, _, _ = _build_admin_service(db)

    with pytest.raises(CategoryAlreadyExistsError):
        await svc.create_category(
            admin_id,
            CreateCategoryRequest(name="Pool Cleaning", base_price_ngn=15000),
        )
    db.rollback.assert_awaited_once()


# ─── Bookings Overview & Stats Tests ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_bookings_and_booking_stats() -> None:
    customer = _make_user(role="customer", full_name="Chidi")
    helper = _make_user(role="helper", full_name="Tunde")
    cat = _make_category()
    now = datetime.now(UTC)
    booking = Booking(
        id=uuid.uuid4(),
        customer_id=customer.id,
        helper_id=helper.id,
        category_id=cat.id,
        status="completed",
        urgency="urgent",
        duration_hours=2.0,
        matching_mode="auto",
        address="Yaba, Lagos",
        latitude=6.5,
        longitude=3.37,
        min_price=10000.0,
        recommended_price=12000.0,
        max_price=15000.0,
        created_at=now,
        updated_at=now,
    )
    booking.category = cat
    booking.customer = customer
    booking.helper = helper
    booking.offers = []

    weekly_res = MagicMock()
    weekly_res.one.return_value = (12, 8)

    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[
            _scalar_result(1),
            _scalars_result([booking]),
            _rows_result([("completed", 5), ("requested", 2)]),
            weekly_res,
        ]
    )
    svc, _, _ = _build_admin_service(db)

    listed = await svc.list_bookings(status="completed")
    assert listed.total == 1
    assert listed.items[0].customer_name == "Chidi"
    assert listed.items[0].helper_name == "Tunde"

    stats = await svc.get_booking_stats()
    assert stats.total_bookings == 7
    assert stats.counts_by_status["completed"] == 5
    assert stats.counts_by_status["requested"] == 2
    assert stats.counts_by_status["disputed"] == 0
    assert stats.weekly_comparison.current_7d_count == 12
    assert stats.weekly_comparison.previous_7d_count == 8
    assert stats.weekly_comparison.delta == 4
    assert stats.weekly_comparison.percent_change == 50.0


# ─── Router RBAC & Date Validation Tests ──────────────────────────────────────


def test_admin_router_rbac_and_booking_date_validation() -> None:
    admin_id = uuid.uuid4()
    now = datetime.now(UTC)
    mock_svc = AsyncMock(spec=AdminService)
    mock_svc.get_booking_stats = AsyncMock(
        return_value=MagicMock(
            total_bookings=0,
            counts_by_status={
                "requested": 0,
                "matched": 0,
                "accepted": 0,
                "en_route": 0,
                "in_progress": 0,
                "completed": 0,
                "cancelled": 0,
                "disputed": 0,
            },
            weekly_comparison={
                "current_7d_count": 0,
                "previous_7d_count": 0,
                "delta": 0,
                "percent_change": None,
            },
            as_of=now,
        )
    )

    client = TestClient(app)

    # 1. Unauthenticated -> 401
    assert client.get("/api/v1/admin/users").status_code == 401

    # 2. Non-admin -> 403
    app.dependency_overrides[get_current_user] = lambda: TokenPayload(
        sub=str(admin_id),
        role="customer",
        iat=now,
        exp=now + timedelta(hours=1),
        type="access",
    )
    try:
        assert client.get("/api/v1/admin/users").status_code == 403

        # 3. Admin with inverted date range -> 422
        app.dependency_overrides[get_current_user] = lambda: TokenPayload(
            sub=str(admin_id),
            role="admin",
            iat=now,
            exp=now + timedelta(hours=1),
            type="access",
        )
        app.dependency_overrides[_get_admin_service] = lambda: mock_svc
        bad_dates = client.get(
            "/api/v1/admin/bookings",
            params={
                "date_from": (now + timedelta(days=2)).isoformat(),
                "date_to": now.isoformat(),
            },
        )
        assert bad_dates.status_code == 422
        assert client.get("/api/v1/admin/bookings/stats").status_code == 200
    finally:
        app.dependency_overrides.clear()


# ─── Admin Bootstrap CLI Helper Test ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_create_admin_user_is_idempotent() -> None:
    existing = _make_user(role="admin", phone="2348012345678")
    db = AsyncMock()
    db.add = MagicMock()
    db.execute = AsyncMock(
        side_effect=[
            # First call: no existing phone, no existing email -> creates admin
            _scalar_result(None),
            _scalar_result(None),
            # Second call: existing phone -> skips creation
            _scalar_result(existing),
        ]
    )
    user_created, created_flag = await create_admin_user(
        session=db,
        phone="08012345678",
        full_name="Ops Admin",
        password="StrongAdminPassword123!",
        email="ops@urgenthelp.com",
    )
    assert created_flag is True
    assert user_created.role == "admin"
    assert user_created.is_phone_verified is True
    assert user_created.email_verified_at is not None

    user_skipped, skipped_flag = await create_admin_user(
        session=db,
        phone="+2348012345678",
        full_name="Ops Admin",
        password="StrongAdminPassword123!",
    )
    assert skipped_flag is False
    assert user_skipped.id == existing.id


# ─── Week 9: Admin Dispute Queue & Resolution Tests ──────────────────────────


@pytest.mark.asyncio
async def test_admin_list_and_resolve_disputes_release_and_refund() -> None:
    from app.core.exceptions import DisputeAlreadyResolvedError
    from app.modules.admin.schemas import ResolveDisputeRequest
    from app.modules.bookings.model import BookingDispute

    admin_id = uuid.uuid4()
    customer = _make_user(role="customer", full_name="Ada Customer")
    helper = _make_user(role="helper", full_name="Tunde Helper")
    cat = _make_category()
    now = datetime.now(UTC)

    booking = Booking(
        id=uuid.uuid4(),
        customer_id=customer.id,
        helper_id=helper.id,
        category_id=cat.id,
        status="disputed",
        urgency="urgent",
        duration_hours=2.0,
        matching_mode="auto",
        address="Yaba, Lagos",
        latitude=6.5,
        longitude=3.37,
        agreed_price=12000.0,
        auto_confirmed=False,
        created_at=now,
        updated_at=now,
    )
    booking.category = cat
    booking.customer = customer
    booking.helper = helper
    booking.offers = []

    dispute = BookingDispute(
        id=uuid.uuid4(),
        booking_id=booking.id,
        opened_by=customer.id,
        reason="Poor quality of work",
        details="Pipe still leaking after repair.",
        evidence_photo_keys=[],
        status="open",
        created_at=now,
        updated_at=now,
    )
    dispute.booking = booking
    dispute.opener = customer

    # 1. List open disputes + resolve refund_customer
    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[
            _rows_result([("open", 1), ("resolved_completed", 3)]),
            _scalars_result([dispute]),
            _scalar_result(dispute),
            _scalar_result(booking),
        ]
    )
    payment_svc = AsyncMock()
    svc, _, _ = _build_admin_service(db)
    svc._payment_service = payment_svc
    notif_mock = AsyncMock()
    svc._notifications = notif_mock

    listed = await svc.list_disputes(status="open")
    assert listed.total == 1
    assert listed.counts_by_status == {
        "open": 1,
        "resolved_completed": 3,
        "resolved_cancelled": 0,
        "all": 4,
    }
    assert listed.items[0].reason == "Poor quality of work"

    resolved = await svc.resolve_dispute(
        admin_id=admin_id,
        dispute_id=dispute.id,
        payload=ResolveDisputeRequest(
            outcome="refund_customer",
            resolution_notes="Confirmed unfinished work via photo evidence.",
        ),
    )
    assert resolved.status == "resolved_cancelled"
    assert booking.status == "cancelled"
    payment_svc.refund_booking_payment_if_paid.assert_awaited_once_with(booking.id)
    assert notif_mock.notify_user.await_count == 2

    # 2. Already resolved dispute -> DisputeAlreadyResolvedError
    db_again = AsyncMock()
    db_again.execute = AsyncMock(return_value=_scalar_result(dispute))
    svc_again, _, _ = _build_admin_service(db_again)
    with pytest.raises(DisputeAlreadyResolvedError):
        await svc_again.resolve_dispute(
            admin_id=admin_id,
            dispute_id=dispute.id,
            payload=ResolveDisputeRequest(
                outcome="release_to_helper",
                resolution_notes="Trying to resolve a second time.",
            ),
        )

    # 3. Resolve release_to_helper -> completed + payout + increments completed_jobs_count
    booking2 = Booking(
        id=uuid.uuid4(),
        customer_id=customer.id,
        helper_id=helper.id,
        category_id=cat.id,
        status="disputed",
        urgency="standard",
        duration_hours=1.0,
        matching_mode="auto",
        address="Ikoyi, Lagos",
        latitude=6.45,
        longitude=3.43,
        agreed_price=10000.0,
        auto_confirmed=False,
        created_at=now,
        updated_at=now,
    )
    booking2.category = cat
    booking2.customer = customer
    booking2.helper = helper
    booking2.offers = []
    dispute2 = BookingDispute(
        id=uuid.uuid4(),
        booking_id=booking2.id,
        opened_by=customer.id,
        reason="Other",
        details="Claimed delay.",
        evidence_photo_keys=[],
        status="open",
        created_at=now,
        updated_at=now,
    )
    dispute2.booking = booking2
    dispute2.opener = customer
    profile = HelperProfile(
        id=uuid.uuid4(),
        user_id=helper.id,
        completed_jobs_count=2,
    )

    db_rel = AsyncMock()
    db_rel.execute = AsyncMock(
        side_effect=[
            _scalar_result(dispute2),
            _scalar_result(booking2),
            _scalar_result(profile),
            _scalar_result(uuid.uuid4()),  # paid payment id
        ]
    )
    payment_svc_2 = AsyncMock()
    svc_rel, _, _ = _build_admin_service(db_rel)
    svc_rel._payment_service = payment_svc_2
    svc_rel._notifications = AsyncMock()

    rel_res = await svc_rel.resolve_dispute(
        admin_id=admin_id,
        dispute_id=dispute2.id,
        payload=ResolveDisputeRequest(
            outcome="release_to_helper",
            resolution_notes="Work verified complete on time.",
        ),
    )
    assert rel_res.status == "resolved_completed"
    assert booking2.status == "completed"
    assert profile.completed_jobs_count == 3
    payment_svc_2.trigger_booking_payout.assert_awaited_once_with(booking2)


@pytest.mark.asyncio
async def test_admin_list_and_retry_failed_payouts() -> None:
    from app.modules.payments.model import Payout
    from app.modules.payments.schemas import PayoutResponse

    now = datetime.now(UTC)
    admin_id = uuid.uuid4()
    customer = _make_user(role="customer", full_name="Ada Customer")
    helper = _make_user(role="helper", full_name="Chidi Plumber", phone="2348033334444")
    cat = _make_category()
    booking = Booking(
        id=uuid.uuid4(),
        customer_id=customer.id,
        helper_id=helper.id,
        category_id=cat.id,
        status="completed",
        urgency="standard",
        duration_hours=2.0,
        matching_mode="auto",
        address="Yaba, Lagos",
        latitude=6.51,
        longitude=3.38,
        agreed_price=20_000.0,
        auto_confirmed=False,
        created_at=now,
        updated_at=now,
    )
    failed_payout = Payout(
        id=uuid.uuid4(),
        payment_id=uuid.uuid4(),
        booking_id=booking.id,
        helper_id=helper.id,
        recipient_code="RCP_chidi",
        amount_kobo=1_800_000,
        transfer_reference="UHP-fail-001",
        transfer_code=None,
        status="failed",
        failure_reason="[EXTERNAL_SERVICE_ERROR] starter business",
        settled_at=None,
        created_at=now,
        updated_at=now,
    )
    retried_payout = Payout(
        id=failed_payout.id,
        payment_id=failed_payout.payment_id,
        booking_id=booking.id,
        helper_id=helper.id,
        recipient_code="RCP_chidi",
        amount_kobo=1_800_000,
        transfer_reference="UHP-retry-002",
        transfer_code="TRF_mock_abc123",
        status="success",
        failure_reason=None,
        settled_at=now,
        created_at=now,
        updated_at=now,
    )

    row_first_res = MagicMock()
    row_first_res.first.return_value = (retried_payout, helper, booking)

    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[
            _rows_result([("failed", 1), ("processing", 2), ("success", 7)]),
            _rows_result([(failed_payout, helper, booking)]),
            row_first_res,
            row_first_res,
        ]
    )
    payment_svc = AsyncMock()
    payout_resp = PayoutResponse(
        id=retried_payout.id,
        payment_id=retried_payout.payment_id,
        booking_id=retried_payout.booking_id,
        helper_id=retried_payout.helper_id,
        amount_kobo=retried_payout.amount_kobo,
        amount_ngn=18_000.0,
        transfer_reference=retried_payout.transfer_reference,
        transfer_code=retried_payout.transfer_code,
        status="success",
        failure_reason=None,
        settled_at=now,
        created_at=now,
        updated_at=now,
    )
    payment_svc.retry_failed_payout = AsyncMock(return_value=payout_resp)
    payment_svc.sync_payout_status = AsyncMock(return_value=payout_resp)

    svc, _, _ = _build_admin_service(db)
    svc._payment_service = payment_svc

    listed = await svc.list_payouts(status="failed")
    assert listed.total == 1
    assert listed.counts_by_status == {
        "failed": 1,
        "processing": 2,
        "pending": 0,
        "success": 7,
        "all": 10,
    }
    assert listed.items[0].helper_name == "Chidi Plumber"
    assert listed.items[0].helper_phone == "2348033334444"
    assert listed.items[0].booking_status == "completed"
    assert "starter business" in (listed.items[0].failure_reason or "")

    retried = await svc.retry_payout(admin_id=admin_id, payout_id=failed_payout.id)
    assert retried.status == "success"
    assert retried.transfer_reference == "UHP-retry-002"
    assert retried.helper_name == "Chidi Plumber"
    assert retried.failure_reason is None
    payment_svc.retry_failed_payout.assert_awaited_once_with(failed_payout.id)

    synced = await svc.sync_payout(admin_id=admin_id, payout_id=failed_payout.id)
    assert synced.status == "success"
    assert synced.helper_name == "Chidi Plumber"
    payment_svc.sync_payout_status.assert_awaited_once_with(failed_payout.id)
