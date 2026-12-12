"""add price haggling fields to bookings and booking_offers

Revision ID: a7c9d4e6f830
Revises: f6b8c3d5e729
Create Date: 2026-12-12 13:05:00.000000+00:00

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a7c9d4e6f830"
down_revision: Union[str, Sequence[str], None] = "f6b8c3d5e729"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("bookings", sa.Column("customer_offer_price", sa.Float(), nullable=True))
    op.add_column("booking_offers", sa.Column("proposed_price", sa.Float(), nullable=True))
    op.execute("ALTER TYPE booking_offer_status_enum ADD VALUE IF NOT EXISTS 'countered'")


def downgrade() -> None:
    # Note: PostgreSQL does not support dropping individual values from an enum type
    # without recreating the type; only the added columns are dropped here.
    op.drop_column("booking_offers", "proposed_price")
    op.drop_column("bookings", "customer_offer_price")
