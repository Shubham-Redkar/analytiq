"""AnalytIQ Schemas - Persistent per-user analytical quota contracts."""

from datetime import datetime

from pydantic import BaseModel, Field


class QuotaStatusResponse(BaseModel):
    """Authoritative rolling-window analytical usage status for the authenticated user."""

    enabled: bool = True
    limit: int = Field(ge=1)
    window_seconds: int = Field(ge=60)
    used: int = Field(ge=0)
    reserved: int = Field(ge=0)
    remaining: int = Field(ge=0)
    next_available_at: datetime | None = None
    server_time: datetime


class QuotaExceededDetail(BaseModel):
    """Structured error payload returned when a user exhausts their rolling quota."""

    code: str = "ANALYSIS_QUOTA_EXCEEDED"
    message: str
    quota: QuotaStatusResponse


class QuotaConflictDetail(BaseModel):
    """Structured error payload for idempotency conflicts or duplicate in-progress requests."""

    code: str
    message: str
    request_id: str | None = None
    session_id: str | None = None
