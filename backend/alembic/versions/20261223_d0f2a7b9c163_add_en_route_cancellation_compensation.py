"""add en-route cancellation compensation fields and enums

Revision ID: d0f2a7b9c163
Revises: c9e1f6a8b052
Create Date: 2026-12-23 22:10:00.000000+00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "d0f2a7b9c163"
down_revision: str | Sequence[str] | None = "c9e1f6a8b052"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TYPE payment_status_enum ADD VALUE IF NOT EXISTS 'partially_refunded'")

    payout_type_enum = postgresql.ENUM(
        "job_settlement",
        "cancellation_compensation",
        name="payout_type_enum",
        create_type=True,
    )
    payout_type_enum.create(op.get_bind(), checkfirst=True)

    op.add_column("bookings", sa.Column("en_route_eta_seconds", sa.Float(), nullable=True))

    op.add_column(
        "payments",
        sa.Column(
            "refunded_amount_kobo",
            sa.BigInteger(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.add_column(
        "payments",
        sa.Column(
            "cancellation_fee_kobo",
            sa.BigInteger(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )

    op.add_column(
        "payouts",
        sa.Column(
            "payout_type",
            postgresql.ENUM(
                "job_settlement",
                "cancellation_compensation",
                name="payout_type_enum",
                create_type=False,
            ),
            nullable=False,
            server_default=sa.text("'job_settlement'"),
        ),
    )
    op.add_column(
        "payouts",
        sa.Column("scheduled_release_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "payouts",
        sa.Column(
            "requires_review",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.create_index("ix_payouts_payout_type", "payouts", ["payout_type"])
    op.create_index("ix_payouts_scheduled_release_at", "payouts", ["scheduled_release_at"])
    op.create_index(
        "ix_payouts_sweep_due",
        "payouts",
        ["status", "payout_type", "scheduled_release_at"],
    )
    op.create_index(
        "ix_payouts_helper_type_created",
        "payouts",
        ["helper_id", "payout_type", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_payouts_helper_type_created", table_name="payouts")
    op.drop_index("ix_payouts_sweep_due", table_name="payouts")
    op.drop_index("ix_payouts_scheduled_release_at", table_name="payouts")
    op.drop_index("ix_payouts_payout_type", table_name="payouts")
    op.drop_column("payouts", "requires_review")
    op.drop_column("payouts", "scheduled_release_at")
    op.drop_column("payouts", "payout_type")

    op.drop_column("payments", "cancellation_fee_kobo")
    op.drop_column("payments", "refunded_amount_kobo")
    op.drop_column("bookings", "en_route_eta_seconds")

    postgresql.ENUM(name="payout_type_enum").drop(op.get_bind(), checkfirst=True)
