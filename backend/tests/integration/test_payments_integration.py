"""Real PostgreSQL + Redis integration tests for Week 5 Payments & Payouts."""

import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta

import pytest
import redis.asyncio as aioredis
from app.core.config import get_settings
from app.core.storage import InMemoryStorageBackend
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


def _sign_webhook(payload: dict[str, object]) -> tuple[bytes, dict[str, str]]:
    raw = json.dumps(payload).encode("utf-8")
    sig = hmac.new(
        get_settings().PAYSTACK_SECRET_KEY.encode("utf-8"),
        raw,
        hashlib.sha512,
    ).hexdigest()
    return raw, {"x-paystack-signature": sig, "Content-Type": "application/json"}


async def _register_and_verify_user(
    client: AsyncClient,
    redis: aioredis.Redis,
    *,
    phone: str,
    email: str,
    full_name: str,
    role: str,
) -> tuple[str, dict[str, str]]:
    reg = await client.post(
        "/api/v1/auth/register",
        json={
            "phone": phone,
            "email": email,
            "full_name": full_name,
            "role": role,
            "password": "StrongPassword123!",
        },
    )
    assert reg.status_code == 201
    data = reg.json()
    user_id = data["id"]
    canonical_phone = data["phone"]

    sms_otp = await redis.get(f"otp:{canonical_phone}")
    email_otp = await redis.get(f"email_otp:{user_id}")
    assert sms_otp is not None and email_otp is not None

    await client.post("/api/v1/auth/otp/verify", json={"phone": phone, "otp": str(sms_otp)})
    verify_email = await client.post(
        "/api/v1/auth/email/verify",
        json={"email": email, "otp": str(email_otp)},
    )
    assert verify_email.status_code == 200
    return user_id, {"Authorization": f"Bearer {verify_email.json()['access_token']}"}


async def _setup_helper(
    client: AsyncClient,
    redis: aioredis.Redis,
    *,
    phone: str,
    email: str,
    full_name: str,
    category_id: str,
    verify_bank: bool,
) -> tuple[str, dict[str, str]]:
    helper_id, headers = await _register_and_verify_user(
        client,
        redis,
        phone=phone,
        email=email,
        full_name=full_name,
        role="helper",
    )
    assert (
        await client.put(
            "/api/v1/users/me",
            headers=headers,
            json={"address": "Lekki Phase 1", "latitude": 6.4474, "longitude": 3.4723},
        )
    ).status_code == 200
    assert (
        await client.put(
            "/api/v1/helpers/me",
            headers=headers,
            json={
                "category_ids": [category_id],
                "service_radius_km": 15.0,
                "is_available": True,
            },
        )
    ).status_code == 200
    if verify_bank:
        assert (
            await client.put(
                "/api/v1/helpers/me/bank-account",
                headers=headers,
                json={
                    "bank_code": "058",
                    "bank_name": "Guaranty Trust Bank",
                    "account_number": "0123456789",
                },
            )
        ).status_code == 200
    return helper_id, headers


@pytest.mark.asyncio
async def test_payment_during_in_progress_gates_complete_and_triggers_payout(
    integration_client: tuple[AsyncClient, AsyncSession, aioredis.Redis, InMemoryStorageBackend],
) -> None:
    """Exercise bank gate on accept, in_progress checkout, 402 complete gate, payout & webhook."""
    client, _, redis, _ = integration_client
    cats = (await client.get("/api/v1/categories")).json()
    plumbing_id = next(c["id"] for c in cats if c["slug"] == "plumbing")

    _, customer_headers = await _register_and_verify_user(
        client,
        redis,
        phone="08066660001",
        email="pay.cust@example.com",
        full_name="Adaeze Pay",
        role="customer",
    )
    _, helper_headers = await _setup_helper(
        client,
        redis,
        phone="08066660002",
        email="pay.helper@example.com",
        full_name="Tunde Pay",
        category_id=plumbing_id,
        verify_bank=False,
    )

    # Banks endpoint works
    banks_res = await client.get("/api/v1/payments/banks", headers=helper_headers)
    assert banks_res.status_code == 200
    assert any(b["code"] == "058" for b in banks_res.json())

    # Create & match booking
    booking_res = await client.post(
        "/api/v1/bookings",
        headers=customer_headers,
        json={
            "category_id": plumbing_id,
            "address": "14 Admiralty Way, Lekki Phase 1",
            "latitude": 6.4480,
            "longitude": 3.4730,
            "matching_mode": "auto",
            "scheduled_at": (datetime.now(UTC) + timedelta(hours=2)).isoformat(),
        },
    )
    assert booking_res.status_code == 201
    booking_id = booking_res.json()["id"]
    assert (
        await client.post(f"/api/v1/bookings/{booking_id}/match", headers=customer_headers)
    ).status_code == 200

    # Accept blocked until helper verifies Nigerian bank account (422)
    blocked_accept = await client.post(
        f"/api/v1/bookings/{booking_id}/accept",
        headers=helper_headers,
    )
    assert blocked_accept.status_code == 422
    assert blocked_accept.json()["code"] == "HELPER_PAYOUT_ACCOUNT_REQUIRED"

    # Helper links bank account -> accept succeeds
    bank_set = await client.put(
        "/api/v1/helpers/me/bank-account",
        headers=helper_headers,
        json={
            "bank_code": "058",
            "bank_name": "Guaranty Trust Bank",
            "account_number": "0123456789",
        },
    )
    assert bank_set.status_code == 200
    assert bank_set.json()["is_verified"] is True
    assert bank_set.json()["account_number_last4"] == "6789"

    assert (
        await client.post(f"/api/v1/bookings/{booking_id}/accept", headers=helper_headers)
    ).status_code == 200

    # en_route blocked (402) before customer funds escrow
    unpaid_en_route = await client.post(
        f"/api/v1/bookings/{booking_id}/en-route",
        headers=helper_headers,
    )
    assert unpaid_en_route.status_code == 402
    assert unpaid_en_route.json()["code"] == "PAYMENT_REQUIRED"

    # Customer initiates escrow payment while accepted (bears Paystack checkout fee)
    init_res = await client.post(
        "/api/v1/payments/initiate",
        headers=customer_headers,
        json={"booking_id": booking_id},
    )
    assert init_res.status_code == 200
    init_data = init_res.json()
    assert init_data["customer_fee_kobo"] > 0
    assert (
        init_data["total_charged_kobo"] == init_data["amount_kobo"] + init_data["customer_fee_kobo"]
    )

    # Signed charge.success webhook marks payment paid
    charge_body, charge_headers = _sign_webhook(
        {
            "event": "charge.success",
            "data": {
                "id": 777111,
                "reference": init_data["reference"],
                "amount": init_data["total_charged_kobo"],
            },
        }
    )
    charge_hook = await client.post(
        "/api/v1/payments/webhook",
        content=charge_body,
        headers=charge_headers,
    )
    assert charge_hook.status_code == 200
    assert charge_hook.json()["handled"] is True

    # Helper heads en_route -> starts -> marks done -> customer confirms -> triggers 90% payout
    assert (
        await client.post(f"/api/v1/bookings/{booking_id}/en-route", headers=helper_headers)
    ).status_code == 200
    assert (
        await client.post(f"/api/v1/bookings/{booking_id}/start", headers=helper_headers)
    ).status_code == 200
    mark_done_res = await client.post(
        f"/api/v1/bookings/{booking_id}/mark-done",
        headers=helper_headers,
    )
    assert mark_done_res.status_code == 200
    assert mark_done_res.json()["status"] == "awaiting_confirmation"

    confirm_res = await client.post(
        f"/api/v1/bookings/{booking_id}/confirm",
        headers=customer_headers,
    )
    assert confirm_res.status_code == 200
    assert confirm_res.json()["status"] == "completed"

    summary = await client.get(
        f"/api/v1/payments/bookings/{booking_id}",
        headers=helper_headers,
    )
    assert summary.status_code == 200
    summary_data = summary.json()
    assert summary_data["payment"]["status"] == "paid"
    assert summary_data["payout"] is not None
    assert summary_data["payout"]["status"] == "processing"
    assert (
        summary_data["payout"]["amount_kobo"] + summary_data["payment"]["platform_commission_kobo"]
        == summary_data["payment"]["amount_kobo"]
    )

    # transfer.success webhook marks payout success and shows in /api/v1/payments/payouts
    trf_body, trf_headers = _sign_webhook(
        {
            "event": "transfer.success",
            "data": {"reference": summary_data["payout"]["transfer_reference"]},
        }
    )
    assert (
        await client.post("/api/v1/payments/webhook", content=trf_body, headers=trf_headers)
    ).status_code == 200

    payouts_res = await client.get("/api/v1/payments/payouts", headers=helper_headers)
    assert payouts_res.status_code == 200
    assert payouts_res.json()["total"] == 1
    assert payouts_res.json()["items"][0]["status"] == "success"


@pytest.mark.asyncio
async def test_paid_booking_cancellation_triggers_auto_refund(
    integration_client: tuple[AsyncClient, AsyncSession, aioredis.Redis, InMemoryStorageBackend],
) -> None:
    """Confirm cancelling a paid accepted booking auto-refunds the payment."""
    client, _, redis, _ = integration_client
    cats = (await client.get("/api/v1/categories")).json()
    plumbing_id = next(c["id"] for c in cats if c["slug"] == "plumbing")

    _, customer_headers = await _register_and_verify_user(
        client,
        redis,
        phone="08066660003",
        email="refund.cust@example.com",
        full_name="Bisi Refund",
        role="customer",
    )
    _, helper_headers = await _setup_helper(
        client,
        redis,
        phone="08066660004",
        email="refund.helper@example.com",
        full_name="Sola Refund",
        category_id=plumbing_id,
        verify_bank=True,
    )

    booking_res = await client.post(
        "/api/v1/bookings",
        headers=customer_headers,
        json={
            "category_id": plumbing_id,
            "address": "Ikoyi, Lagos",
            "latitude": 6.4549,
            "longitude": 3.4346,
            "matching_mode": "auto",
            "scheduled_at": (datetime.now(UTC) + timedelta(hours=4)).isoformat(),
        },
    )
    booking_id = booking_res.json()["id"]
    await client.post(f"/api/v1/bookings/{booking_id}/match", headers=customer_headers)
    await client.post(f"/api/v1/bookings/{booking_id}/accept", headers=helper_headers)

    # Customer pre-pays in accepted state
    init_res = await client.post(
        "/api/v1/payments/initiate",
        headers=customer_headers,
        json={"booking_id": booking_id},
    )
    pay_data = init_res.json()
    raw, headers = _sign_webhook(
        {
            "event": "charge.success",
            "data": {
                "id": 888222,
                "reference": pay_data["reference"],
                "amount": pay_data["total_charged_kobo"],
            },
        }
    )
    await client.post("/api/v1/payments/webhook", content=raw, headers=headers)

    # Cancel while accepted -> auto-refunds payment
    cancel_res = await client.post(
        f"/api/v1/bookings/{booking_id}/cancel",
        headers=customer_headers,
        json={"reason": "Emergency travel"},
    )
    assert cancel_res.status_code == 200
    assert cancel_res.json()["status"] == "cancelled"

    summary = await client.get(
        f"/api/v1/payments/bookings/{booking_id}",
        headers=customer_headers,
    )
    assert summary.status_code == 200
    assert summary.json()["payment"]["status"] == "refunded"
    assert summary.json()["payout"] is None
