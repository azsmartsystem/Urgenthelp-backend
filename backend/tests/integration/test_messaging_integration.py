"""Real PostgreSQL + Redis integration tests for Week 6 Real-time Messaging."""

import asyncio
import contextlib
import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import redis.asyncio as aioredis
from app.core.config import get_settings
from app.core.security import create_access_token, hash_password
from app.core.storage import InMemoryStorageBackend
from app.main import app
from app.modules.bookings.model import Booking
from app.modules.categories.model import ServiceCategory
from app.modules.messaging.service import MAX_CHAT_IMAGE_BYTES
from app.modules.payments.model import Payment
from app.modules.users.model import User
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.types import ASGIApp
from starlette.types import Message as ASGIMessage
from starlette.websockets import WebSocketDisconnect

pytestmark = pytest.mark.integration

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 64


class _ASGIWebSocketClient:
    """Async in-process ASGI WebSocket client sharing the test event loop."""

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

    async def send_text(self, text: str) -> None:
        await self._recv_queue.put({"type": "websocket.receive", "text": text})

    async def send_bytes(self, data: bytes) -> None:
        await self._recv_queue.put({"type": "websocket.receive", "bytes": data})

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
        predicate: object,
        *,
        timeout: float = 3.0,
    ) -> dict[str, object]:
        assert callable(predicate)
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            assert remaining > 0, "Timed out waiting for expected WebSocket event"
            frame = await self.receive_json(timeout=remaining)
            if predicate(frame):
                return frame

    async def close(self) -> None:
        if self._task is None:
            return
        if not self._task.done():
            await self._recv_queue.put({"type": "websocket.disconnect", "code": 1000})
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._task, timeout=3.0)
        self._task = None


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


async def _create_admin_headers(db: AsyncSession) -> tuple[uuid.UUID, dict[str, str]]:
    admin = User(
        phone="2348099998888",
        email="msg.admin@example.com",
        email_verified_at=datetime.now(UTC),
        full_name="Dispute Admin",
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


async def _setup_accepted_booking(
    client: AsyncClient,
    db: AsyncSession,
    redis: aioredis.Redis,
    *,
    cust_phone: str,
    cust_email: str,
    helper_phone: str,
    helper_email: str,
) -> tuple[str, dict[str, str], str, dict[str, str], str]:
    cat_res = await db.execute(select(ServiceCategory).where(ServiceCategory.slug == "plumbing"))
    category = cat_res.scalar_one()

    cust_id, cust_headers = await _register_and_verify_user(
        client,
        redis,
        phone=cust_phone,
        email=cust_email,
        full_name="Adaeze Customer",
        role="customer",
    )
    helper_id, helper_headers = await _register_and_verify_user(
        client,
        redis,
        phone=helper_phone,
        email=helper_email,
        full_name="Tunde Helper",
        role="helper",
    )

    assert (
        await client.put(
            "/api/v1/users/me",
            headers=helper_headers,
            json={"address": "Lekki Phase 1", "latitude": 6.4474, "longitude": 3.4723},
        )
    ).status_code == 200
    assert (
        await client.put(
            "/api/v1/helpers/me",
            headers=helper_headers,
            json={
                "category_ids": [str(category.id)],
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

    booking_res = await client.post(
        "/api/v1/bookings",
        headers=cust_headers,
        json={
            "category_id": str(category.id),
            "address": "12 Admiralty Way, Lekki",
            "latitude": 6.4478,
            "longitude": 3.4730,
            "urgency": "standard",
            "matching_mode": "auto",
        },
    )
    assert booking_res.status_code == 201
    booking_id = booking_res.json()["id"]

    # Before matching -> requested -> 409 ConversationUnavailableError
    unavail = await client.get(f"/api/v1/messages/{booking_id}", headers=cust_headers)
    assert unavail.status_code == 409
    assert unavail.json()["code"] == "MESSAGING_CONVERSATION_UNAVAILABLE"

    # Match and accept
    assert (
        await client.post(f"/api/v1/bookings/{booking_id}/match", headers=cust_headers)
    ).status_code == 200
    assert (
        await client.post(f"/api/v1/bookings/{booking_id}/accept", headers=helper_headers)
    ).status_code == 200

    return cust_id, cust_headers, helper_id, helper_headers, booking_id


@pytest.mark.asyncio
async def test_realtime_messaging_ws_rest_images_presence_and_admin_audit(
    integration_client: tuple[AsyncClient, AsyncSession, aioredis.Redis, InMemoryStorageBackend],
) -> None:
    """Exercise ticket auth, WS Pub/Sub, multi-tab presence, images, inbox, and admin audit."""
    client, db, redis, storage = integration_client
    _, admin_headers = await _create_admin_headers(db)
    _, stranger_headers = await _register_and_verify_user(
        client,
        redis,
        phone="08077770099",
        email="stranger.msg@example.com",
        full_name="Stranger User",
        role="customer",
    )

    cust_id, cust_headers, helper_id, helper_headers, booking_id = await _setup_accepted_booking(
        client,
        db,
        redis,
        cust_phone="08077770001",
        cust_email="cust.msg1@example.com",
        helper_phone="08077770002",
        helper_email="helper.msg1@example.com",
    )

    # Unauthenticated ws-ticket -> 401
    assert (await client.post("/api/v1/messages/ws-ticket")).status_code == 401

    # REST stranger 403 checks across all booking-scoped endpoints
    assert (
        await client.get(f"/api/v1/messages/{booking_id}", headers=stranger_headers)
    ).status_code == 403
    assert (
        await client.post(
            f"/api/v1/messages/{booking_id}",
            headers=stranger_headers,
            json={"content": "Intruder"},
        )
    ).status_code == 403
    assert (
        await client.post(
            f"/api/v1/messages/{booking_id}/image",
            headers=stranger_headers,
            files={"file": ("s.png", PNG_BYTES, "image/png")},
        )
    ).status_code == 403
    assert (
        await client.post(f"/api/v1/messages/{booking_id}/read", headers=stranger_headers)
    ).status_code == 403

    # Issue tickets for customer (2 tabs), helper, stranger, admin
    t_cust_1 = (await client.post("/api/v1/messages/ws-ticket", headers=cust_headers)).json()[
        "ticket"
    ]
    t_cust_2 = (await client.post("/api/v1/messages/ws-ticket", headers=cust_headers)).json()[
        "ticket"
    ]
    t_helper = (await client.post("/api/v1/messages/ws-ticket", headers=helper_headers)).json()[
        "ticket"
    ]
    t_stranger = (await client.post("/api/v1/messages/ws-ticket", headers=stranger_headers)).json()[
        "ticket"
    ]
    t_admin = (await client.post("/api/v1/messages/ws-ticket", headers=admin_headers)).json()[
        "ticket"
    ]

    # WS close code checks
    with pytest.raises(WebSocketDisconnect) as exc_4401:
        async with _ASGIWebSocketClient(app, f"/api/v1/messages/ws/{booking_id}", "ticket=bogus"):
            pass
    assert exc_4401.value.code == 4401

    with pytest.raises(WebSocketDisconnect) as exc_4403_stranger:
        async with _ASGIWebSocketClient(
            app, f"/api/v1/messages/ws/{booking_id}", f"ticket={t_stranger}"
        ):
            pass
    assert exc_4403_stranger.value.code == 4403

    with pytest.raises(WebSocketDisconnect) as exc_4403_admin:
        async with _ASGIWebSocketClient(
            app, f"/api/v1/messages/ws/{booking_id}", f"ticket={t_admin}"
        ):
            pass
    assert exc_4403_admin.value.code == 4403

    with pytest.raises(WebSocketDisconnect) as exc_4404:
        t_miss = (await client.post("/api/v1/messages/ws-ticket", headers=cust_headers)).json()[
            "ticket"
        ]
        async with _ASGIWebSocketClient(
            app, f"/api/v1/messages/ws/{uuid.uuid4()}", f"ticket={t_miss}"
        ):
            pass
    assert exc_4404.value.code == 4404

    # Open customer tab 1, customer tab 2, and helper socket
    async with _ASGIWebSocketClient(
        app, f"/api/v1/messages/ws/{booking_id}", f"ticket={t_cust_1}"
    ) as ws_cust_1:
        # Ticket cannot be reused (GETDEL consumed it)
        with pytest.raises(WebSocketDisconnect) as exc_reuse:
            async with _ASGIWebSocketClient(
                app, f"/api/v1/messages/ws/{booking_id}", f"ticket={t_cust_1}"
            ):
                pass
        assert exc_reuse.value.code == 4401

        async with (
            _ASGIWebSocketClient(
                app, f"/api/v1/messages/ws/{booking_id}", f"ticket={t_cust_2}"
            ) as ws_cust_2,
            _ASGIWebSocketClient(
                app, f"/api/v1/messages/ws/{booking_id}", f"ticket={t_helper}"
            ) as ws_helper,
        ):
            # Heartbeat ping/pong
            await ws_cust_1.send_json({"type": "ping"})
            pong = await ws_cust_1.receive_until(lambda f: f.get("type") == "pong")
            assert pong["type"] == "pong"

            # Binary frame -> MESSAGING_INVALID_FRAME without dropping connection
            await ws_cust_1.send_bytes(b"\x00\x01\x02")
            bin_err = await ws_cust_1.receive_until(lambda f: f.get("type") == "error")
            assert bin_err["code"] == "MESSAGING_INVALID_FRAME"

            # Customer sends text over WS -> persisted & broadcast to helper
            await ws_cust_1.send_json({"type": "message.send", "content": "Hello from WS!"})
            ev_helper = await ws_helper.receive_until(
                lambda f: (
                    f.get("type") == "message.new"
                    and isinstance(f.get("message"), dict)
                    and f["message"].get("content") == "Hello from WS!"
                )
            )
            assert ev_helper["message"]["sender_id"] == cust_id  # type: ignore[index]

            # Helper sends text via REST fallback -> delivered to WS
            rest_msg = await client.post(
                f"/api/v1/messages/{booking_id}",
                headers=helper_headers,
                json={"content": "Reply via REST"},
            )
            assert rest_msg.status_code == 201
            ev_cust = await ws_cust_1.receive_until(
                lambda f: (
                    f.get("type") == "message.new"
                    and isinstance(f.get("message"), dict)
                    and f["message"].get("content") == "Reply via REST"
                )
            )
            assert ev_cust["message"]["sender_id"] == helper_id  # type: ignore[index]

            # Image validation errors: 415 unsupported type & 413 too large
            bad_img = await client.post(
                f"/api/v1/messages/{booking_id}/image",
                headers=cust_headers,
                files={"file": ("bad.txt", b"not an image", "text/plain")},
            )
            assert bad_img.status_code == 415

            big_img = await client.post(
                f"/api/v1/messages/{booking_id}/image",
                headers=cust_headers,
                files={
                    "file": (
                        "huge.jpg",
                        JPEG_BYTES + b"\x00" * MAX_CHAT_IMAGE_BYTES,
                        "image/jpeg",
                    )
                },
            )
            assert big_img.status_code == 413

            # Valid image upload -> private key + presigned URL + WS broadcast
            img_res = await client.post(
                f"/api/v1/messages/{booking_id}/image",
                headers=cust_headers,
                files={"file": ("sink.png", PNG_BYTES, "image/png")},
                data={"caption": "Pipe under sink"},
            )
            assert img_res.status_code == 201
            img_body = img_res.json()
            assert img_body["message_type"] == "image"
            assert img_body["media_key"].startswith(f"chat-media/{booking_id}/")
            assert "expires_in=900" in img_body["media_url"]
            assert storage.get_object(img_body["media_key"]) is not None

            ev_img = await ws_helper.receive_until(
                lambda f: (
                    f.get("type") == "message.new"
                    and isinstance(f.get("message"), dict)
                    and f["message"].get("message_type") == "image"
                )
            )
            assert ev_img["message"]["media_url"] == img_body["media_url"]  # type: ignore[index]

            # Multi-tab presence: close customer tab 2 while tab 1 stays open -> still online
            await ws_cust_2.close()
            inbox_helper = await client.get(
                "/api/v1/messages/conversations", headers=helper_headers
            )
            assert inbox_helper.status_code == 200
            inbox_data = inbox_helper.json()
            assert inbox_data["total"] == 1
            conv_item = inbox_data["items"][0]
            assert conv_item["unread_count"] == 2  # WS text + image from customer
            assert conv_item["call_enabled"] is False
            assert conv_item["counterparty"]["call_enabled"] is False
            assert conv_item["counterparty"]["masked_phone"] == "234****0001"
            assert "2348077770001" not in json.dumps(inbox_data)
            assert conv_item["counterparty"]["is_online"] is True

            # Admin read-only dispute audit: does NOT mutate read_at and blocks writes
            admin_hist = await client.get(f"/api/v1/messages/{booking_id}", headers=admin_headers)
            assert admin_hist.status_code == 200
            admin_json = admin_hist.json()
            assert admin_json["is_writable"] is False
            assert admin_json["total"] == 3
            assert all(m["read_at"] is None for m in admin_json["items"])
            assert "2348077770001" not in json.dumps(admin_json)
            assert "2348077770002" not in json.dumps(admin_json)

            assert (
                await client.post(
                    f"/api/v1/messages/{booking_id}",
                    headers=admin_headers,
                    json={"content": "Admin note"},
                )
            ).status_code == 403
            assert (
                await client.post(f"/api/v1/messages/{booking_id}/read", headers=admin_headers)
            ).status_code == 403

            # Helper marks messages read -> marked_count=2, broadcasts message.read
            read_res = await client.post(
                f"/api/v1/messages/{booking_id}/read", headers=helper_headers
            )
            assert read_res.status_code == 200
            assert read_res.json()["marked_count"] == 2
            ev_read = await ws_cust_1.receive_until(lambda f: f.get("type") == "message.read")
            assert ev_read["marked_count"] == 2

    # After all customer & helper sockets close, presence becomes offline
    inbox_after = await client.get("/api/v1/messages/conversations", headers=helper_headers)
    assert inbox_after.json()["items"][0]["counterparty"]["is_online"] is False
    assert inbox_after.json()["items"][0]["last_message"]["message_type"] == "image"

    # History pagination: page=2&page_size=2 returns the 3rd message
    hist_p2 = await client.get(
        f"/api/v1/messages/{booking_id}?page=2&page_size=2", headers=cust_headers
    )
    assert hist_p2.status_code == 200
    assert hist_p2.json()["total"] == 3
    assert len(hist_p2.json()["items"]) == 1
    assert hist_p2.json()["items"][0]["message_type"] == "image"

    # Multi-conversation inbox ordering (most recent activity first) & pagination
    cat_res = await db.execute(select(ServiceCategory).where(ServiceCategory.slug == "plumbing"))
    category = cat_res.scalar_one()
    b2_res = await client.post(
        "/api/v1/bookings",
        headers=cust_headers,
        json={
            "category_id": str(category.id),
            "address": "15 Admiralty Way, Lekki",
            "latitude": 6.4478,
            "longitude": 3.4730,
            "urgency": "standard",
            "matching_mode": "auto",
            "scheduled_at": (datetime.now(UTC) + timedelta(days=2)).isoformat(),
        },
    )
    assert b2_res.status_code == 201
    booking2_id = b2_res.json()["id"]
    assert (
        await client.post(f"/api/v1/bookings/{booking2_id}/match", headers=cust_headers)
    ).status_code == 200
    assert (
        await client.post(f"/api/v1/bookings/{booking2_id}/accept", headers=helper_headers)
    ).status_code == 200
    assert (
        await client.post(
            f"/api/v1/messages/{booking2_id}",
            headers=cust_headers,
            json={"content": "Second booking latest"},
        )
    ).status_code == 201

    inbox_p1 = await client.get(
        "/api/v1/messages/conversations?page=1&page_size=1", headers=cust_headers
    )
    assert inbox_p1.status_code == 200
    assert inbox_p1.json()["total"] == 2
    assert len(inbox_p1.json()["items"]) == 1
    assert inbox_p1.json()["items"][0]["booking_id"] == booking2_id
    assert inbox_p1.json()["items"][0]["last_message"]["content"] == "Second booking latest"

    inbox_p2 = await client.get(
        "/api/v1/messages/conversations?page=2&page_size=1", headers=cust_headers
    )
    assert inbox_p2.status_code == 200
    assert inbox_p2.json()["total"] == 2
    assert len(inbox_p2.json()["items"]) == 1
    assert inbox_p2.json()["items"][0]["booking_id"] == booking_id


@pytest.mark.asyncio
async def test_completed_24h_grace_window_and_cancelled_booking_lock(
    integration_client: tuple[AsyncClient, AsyncSession, aioredis.Redis, InMemoryStorageBackend],
) -> None:
    """Verify completed_at + 24h window and immediate cancelled read-only lock."""
    client, db, redis, _ = integration_client

    cust_id, cust_headers, _, helper_headers, booking_id = await _setup_accepted_booking(
        client,
        db,
        redis,
        cust_phone="08088880001",
        cust_email="cust.grace@example.com",
        helper_phone="08088880002",
        helper_email="helper.grace@example.com",
    )

    # Fund escrow first -> en_route -> in_progress -> mark-done -> confirm
    booking_uuid = uuid.UUID(booking_id)
    booking_row = (await db.execute(select(Booking).where(Booking.id == booking_uuid))).scalar_one()
    db.add(
        Payment(
            booking_id=booking_row.id,
            customer_id=uuid.UUID(cust_id),
            reference=f"UH_TEST_{uuid.uuid4().hex[:10]}",
            provider="paystack",
            currency="NGN",
            amount_kobo=800000,
            customer_fee_kobo=22000,
            total_charged_kobo=822000,
            platform_commission_kobo=80000,
            helper_payout_kobo=720000,
            status="paid",
            paid_at=datetime.now(UTC),
        )
    )
    await db.commit()

    assert (
        await client.post(f"/api/v1/bookings/{booking_id}/en-route", headers=helper_headers)
    ).status_code == 200
    assert (
        await client.post(f"/api/v1/bookings/{booking_id}/start", headers=helper_headers)
    ).status_code == 200
    assert (
        await client.post(f"/api/v1/bookings/{booking_id}/mark-done", headers=helper_headers)
    ).status_code == 200

    # Chat stays writable during awaiting_confirmation window
    ok_awaiting = await client.post(
        f"/api/v1/messages/{booking_id}",
        headers=cust_headers,
        json={"content": "Looks great, confirming now!"},
    )
    assert ok_awaiting.status_code == 201

    confirm_res = await client.post(f"/api/v1/bookings/{booking_id}/confirm", headers=cust_headers)
    assert confirm_res.status_code == 200

    await db.refresh(booking_row)
    assert booking_row.completed_at is not None

    # Simulate T0 + 23h (with updated_at shifted far back to prove completed_at is the anchor)
    now = datetime.now(UTC)
    booking_row.completed_at = now - timedelta(hours=23)
    booking_row.updated_at = now - timedelta(hours=48)
    await db.commit()

    ok_23h = await client.post(
        f"/api/v1/messages/{booking_id}",
        headers=cust_headers,
        json={"content": "Thanks for the great work!"},
    )
    assert ok_23h.status_code == 201

    # Simulate T0 + 25h (with updated_at set to now to prove updated_at cannot extend the window)
    booking_row.completed_at = now - timedelta(hours=25)
    booking_row.updated_at = now
    await db.commit()

    locked_25h = await client.post(
        f"/api/v1/messages/{booking_id}",
        headers=cust_headers,
        json={"content": "Too late"},
    )
    assert locked_25h.status_code == 403
    assert locked_25h.json()["code"] == "MESSAGING_CONVERSATION_READ_ONLY"

    hist_25h = await client.get(f"/api/v1/messages/{booking_id}", headers=cust_headers)
    assert hist_25h.status_code == 200
    assert hist_25h.json()["is_writable"] is False
    assert hist_25h.json()["total"] == 2

    # Separate cancelled booking -> immediately read-only
    _, cust2_headers, _, _, cancel_booking_id = await _setup_accepted_booking(
        client,
        db,
        redis,
        cust_phone="08088880003",
        cust_email="cust.cancel@example.com",
        helper_phone="08088880004",
        helper_email="helper.cancel@example.com",
    )
    assert (
        await client.post(
            f"/api/v1/messages/{cancel_booking_id}",
            headers=cust2_headers,
            json={"content": "Before cancel"},
        )
    ).status_code == 201
    assert (
        await client.post(
            f"/api/v1/bookings/{cancel_booking_id}/cancel",
            headers=cust2_headers,
            json={"reason": "Changed plans"},
        )
    ).status_code == 200

    locked_cancel = await client.post(
        f"/api/v1/messages/{cancel_booking_id}",
        headers=cust2_headers,
        json={"content": "After cancel"},
    )
    assert locked_cancel.status_code == 403
    assert locked_cancel.json()["code"] == "MESSAGING_CONVERSATION_READ_ONLY"

    hist_cancel = await client.get(f"/api/v1/messages/{cancel_booking_id}", headers=cust2_headers)
    assert hist_cancel.status_code == 200
    assert hist_cancel.json()["is_writable"] is False
    assert hist_cancel.json()["total"] == 1

    # WS typing on cancelled (read-only) booking emits MESSAGING_CONVERSATION_READ_ONLY
    t_cancel = (await client.post("/api/v1/messages/ws-ticket", headers=cust2_headers)).json()[
        "ticket"
    ]
    async with _ASGIWebSocketClient(
        app, f"/api/v1/messages/ws/{cancel_booking_id}", f"ticket={t_cancel}"
    ) as ws_ro:
        await ws_ro.send_json({"type": "typing", "is_typing": True})
        ro_err = await ws_ro.receive_until(lambda f: f.get("type") == "error")
        assert ro_err["code"] == "MESSAGING_CONVERSATION_READ_ONLY"

    # 7-day inbox auto-archive: completed > 7 days ago is hidden from default inbox,
    # returned with is_archived=True when include_archived=true, and still readable directly.
    booking_row.completed_at = now - timedelta(days=8)
    await db.commit()

    inbox_default = await client.get("/api/v1/messages/conversations", headers=cust_headers)
    assert inbox_default.status_code == 200
    assert inbox_default.json()["total"] == 0
    assert inbox_default.json()["items"] == []

    inbox_archived = await client.get(
        "/api/v1/messages/conversations?include_archived=true", headers=cust_headers
    )
    assert inbox_archived.status_code == 200
    assert inbox_archived.json()["total"] == 1
    assert inbox_archived.json()["items"][0]["booking_id"] == booking_id
    assert inbox_archived.json()["items"][0]["is_archived"] is True

    # Messages persist in DB and remain readable from Booking Detail after archival
    hist_archived = await client.get(f"/api/v1/messages/{booking_id}", headers=cust_headers)
    assert hist_archived.status_code == 200
    assert hist_archived.json()["is_writable"] is False
    assert hist_archived.json()["total"] == 2

    # Same for cancelled booking > 7 days ago
    cancel_row = (
        await db.execute(select(Booking).where(Booking.id == uuid.UUID(cancel_booking_id)))
    ).scalar_one()
    cancel_row.updated_at = now - timedelta(days=8)
    await db.commit()

    cancel_inbox_default = await client.get("/api/v1/messages/conversations", headers=cust2_headers)
    assert cancel_inbox_default.status_code == 200
    assert cancel_inbox_default.json()["total"] == 0

    cancel_inbox_archived = await client.get(
        "/api/v1/messages/conversations?include_archived=true", headers=cust2_headers
    )
    assert cancel_inbox_archived.status_code == 200
    assert cancel_inbox_archived.json()["total"] == 1
    assert cancel_inbox_archived.json()["items"][0]["is_archived"] is True
