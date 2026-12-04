"""AnalytIQ OAuth - Google OAuth 2.0 & OpenID Connect protocol client."""

import base64
import hashlib
import hmac
import logging
import secrets
import time
from typing import Any
from urllib.parse import urlencode

import httpx
from app.core.config import get_settings
from app.core.security import hash_session_token
from app.services.oauth.contracts import GoogleUserClaims, OAuthFlowError
from joserfc import jwt
from joserfc.errors import JoseError
from joserfc.jwk import KeySet

logger = logging.getLogger(__name__)

GOOGLE_AUTH_ENDPOINT = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"  # noqa: S105
GOOGLE_JWKS_URI = "https://www.googleapis.com/oauth2/v3/certs"
GOOGLE_ISSUERS = ("https://accounts.google.com", "accounts.google.com")
GOOGLE_SCOPES = "openid email profile"
MAX_PROVIDER_RESPONSE_BYTES = 256 * 1024  # 256 KiB
JWKS_CACHE_TTL_SECONDS = 3600.0


def build_pkce_pair() -> tuple[str, str]:
    """Generate a cryptographically random PKCE verifier and S256 code challenge."""
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


class GoogleOAuthClient:
    """Protocol client for Google Authorization Code + PKCE + OIDC ID token validation."""

    def __init__(self) -> None:
        self._jwks_cache: KeySet | None = None
        self._jwks_expires_at: float = 0.0

    def build_authorization_url(
        self,
        *,
        state: str,
        nonce: str,
        code_challenge: str,
    ) -> str:
        """Build the Google OAuth 2.0 authorization URL using server-controlled config."""
        settings = get_settings()
        params = {
            "client_id": settings.google_oauth_client_id,
            "redirect_uri": settings.google_oauth_redirect_uri,
            "response_type": "code",
            "scope": GOOGLE_SCOPES,
            "state": state,
            "nonce": nonce,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "prompt": "select_account",
        }
        return f"{GOOGLE_AUTH_ENDPOINT}?{urlencode(params)}"

    async def exchange_code(self, *, code: str, code_verifier: str) -> str:
        """Exchange an authorization code for a Google ID token (single bounded attempt)."""
        settings = get_settings()
        timeout = httpx.Timeout(connect=5.0, read=15.0, write=10.0, pool=5.0)
        payload = {
            "client_id": settings.google_oauth_client_id,
            "client_secret": settings.google_oauth_client_secret,
            "code": code,
            "code_verifier": code_verifier,
            "grant_type": "authorization_code",
            "redirect_uri": settings.google_oauth_redirect_uri,
        }

        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.post(GOOGLE_TOKEN_ENDPOINT, data=payload)
        except httpx.TimeoutException as exc:
            raise OAuthFlowError(
                "provider_unavailable", "Google token endpoint timed out."
            ) from exc
        except httpx.HTTPError as exc:
            raise OAuthFlowError(
                "provider_unavailable", f"Google token endpoint HTTP error: {type(exc).__name__}"
            ) from exc

        if len(resp.content) > MAX_PROVIDER_RESPONSE_BYTES:
            raise OAuthFlowError(
                "provider_unavailable", "Google token response exceeded size limit."
            )

        if resp.status_code != 200:
            raise OAuthFlowError(
                "oauth_failed", f"Google token exchange failed with status {resp.status_code}."
            )

        try:
            data = resp.json()
        except ValueError as exc:
            raise OAuthFlowError(
                "provider_unavailable", "Malformed JSON from Google token endpoint."
            ) from exc

        id_token = data.get("id_token") if isinstance(data, dict) else None
        if not isinstance(id_token, str) or not id_token.strip():
            raise OAuthFlowError("oauth_failed", "Google token response missing id_token.")
        return id_token

    async def _get_jwks(self, force_refresh: bool = False) -> KeySet:
        """Fetch and cache Google's public OIDC JWK Set with bounded TTL."""
        now = time.monotonic()
        if not force_refresh and self._jwks_cache is not None and now < self._jwks_expires_at:
            return self._jwks_cache

        timeout = httpx.Timeout(connect=5.0, read=10.0, write=5.0, pool=5.0)
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.get(GOOGLE_JWKS_URI)
        except httpx.HTTPError as exc:
            raise OAuthFlowError(
                "provider_unavailable", f"Failed to fetch Google JWKS: {type(exc).__name__}"
            ) from exc

        if resp.status_code != 200 or len(resp.content) > MAX_PROVIDER_RESPONSE_BYTES:
            raise OAuthFlowError(
                "provider_unavailable", "Invalid response from Google JWKS endpoint."
            )

        try:
            jwks_data = resp.json()
            key_set = KeySet.import_key_set(jwks_data)
        except Exception as exc:
            raise OAuthFlowError(
                "provider_unavailable", "Invalid JWKS payload from Google."
            ) from exc

        self._jwks_cache = key_set
        self._jwks_expires_at = now + JWKS_CACHE_TTL_SECONDS
        return key_set

    async def verify_id_token(
        self,
        *,
        id_token: str,
        expected_nonce_hash: str,
    ) -> GoogleUserClaims:
        """Verify Google OIDC ID token signature, standard claims, nonce, and verified email."""
        settings = get_settings()
        client_id = settings.google_oauth_client_id

        claims: dict[str, Any] | None = None
        last_err: Exception | None = None
        claims_requests = jwt.JWTClaimsRegistry(
            iss={"essential": True, "values": list(GOOGLE_ISSUERS)},
            aud={"essential": True, "value": client_id},
            sub={"essential": True},
            exp={"essential": True},
            iat={"essential": True},
        )
        for force_refresh in (False, True):
            key_set = await self._get_jwks(force_refresh=force_refresh)
            try:
                token_obj = jwt.decode(id_token, key_set, algorithms=["RS256"])
                claims_requests.validate(token_obj.claims)
                claims = dict(token_obj.claims)
                break
            except (JoseError, ValueError) as exc:
                last_err = exc
                claims = None

        if claims is None:
            raise OAuthFlowError(
                "oauth_failed", f"Google ID token verification failed: {type(last_err).__name__}"
            )

        # Verify azp if present (must match our client_id)
        azp = claims.get("azp")
        if azp is not None and azp != client_id:
            raise OAuthFlowError("oauth_failed", "Google ID token azp mismatch.")

        # Verify OIDC nonce matches SHA-256 hash stored in server transaction
        raw_nonce = claims.get("nonce")
        if not isinstance(raw_nonce, str) or not raw_nonce:
            raise OAuthFlowError("invalid_transaction", "Google ID token missing nonce.")
        if not hmac.compare_digest(hash_session_token(raw_nonce), expected_nonce_hash):
            raise OAuthFlowError("invalid_transaction", "Google ID token nonce mismatch.")

        sub = str(claims.get("sub", "")).strip()
        email = str(claims.get("email", "")).strip().lower()
        email_verified = claims.get("email_verified") is True
        raw_name = claims.get("name")
        name = (
            str(raw_name).strip()[:100] if isinstance(raw_name, str) and raw_name.strip() else None
        )

        if not sub or not email:
            raise OAuthFlowError(
                "oauth_failed", "Google ID token missing required subject or email."
            )
        if not email_verified:
            raise OAuthFlowError("unverified_email", "Google account email is not verified.")

        return GoogleUserClaims(sub=sub, email=email, email_verified=True, name=name)


google_oauth_client = GoogleOAuthClient()
