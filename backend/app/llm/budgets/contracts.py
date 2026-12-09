"""Contracts and typed exceptions for persistent global provider budgets."""

import uuid
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from app.llm.exceptions import LLMError


class ProviderBudgetDimension(StrEnum):
    """Rate-limit budget dimensions enforced per provider scope."""

    RPM = "rpm"
    RPD = "rpd"
    TPM = "tpm"
    TPD = "tpd"


class DailyResetMode(StrEnum):
    """Provider-specific daily reset semantics."""

    UTC_MIDNIGHT = "utc_midnight"
    PACIFIC_MIDNIGHT = "pacific_midnight"
    ROLLING_24H = "rolling_24h"


class TokenAccountingMode(StrEnum):
    """Token consumption metric counted against provider TPM/TPD limits."""

    TOTAL = "total"
    INPUT_ONLY = "input"


@dataclass(frozen=True, slots=True)
class ProviderBudgetPolicy:
    """Immutable configuration describing one provider quota pool's rules."""

    provider: str
    model: str
    scope_key: str
    applies: bool
    enforced: bool
    verification_status: str  # "verified" | "unverified" | "not_applicable"
    daily_reset_mode: DailyResetMode
    accounting_mode: TokenAccountingMode
    rpm_limit: int | None = None
    rpd_limit: int | None = None
    tpm_limit: int | None = None
    tpd_limit: int | None = None
    account_rpm: int | None = None
    account_rpd: int | None = None
    account_tpm: int | None = None
    account_tpd: int | None = None
    tpd_applicable: bool = True


@dataclass(frozen=True, slots=True)
class TokenReservationEstimate:
    """Conservative pre-dispatch token estimate derived from an outgoing request."""

    estimated_input_tokens: int
    reserved_output_tokens: int
    reserved_token_units: int


@dataclass(slots=True)
class ProviderBudgetReservation:
    """Handle representing an active global provider budget reservation."""

    attempt_record_id: uuid.UUID
    budget_scope_id: uuid.UUID
    scope_key: str
    provider: str
    model: str
    attempt_id: str
    reserved_request_units: int
    reserved_token_units: int
    dispatched: bool = False
    reconciled: bool = False


class ProviderBudgetError(LLMError):
    """Base error for global provider budget admission and durability failures."""


class ProviderBudgetExhaustedError(ProviderBudgetError):
    """Raised when one or more provider budget dimensions are temporarily exhausted."""

    def __init__(
        self,
        *,
        provider: str,
        scope_key: str,
        limiting_dimensions: list[str],
        retry_at: datetime | None = None,
        retry_after_seconds: int | None = None,
    ) -> None:
        super().__init__(
            "AI analysis capacity is temporarily unavailable. Please try again later.",
            provider=provider,
            fallback_eligible=True,
        )
        self.code = "PROVIDER_BUDGET_EXHAUSTED"
        self.scope_key = scope_key
        self.limiting_dimensions = limiting_dimensions
        self.retry_at = retry_at
        self.retry_after_seconds = retry_after_seconds


class ProviderRequestTooLargeError(ProviderBudgetError):
    """Raised when a single request exceeds a provider's configured minute/daily window."""

    def __init__(
        self,
        *,
        provider: str,
        scope_key: str,
        reserved_tokens: int,
        limit_tokens: int,
        dimension: str,
    ) -> None:
        super().__init__(
            "This analytical request exceeds the configured single-request capacity limit.",
            provider=provider,
            fallback_eligible=True,
        )
        self.code = "PROVIDER_REQUEST_TOO_LARGE"
        self.scope_key = scope_key
        self.reserved_tokens = reserved_tokens
        self.limit_tokens = limit_tokens
        self.dimension = dimension


class ProviderBudgetUnavailableError(ProviderBudgetError):
    """Raised when global budget persistence fails (fail-closed before dispatch)."""

    def __init__(self, *, provider: str, scope_key: str) -> None:
        super().__init__(
            "AI analysis capacity verification is temporarily unavailable.",
            provider=provider,
            fallback_eligible=False,
        )
        self.code = "PROVIDER_BUDGET_UNAVAILABLE"
        self.scope_key = scope_key
