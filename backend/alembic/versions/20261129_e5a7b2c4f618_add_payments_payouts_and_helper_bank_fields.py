"""add payments, payouts, and helper bank account fields

Revision ID: e5a7b2c4f618
Revises: d4f6a1b3e512
Create Date: 2026-11-29 16:07:00.000000+00:00

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "e5a7b2c4f618"
down_revision: Union[str, Sequence[str], None] = "d4f6a1b3e512"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("helper_profiles", sa.Column("bank_code", sa.String(length=20), nullable=True))
    op.add_column("helper_profiles", sa.Column("bank_name", sa.String(length=100), nullable=True))
    op.add_column(
        "helper_profiles", sa.Column("account_number_last4", sa.String(length=4), nullable=True)
    )
    op.add_column(
        "helper_profiles", sa.Column("account_name", sa.String(length=150), nullable=True)
    )
    op.add_column(
        "helper_profiles",
        sa.Column("paystack_recipient_code", sa.String(length=100), nullable=True),
    )

    op.create_table(
        "payments",
        sa.Column("booking_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("customer_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("reference", sa.String(length=100), nullable=False),
        sa.Column(
            "provider",
            sa.Enum("paystack", "flutterwave", name="payment_provider_enum"),
            server_default=sa.text("'paystack'"),
            nullable=False,
        ),
        sa.Column(
            "currency",
            sa.String(length=3),
            server_default=sa.text("'NGN'"),
            nullable=False,
        ),
        sa.Column("amount_kobo", sa.BigInteger(), nullable=False),
        sa.Column("customer_fee_kobo", sa.BigInteger(), nullable=False),
        sa.Column("total_charged_kobo", sa.BigInteger(), nullable=False),
        sa.Column("platform_commission_kobo", sa.BigInteger(), nullable=False),
        sa.Column("helper_payout_kobo", sa.BigInteger(), nullable=False),
        sa.Column(
            "status",
            sa.Enum("pending", "paid", "failed", "refunded", name="payment_status_enum"),
            server_default=sa.text("'pending'"),
            nullable=False,
        ),
        sa.Column("authorization_url", sa.String(length=500), nullable=True),
        sa.Column("gateway_reference", sa.String(length=100), nullable=True),
        sa.Column("paid_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("refunded_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["booking_id"], ["bookings.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["customer_id"], ["users.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_payments_booking_id"), "payments", ["booking_id"], unique=False)
    op.create_index(op.f("ix_payments_customer_id"), "payments", ["customer_id"], unique=False)
    op.create_index(op.f("ix_payments_reference"), "payments", ["reference"], unique=True)
    op.create_index(op.f("ix_payments_status"), "payments", ["status"], unique=False)
    op.create_index(
        "uq_payments_paid_booking",
        "payments",
        ["booking_id"],
        unique=True,
        postgresql_where=sa.text("status = 'paid'"),
    )

    op.create_table(
        "payouts",
        sa.Column("payment_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("booking_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("helper_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("recipient_code", sa.String(length=100), nullable=False),
        sa.Column("amount_kobo", sa.BigInteger(), nullable=False),
        sa.Column("transfer_reference", sa.String(length=100), nullable=False),
        sa.Column("transfer_code", sa.String(length=100), nullable=True),
        sa.Column(
            "status",
            sa.Enum("pending", "processing", "success", "failed", name="payout_status_enum"),
            server_default=sa.text("'pending'"),
            nullable=False,
        ),
        sa.Column("failure_reason", sa.Text(), nullable=True),
        sa.Column("settled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["booking_id"], ["bookings.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["helper_id"], ["users.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["payment_id"], ["payments.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("payment_id"),
    )
    op.create_index(op.f("ix_payouts_booking_id"), "payouts", ["booking_id"], unique=True)
    op.create_index(op.f("ix_payouts_helper_id"), "payouts", ["helper_id"], unique=False)
    op.create_index(op.f("ix_payouts_status"), "payouts", ["status"], unique=False)
    op.create_index(
        op.f("ix_payouts_transfer_reference"), "payouts", ["transfer_reference"], unique=True
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_payouts_transfer_reference"), table_name="payouts")
    op.drop_index(op.f("ix_payouts_status"), table_name="payouts")
    op.drop_index(op.f("ix_payouts_helper_id"), table_name="payouts")
    op.drop_index(op.f("ix_payouts_booking_id"), table_name="payouts")
    op.drop_table("payouts")

    op.drop_index("uq_payments_paid_booking", table_name="payments")
    op.drop_index(op.f("ix_payments_status"), table_name="payments")
    op.drop_index(op.f("ix_payments_reference"), table_name="payments")
    op.drop_index(op.f("ix_payments_customer_id"), table_name="payments")
    op.drop_index(op.f("ix_payments_booking_id"), table_name="payments")
    op.drop_table("payments")

    op.execute("DROP TYPE IF EXISTS payout_status_enum")
    op.execute("DROP TYPE IF EXISTS payment_status_enum")
    op.execute("DROP TYPE IF EXISTS payment_provider_enum")

    op.drop_column("helper_profiles", "paystack_recipient_code")
    op.drop_column("helper_profiles", "account_name")
    op.drop_column("helper_profiles", "account_number_last4")
    op.drop_column("helper_profiles", "bank_name")
    op.drop_column("helper_profiles", "bank_code")
