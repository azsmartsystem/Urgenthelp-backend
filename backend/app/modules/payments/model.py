"""Payment and Payout ORM models for per-booking escrow settlement."""

import uuid
from datetime import datetime

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column


class Payment(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Per-booking customer payment record (all money stored in integer kobo)."""

    __tablename__ = "payments"
    __table_args__ = (
        Index(
            "uq_payments_paid_booking",
            "booking_id",
            unique=True,
            postgresql_where=text("status = 'paid'"),
        ),
    )

    booking_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("bookings.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    customer_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    reference: Mapped[str] = mapped_column(String(100), unique=True, nullable=False, index=True)
    provider: Mapped[str] = mapped_column(
        Enum("paystack", "flutterwave", name="payment_provider_enum"),
        nullable=False,
        default="paystack",
        server_default=text("'paystack'"),
    )
    currency: Mapped[str] = mapped_column(
        String(3),
        nullable=False,
        default="NGN",
        server_default=text("'NGN'"),
    )

    amount_kobo: Mapped[int] = mapped_column(BigInteger, nullable=False)
    customer_fee_kobo: Mapped[int] = mapped_column(BigInteger, nullable=False)
    total_charged_kobo: Mapped[int] = mapped_column(BigInteger, nullable=False)
    platform_commission_kobo: Mapped[int] = mapped_column(BigInteger, nullable=False)
    helper_payout_kobo: Mapped[int] = mapped_column(BigInteger, nullable=False)
    refunded_amount_kobo: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    cancellation_fee_kobo: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        default=0,
        server_default=text("0"),
    )

    status: Mapped[str] = mapped_column(
        Enum(
            "pending",
            "paid",
            "failed",
            "refunded",
            "partially_refunded",
            name="payment_status_enum",
        ),
        nullable=False,
        default="pending",
        server_default=text("'pending'"),
        index=True,
    )
    authorization_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    gateway_reference: Mapped[str | None] = mapped_column(String(100), nullable=True)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    refunded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Payout(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Helper settlement or en-route cancellation compensation transfer."""

    __tablename__ = "payouts"
    __table_args__ = (
        Index(
            "ix_payouts_sweep_due",
            "status",
            "payout_type",
            "scheduled_release_at",
        ),
        Index(
            "ix_payouts_helper_type_created",
            "helper_id",
            "payout_type",
            "created_at",
        ),
    )

    payment_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("payments.id", ondelete="RESTRICT"),
        unique=True,
        nullable=False,
    )
    booking_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("bookings.id", ondelete="RESTRICT"),
        unique=True,
        nullable=False,
        index=True,
    )
    helper_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    payout_type: Mapped[str] = mapped_column(
        Enum(
            "job_settlement",
            "cancellation_compensation",
            name="payout_type_enum",
        ),
        nullable=False,
        default="job_settlement",
        server_default=text("'job_settlement'"),
        index=True,
    )
    recipient_code: Mapped[str] = mapped_column(String(100), nullable=False)
    amount_kobo: Mapped[int] = mapped_column(BigInteger, nullable=False)
    transfer_reference: Mapped[str] = mapped_column(
        String(100), unique=True, nullable=False, index=True
    )
    transfer_code: Mapped[str | None] = mapped_column(String(100), nullable=True)
    status: Mapped[str] = mapped_column(
        Enum("pending", "processing", "success", "failed", name="payout_status_enum"),
        nullable=False,
        default="pending",
        server_default=text("'pending'"),
        index=True,
    )
    scheduled_release_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        index=True,
    )
    requires_review: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    failure_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
