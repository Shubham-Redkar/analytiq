"""AnalytIQ Models - Short-lived single-use OAuth authorization transactions."""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, String, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class OAuthTransaction(Base):
    """Server-side single-use PKCE/state/nonce transaction for OAuth 2.0 flows."""

    __tablename__ = "oauth_transactions"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    state_hash: Mapped[str] = mapped_column(
        String(64),
        unique=True,
        index=True,
        nullable=False,
    )
    nonce_hash: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
    )
    pkce_verifier: Mapped[str] = mapped_column(
        String(128),
        nullable=False,
    )
    browser_binding_hash: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
    )
    intent: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="login",
    )
    link_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=True,
    )
    redirect_to: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        default="/dashboard",
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        index=True,
        nullable=False,
    )
    consumed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    def __repr__(self) -> str:
        return f"<OAuthTransaction id={self.id} intent={self.intent}>"
