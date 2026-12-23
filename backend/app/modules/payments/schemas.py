"""Pydantic schemas for per-booking payments, payouts, and helper bank verification."""

import uuid
from datetime import datetime
from typing import Annotated, Literal

from app.schemas.base import AppBaseModel
from pydantic import ConfigDict, Field, Strict, field_validator

PaymentProvider = Literal["paystack", "flutterwave"]
PaymentStatus = Literal["pending", "paid", "failed", "refunded", "partially_refunded"]
PayoutStatus = Literal["pending", "processing", "success", "failed"]
PayoutType = Literal["job_settlement", "cancellation_compensation"]


class BankResponse(AppBaseModel):
    """Supported Nigerian bank entry."""

    name: str
    code: str
    slug: str


class SetHelperBankAccountRequest(AppBaseModel):
    """Payload to bind and verify a helper's Nigerian NUBAN payout bank account."""

    model_config = ConfigDict(
        from_attributes=True,
        strict=True,
        populate_by_name=True,
        extra="forbid",
    )

    bank_code: str = Field(min_length=2, max_length=20, examples=["058"])
    bank_name: str = Field(min_length=2, max_length=100, examples=["Guaranty Trust Bank"])
    account_number: str = Field(
        min_length=10, max_length=10, pattern=r"^\d{10}$", examples=["0123456789"]
    )

    @field_validator("bank_code", "bank_name")
    @classmethod
    def strip_text(cls, v: str) -> str:
        stripped = v.strip()
        if len(stripped) < 2:
            raise ValueError("Value must be at least 2 non-whitespace characters.")
        return stripped


class HelperBankAccountResponse(AppBaseModel):
    """Masked helper bank account status."""

    is_verified: bool
    bank_code: str | None = None
    bank_name: str | None = None
    account_number_last4: str | None = None
    account_name: str | None = None


class InitiatePaymentRequest(AppBaseModel):
    """Customer request to initialize Paystack checkout for a booking."""

    model_config = ConfigDict(
        from_attributes=True,
        strict=True,
        populate_by_name=True,
        extra="forbid",
    )

    booking_id: Annotated[uuid.UUID, Strict(False)]


class InitiatePaymentResponse(AppBaseModel):
    """Checkout response containing authorization URL and grossed-up NGN/kobo breakdown."""

    payment_id: uuid.UUID
    booking_id: uuid.UUID
    reference: str
    provider: PaymentProvider
    currency: str
    status: PaymentStatus
    authorization_url: str
    access_code: str | None = None
    amount_kobo: int
    customer_fee_kobo: int
    total_charged_kobo: int
    amount_ngn: float
    customer_fee_ngn: float
    total_charged_ngn: float


class PaymentDetailResponse(AppBaseModel):
    """Detailed payment record for a booking."""

    id: uuid.UUID
    booking_id: uuid.UUID
    customer_id: uuid.UUID
    reference: str
    provider: PaymentProvider
    currency: str
    status: PaymentStatus
    amount_kobo: int
    customer_fee_kobo: int
    total_charged_kobo: int
    platform_commission_kobo: int
    helper_payout_kobo: int
    refunded_amount_kobo: int = 0
    cancellation_fee_kobo: int = 0
    authorization_url: str | None = None
    gateway_reference: str | None = None
    paid_at: datetime | None = None
    refunded_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class PayoutResponse(AppBaseModel):
    """Helper payout record for a completed booking or en-route cancellation compensation."""

    id: uuid.UUID
    payment_id: uuid.UUID
    booking_id: uuid.UUID
    helper_id: uuid.UUID
    payout_type: PayoutType = "job_settlement"
    amount_kobo: int
    amount_ngn: float
    transfer_reference: str
    transfer_code: str | None = None
    status: PayoutStatus
    scheduled_release_at: datetime | None = None
    requires_review: bool = False
    failure_reason: str | None = None
    settled_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class BookingPaymentSummaryResponse(AppBaseModel):
    """Combined payment and payout state for a booking."""

    payment: PaymentDetailResponse
    payout: PayoutResponse | None = None


class PaginatedPayoutsResponse(AppBaseModel):
    """Paginated helper payout history."""

    items: list[PayoutResponse]
    total: int
    page: int
    page_size: int


class WebhookAckResponse(AppBaseModel):
    """Acknowledgment returned to Paystack webhook deliveries."""

    received: bool = True
    event: str
    handled: bool
