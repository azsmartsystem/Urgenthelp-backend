# 🚀 UrgentHelp BACKEND — PROJECT TRACKER

**Developer:** Backend Dev, Patrick Okafor
**Client:** UrgentHelp
**Contract Start:** October 1, 2026
**Contract End:** December 31, 2026 (13 weeks)
**Daily Commitment:** ~4 hours/day (AI-assisted)

---

## MILESTONE OVERVIEW

### M1: Foundation & Core API

**Status:** 🔄 IN PROGRESS
**Deadline:** November 1, 2026 (4 weeks)
**Deliverable:** Admin can log in, see registered users, manage categories. Auth fully working.

### M2: Core Booking Flow + Payments

**Status:** 🔄 IN PROGRESS *(Backend E2E & Docs complete — live provider smoke test + demo video pending)*
**Deadline:** December 1, 2026 (4 weeks)
**Deliverable:** Customer can create booking, match with helper, chat, and pay end-to-end.

### M3: Polish, Identity Verification & Deployment

**Status:** 🔄 IN PROGRESS *(Week 9 Location/Escrow/Helper Dashboard/Disputes/Sweeps complete)*
**Deadline:** December 31, 2026 (4 weeks)
**Deliverable:** UAT-ready platform deployed to production with monitoring.

---

## MONTH 1: FOUNDATION (Oct 1 – Nov 1)

> **Goal:** Client can log in to admin panel, see registered users, and manage service categories. All auth flows working.

---

### Week 1: Oct 1–7 — Setup & Auth Foundation

**Focus:** Project bootstrap + Registration + OTP Login

#### 🎯 Tasks 001

- [x] **Project Bootstrap** *(Done — Sep 30)*
  - [x] uv + FastAPI project scaffold
  - [x] Modular monolith structure (`app/modules/`, `app/engines/`, `app/core/`)
  - [x] pyproject.toml with all dependencies
  - [x] `.env.example` with all required variables
  - [x] Gunicorn production config
  - [x] pre-commit hooks (ruff + mypy + conventional commits)
  - [x] Git repo initialised + remote added
  - **Est. Time:** 4h | **Blocker?** ❌ None

- [x] **Database Setup** *(Done — Oct 4)*
  - [x] PostgreSQL running locally (Docker or native)
  - [x] Alembic initialised (`alembic.ini`, `script.py.mako`, `env.py`)
  - [x] First migration: `users` table
  - [x] `uv run alembic upgrade head` — confirm table created
  - **Est. Time:** 3h | **Blocker?** ❌ None

- [x] **Auth — Registration Endpoint** `POST /api/v1/auth/register` *(Done — Oct 7)*
  - [x] Implement `AuthService.register()` — hash password (bcrypt), persist `User`
  - [x] Return access + refresh JWT pair
  - [x] Handle `PhoneAlreadyRegisteredError` and `EmailAlreadyRegisteredError`
  - [x] Write `test_service.py` tests
  - **Est. Time:** 4h | **Blocker?** ❌ None

- [x] **Auth — Password Login** `POST /api/v1/auth/login` *(Done — Oct 7)*
  - [x] Implement `AuthService.login()` — verify bcrypt password hash
  - [x] Return access + refresh JWT pair
  - [x] Handle `InvalidCredentialsError` and `InactiveUserError`
  - [x] Write tests
  - **Est. Time:** 2h | **Blocker?** ❌ None

- [x] **Auth — OTP Send/Verify** `POST /api/v1/auth/otp/send` + `/verify` *(Done — Oct 7)*
  - [x] Generate 6-digit OTP, store in Redis with 10min TTL
  - [x] Verify OTP, return JWT pair on success, invalidate OTP in Redis
  - [x] Handle `OTPExpiredError` and `InvalidOTPError`
  - [x] Write tests
  - **Est. Time:** 5h | **Blocker?** ❌ None

- [x] **Auth — Token Refresh** `POST /api/v1/auth/refresh` *(Done — Oct 7)*
  - [x] Decode refresh token, issue new access + refresh token pair
  - [x] Invalidate old refresh token (Redis blacklist)
  - [x] Write tests
  - **Est. Time:** 2h | **Blocker?** ❌ None

- [x] **Nigerian Phone Normalization & DB Constraint** *(Done — Oct 8)*
  - [x] Auto-convert `08...`, `234...`, `+234...`, formatted strings to `234XXXXXXXXXX`
  - [x] Pydantic `NigerianPhone` type validator across all auth request schemas
  - [x] PostgreSQL CHECK constraint `ck_users_phone_format` on `users.phone`
  - [x] Alembic migration `26db6f25013c`
  - [x] Unit & integration tests (70 passed, 92.88% coverage)
  - **Est. Time:** 2h | **Blocker?** ❌ None

- [x] **Email Channel — Schema** *(Done — Oct 4)*
  - [x] `users.email` (nullable, unique, not a login identifier)
  - [x] `users.email_verified_at` (only verified emails may receive reset links)
  - [x] `notification_preferences` table (user, channel, event type, enabled)
  - [x] Email settings in `Settings` and `.env.example`
  - **Est. Time:** 2h | **Blocker?** ❌ None

- [x] **Email Channel — Verification** `POST /api/v1/users/me/email` + `/email/verify` *(Done — Nov 1)*
  - [x] Accept optional email at registration (`EmailStr`)
  - [x] Send single-use verification code (`email_otp:{user_id}` in Redis, 24h TTL)
  - [x] Set `email_verified_at` on success; keep previous verified until new OTP is verified
  - [x] Integrate email provider protocol and mock provider (log-only in dev/test)
  - [x] Write unit & integration tests (100% coverage on UserService)
  - **Est. Time:** 5h | **Blocker?** ❌ None

- [x] **Account Recovery (tiered)** `POST /api/v1/auth/password/forgot` + `/reset` *(Done — Nov 5)*
  - [x] Verified email on file: send reset link (default)
  - [x] No verified email: SMS OTP to registered phone (fallback)
  - [x] Neither available: manual admin recovery via ID verification
  - [x] Identical response whether or not the account exists (no enumeration)
  - [x] Single-use random token, hash stored in Redis, 30 min TTL (not a JWT)
  - [x] Revoke all refresh tokens after a successful reset
  - [x] Rate limit per phone, email and IP
  - [x] Write tests
  - **Est. Time:** 6h | **Blocker?** ❌ None

- [x] **Notification Preferences** `GET/PUT /api/v1/notifications/preferences` *(Done — Nov 17)*
  - [x] List and update per-channel, per-event opt-ins
  - [x] Transactional events (reset, security, receipts) are never opt-out
  - [x] Write tests
  - **Est. Time:** 3h | **Blocker?** ❌ None

**Week 1 Goals:**

- [x] User can register with phone + password
- [x] User can request and verify OTP
- [x] JWT pair returned correctly
- [x] All auth tests passing (92% coverage, strict mypy clean)

---

### Week 2: Oct 8–14 — User & Helper Profiles

**Focus:** Profile management (single model, role-based views)

#### 🎯 Tasks 002

- [x] **Migration: `helper_profiles` extension fields** *(Done — Nov 19)*
  - [x] `helper_profiles` + `helper_categories` FK join table + `identity_verifications` (service radius, availability schedule, bio, certifications)
  - [x] Alembic migration (`20261119_9b4e1c2f7a11`)
  - **Est. Time:** 2h | **Blocker?** ❌ None

- [x] **Users Module** — `GET/PUT /api/v1/users/me` *(Done — Nov 18)*
  - [x] `UserService.get_me()` — fetch authenticated user profile
  - [x] `UserService.update_profile()` — update name, photo, address
  - [x] Profile photo upload (`StorageBackend` Protocol: local/S3)
  - [x] Write tests
  - **Est. Time:** 4h | **Blocker?** ❌ None

- [x] **Helpers Module** — `GET/PUT /api/v1/helpers/me` + `GET /api/v1/helpers/nearby` *(Done — Nov 19)*
  - [x] `HelperService.update_helper_profile()` — skills (`category_ids`), availability, radius, bio, certifications
  - [x] `HelperService.get_helpers_nearby()` — shared `core/geo.py` bounding-box + Haversine geospatial query
  - [x] Write tests
  - **Est. Time:** 5h | **Blocker?** ❌ None

- [x] **Service Categories Module** — `GET /api/v1/categories` *(Done — Nov 18)*
  - [x] `CategoryService.list_categories()` — return all active categories
  - [x] Migration: `service_categories` table
  - [x] Seed canonical PRD categories (`20261118_7c4a9e1b2d08`)
  - [x] Write tests
  - **Est. Time:** 3h | **Blocker?** ❌ None

- [x] **Identity Verification — Upload** `POST /api/v1/users/verify-identity` *(Done — Nov 19)*
  - [x] Accept government ID upload (jpg/png/pdf, max 5MB, magic-byte validated)
  - [x] Store via `StorageBackend` (`identity-docs/<user-id>/<uuid>.<ext>`)
  - [x] Set `is_id_verified = False`, create `pending` `IdentityVerification` record for admin review
  - [x] Write tests
  - **Est. Time:** 3h | **Blocker?** ❌ None

**Week 2 Goals:**

- [x] Customer and Helper can update their profiles
- [x] Helper can set skills, radius, and availability
- [x] Categories API returns the canonical PRD categories
- [x] ID document upload working

---

### Week 3: Oct 15–21 — Booking Lifecycle + Matching

**Focus:** Create a booking, match a helper, state machine

#### 🎯 Tasks 003

- [x] **Migration: `bookings` lifecycle fields + `booking_offers` table** *(Done — Nov 22)*
  - [x] All fields: status, urgency, duration_hours, matching_mode, location, notes, prices (min/recommended/max/agreed), cancellation metadata, customer_id, helper_id, category_id
  - [x] `booking_offers` table + PostgreSQL partial unique index `uq_bookings_active_helper` (1 active job per helper)
  - [x] Alembic migration (`20261122_c3e5f0a2d409`)
  - **Est. Time:** 1h | **Blocker?** ❌ None

- [x] **Bookings Module — Create** `POST /api/v1/bookings` *(Done — Nov 22)*
  - [x] `BookingService.create_booking()` — validate category, calculate price via `engines.pricing` using DB `ServiceCategory.base_price_ngn` (`distance_km=0.0`)
  - [x] Return recommended price range to customer
  - [x] Write tests
  - **Est. Time:** 4h | **Blocker?** ❌ None

- [x] **Bookings Module — Matching** `POST /api/v1/bookings/{id}/match` + `/select-helper` *(Done — Nov 22)*
  - [x] `BookingService.match_helpers()` — query available non-busy helpers within each helper's `service_radius_km`, run `engines.matching.rank_helpers()`
  - [x] Dual mode: `auto` broadcasts to top-3 ranked helpers (FCM `MockPushProvider` stub, first-to-accept) and transitions `requested → matched`; `manual` returns ranked candidates (with optional `include_busy=true` sorted last) for `POST /bookings/{id}/select-helper`
  - [x] `GET /api/v1/helpers/nearby` exposes `is_busy` flag sorted strictly after available helpers
  - [x] Write tests including `NoAvailableHelpersError` and `HelperBusyError`
  - **Est. Time:** 5h | **Blocker?** ❌ None

- [x] **Bookings Module — State Transitions** *(Done — Nov 22)*
  - [x] `POST /api/v1/bookings/{id}/accept` → `matched → accepted` (row-locked `FOR UPDATE`, supersedes other pending offers)
  - [x] `POST /api/v1/bookings/{id}/decline` → declines offer (reverts `matched → requested` when no pending offers remain)
  - [x] `POST /api/v1/bookings/{id}/en-route` → `accepted → en_route`
  - [x] `POST /api/v1/bookings/{id}/start` → `en_route → in_progress`
  - [x] `POST /api/v1/bookings/{id}/complete` → `in_progress → completed` (increments `completed_jobs_count`)
  - [x] `POST /api/v1/bookings/{id}/cancel` — cancel from valid states (`requested`, `matched`, `accepted`)
  - [x] Enforce `booking.can_transition_to()` on every update
  - [x] Write state machine tests
  - **Est. Time:** 5h | **Blocker?** ❌ None

- [x] **Bookings Module — List/Get** *(Done — Nov 22)*
  - [x] `GET /api/v1/bookings` — customer's booking history (paginated)
  - [x] `GET /api/v1/bookings/{id}` — booking detail
  - [x] `GET /api/v1/helpers/me/bookings` — helper's job queue (assigned jobs + pending offers)
  - **Est. Time:** 2h | **Blocker?** ❌ None

**Week 3 Goals:**

- [x] Full booking lifecycle working end-to-end (create → match → accept → en_route → start → complete)
- [x] State machine enforced — invalid transitions return typed errors
- [x] AI Matching engine integrated and returning ranked helpers (auto + manual modes)

---

### Week 4: Oct 22–31 — Admin Dashboard APIs

**Focus:** Admin can see and manage everything

#### 🎯 Tasks

- [x] **Admin — User Management** *(Done — Nov 29)*
  - [x] `GET /api/v1/admin/users` — list all users, filter by role/status (paginated)
  - [x] `GET /api/v1/admin/users/{id}` — full user detail
  - [x] `POST /api/v1/admin/users/{id}/suspend` — suspend account (expires pending offers, drains in-flight bookings)
  - [x] `POST /api/v1/admin/users/{id}/activate` — reactivate
  - **Est. Time:** 4h | **Blocker?** ❌ None

- [x] **Admin — Identity Verification Queue** *(Done — Nov 29)*
  - [x] `GET /api/v1/admin/verifications` — pending ID reviews (with presigned document URLs)
  - [x] `POST /api/v1/admin/verifications/{id}/approve`
  - [x] `POST /api/v1/admin/verifications/{id}/reject`
  - [x] Approved → sets `is_id_verified = True`, sends verified-email notification
  - **Est. Time:** 3h | **Blocker?** ❌ None

- [x] **Admin — Category Management** *(Done — Nov 29)*
  - [x] `GET /api/v1/admin/categories` — list all categories (including soft-deleted)
  - [x] `POST /api/v1/admin/categories` — create new category
  - [x] `PUT /api/v1/admin/categories/{id}` — update (name, base price, active)
  - [x] `DELETE /api/v1/admin/categories/{id}` — soft delete
  - **Est. Time:** 3h | **Blocker?** ❌ None

- [x] **Admin — Bookings Overview** *(Done — Nov 29)*
  - [x] `GET /api/v1/admin/bookings` — all bookings, filter by status/date/category
  - [x] `GET /api/v1/admin/bookings/stats` — count by status, rolling 7-day this week vs last week
  - **Est. Time:** 3h | **Blocker?** ❌ None

- [ ] **M1 Review Prep**
  - [x] Run `uv run pytest --cov` — confirm ≥80% coverage
  - [x] Run `uv run mypy app/` — confirm zero errors
  - [ ] Test all endpoints via `/docs` Swagger UI
  - [ ] Record short Loom demo for client
  - **Est. Time:** 4h | **Blocker?** ❌ None

**Week 4 Goals:**

- [x] Admin can see all users, approve ID verifications, manage categories
- [ ] M1 demo video recorded
- [x] Test coverage ≥80%, mypy clean

---

## MONTH 2: CORE FEATURES (Nov 3 – Dec 1)

> **Goal:** End-to-end booking flow working. Customer books → matches helper → chats → pays directly via Paystack escrow → 90/10 split settlement.

---

### Week 5: Nov 3–9 — Direct Per-Booking Escrow Payments & Payouts

**Focus:** Paystack per-booking checkout (customer-borne fee), helper NUBAN verification, 90/10 transfer settlement (aligned with `PAYMENT_OPERATIONS_REPORT.md` — no stored-value customer wallet)

#### 🎯 Tasks 004

- [x] **Migration: `payments`, `payouts`, and `helper_profiles` bank fields** *(Done — Nov 29)*
  - [x] `payments`: integer kobo ledger (`amount_kobo`, `customer_fee_kobo`, `total_charged_kobo`, `platform_commission_kobo`, `helper_payout_kobo`), partial unique paid index `uq_payments_paid_booking`
  - [x] `payouts`: 90% transfer tracking (`recipient_code`, `transfer_reference`, `transfer_code`, `status`, `settled_at`)
  - [x] `helper_profiles`: `bank_code`, `bank_name`, `account_number_last4`, `account_name`, `paystack_recipient_code`
  - [x] Alembic migration (`20261129_e5a7b2c4f618`)
  - **Est. Time:** 2h | **Blocker?** ❌ None

- [x] **Helper Bank Verification & Banks List** `GET /api/v1/payments/banks` + `GET/PUT /api/v1/helpers/me/bank-account` *(Done — Nov 29)*
  - [x] `PaymentGateway` Protocol (`PaystackGateway` + `MockPaymentGateway`)
  - [x] Resolve Nigerian NUBAN via Paystack and create Transfer Recipient
  - [x] Require verified bank account (`paystack_recipient_code`) before helper can accept bookings (`HelperPayoutAccountRequiredError`)
  - **Est. Time:** 4h | **Blocker?** ❌ None

- [x] **Paystack — Initiate Payment** `POST /api/v1/payments/initiate` *(Done — Nov 29)*
  - [x] Allow payment while booking is `accepted`, `en_route`, or `in_progress`
  - [x] Gross-up Paystack checkout fee (1.5% + ₦100, waived < ₦2,500, capped at ₦2,000) in integer kobo so customer bears checkout fee
  - [x] Return `authorization_url` and kobo/NGN breakdown; `TypeGuard` payload narrowing
  - **Est. Time:** 4h | **Blocker?** ⚠️ Paystack live/test secret key for real checkout
- [x] **Paystack — Webhook Handler** `POST /api/v1/payments/webhook` *(Done — Nov 29)*
  - [x] Verify `x-paystack-signature` HMAC-SHA512 (`hmac.compare_digest`) — reject 401 if invalid
  - [x] Idempotently handle `charge.success` (mark payment `paid`), `transfer.success`/`transfer.failed`/`transfer.reversed` (settle/fail payout), and `refund.processed`
  - [x] Write unit + integration tests for signature verification and webhook idempotency
  - **Est. Time:** 4h | **Blocker?** ❌ None

- [x] **Booking Completion Gate, 90/10 Payout & Auto-Refund** *(Done — Nov 29)*
  - [x] Gate `POST /api/v1/bookings/{id}/complete` on `paid` payment (`402 PaymentRequiredError`)
  - [x] Retain 10% commission (UrgentHelp absorbs bank transfer fee) and initiate 90% Paystack transfer on completion
  - [x] Auto-refund paid booking on cancellation (`accepted → cancelled`)
  - [x] `GET /api/v1/payments/bookings/{booking_id}` + `GET /api/v1/payments/payouts`
  - **Est. Time:** 4h | **Blocker?** ❌ None

**Week 5 Goals:**

- [x] Helper verifies Nigerian bank account before accepting bookings
- [x] Customer pays via Paystack (bearing checkout fee) before completion
- [x] 90/10 split settlement & auto-refund working end-to-end without stored-value wallet

---

### Week 6: Nov 10–16 — Real-time Messaging

**Focus:** In-app chat via WebSockets

#### Tasks 005

- [x] **Migration: `conversations` + `messages` tables** *(Done — Dec 1)*
  - [x] Conversation linked to booking_id (1-to-1 per booking) + `bookings.completed_at` for 24h post-completion grace window
  - [x] Message: sender_id, content, type (`text|image`), media_key, read_at
  - [x] Alembic migration (`20261201_f6b8c3d5e729`)
  - **Est. Time:** 2h | **Blocker?** ❌ None

- [x] **WebSocket Connection Manager** *(Done — Dec 1)*
  - [x] `ConnectionManager` class — local WS rooms + Redis Pub/Sub (`chat:booking:{booking_id}`) multi-worker fan-out + Redis TTL presence (`presence:user:{user_id}:{conn_id}`, 60s TTL refreshed on `ping`)
  - [x] `WS /api/v1/messages/ws/{booking_id}` — WS endpoint
  - [x] Authenticate via single-use 30s Redis `GETDEL` ticket (`POST /api/v1/messages/ws-ticket`)
  - **Est. Time:** 4h | **Blocker?** ❌ None

- [x] **Messaging Service** *(Done — Dec 1; 7-day archive added Dec 17)*
  - [x] `MessagingService.send_text_message()` & `send_image_message()` (private `chat-media/` storage + 15-min presigned URLs) — persist + broadcast
  - [x] `MessagingService.get_history()` & `list_conversations()` — paginated history & inbox with masked counterparty phones (`call_enabled: false`), 7-day auto-archive (`?include_archived=false`, `is_archived` flag, indefinite DB persistence), and read-only admin dispute audit
  - [x] Mark messages as read (`POST /api/v1/messages/{booking_id}/read` & WS `message.read`)
  - [x] Write unit + Postgres/Redis integration tests
  - **Est. Time:** 4h | **Blocker?** ❌ None

- [x] **HTTP Fallback Endpoints** *(Done — Dec 1; updated Dec 17)*
  - [x] `GET /api/v1/messages/conversations` — paginated inbox (`?include_archived=false` default, auto-archives closed bookings after 7 days)
  - [x] `GET /api/v1/messages/{booking_id}` — message history
  - [x] `POST /api/v1/messages/{booking_id}` — send text (non-WS fallback)
  - [x] `POST /api/v1/messages/{booking_id}/image` — image upload
  - **Est. Time:** 2h | **Blocker?** ❌ None

**Week 6 Goals:**

- [x] Two users can exchange messages in real-time via WebSocket
- [x] Message history persisted and retrievable
- [x] Works with REST fallbacks, media attachments, presence, and read-only post-completion/cancellation locks

---

### Week 7: Nov 17–23 — Notifications + Reviews

**Focus:** Firebase push notifications + post-booking ratings

#### 🎯 Tasks 006

- [x] **Firebase FCM Setup** *(Done — Dec 18)*
  - [x] `FCMPushProvider` wrapping FCM Admin SDK via `asyncio.to_thread` + dead-token pruning on `UnregisteredError` (`PUSH_PROVIDER=mock|fcm`)
  - [x] Multi-device `push_tokens` table (`web|android|ios`) + `PUT/DELETE /api/v1/users/me/fcm-token` & `GET /api/v1/notifications/push-tokens`
  - [x] Send on: booking matched/offer, helper accepted, InDrive counter-offer, payment received, booking completed, offline chat message received (Redis presence check), review received
  - **Est. Time:** 4h | **Blocker?** ⚠️ Firebase project + service account JSON (for live `PUSH_PROVIDER=fcm`)

- [x] **In-App Notification Store & Live SSE** *(Done — Dec 18)*
  - [x] `GET /api/v1/notifications` — paginated inbox with `unread_only` filter and `unread_count` badge
  - [x] `POST /api/v1/notifications/{id}/read` & `POST /api/v1/notifications/read-all`
  - [x] `POST /api/v1/notifications/stream-ticket` + `GET /api/v1/notifications/stream` (SSE over Redis Pub/Sub, single-use 30s ticket, `X-Accel-Buffering: no`, 25s heartbeats)
  - **Est. Time:** 2h | **Blocker?** ❌ None

- [x] **Reviews Module** *(Done — Dec 18)*
  - [x] `POST /api/v1/reviews` — immutable customer → helper rating (1–5) + comment within 14-day post-completion window
  - [x] Prevent reviewing before completion; prevent double review (`uq_reviews_booking_reviewer`)
  - [x] `GET /api/v1/helpers/{id}/reviews` — helper's public review list + aggregate rating
  - [x] Trigger `calculate_trust_score()` and update `HelperProfile.avg_rating` + `User.trust_score` after each review submission
  - [x] Write tests
  - **Est. Time:** 4h | **Blocker?** ❌ None

**Week 7 Goals:**

- [x] Push notification + in-app + SSE architecture wired across booking, payment, chat, and review events
- [x] Customer can rate and review after job completion (14-day window)
- [x] Trust score updates automatically post-review

---

### Week 8: Nov 24 – Dec 1 — Integration, Tests & M2 Review

**Focus:** Wire everything together, polish, test

#### 🎯 Tasks 007

- [x] **End-to-End Flow Test** *(Done — Dec 20)*
  - [x] Register & verify customer + helper (canonical Nigerian phone, JWT pair, FCM tokens)
  - [x] Full cross-module Postgres + Redis E2E (`tests/integration/test_m2_e2e.py`): KYC + admin approval → NUBAN bank verify → create booking (AI pricing) → AI matching → InDrive ±30% counter-offer haggle → real-time WS chat & offline-only FCM push suppression → `en_route` → `start` → `402` unpaid escrow gate → Paystack checkout (at agreed price + grossed-up fee) & signed HMAC-SHA512 webhooks → `complete` → 90/10 split payout settlement → 5-star review & trust score update → notification inbox + admin stats
  - [x] Paid-booking cancellation branch (`accepted → cancelled`) verifying automatic Paystack refund, `refund.processed` webhook, and read-only chat lock
  - **Est. Time:** 6h | **Blocker?** ❌ None

- [ ] **Fraud Engine Integration** *(Deferred to Week 10 Security Hardening — see `design_decisions/ARCH-002-deferring-fraud-engine-and-deterministic-m2-e2e.md`)*
  - [ ] Refactor `fraud.py` to event-scoped checks with minimum sample floors and shadow-mode logging alongside Redis rate limiting
  - [ ] Auto-suspend only on confirmed critical abuse; expose admin audit feed
  - **Est. Time:** 3h | **Blocker?** ❌ None

- [x] **API Documentation Polish** *(Done — Dec 20)*
  - [x] Removed obsolete `/api/v1/wallet` placeholder stub and unused `InsufficientWalletBalanceError`
  - [x] Added shared `ErrorResponse` + `error_responses()` map, concise summaries, and OpenAPI tags across all 12 routers + realistic Nigerian request examples
  - [x] Regenerated `backend/UrgentHelp.postman_collection.json` (80 requests across 13 folders) directly from FastAPI's OpenAPI schema
  - **Est. Time:** 3h | **Blocker?** ❌ None

- [ ] **M2 Review Prep**
  - [x] Full test run: `uv run pytest --cov` ≥ 80% *(95%+ coverage, all unit + Postgres/Redis integration tests passing)*
  - [x] mypy strict clean: `uv run mypy` *(125 files, zero errors)* + `ruff check` & `ruff format` clean
  - [ ] Run manual live smoke test with real Twilio, Paystack, and Firebase FCM accounts
  - [ ] Record end-to-end demo video
  - [x] Update this tracker
  - **Est. Time:** 4h | **Blocker?** ❌ None

**Week 8 Goals:**

- [x] Complete booking lifecycle working end-to-end, tested
- [ ] Demo video recorded for M2 submission

---

## MONTH 3: POLISH & LAUNCH (Dec 3 – Dec 31)

> **Goal:** UAT-ready, deployed, monitored, documented. Client can run independently.

---

### Week 9: Dec 3–9 — Location Tracking + Helper App APIs

**Focus:** GPS status updates, helper-side endpoints, two-step escrow confirmation, disputes & lightweight DB sweeps *(see `design_decisions/PAY-002-two-step-escrow-confirmation-price-locked-rematch-and-db-sweeps.md`)*

#### 🎯 Tasks 008

- [x] **Location Tracking & Lifecycle Timestamps** *(Done — Dec 22)*
  - [x] Kept existing live WebSocket GPS + OSRM routing in `app/modules/tracking/` as single source of truth
  - [x] Added optional `{ latitude, longitude }` body on `POST /api/v1/bookings/{id}/en-route` (seeding Redis tracking state) and `POST /api/v1/bookings/{id}/start`
  - [x] Added lifecycle timestamps (`accepted_at`, `en_route_at`, `started_at`, `helper_completed_at`, `auto_confirmed`, nudge timestamps) via Alembic migration `20261222_c9e1f6a8b052`
  - **Est. Time:** 3h | **Blocker?** ❌ None

- [x] **Helper Dashboard APIs & UI Wiring** *(Done — Dec 22)*
  - [x] `GET /api/v1/helpers/me/earnings` — WAT (`Africa/Lagos`) `today`, `this_week`, `this_month`, `all_time` + locked `awaiting_confirmation` escrow balance (wired in `HelperHome.tsx` & `HelperEarnings.tsx`)
  - [x] `GET /api/v1/helpers/me/stats` — `avg_rating`, `reviews_count`, `completed_jobs_count`, `trust_score`, honest `on_time_rate` (`null` until timestamped jobs exist; wired in `HelperProfilePage.tsx`)
  - [x] `PUT /api/v1/helpers/me/availability` — dedicated online/offline toggle (wired in `HelperHome.tsx`, fixed `/helper/payout` link)
  - **Est. Time:** 4h | **Blocker?** ❌ None

- [x] **Dispute Flow & Admin Resolution Queue** *(Done — Dec 22)*
  - [x] Dedicated `booking_disputes` table (`status`: `open | resolved_completed | resolved_cancelled`, `reason`, `details`, `evidence_photo_keys`, `resolution_notes`)
  - [x] `POST /api/v1/bookings/{id}/dispute`, `POST /api/v1/bookings/{id}/dispute/evidence` (up to 4 images via `StorageBackend`), and `GET /api/v1/bookings/{id}/dispute` (valid from `in_progress` or `awaiting_confirmation`)
  - [x] `GET /api/v1/admin/disputes` + `POST /api/v1/admin/disputes/{id}/resolve` (`release_to_helper` → `completed` + 90% payout; `refund_customer` → `cancelled` + Paystack refund)
  - [x] Wired `ReportProblem.tsx` + new Admin Console `Disputes` screen
  - **Est. Time:** 3h | **Blocker?** ❌ None

- [x] **Two-Step Escrow Confirmation & Booking Lifecycle Safeguards** *(Done — Dec 22)*
  - [x] Moved hard `402 PAYMENT_REQUIRED` escrow gate to `POST /api/v1/bookings/{id}/en-route` so helpers never burn transport fare unpaid (`HelperJobWon.tsx` & `Tracking.tsx` & `ReviewAndPay.tsx` wired)
  - [x] Replaced `/complete` with `POST /api/v1/bookings/{id}/mark-done` (`in_progress → awaiting_confirmation`, freeing helper immediately from `uq_bookings_active_helper`) + `POST /api/v1/bookings/{id}/confirm` (`awaiting_confirmation → completed` + instant 90/10 Paystack payout)
  - [x] Penalty-free `POST /api/v1/bookings/{id}/no-show-rematch` past `+30 min` grace: marks absent helper `no_show`, carries over paid escrow at a locked price (blocks `counter_offer` with `409`), customer can still cancel for full Paystack refund
  - [x] Lightweight idempotent DB-driven periodic sweep (`app/tasks/sweep.py`, `uv run python -m app.tasks.sweep` with `FOR UPDATE SKIP LOCKED` over Celery Beat): 12h auto-settle, 30m unpaid `accepted` expiry, `+20m` stale `accepted` nudge, `duration_hours + 2h` stale `in_progress` nudge
  - **Est. Time:** 4h | **Blocker?** ❌ None

**Week 9 Goals:**

- [x] Live WS tracking preserved with optional coords on `/en-route` & `/start`
- [x] Helper WAT earnings, real stats, and availability toggle working end-to-end
- [x] Dispute flow + Admin Disputes resolution queue implemented
- [x] Two-step escrow confirmation, 12h auto-settle, price-locked no-show rematch, and DB-driven periodic sweeps active

---

### Week 10: Dec 10–16 — Security Hardening + Rate Limiting

**Focus:** Make it production-safe

#### 🎯 Tasks 010

- [ ] **Rate Limiting**
  - [x] OTP endpoints: 3 requests per phone per 10 minutes (Redis counter)
  - [ ] Auth endpoints: 10 requests per IP per minute
  - [ ] Implement via FastAPI middleware using Redis
  - **Est. Time:** 4h | **Blocker?** ❌ None

- [ ] **Fraud Engine Integration (`run_fraud_check()`)** *(Moved from Week 8 — see `design_decisions/ARCH-002-deferring-fraud-engine-and-deterministic-m2-e2e.md`)*
  - [ ] Refactor `app/engines/fraud.py` to event-scoped rules with minimum sample floors (remove `<24h` new-account hard block)
  - [ ] Wire `run_fraud_check()` in shadow mode on registration, booking creation, payment failures, cancellations, reviews, and GPS pings
  - [ ] Persist `fraud_events` audit log + `GET /api/v1/admin/fraud-events` dashboard endpoint; auto-suspend only on confirmed critical abuse
  - **Est. Time:** 3h | **Blocker?** ❌ None

- [ ] **Input Sanitisation Review**
  - [ ] Audit all `str` fields for max_length constraints
  - [ ] Confirm all file upload endpoints validate MIME type + file size
  - [ ] SQL injection: confirm all queries use ORM (no raw SQL)
  - **Est. Time:** 3h | **Blocker?** ❌ None

- [ ] **Sentry Integration**
  - [ ] Add Sentry DSN to `.env`
  - [ ] Verify unhandled exceptions appear in Sentry dashboard
  - [ ] Set environment and release tags
  - **Est. Time:** 2h | **Blocker?** ❌ None

- [ ] **Secrets Audit**
  - [ ] Confirm `.env` is in `.gitignore` (it is ✅)
  - [ ] Rotate all test keys before production deployment
  - [ ] Verify no secrets in git history
  - **Est. Time:** 2h | **Blocker?** ❌ None

**Week 10 Goals:**

- [ ] OTP brute-force protected
- [ ] Fraud engine (`run_fraud_check()`) wired in shadow mode with event-scoped rules
- [ ] Sentry capturing errors in staging
- [ ] Security audit complete

---

### Week 11: Dec 17–23 — Staging Deployment + Load Testing

**Focus:** Get it running on a real server

#### 🎯 Tasks 011

- [ ] **Choose & Configure Cloud Provider**
  - [ ] Recommended: Railway (fast) or AWS EC2 (more control)
  - [ ] Set up staging environment (separate from prod)
  - [ ] Configure env vars in server environment (never upload .env file)
  - **Est. Time:** 4h | **Blocker?** ⚠️ Server access / billing

- [ ] **Database on Cloud**
  - [ ] Provision managed PostgreSQL (Railway Postgres / AWS RDS / Supabase)
  - [ ] Run `uv run alembic upgrade head` on production DB
  - [ ] Verify connections pooling correctly
  - **Est. Time:** 3h | **Blocker?** ❌ None

- [ ] **CI/CD Pipeline**
  - [ ] GitHub Actions: run tests + mypy on every push to `main`
  - [ ] Auto-deploy to staging on push to `main`
  - [ ] Notify on failure
  - **Est. Time:** 4h | **Blocker?** ❌ None

- [ ] **Load Testing**
  - [ ] Use `locust` or `k6` to simulate 100 concurrent booking requests
  - [ ] Identify bottlenecks (DB connections, matching engine)
  - [ ] Tune Gunicorn worker count
  - **Est. Time:** 3h | **Blocker?** ❌ None

**Week 11 Goals:**

- [ ] App running on staging URL
- [ ] Client can access staging `/docs` for manual testing
- [ ] CI/CD running on GitHub

---

### Week 12–13: Dec 24–31 — UAT, Bug Fixes & Handoff

**Focus:** Fix everything, hand over cleanly

#### 🎯 Tasks 012

- [ ] **User Acceptance Testing (UAT)**
  - [ ] Share staging URL with client + frontend team
  - [ ] Collect and log all bugs found during UAT
  - [ ] Fix all P0 (critical) and P1 (high) bugs
  - **Est. Time:** 8h | **Blocker?** ⚠️ Frontend team availability

- [ ] **Final Test Run**
  - [ ] `uv run pytest --cov` — ≥80% coverage confirmed
  - [ ] `uv run mypy app/` — zero errors
  - [ ] `uv run ruff check app/` — zero issues
  - **Est. Time:** 2h | **Blocker?** ❌ None

- [ ] **Production Deployment**
  - [ ] Deploy to production server
  - [ ] Run migrations on production DB
  - [ ] Smoke test all critical endpoints
  - [ ] Disable `/docs` in production (already configured ✅)
  - **Est. Time:** 4h | **Blocker?** ❌ None

- [ ] **Handoff Package**
  - [ ] Updated README with setup, deploy, and maintenance instructions
  - [ ] `.env.example` fully documented ✅
  - [ ] Recorded walkthrough video of codebase architecture
  - [ ] Post-contract roadmap: what to build in Month 4–6
    - [ ] Phase 2 pricing: real matched Haversine `distance_km` travel recalc + admin-configurable `RATE_PER_KM`
    - [ ] Phase 2 pricing: local supply/demand surge multiplier by zone
    - [ ] Phase 2 pricing: Redis-cached FX rate conversion (1–4h TTL) if multi-currency / USDC checkout is added
  - [ ] Transfer repo ownership or add client as collaborator
  - **Est. Time:** 5h | **Blocker?** ❌ None

**Week 12–13 Goals:**

- [ ] Production live and stable
- [ ] Client can operate and extend the platform independently
- [ ] Final invoice submitted

---

## SPRINT VELOCITY TRACKER

| Week | Planned Hours | Actual Hours | Tasks Done | Notes |
| ------ | ------------- | ------------- | ----------- | ------- |
| W1 (Bootstrap) | 8h | ~4h | ✅ Full scaffold | Done Sep 30 |
| W1 (Auth) | 14h | — | ✅ Auth, OTP, recovery, notifications | Done Nov 17 |
| W2 | 18h | — | ✅ Users, helpers, categories, ID upload | Done Nov 19 |
| W3 | 18h | — | ✅ Bookings lifecycle, dual matching, busy flag | Done Nov 22 |
| W4 | 17h | — | ✅ Admin APIs (users, KYC, categories, bookings/stats, CLI) | Done Nov 29 |
| W5 | 18h | — | ✅ Direct Paystack escrow, bank gate, 90/10 payout, refunds | Done Nov 29 |
| W6 | 12h | — | ✅ Real-time WS chat, Redis Pub/Sub & presence, media, 24h grace, 7d inbox archive, admin audit | Done Dec 1 (updated Dec 17) |
| W7 | 10h | — | ✅ FCM push, multi-device tokens, in-app inbox, live SSE, reviews & trust score | Done Dec 18 |
| W8 | 16h | — | ✅ Full M2 E2E Postgres+Redis suite, OpenAPI `/docs` + Postman polish, wallet stub removed (fraud wiring deferred to W10) | Done Dec 20 (live smoke + demo video pending) |
| W9 | 10h | — | ✅ Two-step escrow (`en_route` 402 gate, `mark-done`/`confirm`, 12h auto-settle), price-locked no-show rematch, `booking_disputes` + Admin queue, WAT Helper Dashboard APIs & UI, DB sweep runner | Done Dec 22 |
| W10 | 14h | — | ⏳ | Includes Fraud Engine (`run_fraud_check()`) moved from W8 |
| W11 | 14h | — | ⏳ | |
| W12–13 | 19h | — | ⏳ | |
| **TOTAL** | **~185h** | — | — | Budget: ~260h |

> **Buffer:** ~75 hours available for scope creep, fixes, and client requests.

---

## RISK REGISTER

| Risk | Likelihood | Impact | Mitigation |
| ------ | ----------- | -------- | ----------- |
| SMS provider signup delayed | Medium | High | Register Termii/Twilio Week 1 Day 1 |
| Paystack integration issues | Low | High | Use sandbox aggressively; test webhooks with ngrok |
| Firebase setup delayed | Low | Medium | Use mock notification service until ready |
| Frontend team blocks on API | Medium | Medium | Deliver Swagger docs by end of W1 |
| Scope creep (client adds features) | High | High | Refer to Discovery Notes; log all change requests |
| DB connection pool exhaustion | Low | High | Tune pool size; add pgbouncer if needed |

---

## BLOCKERS LOG

| Date | Blocker | Owner | Resolved? |
|------|---------|-------|-----------|
| —--- | -—----- | —---- | —-------- |

---

## 🔑 CREDENTIALS & KEYS NEEDED FROM CLIENT

- [x] Paystack Secret Key (live)
- [x] Firebase Service Account JSON
- [ ] Google Maps API Key
- [x] SMS Provider account (Termii / Twilio)
- [x] AWS S3 or Cloudflare R2 credentials
- [x] Domain name + SSL (for production)
- [x] Cloud server access (Railway / AWS)
