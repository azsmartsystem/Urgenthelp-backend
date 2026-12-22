"""add escrow confirmation timestamps, enum values, and booking_disputes table

Revision ID: c9e1f6a8b052
Revises: b8d0e5f7a941
Create Date: 2026-12-22 13:35:00.000000+00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "c9e1f6a8b052"
down_revision: str | Sequence[str] | None = "b8d0e5f7a941"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TYPE booking_status_enum ADD VALUE IF NOT EXISTS 'awaiting_confirmation'")
    op.execute("ALTER TYPE booking_offer_status_enum ADD VALUE IF NOT EXISTS 'no_show'")

    op.add_column("bookings", sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("bookings", sa.Column("en_route_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("bookings", sa.Column("started_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "bookings",
        sa.Column("helper_completed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "bookings",
        sa.Column(
            "auto_confirmed",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.add_column(
        "bookings",
        sa.Column("stale_accepted_nudge_sent_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "bookings",
        sa.Column("stale_in_progress_nudge_sent_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_bookings_helper_completed_at", "bookings", ["helper_completed_at"])
    op.create_index("ix_bookings_status_accepted_at", "bookings", ["status", "accepted_at"])

    dispute_status_enum = postgresql.ENUM(
        "open",
        "resolved_completed",
        "resolved_cancelled",
        name="dispute_status_enum",
        create_type=True,
    )
    dispute_status_enum.create(op.get_bind(), checkfirst=True)

    op.create_table(
        "booking_disputes",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("booking_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("opened_by", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("reason", sa.String(length=100), nullable=False),
        sa.Column("details", sa.Text(), nullable=False),
        sa.Column(
            "evidence_photo_keys",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'"),
            nullable=False,
        ),
        sa.Column(
            "status",
            postgresql.ENUM(
                "open",
                "resolved_completed",
                "resolved_cancelled",
                name="dispute_status_enum",
                create_type=False,
            ),
            server_default=sa.text("'open'"),
            nullable=False,
        ),
        sa.Column("resolved_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("resolution_notes", sa.Text(), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["booking_id"], ["bookings.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["opened_by"], ["users.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["resolved_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("booking_id", name="uq_booking_disputes_booking_id"),
    )
    op.create_index("ix_booking_disputes_booking_id", "booking_disputes", ["booking_id"])
    op.create_index("ix_booking_disputes_opened_by", "booking_disputes", ["opened_by"])
    op.create_index("ix_booking_disputes_status", "booking_disputes", ["status"])


def downgrade() -> None:
    op.drop_index("ix_booking_disputes_status", table_name="booking_disputes")
    op.drop_index("ix_booking_disputes_opened_by", table_name="booking_disputes")
    op.drop_index("ix_booking_disputes_booking_id", table_name="booking_disputes")
    op.drop_table("booking_disputes")
    postgresql.ENUM(name="dispute_status_enum").drop(op.get_bind(), checkfirst=True)

    op.drop_index("ix_bookings_status_accepted_at", table_name="bookings")
    op.drop_index("ix_bookings_helper_completed_at", table_name="bookings")
    op.drop_column("bookings", "stale_in_progress_nudge_sent_at")
    op.drop_column("bookings", "stale_accepted_nudge_sent_at")
    op.drop_column("bookings", "auto_confirmed")
    op.drop_column("bookings", "helper_completed_at")
    op.drop_column("bookings", "started_at")
    op.drop_column("bookings", "en_route_at")
    op.drop_column("bookings", "accepted_at")
