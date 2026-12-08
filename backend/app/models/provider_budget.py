"""AnalytIQ Models - Persistent global provider budget scopes and attempt ledger."""

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base


class ProviderAttemptStatus(StrEnum):
    """Lifecycle states for a global provider budget usage attempt."""

    RESERVED = "reserved"
    DISPATCHED = "dispatched"
    RECONCILED = "reconciled"
    RELEASED = "released"
    EXPIRED = "expired"


class ProviderBudgetScope(Base):
    """Stable serialization scope representing an upstream provider quota pool."""

    __tablename__ = "provider_budget_scopes"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    scope_key: Mapped[str] = mapped_column(
        String(64),
        unique=True,
        nullable=False,
    )
    provider: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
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

    attempts: Mapped[list["ProviderUsageAttempt"]] = relationship(
        "ProviderUsageAttempt",
        back_populates="scope",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class ProviderUsageAttempt(Base):
    """Authoritative PostgreSQL ledger record for each provider generation attempt.

    Intentionally carries no user foreign key so user account deletion never erases
    shared global provider usage accounting, and stores zero prompt/data/key payloads.
    """

    __tablename__ = "provider_usage_attempts"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    budget_scope_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("provider_budget_scopes.id", ondelete="CASCADE"),
        nullable=False,
    )
    provider: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
    )
    model: Mapped[str] = mapped_column(
        String(128),
        nullable=False,
    )
    workflow_request_id: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
    )
    operation_id: Mapped[str] = mapped_column(
        String(96),
        nullable=False,
    )
    attempt_id: Mapped[str] = mapped_column(
        String(96),
        nullable=False,
    )
    attempt_number: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
    )
    stage: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
    )
    status: Mapped[str] = mapped_column(
        String(16),
        default=ProviderAttemptStatus.RESERVED.value,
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
    dispatched_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    reconciled_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    released_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    release_reason: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
    )
    reserved_request_units: Mapped[int] = mapped_column(
        Integer,
        default=1,
        nullable=False,
    )
    reserved_input_tokens: Mapped[int] = mapped_column(
        Integer,
        default=0,
        nullable=False,
    )
    reserved_output_tokens: Mapped[int] = mapped_column(
        Integer,
        default=0,
        nullable=False,
    )
    reserved_token_units: Mapped[int] = mapped_column(
        Integer,
        default=0,
        nullable=False,
    )
    actual_input_tokens: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )
    actual_completion_tokens: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )
    actual_reasoning_tokens: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )
    actual_total_tokens: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )
    accounted_request_units: Mapped[int] = mapped_column(
        Integer,
        default=0,
        nullable=False,
    )
    accounted_token_units: Mapped[int] = mapped_column(
        Integer,
        default=0,
        nullable=False,
    )
    usage_available: Mapped[bool | None] = mapped_column(
        Boolean,
        nullable=True,
    )
    estimation_overrun: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        nullable=False,
    )
    outcome: Mapped[str | None] = mapped_column(
        String(32),
        nullable=True,
    )
    error_category: Mapped[str | None] = mapped_column(
        String(64),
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

    scope: Mapped["ProviderBudgetScope"] = relationship(
        "ProviderBudgetScope",
        back_populates="attempts",
    )

    __table_args__ = (
        UniqueConstraint("budget_scope_id", "attempt_id", name="uq_budget_scope_attempt"),
        CheckConstraint(
            "status IN ('reserved', 'dispatched', 'reconciled', 'released', 'expired')",
            name="ck_budget_status_valid",
        ),
        CheckConstraint(
            "reserved_request_units >= 0 AND reserved_input_tokens >= 0 "
            "AND reserved_output_tokens >= 0 AND reserved_token_units >= 0 "
            "AND accounted_request_units >= 0 AND accounted_token_units >= 0",
            name="ck_budget_nonnegative_units",
        ),
        CheckConstraint(
            "(status NOT IN ('dispatched', 'reconciled')) OR (dispatched_at IS NOT NULL)",
            name="ck_budget_dispatched_has_timestamp",
        ),
        CheckConstraint(
            "(status != 'reconciled') OR (reconciled_at IS NOT NULL)",
            name="ck_budget_reconciled_has_timestamp",
        ),
        Index(
            "ix_budget_scope_active_reserved",
            "budget_scope_id",
            "status",
            "reservation_expires_at",
        ),
        Index(
            "ix_budget_scope_dispatched_window",
            "budget_scope_id",
            "status",
            "dispatched_at",
        ),
        Index(
            "ix_budget_retention_cleanup",
            "status",
            "created_at",
        ),
    )
