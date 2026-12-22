"""Real PostgreSQL + Redis integration tests for Week 4 Admin Dashboard APIs."""

import hashlib
import hmac
import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import redis.asyncio as aioredis
from app.core.config import get_settings
from app.core.security import create_access_token, hash_password
from app.core.storage import InMemoryStorageBackend
from app.modules.bookings.model import Booking
from app.modules.users.model import User
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


async def _create_admin_headers(db: AsyncSession) -> tuple[uuid.UUID, dict[str, str]]:
    from app.core.config import get_settings

    admin = User(
        phone="2348090000001",
        email="admin.ops@example.com",
        email_verified_at=datetime.now(UTC),
        full_name="Platform Admin",
        hashed_password=hash_password("AdminPassword123!"),
        role="admin",
        is_active=True,
        is_id_verified=True,
        is_phone_verified=True,
        phone_verified_at=datetime.now(UTC),
    )
    db.add(admin)
    await db.commit()
    await db.refresh(admin)

    token = create_access_token(admin.id, admin.role, get_settings())
    return admin.id, {"Authorization": f"Bearer {token}"}


async def _register_and_verify_user(
    client: AsyncClient,
    redis: aioredis.Redis,
    *,
    phone: str,
    email: str | None,
    full_name: str,
    role: str,
    verify_email_flag: bool = True,
) -> tuple[str, dict[str, str]]:
    payload: dict[str, str] = {
        "phone": phone,
        "full_name": full_name,
        "role": role,
        "password": "StrongPassword123!",
    }
    if email is not None:
        payload["email"] = email

    reg = await client.post("/api/v1/auth/register", json=payload)
    assert reg.status_code == 201
    data = reg.json()
    user_id = data["id"]
    canonical_phone = data["phone"]

    sms_otp = await redis.get(f"otp:{canonical_phone}")
    assert sms_otp is not None
    otp_res = await client.post(
        "/api/v1/auth/otp/verify",
        json={"phone": phone, "otp": str(sms_otp)},
    )
    assert otp_res.status_code == 200
    access_token = otp_res.json()["access_token"]

    if email is not None and verify_email_flag:
        email_otp = await redis.get(f"email_otp:{user_id}")
        assert email_otp is not None
        verify_res = await client.post(
            "/api/v1/auth/email/verify",
            json={"email": email, "otp": str(email_otp)},
        )
        assert verify_res.status_code == 200
        access_token = verify_res.json()["access_token"]

    return user_id, {"Authorization": f"Bearer {access_token}"}


@pytest.mark.asyncio
async def test_admin_rbac_and_user_suspension_drain_lifecycle(
    integration_client: tuple[AsyncClient, AsyncSession, aioredis.Redis, InMemoryStorageBackend],
) -> None:
    """Verify RBAC, user filters/detail, suspend offer-drain, and activate."""
    client, db, redis, _ = integration_client
    admin_id, admin_headers = await _create_admin_headers(db)

    customer_id, customer_headers = await _register_and_verify_user(
        client,
        redis,
        phone="08055550001",
        email="cust.admin@example.com",
        full_name="Adaeze Customer",
        role="customer",
    )
    helper_id, helper_headers = await _register_and_verify_user(
        client,
        redis,
        phone="08055550002",
        email="helper.admin@example.com",
        full_name="Tunde Plumber",
        role="helper",
    )

    # RBAC check: unauthenticated -> 401, customer -> 403
    assert (await client.get("/api/v1/admin/users")).status_code == 401
    assert (await client.get("/api/v1/admin/users", headers=customer_headers)).status_code == 403

    # Self-suspend -> 403
    self_suspend = await client.post(
        f"/api/v1/admin/users/{admin_id}/suspend",
        headers=admin_headers,
    )
    assert self_suspend.status_code == 403

    # Setup helper profile + location + Plumbing skill
    cats_res = await client.get("/api/v1/categories")
    plumbing_id = next(c["id"] for c in cats_res.json() if c["slug"] == "plumbing")

    await client.put(
        "/api/v1/users/me",
        headers=helper_headers,
        json={"address": "Lekki Phase 1", "latitude": 6.4474, "longitude": 3.4723},
    )
    await client.put(
        "/api/v1/helpers/me",
        headers=helper_headers,
        json={
            "category_ids": [plumbing_id],
            "service_radius_km": 15.0,
            "is_available": True,
        },
    )
    assert (
        await client.put(
            "/api/v1/helpers/me/bank-account",
            headers=helper_headers,
            json={
                "bank_code": "058",
                "bank_name": "Guaranty Trust Bank",
                "account_number": "0123456789",
            },
        )
    ).status_code == 200

    # Booking 1: helper accepts -> stays accepted (in-flight drain test)
    b1_res = await client.post(
        "/api/v1/bookings",
        headers=customer_headers,
        json={
            "category_id": plumbing_id,
            "address": "Lekki Phase 1, Plot 4",
            "latitude": 6.4480,
            "longitude": 3.4730,
            "matching_mode": "auto",
            "scheduled_at": (datetime.now(UTC) + timedelta(hours=3)).isoformat(),
        },
    )
    assert b1_res.status_code == 201
    b1_id = b1_res.json()["id"]
    assert (
        await client.post(f"/api/v1/bookings/{b1_id}/match", headers=customer_headers)
    ).status_code == 200
    assert (
        await client.post(f"/api/v1/bookings/{b1_id}/accept", headers=helper_headers)
    ).status_code == 200

    # Booking 2: matched with a pending offer to the same helper (scheduled later)
    b2_res = await client.post(
        "/api/v1/bookings",
        headers=customer_headers,
        json={
            "category_id": plumbing_id,
            "address": "Lekki Phase 1, Plot 9",
            "latitude": 6.4490,
            "longitude": 3.4740,
            "matching_mode": "auto",
            "scheduled_at": (datetime.now(UTC) + timedelta(hours=8)).isoformat(),
        },
    )
    assert b2_res.status_code == 201
    b2_id = b2_res.json()["id"]
    match2 = await client.post(f"/api/v1/bookings/{b2_id}/match", headers=customer_headers)
    assert match2.status_code == 200
    assert match2.json()["status"] == "matched"

    # Admin lists users and inspects helper detail
    users_res = await client.get(
        "/api/v1/admin/users",
        headers=admin_headers,
        params={"role": "helper", "search": "Tunde"},
    )
    assert users_res.status_code == 200
    assert users_res.json()["total"] == 1
    detail_res = await client.get(
        f"/api/v1/admin/users/{helper_id}",
        headers=admin_headers,
    )
    assert detail_res.status_code == 200
    assert detail_res.json()["active_bookings_count"] == 1
    assert detail_res.json()["helper_profile"] is not None

    # Admin suspends helper -> expires pending offer on b2 and reverts b2 to requested
    suspend_res = await client.post(
        f"/api/v1/admin/users/{helper_id}/suspend",
        headers=admin_headers,
    )
    assert suspend_res.status_code == 200
    assert suspend_res.json()["user"]["is_active"] is False
    assert suspend_res.json()["expired_offers_count"] == 1
    assert suspend_res.json()["reverted_bookings_count"] == 1

    b2_after = await client.get(f"/api/v1/bookings/{b2_id}", headers=customer_headers)
    assert b2_after.json()["status"] == "requested"

    # Customer pays for b1 into escrow before helper heads over
    init_pay = await client.post(
        "/api/v1/payments/initiate",
        headers=customer_headers,
        json={"booking_id": b1_id},
    )
    assert init_pay.status_code == 200
    pay_data = init_pay.json()
    hook_body = json.dumps(
        {
            "event": "charge.success",
            "data": {
                "id": 1001,
                "reference": pay_data["reference"],
                "amount": pay_data["total_charged_kobo"],
            },
        }
    ).encode("utf-8")
    hook_sig = hmac.new(
        get_settings().PAYSTACK_SECRET_KEY.encode("utf-8"),
        hook_body,
        hashlib.sha512,
    ).hexdigest()
    assert (
        await client.post(
            "/api/v1/payments/webhook",
            content=hook_body,
            headers={"x-paystack-signature": hook_sig, "Content-Type": "application/json"},
        )
    ).status_code == 200

    # Suspended helper can drain accepted b1 through en-route -> start -> mark-done -> confirm
    assert (
        await client.post(f"/api/v1/bookings/{b1_id}/en-route", headers=helper_headers)
    ).status_code == 200
    assert (
        await client.post(f"/api/v1/bookings/{b1_id}/start", headers=helper_headers)
    ).status_code == 200

    mark_done_res = await client.post(f"/api/v1/bookings/{b1_id}/mark-done", headers=helper_headers)
    assert mark_done_res.status_code == 200
    assert mark_done_res.json()["status"] == "awaiting_confirmation"

    confirm_res = await client.post(f"/api/v1/bookings/{b1_id}/confirm", headers=customer_headers)
    assert confirm_res.status_code == 200
    assert confirm_res.json()["status"] == "completed"

    # Reactivate helper -> eligible for matching again
    activate_res = await client.post(
        f"/api/v1/admin/users/{helper_id}/activate",
        headers=admin_headers,
    )
    assert activate_res.status_code == 200
    assert activate_res.json()["user"]["is_active"] is True
    rematch = await client.post(f"/api/v1/bookings/{b2_id}/match", headers=customer_headers)
    assert rematch.status_code == 200
    assert rematch.json()["status"] == "matched"
    assert customer_id != helper_id


@pytest.mark.asyncio
async def test_admin_kyc_queue_email_gate_and_presigned_urls(
    integration_client: tuple[AsyncClient, AsyncSession, aioredis.Redis, InMemoryStorageBackend],
) -> None:
    """Exercise KYC upload -> presigned list -> verified-email gate -> approve/reject + 409."""
    client, db, redis, _ = integration_client
    _, admin_headers = await _create_admin_headers(db)

    # Register helper WITHOUT verifying email yet
    helper_id, helper_headers = await _register_and_verify_user(
        client,
        redis,
        phone="08055550003",
        email="kyc.helper@example.com",
        full_name="Kemi KYC",
        role="helper",
        verify_email_flag=False,
    )

    # Upload ID document
    upload_res = await client.post(
        "/api/v1/users/verify-identity",
        headers=helper_headers,
        data={"document_type": "nin"},
        files={"file": ("nin.pdf", b"%PDF-1.4\n%mock-pdf-content", "application/pdf")},
    )
    assert upload_res.status_code == 201
    verif_id = upload_res.json()["id"]

    # Admin lists pending verifications -> gets presigned URL and unverified email flag
    queue_res = await client.get("/api/v1/admin/verifications", headers=admin_headers)
    assert queue_res.status_code == 200
    assert queue_res.json()["total"] == 1
    item = queue_res.json()["items"][0]
    assert item["id"] == verif_id
    assert "?expires_in=" in item["document_url"]
    assert item["user_email_verified"] is False

    # Approve blocked because email is not verified (403 AUTH_EMAIL_NOT_VERIFIED)
    blocked_approve = await client.post(
        f"/api/v1/admin/verifications/{verif_id}/approve",
        headers=admin_headers,
    )
    assert blocked_approve.status_code == 403
    assert blocked_approve.json()["code"] == "AUTH_EMAIL_NOT_VERIFIED"

    # Verify email now -> approve succeeds
    email_otp = await redis.get(f"email_otp:{helper_id}")
    assert email_otp is not None
    verify_email_res = await client.post(
        "/api/v1/auth/email/verify",
        json={"email": "kyc.helper@example.com", "otp": str(email_otp)},
    )
    assert verify_email_res.status_code == 200

    approved = await client.post(
        f"/api/v1/admin/verifications/{verif_id}/approve",
        headers=admin_headers,
    )
    assert approved.status_code == 200
    assert approved.json()["status"] == "approved"

    user_row = (await db.execute(select(User).where(User.id == uuid.UUID(helper_id)))).scalar_one()
    assert user_row.is_id_verified is True

    # Double-approve -> 409 VERIFICATION_ALREADY_REVIEWED
    double_approve = await client.post(
        f"/api/v1/admin/verifications/{verif_id}/approve",
        headers=admin_headers,
    )
    assert double_approve.status_code == 409
    assert double_approve.json()["code"] == "VERIFICATION_ALREADY_REVIEWED"

    # Re-upload and test rejection requiring reason
    upload2 = await client.post(
        "/api/v1/users/verify-identity",
        headers=helper_headers,
        data={"document_type": "voters_card"},
        files={"file": ("card.png", b"\x89PNG\r\n\x1a\n" + b"0" * 32, "image/png")},
    )
    assert upload2.status_code == 201
    verif2_id = upload2.json()["id"]

    bad_reject = await client.post(
        f"/api/v1/admin/verifications/{verif2_id}/reject",
        headers=admin_headers,
        json={"rejection_reason": "no"},
    )
    assert bad_reject.status_code == 422

    ok_reject = await client.post(
        f"/api/v1/admin/verifications/{verif2_id}/reject",
        headers=admin_headers,
        json={"rejection_reason": "Voter card image is cropped at the bottom."},
    )
    assert ok_reject.status_code == 200
    assert ok_reject.json()["status"] == "rejected"
    await db.refresh(user_row)
    assert user_row.is_id_verified is False


@pytest.mark.asyncio
async def test_admin_categories_crud_and_bookings_stats(
    integration_client: tuple[AsyncClient, AsyncSession, aioredis.Redis, InMemoryStorageBackend],
) -> None:
    """Exercise admin category CRUD (soft delete/reactivate) and booking stats."""
    client, db, redis, _ = integration_client
    _, admin_headers = await _create_admin_headers(db)
    customer_id, _ = await _register_and_verify_user(
        client,
        redis,
        phone="08055550004",
        email="stats.customer@example.com",
        full_name="Seyi Customer",
        role="customer",
    )

    # 1. Category create, duplicate 409, update, soft delete, reactivate
    created = await client.post(
        "/api/v1/admin/categories",
        headers=admin_headers,
        json={
            "name": "Solar Panel Maintenance",
            "description": "Inverter and rooftop panel cleaning",
            "base_price_ngn": 18000,
        },
    )
    assert created.status_code == 201
    cat_id = created.json()["id"]
    assert created.json()["slug"] == "solar-panel-maintenance"

    dup = await client.post(
        "/api/v1/admin/categories",
        headers=admin_headers,
        json={"name": "Solar Panel Maintenance", "base_price_ngn": 18000},
    )
    assert dup.status_code == 409

    soft_del = await client.delete(f"/api/v1/admin/categories/{cat_id}", headers=admin_headers)
    assert soft_del.status_code == 200
    assert soft_del.json()["is_active"] is False

    public_cats = await client.get("/api/v1/categories")
    assert all(c["id"] != cat_id for c in public_cats.json())

    admin_cats = await client.get("/api/v1/admin/categories", headers=admin_headers)
    assert any(c["id"] == cat_id and c["is_active"] is False for c in admin_cats.json())

    reactivated = await client.put(
        f"/api/v1/admin/categories/{cat_id}",
        headers=admin_headers,
        json={"base_price_ngn": 20000, "is_active": True},
    )
    assert reactivated.status_code == 200
    assert reactivated.json()["is_active"] is True
    assert reactivated.json()["base_price_ngn"] == 20000.0

    # 2. Seed bookings across current 7d and previous 7d windows and check list + stats
    now = datetime.now(UTC)
    b_recent = Booking(
        customer_id=uuid.UUID(customer_id),
        category_id=uuid.UUID(cat_id),
        status="completed",
        urgency="standard",
        duration_hours=2.0,
        matching_mode="auto",
        address="Surulere, Lagos",
        latitude=6.4969,
        longitude=3.3553,
        created_at=now - timedelta(days=1),
        updated_at=now - timedelta(days=1),
    )
    b_prev = Booking(
        customer_id=uuid.UUID(customer_id),
        category_id=uuid.UUID(cat_id),
        status="requested",
        urgency="urgent",
        duration_hours=1.0,
        matching_mode="manual",
        address="Ikeja, Lagos",
        latitude=6.6018,
        longitude=3.3515,
        created_at=now - timedelta(days=10),
        updated_at=now - timedelta(days=10),
    )
    db.add_all([b_recent, b_prev])
    await db.commit()

    filtered = await client.get(
        "/api/v1/admin/bookings",
        headers=admin_headers,
        params={
            "status": "completed",
            "category_id": cat_id,
            "date_from": (now - timedelta(days=3)).isoformat(),
            "date_to": now.isoformat(),
        },
    )
    assert filtered.status_code == 200
    assert filtered.json()["total"] == 1
    assert filtered.json()["items"][0]["customer_name"] == "Seyi Customer"

    stats = await client.get("/api/v1/admin/bookings/stats", headers=admin_headers)
    assert stats.status_code == 200
    stats_body = stats.json()
    assert stats_body["total_bookings"] == 2
    assert stats_body["counts_by_status"]["completed"] == 1
    assert stats_body["counts_by_status"]["requested"] == 1
    assert stats_body["weekly_comparison"]["current_7d_count"] == 1
    assert stats_body["weekly_comparison"]["previous_7d_count"] == 1
    assert stats_body["weekly_comparison"]["delta"] == 0
    assert stats_body["weekly_comparison"]["percent_change"] == 0.0
