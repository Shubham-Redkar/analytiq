"""AnalytIQ OAuth Contracts - Typed error codes and verified Google OIDC claims."""

from dataclasses import dataclass
from typing import Literal

OAuthErrorCode = Literal[
    "access_denied",
    "provider_unavailable",
    "expired_transaction",
    "invalid_transaction",
    "linking_required",
    "already_linked",
    "unverified_email",
    "email_mismatch",
    "account_inactive",
    "oauth_failed",
]


@dataclass(frozen=True)
class GoogleUserClaims:
    """Validated identity claims extracted from a verified Google ID token."""

    sub: str
    email: str
    email_verified: bool
    name: str | None = None


class OAuthFlowError(Exception):
    """Sanitized OAuth domain error mapped to stable frontend error codes."""

    def __init__(self, code: OAuthErrorCode, log_message: str) -> None:
        super().__init__(log_message)
        self.code = code
        self.log_message = log_message
