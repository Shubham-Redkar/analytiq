"""Error classification, failover eligibility, and duration parsing policies."""

import asyncio
import re

from app.llm.exceptions import (
    LLMAuthenticationError,
    LLMContextLimitExceededError,
    LLMInvalidResponseError,
    LLMModelUnavailableError,
    LLMProviderOverloadError,
    LLMProviderUnavailableError,
    LLMRateLimitError,
    LLMSafetyBlockedError,
    LLMStructuredOutputError,
    LLMTimeoutError,
)

_DURATION_PART_RE = re.compile(r"(\d+(?:\.\d+)?)(ms|h|m|s)")


def parse_duration_seconds(raw: str | float | int | None) -> float | None:
    """Parse HTTP Retry-After or Groq reset duration strings (e.g. '12h0m0s', '500ms')."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if val > 0.0 else None
    text = str(raw).strip().lower()
    if not text:
        return None
    try:
        val = float(text)
        return val if val > 0.0 else None
    except ValueError:
        pass

    total = 0.0
    matched = False
    for num_str, unit in _DURATION_PART_RE.findall(text):
        matched = True
        num = float(num_str)
        if unit == "ms":
            total += num / 1000.0
        elif unit == "s":
            total += num
        elif unit == "m":
            total += num * 60.0
        elif unit == "h":
            total += num * 3600.0
    return total if matched and total > 0.0 else None


def is_fallback_eligible(exc: BaseException) -> bool:
    """Determine whether an exception is eligible for automatic cloud failover."""
    if isinstance(exc, asyncio.CancelledError):
        return False

    explicit = getattr(exc, "fallback_eligible", None)
    if isinstance(explicit, bool):
        return explicit

    if isinstance(
        exc,
        (
            LLMRateLimitError,
            LLMProviderOverloadError,
            LLMProviderUnavailableError,
            LLMTimeoutError,
            LLMModelUnavailableError,
        ),
    ):
        return True

    if isinstance(
        exc,
        (
            LLMAuthenticationError,
            LLMContextLimitExceededError,
            LLMInvalidResponseError,
            LLMStructuredOutputError,
            LLMSafetyBlockedError,
            ValueError,
            TypeError,
        ),
    ):
        return False

    return False


def classify_error_category(exc: BaseException) -> str:
    """Return normalized error category identifier for accounting and circuit policy."""
    if isinstance(exc, asyncio.CancelledError):
        return "cancelled"
    if isinstance(exc, LLMRateLimitError):
        meta = getattr(exc, "rate_limit_metadata", {}) or {}
        if meta.get("remaining_requests_rpd") == 0 or meta.get("daily_exhausted"):
            return "quota_exhausted"
        return "rate_limit"
    if isinstance(exc, LLMProviderOverloadError):
        return "provider_overload"
    if isinstance(exc, LLMTimeoutError):
        return "timeout"
    if isinstance(exc, LLMProviderUnavailableError):
        return "provider_unavailable"
    if isinstance(exc, LLMModelUnavailableError):
        return "model_unavailable"
    if isinstance(exc, LLMAuthenticationError):
        return "authentication_error"
    if isinstance(exc, LLMContextLimitExceededError):
        return "context_limit_exceeded"
    if isinstance(exc, LLMStructuredOutputError):
        return "structured_output_error"
    if isinstance(exc, LLMInvalidResponseError):
        return "invalid_request_or_response"
    if isinstance(exc, LLMSafetyBlockedError):
        return "safety_blocked"
    return "internal_error"


def sanitize_failover_reason(exc: BaseException) -> str:
    """Return a safe, non-sensitive failover reason label."""
    return classify_error_category(exc)
