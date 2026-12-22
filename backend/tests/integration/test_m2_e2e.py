"""Week 8 Milestone 2 End-to-End Integration Tests (real PostgreSQL + real Redis).

Proves the complete cross-module marketplace journey across all M1/M2 domains:
Auth -> Profiles/KYC/Admin -> Helper Bank Verification -> Booking/Pricing ->
AI Matching & InDrive Counter-Offer Haggling -> Real-Time WS Chat & Offline-Only
FCM Push Suppression -> Escrow 402 Gate & Paystack Checkout/Webhooks ->
90/10 Settlement -> Post-Completion Reviews & Trust Score -> Notification Inbox,
plus the paid-cancellation automatic refund branch.
"""

import asyncio
import contextlib
import hashlib
import hmac
import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import redis.asyncio as aioredis
from app.core.config import Settings, get_settings
from app.core.security import create_access_token, hash_password
from app.core.storage import InMemoryStorageBackend
from app.main import app
from app.modules.notifications.push import MockPushProvider
from app.modules.users.model import User
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.types import ASGIApp
from starlette.types import Message as ASGIMessage
from starlette.websockets import WebSocketDisconnect

pytestmark = pytest.mark.integration

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


class _ASGIWebSocketClient:
    """In-process async ASGI WebSocket client sharing the pytest event loop."""

    def __init__(self, asgi_app: ASGIApp, path: str, query_string: str = "") -> None:
        self._app = asgi_app
        self._path = path
        self._query_string = query_string.encode("utf-8")
        self._recv_queue: asyncio.Queue[ASGIMessage] = asyncio.Queue()
        self._send_queue: asyncio.Queue[ASGIMessage] = asyncio.Queue()
        self._task: asyncio.Task[None] | None = None

    async def __aenter__(self) -> "_ASGIWebSocketClient":
        scope = {
            "type": "websocket",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "scheme": "ws",
            "path": self._path,
            "raw_path": self._path.encode("utf-8"),
            "query_string": self._query_string,
            "headers": [(b"host", b"test")],
            "client": ("127.0.0.1", 50000),
            "server": ("test", 80),
        }

        async def receive() -> ASGIMessage:
            return await self._recv_queue.get()

        async def send(message: ASGIMessage) -> None:
            await self._send_queue.put(message)

        async def _run_app() -> None:
            await self._app(scope, receive, send)

        self._task = asyncio.create_task(_run_app())
        await self._recv_queue.put({"type": "websocket.connect"})

        first = await asyncio.wait_for(self._send_queue.get(), timeout=3.0)
        if first["type"] == "websocket.close":
            code = int(first.get("code", 1000))
            await self._task
            raise WebSocketDisconnect(code=code)
        assert first["type"] == "websocket.accept"
        return self

    async def __aexit__(self, *_args: object) -> None:
        await self.close()

    async def send_json(self, payload: dict[str, object]) -> None:
        await self._recv_queue.put({"type": "websocket.receive", "text": json.dumps(payload)})

    async def receive_json(self, timeout: float = 3.0) -> dict[str, object]:
        msg = await asyncio.wait_for(self._send_queue.get(), timeout=timeout)
        if msg["type"] == "websocket.close":
            raise WebSocketDisconnect(code=int(msg.get("code", 1000)))
        text = msg.get("text")
        assert isinstance(text, str)
        parsed = json.loads(text)
        assert isinstance(parsed, dict)
        return parsed

    async def receive_until(
        self,
        event_type: str,
        *,
        timeout: float = 3.0,
    ) -> dict[str, object]:
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            assert remaining > 0, f"Timed out waiting for WS event '{event_type}'."
            frame = await self.receive_json(timeout=remaining)
            if frame.get("type") == event_type:
                return frame

    async def close(self, code: int = 1000) -> None:
        if self._task is not None and not self._task.done():
            await self._recv_queue.put({"type": "websocket.disconnect", "code": code})
            with contextlib.suppress(asyncio.CancelledError, WebSocketDisconnect):
                await asyncio.wait_for(self._task, timeout=3.0)


def _sign_paystack_webhook(payload: dict[str, object]) -> tuple[bytes, dict[str, str]]:
    raw = json.dumps(payload).encode("utf-8")
    sig = hmac.new(
        get_settings().PAYSTACK_SECRET_KEY.encode("utf-8"),
        raw,
        hashlib.sha512,
    ).hexdigest()
    return raw, {"x-paystack-signature": sig, "Content-Type": "application/json"}


async def _create_admin_headers(db: AsyncSession) -> dict[str, str]:
    admin = User(
        phone="2348099990001",
        email="m2.admin@example.com",
        email_verified_at=datetime.now(UTC),
        full_name="M2 Admin",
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
    return {"Authorization": f"Bearer {token}"}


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
    user_id = str(data["id"])
    canonical_phone = str(data["phone"])
    assert canonical_phone.startswith("234")

    sms_otp = await redis.get(f"otp:{canonical_phone}")
    email_otp = await redis.get(f"email_otp:{user_id}")
    assert sms_otp is not None and email_otp is not None

    otp_res = await client.post(
        "/api/v1/auth/otp/verify",
        json={"phone": phone, "otp": str(sms_otp)},
    )
    assert otp_res.status_code == 200

    email_res = await client.post(
        "/api/v1/auth/email/verify",
        json={"email": email, "otp": str(email_otp)},
    )
    assert email_res.status_code == 200
    token = str(email_res.json()["access_token"])
    return user_id, {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_m2_full_marketplace_lifecycle_end_to_end(
    integration_client: tuple[AsyncClient, AsyncSession, aioredis.Redis, InMemoryStorageBackend],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise the complete M2 booking, negotiation, chat, escrow, payout, and review flow."""
    client, db, redis, _ = integration_client

    # Capture every FCM push dispatched across booking, chat, payment, and review events.
    recording_push = MockPushProvider()

    def _shared_push_provider(_settings: Settings | None = None) -> MockPushProvider:
        return recording_push

    monkeypatch.setattr("app.modules.notifications.push.get_push_provider", _shared_push_provider)
    monkeypatch.setattr(
        "app.modules.notifications.service.get_push_provider", _shared_push_provider
    )
    monkeypatch.setattr("app.modules.bookings.router.get_push_provider", _shared_push_provider)

    # 1. Admin & Categories
    admin_headers = await _create_admin_headers(db)
    cats_res = await client.get("/api/v1/categories")
    assert cats_res.status_code == 200
    plumbing = next(c for c in cats_res.json() if c["slug"] == "plumbing")
    plumbing_id = str(plumbing["id"])

    # 2. Register & verify customer + helper
    customer_id, customer_headers = await _register_and_verify_user(
        client,
        redis,
        phone="08088881001",
        email="m2.customer@example.com",
        full_name="Chidinma Okafor",
        role="customer",
    )
    helper_id, helper_headers = await _register_and_verify_user(
        client,
        redis,
        phone="08088881002",
        email="m2.helper@example.com",
        full_name="Emeka Plumber",
        role="helper",
    )

    # 3. Register FCM device tokens for both users
    cust_fcm = "fcm_customer_web_token_m2_e2e_001"
    helper_fcm = "fcm_helper_android_token_m2_e2e_002"
    assert (
        await client.put(
            "/api/v1/users/me/fcm-token",
            headers=customer_headers,
            json={"token": cust_fcm, "platform": "web"},
        )
    ).status_code == 200
    assert (
        await client.put(
            "/api/v1/users/me/fcm-token",
            headers=helper_headers,
            json={"token": helper_fcm, "platform": "android"},
        )
    ).status_code == 200

    helper_tokens = await client.get("/api/v1/notifications/push-tokens", headers=helper_headers)
    assert helper_tokens.status_code == 200
    assert len(helper_tokens.json()) == 1

    # 4. Profiles, KYC submission + Admin approval, skills, and NUBAN payout bank verification
    assert (
        await client.put(
            "/api/v1/users/me",
            headers=customer_headers,
            json={
                "address": "14 Admiralty Way, Lekki Phase 1, Lagos",
                "latitude": 6.4474,
                "longitude": 3.4723,
            },
        )
    ).status_code == 200
    assert (
        await client.put(
            "/api/v1/users/me",
            headers=helper_headers,
            json={
                "address": "22 Fola Osibo Street, Lekki Phase 1, Lagos",
                "latitude": 6.4480,
                "longitude": 3.4730,
            },
        )
    ).status_code == 200

    kyc_res = await client.post(
        "/api/v1/users/verify-identity",
        headers=helper_headers,
        data={"document_type": "nin"},
        files={"file": ("nin.png", PNG_BYTES, "image/png")},
    )
    assert kyc_res.status_code == 201
    verification_id = str(kyc_res.json()["id"])

    approve_res = await client.post(
        f"/api/v1/admin/verifications/{verification_id}/approve",
        headers=admin_headers,
    )
    assert approve_res.status_code == 200
    assert approve_res.json()["status"] == "approved"

    helper_me_user = await client.get("/api/v1/users/me", headers=helper_headers)
    assert helper_me_user.status_code == 200
    assert helper_me_user.json()["is_id_verified"] is True

    assert (
        await client.put(
            "/api/v1/helpers/me",
            headers=helper_headers,
            json={
                "bio": "Certified Lekki plumbing specialist.",
                "nearest_landmark": "Lekki Toll Gate",
                "service_radius_km": 15.0,
                "is_available": True,
                "category_ids": [plumbing_id],
            },
        )
    ).status_code == 200

    banks_res = await client.get("/api/v1/payments/banks", headers=helper_headers)
    assert banks_res.status_code == 200
    assert any(b["code"] == "058" for b in banks_res.json())

    bank_res = await client.put(
        "/api/v1/helpers/me/bank-account",
        headers=helper_headers,
        json={
            "bank_code": "058",
            "bank_name": "Guaranty Trust Bank",
            "account_number": "0123456789",
        },
    )
    assert bank_res.status_code == 200
    assert bank_res.json()["is_verified"] is True

    # 5. Customer creates booking -> AI pricing recommendation -> AI matching
    create_res = await client.post(
        "/api/v1/bookings",
        headers=customer_headers,
        json={
            "category_id": plumbing_id,
            "address": "14 Admiralty Way, Lekki Phase 1, Lagos",
            "latitude": 6.4474,
            "longitude": 3.4723,
            "urgency": "urgent",
            "duration_hours": 2.0,
            "matching_mode": "auto",
            "scheduled_at": (datetime.now(UTC) + timedelta(hours=2)).isoformat(),
            "notes": "Burst kitchen pipe under the sink.",
        },
    )
    assert create_res.status_code == 201
    booking_data = create_res.json()
    booking_id = str(booking_data["id"])
    assert booking_data["status"] == "requested"
    recommended_price = float(booking_data["price_range"]["recommended"])
    assert float(booking_data["price_range"]["minimum"]) <= recommended_price
    assert recommended_price <= float(booking_data["price_range"]["maximum"])

    match_res = await client.post(
        f"/api/v1/bookings/{booking_id}/match",
        headers=customer_headers,
    )
    assert match_res.status_code == 200
    assert match_res.json()["status"] == "matched"

    # 6. InDrive 1-round ±30% counter-offer haggling -> customer accepts -> locks agreed_price
    counter_price = round(recommended_price * 1.15, 2)
    counter_res = await client.post(
        f"/api/v1/bookings/{booking_id}/counter-offer",
        headers=helper_headers,
        json={"proposed_price": counter_price},
    )
    assert counter_res.status_code == 200
    countered_offers = [o for o in counter_res.json()["offers"] if o["helper_id"] == helper_id]
    assert len(countered_offers) == 1
    offer_id = str(countered_offers[0]["id"])
    assert countered_offers[0]["status"] == "countered"
    assert float(countered_offers[0]["proposed_price"]) == pytest.approx(counter_price)

    accept_counter = await client.post(
        f"/api/v1/bookings/{booking_id}/offers/{offer_id}/accept",
        headers=customer_headers,
    )
    assert accept_counter.status_code == 200
    assert accept_counter.json()["status"] == "accepted"
    assert accept_counter.json()["helper_id"] == helper_id
    assert float(accept_counter.json()["agreed_price"]) == pytest.approx(counter_price)

    # 7. Real-time chat + offline-only FCM push suppression verification
    pushes_before_offline_msg = len(recording_push.sent_pushes)
    offline_msg_res = await client.post(
        f"/api/v1/messages/{booking_id}",
        headers=customer_headers,
        json={"content": "Please bring PTFE tape and a pipe wrench."},
    )
    assert offline_msg_res.status_code == 201
    offline_chat_pushes = [
        p
        for p in recording_push.sent_pushes[pushes_before_offline_msg:]
        if p["token"] == helper_fcm
    ]
    assert len(offline_chat_pushes) == 1

    # Both users connect over WebSocket via single-use 30s tickets
    cust_ticket = (
        await client.post("/api/v1/messages/ws-ticket", headers=customer_headers)
    ).json()["ticket"]
    helper_ticket = (
        await client.post("/api/v1/messages/ws-ticket", headers=helper_headers)
    ).json()["ticket"]

    async with (
        _ASGIWebSocketClient(
            app, f"/api/v1/messages/ws/{booking_id}", f"ticket={cust_ticket}"
        ) as cust_ws,
        _ASGIWebSocketClient(
            app, f"/api/v1/messages/ws/{booking_id}", f"ticket={helper_ticket}"
        ) as helper_ws,
    ):
        pushes_before_online_msg = len(recording_push.sent_pushes)
        await helper_ws.send_json(
            {"type": "message.send", "content": "On my way now with spare fittings!"}
        )
        received = await cust_ws.receive_until("message.new")
        msg_payload = received["message"]
        assert isinstance(msg_payload, dict)
        assert msg_payload["content"] == "On my way now with spare fittings!"
        assert msg_payload["sender_id"] == helper_id

        # Customer is online on WS -> offline chat push MUST be suppressed
        online_chat_pushes = [
            p
            for p in recording_push.sent_pushes[pushes_before_online_msg:]
            if p["token"] == cust_fcm
        ]
        assert online_chat_pushes == []

    # Mark messages read & verify privacy-safe inbox
    read_res = await client.post(
        f"/api/v1/messages/{booking_id}/read",
        headers=customer_headers,
    )
    assert read_res.status_code == 200
    assert read_res.json()["marked_count"] == 1

    inbox_res = await client.get("/api/v1/messages/conversations", headers=customer_headers)
    assert inbox_res.status_code == 200
    assert inbox_res.json()["total"] == 1
    conv = inbox_res.json()["items"][0]
    assert conv["call_enabled"] is False
    assert conv["unread_count"] == 0
    assert conv["counterparty"]["call_enabled"] is False

    # 8. Hard 402 escrow gate blocks en_route until customer funds Paystack escrow
    blocked_en_route = await client.post(
        f"/api/v1/bookings/{booking_id}/en-route",
        headers=helper_headers,
    )
    assert blocked_en_route.status_code == 402
    assert blocked_en_route.json()["code"] == "PAYMENT_REQUIRED"

    # 9. Paystack checkout in accepted status charges agreed counter-offer price + customer fee
    init_res = await client.post(
        "/api/v1/payments/initiate",
        headers=customer_headers,
        json={"booking_id": booking_id},
    )
    assert init_res.status_code == 200
    init_data = init_res.json()
    expected_amount_kobo = round(counter_price * 100)
    assert init_data["amount_kobo"] == expected_amount_kobo
    assert init_data["customer_fee_kobo"] > 0
    assert (
        init_data["total_charged_kobo"] == init_data["amount_kobo"] + init_data["customer_fee_kobo"]
    )
    assert str(init_data["authorization_url"]).startswith("http")

    # Invalid Paystack webhook signature -> 401
    bad_hook = await client.post(
        "/api/v1/payments/webhook",
        content=b'{"event":"charge.success"}',
        headers={"x-paystack-signature": "invalid-signature", "Content-Type": "application/json"},
    )
    assert bad_hook.status_code == 401

    # Valid signed charge.success webhook + idempotent replay
    charge_body, charge_headers = _sign_paystack_webhook(
        {
            "event": "charge.success",
            "data": {
                "id": 991234,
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

    replay_hook = await client.post(
        "/api/v1/payments/webhook",
        content=charge_body,
        headers=charge_headers,
    )
    assert replay_hook.status_code == 200

    # 10. Helper transitions en_route (with coords) -> start -> mark-done -> customer confirm
    en_route_res = await client.post(
        f"/api/v1/bookings/{booking_id}/en-route",
        headers=helper_headers,
        json={"latitude": 6.4470, "longitude": 3.4715},
    )
    assert en_route_res.status_code == 200
    assert en_route_res.json()["status"] == "en_route"
    assert en_route_res.json()["en_route_at"] is not None

    start_res = await client.post(
        f"/api/v1/bookings/{booking_id}/start",
        headers=helper_headers,
    )
    assert start_res.status_code == 200
    assert start_res.json()["status"] == "in_progress"

    mark_done_res = await client.post(
        f"/api/v1/bookings/{booking_id}/mark-done",
        headers=helper_headers,
    )
    assert mark_done_res.status_code == 200
    assert mark_done_res.json()["status"] == "awaiting_confirmation"
    assert mark_done_res.json()["helper_completed_at"] is not None

    # Helper dashboard shows locked awaiting_confirmation escrow before customer confirms
    pre_earnings = await client.get("/api/v1/helpers/me/earnings", headers=helper_headers)
    assert pre_earnings.status_code == 200
    assert pre_earnings.json()["awaiting_confirmation_count"] == 1
    assert pre_earnings.json()["awaiting_confirmation_kobo"] > 0

    confirm_res = await client.post(
        f"/api/v1/bookings/{booking_id}/confirm",
        headers=customer_headers,
    )
    assert confirm_res.status_code == 200
    assert confirm_res.json()["status"] == "completed"

    pay_summary = await client.get(
        f"/api/v1/payments/bookings/{booking_id}",
        headers=helper_headers,
    )
    assert pay_summary.status_code == 200
    pay_data = pay_summary.json()
    assert pay_data["payment"]["status"] == "paid"
    assert pay_data["payout"] is not None
    assert pay_data["payout"]["status"] == "processing"
    assert (
        pay_data["payout"]["amount_kobo"] + pay_data["payment"]["platform_commission_kobo"]
        == expected_amount_kobo
    )

    transfer_body, transfer_headers = _sign_paystack_webhook(
        {
            "event": "transfer.success",
            "data": {"reference": pay_data["payout"]["transfer_reference"]},
        }
    )
    assert (
        await client.post(
            "/api/v1/payments/webhook",
            content=transfer_body,
            headers=transfer_headers,
        )
    ).status_code == 200

    payouts_res = await client.get("/api/v1/payments/payouts", headers=helper_headers)
    assert payouts_res.status_code == 200
    assert payouts_res.json()["total"] == 1
    assert payouts_res.json()["items"][0]["status"] == "success"

    post_earnings = await client.get("/api/v1/helpers/me/earnings", headers=helper_headers)
    assert post_earnings.status_code == 200
    assert post_earnings.json()["today"]["settled_kobo"] == pay_data["payout"]["amount_kobo"]
    assert post_earnings.json()["awaiting_confirmation_count"] == 0

    stats_res = await client.get("/api/v1/helpers/me/stats", headers=helper_headers)
    assert stats_res.status_code == 200
    assert stats_res.json()["completed_jobs_count"] == 1
    assert stats_res.json()["on_time_rate"] == 100.0

    # 11. Customer submits 5-star review -> updates avg_rating & trust_score; blocks double review
    review_res = await client.post(
        "/api/v1/reviews",
        headers=customer_headers,
        json={
            "booking_id": booking_id,
            "rating": 5,
            "comment": "Fast arrival and spotless pipe repair!",
        },
    )
    assert review_res.status_code == 201
    assert review_res.json()["rating"] == 5
    assert review_res.json()["reviewer_id"] == customer_id
    assert review_res.json()["reviewee_id"] == helper_id

    dup_review = await client.post(
        "/api/v1/reviews",
        headers=customer_headers,
        json={"booking_id": booking_id, "rating": 4, "comment": "Duplicate attempt"},
    )
    assert dup_review.status_code == 409

    helper_reviews = await client.get(f"/api/v1/helpers/{helper_id}/reviews")
    assert helper_reviews.status_code == 200
    assert helper_reviews.json()["total_reviews"] == 1
    assert helper_reviews.json()["avg_rating"] == pytest.approx(5.0)

    helper_profile = await client.get("/api/v1/helpers/me", headers=helper_headers)
    assert helper_profile.status_code == 200
    assert helper_profile.json()["completed_jobs_count"] == 1
    assert helper_profile.json()["avg_rating"] == pytest.approx(5.0)
    assert float(helper_profile.json()["trust_score"]) > 0.0

    # 12. Notification inbox populated across lifecycle & read-all zeroes unread badge
    helper_notifs = await client.get("/api/v1/notifications", headers=helper_headers)
    assert helper_notifs.status_code == 200
    assert helper_notifs.json()["unread_count"] > 0

    cust_notifs = await client.get("/api/v1/notifications", headers=customer_headers)
    assert cust_notifs.status_code == 200
    assert cust_notifs.json()["unread_count"] > 0

    read_all = await client.post("/api/v1/notifications/read-all", headers=helper_headers)
    assert read_all.status_code == 200
    after_read_all = await client.get("/api/v1/notifications", headers=helper_headers)
    assert after_read_all.json()["unread_count"] == 0

    # 13. Admin booking stats reflects completed booking
    stats_res = await client.get("/api/v1/admin/bookings/stats", headers=admin_headers)
    assert stats_res.status_code == 200
    assert stats_res.json()["counts_by_status"]["completed"] >= 1


@pytest.mark.asyncio
async def test_m2_paid_booking_cancellation_refunds_and_locks_chat(
    integration_client: tuple[AsyncClient, AsyncSession, aioredis.Redis, InMemoryStorageBackend],
) -> None:
    """Confirm cancelling a paid accepted booking auto-refunds and turns chat read-only."""
    client, _, redis, _ = integration_client
    cats = (await client.get("/api/v1/categories")).json()
    plumbing_id = str(next(c["id"] for c in cats if c["slug"] == "plumbing"))

    _, customer_headers = await _register_and_verify_user(
        client,
        redis,
        phone="08088882001",
        email="m2.cancel.cust@example.com",
        full_name="Tola Cancel",
        role="customer",
    )
    _, helper_headers = await _register_and_verify_user(
        client,
        redis,
        phone="08088882002",
        email="m2.cancel.helper@example.com",
        full_name="Kemi Cancel",
        role="helper",
    )

    assert (
        await client.put(
            "/api/v1/users/me",
            headers=helper_headers,
            json={"address": "Victoria Island, Lagos", "latitude": 6.4281, "longitude": 3.4219},
        )
    ).status_code == 200
    assert (
        await client.put(
            "/api/v1/helpers/me",
            headers=helper_headers,
            json={
                "category_ids": [plumbing_id],
                "service_radius_km": 15.0,
                "is_available": True,
            },
        )
    ).status_code == 200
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

    # Create -> match -> accept -> send chat message
    create_res = await client.post(
        "/api/v1/bookings",
        headers=customer_headers,
        json={
            "category_id": plumbing_id,
            "address": "10 Adeola Odeku, Victoria Island, Lagos",
            "latitude": 6.4285,
            "longitude": 3.4220,
            "matching_mode": "auto",
            "scheduled_at": (datetime.now(UTC) + timedelta(hours=3)).isoformat(),
        },
    )
    assert create_res.status_code == 201
    booking_id = str(create_res.json()["id"])

    assert (
        await client.post(f"/api/v1/bookings/{booking_id}/match", headers=customer_headers)
    ).status_code == 200
    assert (
        await client.post(f"/api/v1/bookings/{booking_id}/accept", headers=helper_headers)
    ).status_code == 200
    assert (
        await client.post(
            f"/api/v1/messages/{booking_id}",
            headers=customer_headers,
            json={"content": "Quick question before you head out."},
        )
    ).status_code == 201

    # Pay via Paystack checkout + charge.success webhook
    init_res = await client.post(
        "/api/v1/payments/initiate",
        headers=customer_headers,
        json={"booking_id": booking_id},
    )
    assert init_res.status_code == 200
    init_data = init_res.json()

    charge_body, charge_headers = _sign_paystack_webhook(
        {
            "event": "charge.success",
            "data": {
                "id": 992233,
                "reference": init_data["reference"],
                "amount": init_data["total_charged_kobo"],
            },
        }
    )
    assert (
        await client.post(
            "/api/v1/payments/webhook",
            content=charge_body,
            headers=charge_headers,
        )
    ).status_code == 200

    # Cancel paid accepted booking -> auto-refund initiated & chat becomes read-only
    cancel_res = await client.post(
        f"/api/v1/bookings/{booking_id}/cancel",
        headers=customer_headers,
        json={"reason": "Emergency resolved before helper departed."},
    )
    assert cancel_res.status_code == 200
    assert cancel_res.json()["status"] == "cancelled"

    refund_body, refund_headers = _sign_paystack_webhook(
        {
            "event": "refund.processed",
            "data": {"transaction_reference": init_data["reference"]},
        }
    )
    assert (
        await client.post(
            "/api/v1/payments/webhook",
            content=refund_body,
            headers=refund_headers,
        )
    ).status_code == 200

    pay_summary = await client.get(
        f"/api/v1/payments/bookings/{booking_id}",
        headers=customer_headers,
    )
    assert pay_summary.status_code == 200
    assert pay_summary.json()["payment"]["status"] == "refunded"
    assert pay_summary.json()["payment"]["refunded_at"] is not None

    # Cancelled booking conversation is locked read-only
    history_res = await client.get(f"/api/v1/messages/{booking_id}", headers=customer_headers)
    assert history_res.status_code == 200
    assert history_res.json()["is_writable"] is False

    blocked_msg = await client.post(
        f"/api/v1/messages/{booking_id}",
        headers=customer_headers,
        json={"content": "Should be rejected after cancellation."},
    )
    assert blocked_msg.status_code == 403
    assert blocked_msg.json()["code"] == "MESSAGING_CONVERSATION_READ_ONLY"

    # Reviewing a cancelled (non-completed) booking is rejected
    bad_review = await client.post(
        "/api/v1/reviews",
        headers=customer_headers,
        json={"booking_id": booking_id, "rating": 5, "comment": "Not completed"},
    )
    assert bad_review.status_code == 409
    assert uuid.UUID(booking_id)  # sanity check valid UUID string
