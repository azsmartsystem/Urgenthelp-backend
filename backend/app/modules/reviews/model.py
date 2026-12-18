"""Review ORM model for post-booking ratings and feedback."""

import uuid

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

# Runtime imports (not TYPE_CHECKING): SQLAlchemy resolves relationship() targets
# at mapper-config time from the class registry.
from app.modules.bookings.model import Booking
from app.modules.users.model import User
from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship


class Review(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Immutable post-booking rating and review submitted after completion."""

    __tablename__ = "reviews"
    __table_args__ = (
        UniqueConstraint("booking_id", "reviewer_id", name="uq_reviews_booking_reviewer"),
        CheckConstraint("rating >= 1 AND rating <= 5", name="ck_reviews_rating_range"),
        Index("ix_reviews_reviewee_created", "reviewee_id", "created_at"),
    )

    booking_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("bookings.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    reviewer_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    reviewee_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    rating: Mapped[int] = mapped_column(Integer, nullable=False)
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)

    booking: Mapped[Booking] = relationship(Booking, foreign_keys=[booking_id])
    reviewer: Mapped[User] = relationship(User, foreign_keys=[reviewer_id])
    reviewee: Mapped[User] = relationship(User, foreign_keys=[reviewee_id])
