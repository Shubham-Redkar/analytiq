"""AnalytIQ OAuth Service - Single-use transaction management and account linking."""

import hmac
import logging
import secrets
from datetime import timedelta
from urllib.parse import unquote

from app.core.config import get_settings
from app.core.security import hash_session_token, utc_now
from app.models.oauth_identity import OAuthIdentity
from app.models.oauth_transaction import OAuthTransaction
from app.models.user import User
from app.services.oauth.contracts import OAuthFlowError
from app.services.oauth.google import build_pkce_pair, google_oauth_client
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

OAUTH_TX_COOKIE_NAME = "analytiq_oauth_tx"


def validate_redirect_target(redirect_to: str | None) -> str:
    """Validate post-authentication destination to prevent open redirects."""
    if not redirect_to:
        return "/dashboard"
    candidate = unquote(redirect_to).strip()
    if (
        not candidate.startswith("/")
        or candidate.startswith("//")
        or "\\" in candidate
        or any(ord(ch) < 32 for ch in candidate)
    ):
        return "/dashboard"
    return candidate[:255]


class OAuthService:
    """Coordinates OAuth transactions, OIDC verification, registration, and linking."""

    async def initiate_transaction(
        self,
        db: AsyncSession,
        *,
        intent: str = "login",
        redirect_to: str | None = None,
        link_user_id: object | None = None,
    ) -> tuple[str, str]:
        """Create a single-use OAuth transaction and return (auth_url, browser_binding_token)."""
        settings = get_settings()
        if not settings.google_oauth_enabled:
            raise OAuthFlowError("provider_unavailable", "Google OAuth is disabled.")

        now = utc_now()
        # Bounded cleanup of stale expired transactions
        stale_cutoff = now - timedelta(hours=1)
        await db.execute(delete(OAuthTransaction).where(OAuthTransaction.expires_at < stale_cutoff))

        state = secrets.token_urlsafe(32)
        nonce = secrets.token_urlsafe(32)
        browser_binding = secrets.token_urlsafe(32)
        pkce_verifier, pkce_challenge = build_pkce_pair()
        safe_redirect = validate_redirect_target(redirect_to)

        tx = OAuthTransaction(
            state_hash=hash_session_token(state),
            nonce_hash=hash_session_token(nonce),
            pkce_verifier=pkce_verifier,
            browser_binding_hash=hash_session_token(browser_binding),
            intent=intent,
            link_user_id=link_user_id,
            redirect_to=safe_redirect,
            expires_at=now + timedelta(seconds=settings.google_oauth_transaction_ttl_seconds),
        )
        db.add(tx)
        await db.flush()

        auth_url = google_oauth_client.build_authorization_url(
            state=state,
            nonce=nonce,
            code_challenge=pkce_challenge,
        )
        return auth_url, browser_binding

    async def complete_google_callback(
        self,
        db: AsyncSession,
        *,
        code: str,
        state: str,
        browser_binding_token: str | None,
        authenticated_user: User | None = None,
    ) -> tuple[User, str, str]:
        """Consume transaction, validate Google ID token, and resolve/create/link user.

        Returns (user, redirect_to, intent).
        """
        if not browser_binding_token:
            raise OAuthFlowError("invalid_transaction", "Missing OAuth browser binding cookie.")

        now = utc_now()
        state_hash = hash_session_token(state)

        # Atomically mark transaction consumed if unconsumed and unexpired
        consume_stmt = (
            update(OAuthTransaction)
            .where(
                OAuthTransaction.state_hash == state_hash,
                OAuthTransaction.consumed_at.is_(None),
                OAuthTransaction.expires_at > now,
            )
            .values(consumed_at=now)
            .returning(OAuthTransaction)
        )
        res = await db.execute(consume_stmt)
        tx = res.scalar_one_or_none()

        if tx is None:
            # Distinguish expired vs invalid/replayed for clear user feedback
            existing_res = await db.execute(
                select(OAuthTransaction).where(OAuthTransaction.state_hash == state_hash)
            )
            existing_tx = existing_res.scalar_one_or_none()
            if (
                existing_tx is not None
                and existing_tx.consumed_at is None
                and existing_tx.expires_at <= now
            ):
                raise OAuthFlowError("expired_transaction", "OAuth transaction expired.")
            raise OAuthFlowError("invalid_transaction", "OAuth transaction invalid or replayed.")

        if not hmac.compare_digest(
            hash_session_token(browser_binding_token), tx.browser_binding_hash
        ):
            raise OAuthFlowError("invalid_transaction", "OAuth browser binding mismatch.")

        if tx.intent == "link":
            if authenticated_user is None or tx.link_user_id != authenticated_user.id:
                raise OAuthFlowError(
                    "invalid_transaction", "Linking transaction does not match authenticated user."
                )

        id_token = await google_oauth_client.exchange_code(
            code=code,
            code_verifier=tx.pkce_verifier,
        )
        claims = await google_oauth_client.verify_id_token(
            id_token=id_token,
            expected_nonce_hash=tx.nonce_hash,
        )

        # Look up existing Google identity by stable `sub`
        ident_res = await db.execute(
            select(OAuthIdentity).where(
                OAuthIdentity.provider == "google",
                OAuthIdentity.provider_subject == claims.sub,
            )
        )
        identity = ident_res.scalar_one_or_none()

        if tx.intent == "link":
            assert authenticated_user is not None
            if identity is not None:
                if identity.user_id != authenticated_user.id:
                    raise OAuthFlowError(
                        "already_linked",
                        "Google identity is already connected to another account.",
                    )
                identity.provider_email = claims.email
                identity.last_login_at = now
                await db.flush()
                return authenticated_user, tx.redirect_to, "link"

            if claims.email != authenticated_user.email.strip().lower():
                raise OAuthFlowError(
                    "email_mismatch",
                    "Google email does not match authenticated AnalytIQ account email.",
                )

            new_identity = OAuthIdentity(
                user_id=authenticated_user.id,
                provider="google",
                provider_subject=claims.sub,
                provider_email=claims.email,
                last_login_at=now,
            )
            db.add(new_identity)
            try:
                await db.flush()
            except IntegrityError as exc:
                raise OAuthFlowError(
                    "already_linked", "Google identity could not be linked due to conflict."
                ) from exc
            logger.info("Google account linked: user_id=%s", authenticated_user.id)
            return authenticated_user, tx.redirect_to, "link"

        # Login / Registration flow
        if identity is not None:
            user_res = await db.execute(select(User).where(User.id == identity.user_id))
            user = user_res.scalar_one_or_none()
            if user is None or not user.is_active:
                raise OAuthFlowError("account_inactive", "User account is inactive.")
            identity.provider_email = claims.email
            identity.last_login_at = now
            await db.flush()
            logger.info("Returning Google user authenticated: user_id=%s", user.id)
            return user, tx.redirect_to, "login"

        # New Google subject: check if email already belongs to an existing AnalytIQ account
        existing_user_res = await db.execute(select(User).where(User.email == claims.email))
        if existing_user_res.scalar_one_or_none() is not None:
            raise OAuthFlowError(
                "linking_required",
                "An account with this email already exists; explicit linking required.",
            )

        # New user + Google identity transactional registration
        display_name = (claims.name or claims.email.split("@")[0])[:100]
        new_user = User(
            email=claims.email,
            password_hash=None,
            display_name=display_name,
            is_active=True,
        )
        db.add(new_user)
        try:
            await db.flush()
            new_identity = OAuthIdentity(
                user_id=new_user.id,
                provider="google",
                provider_subject=claims.sub,
                provider_email=claims.email,
                last_login_at=now,
            )
            db.add(new_identity)
            await db.flush()
        except IntegrityError as exc:
            await db.rollback()
            raise OAuthFlowError(
                "linking_required", "Concurrent account registration conflict."
            ) from exc

        logger.info("New Google user registered: user_id=%s", new_user.id)
        return new_user, tx.redirect_to, "login"


oauth_service = OAuthService()
