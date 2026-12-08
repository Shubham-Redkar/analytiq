"""AnalytIQ Models - Persistent per-user analytical query quota ledger."""

import uuid
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

if TYPE_CHECKING:
    from app.models.user import User


class QuotaReservationStatus(StrEnum):
    """Lifecycle states for a per-user analytical query quota reservation."""

    RESERVED = "reserved"
    CHARGED = "charged"
    RELEASED = "released"
    EXPIRED = "expired"


class AnalysisQuotaReservation(Base):
    """Authoritative PostgreSQL ledger record for per-user analytical query quota."""

    __tablename__ = "analysis_quota_reservations"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    request_id: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
    )
    idempotency_key: Mapped[str] = mapped_column(
        String(128),
        nullable=False,
    )
    request_fingerprint: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
    )
    endpoint_kind: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
    )
    status: Mapped[str] = mapped_column(
        String(16),
        default=QuotaReservationStatus.RESERVED.value,
        nullable=False,
    )
    reserved_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    reservation_expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )
    charged_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    released_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    release_reason: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
    )
    workflow_status: Mapped[str | None] = mapped_column(
        String(32),
        nullable=True,
    )
    session_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    user: Mapped["User"] = relationship(
        "User",
        back_populates="quota_reservations",
    )

    __table_args__ = (
        UniqueConstraint("user_id", "request_id", name="uq_quota_user_request"),
        UniqueConstraint("user_id", "idempotency_key", name="uq_quota_user_idempotency"),
        CheckConstraint(
            "status IN ('reserved', 'charged', 'released', 'expired')",
            name="ck_quota_status_valid",
        ),
        CheckConstraint(
            "(status != 'charged') OR (charged_at IS NOT NULL)",
            name="ck_quota_charged_has_timestamp",
        ),
        CheckConstraint(
            "(status != 'released') OR (released_at IS NOT NULL)",
            name="ck_quota_released_has_timestamp",
        ),
        Index(
            "ix_quota_user_charged_window",
            "user_id",
            "status",
            "charged_at",
        ),
        Index(
            "ix_quota_user_active_reserved",
            "user_id",
            "status",
            "reservation_expires_at",
        ),
        Index(
            "ix_quota_retention_cleanup",
            "status",
            "created_at",
        ),
    )

    def __repr__(self) -> str:
        return (
            f"<AnalysisQuotaReservation id={self.id} user_id={self.user_id} "
            f"status={self.status} request_id={self.request_id}>"
        )
