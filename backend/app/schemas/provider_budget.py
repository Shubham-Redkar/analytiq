"""AnalytIQ Schemas - Operational diagnostics and public shared-capacity errors."""

from datetime import datetime

from pydantic import BaseModel, Field


class SharedCapacityErrorDetail(BaseModel):
    """Sanitized public payload returned when shared AI provider capacity is unavailable."""

    code: str = "AI_CAPACITY_UNAVAILABLE"
    message: str = "AI analysis capacity is temporarily unavailable. Please try again later."
    retry_at: datetime | None = None
    user_quota_charged: bool = False


class ProviderBudgetDiagnosticsSnapshot(BaseModel):
    """Operational diagnostics snapshot for a configured cloud provider quota pool."""

    provider: str
    model: str
    scope_key: str
    verification_status: str  # "verified" | "unverified" | "not_applicable"
    enforced: bool
    daily_reset_mode: str
    accounting_mode: str
    rpm_limit: int | None = None
    rpd_limit: int | None = None
    tpm_limit: int | None = None
    tpd_limit: int | None = None
    tpd_applicable: bool = True
    minute_accounted_requests: int = 0
    minute_reserved_requests: int = 0
    minute_accounted_tokens: int = 0
    minute_reserved_tokens: int = 0
    daily_accounted_requests: int = 0
    daily_reserved_requests: int = 0
    daily_accounted_tokens: int = 0
    daily_reserved_tokens: int = 0
    unknown_usage_attempts: int = 0
    estimation_overruns: int = 0
    available: bool = True
    limiting_dimensions: list[str] = Field(default_factory=list)
    estimated_recovery_at: datetime | None = None
    server_time: datetime
