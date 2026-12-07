"""Exceptions raised by LLM providers with safe, categorized error definitions."""

from typing import Any


class LLMError(Exception):
    """Base exception for all LLM provider errors."""

    def __init__(
        self,
        message: str,
        provider: str = "unknown",
        *,
        retry_after_seconds: float | None = None,
        fallback_eligible: bool | None = None,
        rate_limit_metadata: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.provider = provider
        self.retry_after_seconds = retry_after_seconds
        self.fallback_eligible = fallback_eligible
        self.rate_limit_metadata = rate_limit_metadata or {}


class LLMProviderUnavailableError(LLMError):
    """The configured LLM provider service could not be reached."""


class LLMModelUnavailableError(LLMError):
    """The configured model is not installed or available on the provider."""


class LLMTimeoutError(LLMError):
    """The LLM request exceeded the configured connection or read deadline."""


class LLMInvalidResponseError(LLMError):
    """The provider returned a malformed or non-compliant response."""


class LLMStructuredOutputError(LLMError):
    """The provider output could not be parsed as valid structured JSON matching schema."""


class LLMContextLimitExceededError(LLMError):
    """The request exceeded the provider's token or context window ceiling."""


class LLMProviderOverloadError(LLMError):
    """The provider is overloaded or resource-constrained."""


class LLMAuthenticationError(LLMError):
    """Provider authentication failed due to missing or invalid credentials."""


class LLMRateLimitError(LLMError):
    """The provider rate limit or quota has been exceeded."""


class LLMSafetyBlockedError(LLMError):
    """The provider blocked or filtered the response due to safety policy."""
