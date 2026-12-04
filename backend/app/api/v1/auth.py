"""AnalytIQ API V1 - Authentication endpoints (register, login, logout, me)."""

import logging
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request, Response, status
from fastapi.responses import RedirectResponse
from sqlalchemy import delete, select

from app.api.deps import CurrentUser, DatabaseSession, get_token_from_request, verify_csrf
from app.core.config import get_settings
from app.core.rate_limit import get_client_ip, rate_limiter
from app.core.security import verify_password
from app.models.oauth_identity import OAuthIdentity
from app.schemas.auth import (
    AuthProvidersResponse,
    GoogleLinkInitRequest,
    GoogleLinkInitResponse,
    GoogleLinkStatusResponse,
    LoginRequest,
    MessageResponse,
    RegisterRequest,
    UserResponse,
)
from app.services.auth import auth_service
from app.services.oauth import OAuthFlowError, oauth_service
from app.services.oauth.service import OAUTH_TX_COOKIE_NAME

logger = logging.getLogger(__name__)
router = APIRouter()


@router.post(
    "/register",
    response_model=UserResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Register a new user account",
)
async def register(
    register_in: RegisterRequest,
    request: Request,
    db: DatabaseSession,
) -> UserResponse:
    """Register a new user with email, password, and display name."""
    rate_limiter.check_and_record(f"register:{get_client_ip(request)}", limit=10, window_seconds=60)
    user = await auth_service.register_user(db, register_in)
    return UserResponse.model_validate(user)


@router.post(
    "/login",
    response_model=UserResponse,
    summary="Log in and obtain a session cookie",
)
async def login(
    login_in: LoginRequest,
    request: Request,
    response: Response,
    db: DatabaseSession,
) -> UserResponse:
    """Authenticate with email and password, setting an HTTP-only session cookie."""
    rate_limiter.check_and_record(f"login:{get_client_ip(request)}", limit=20, window_seconds=60)
    settings = get_settings()
    user = await auth_service.authenticate_user(
        db=db,
        email=login_in.email,
        password=login_in.password,
    )

    # Rotate any pre-existing session cookie to prevent session fixation
    old_token, _ = get_token_from_request(request)
    if old_token:
        await auth_service.revoke_session(db, old_token)

    client_ip = request.client.host if request.client else None
    user_agent = request.headers.get("user-agent")

    _, raw_token = await auth_service.create_session(
        db=db,
        user_id=user.id,
        ip_address=client_ip,
        user_agent=user_agent,
    )

    samesite_policy: Literal["lax", "strict", "none"] = "lax"
    if settings.cookie_samesite in ("lax", "strict", "none"):
        samesite_policy = settings.cookie_samesite  # type: ignore[assignment]

    response.set_cookie(
        key=settings.session_cookie_name,
        value=raw_token,
        max_age=settings.session_expire_days * 86400,
        httponly=True,
        samesite=samesite_policy,
        secure=settings.cookie_secure,
        path="/",
    )

    return UserResponse.model_validate(user)


@router.post(
    "/logout",
    response_model=MessageResponse,
    summary="Log out and revoke current session",
)
async def logout(
    request: Request,
    response: Response,
    db: DatabaseSession,
) -> MessageResponse:
    """Revoke current session and delete the session cookie."""
    settings = get_settings()
    token, source = get_token_from_request(request)

    if source == "cookie":
        verify_csrf(request)

    if token:
        await auth_service.revoke_session(db, token)

    samesite_policy: Literal["lax", "strict", "none"] = "lax"
    if settings.cookie_samesite in ("lax", "strict", "none"):
        samesite_policy = settings.cookie_samesite  # type: ignore[assignment]

    response.delete_cookie(
        key=settings.session_cookie_name,
        path="/",
        httponly=True,
        secure=settings.cookie_secure,
        samesite=samesite_policy,
    )

    return MessageResponse(message="Successfully logged out.")


@router.get(
    "/me",
    response_model=UserResponse,
    summary="Get current authenticated user profile",
)
async def get_me(
    current_user: CurrentUser,
) -> UserResponse:
    """Return profile of currently authenticated user."""
    return UserResponse.model_validate(current_user)


@router.get(
    "/providers",
    response_model=AuthProvidersResponse,
    summary="Get public authentication provider availability",
)
async def get_auth_providers() -> AuthProvidersResponse:
    """Expose only whether Google OAuth is enabled (never secrets)."""
    settings = get_settings()
    return AuthProvidersResponse(google_enabled=settings.google_oauth_enabled)


@router.get(
    "/google",
    summary="Initiate Google OAuth 2.0 / OIDC sign-in flow",
)
async def google_login(
    request: Request,
    db: DatabaseSession,
    redirect: str | None = Query(default="/dashboard", max_length=255),
) -> RedirectResponse:
    """Create a single-use OAuth transaction and redirect browser to Google."""
    rate_limiter.check_and_record(
        f"oauth_init:{get_client_ip(request)}", limit=20, window_seconds=60
    )
    settings = get_settings()
    frontend_base = settings.frontend_base_url.rstrip("/")

    try:
        auth_url, binding_token = await oauth_service.initiate_transaction(
            db,
            intent="login",
            redirect_to=redirect,
        )
    except OAuthFlowError as err:
        logger.warning("Google OAuth initiation failed: code=%s", err.code)
        return RedirectResponse(
            url=f"{frontend_base}/login?oauth_error={err.code}",
            status_code=status.HTTP_302_FOUND,
        )

    logger.info("Google OAuth login transaction initiated")
    resp = RedirectResponse(url=auth_url, status_code=status.HTTP_302_FOUND)
    resp.set_cookie(
        key=OAUTH_TX_COOKIE_NAME,
        value=binding_token,
        max_age=settings.google_oauth_transaction_ttl_seconds,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
        path="/",
    )
    return resp


@router.get(
    "/google/callback",
    summary="Handle Google OAuth 2.0 callback",
)
async def google_callback(
    request: Request,
    db: DatabaseSession,
    code: str | None = Query(default=None, max_length=2048),
    state: str | None = Query(default=None, max_length=512),
    error: str | None = Query(default=None, max_length=128),
) -> RedirectResponse:
    """Validate callback, exchange code with PKCE, verify ID token, and issue session."""
    rate_limiter.check_and_record(
        f"oauth_callback:{get_client_ip(request)}", limit=30, window_seconds=60
    )
    settings = get_settings()
    frontend_base = settings.frontend_base_url.rstrip("/")

    def _error_redirect(err_code: str, target_path: str = "/login") -> RedirectResponse:
        resp = RedirectResponse(
            url=f"{frontend_base}{target_path}?oauth_error={err_code}",
            status_code=status.HTTP_302_FOUND,
        )
        resp.delete_cookie(
            key=OAUTH_TX_COOKIE_NAME,
            path="/",
            httponly=True,
            secure=settings.cookie_secure,
            samesite="lax",
        )
        return resp

    if error:
        mapped = "access_denied" if error == "access_denied" else "oauth_failed"
        logger.info("Google OAuth callback returned provider error: %s", mapped)
        return _error_redirect(mapped)

    if not code or not state:
        return _error_redirect("invalid_transaction")

    # Resolve optional current session for explicit account-linking transactions
    old_token, _ = get_token_from_request(request)
    current_user = await auth_service.get_user_from_token(db, old_token) if old_token else None
    binding_token = request.cookies.get(OAUTH_TX_COOKIE_NAME)

    try:
        user, redirect_to, intent = await oauth_service.complete_google_callback(
            db,
            code=code,
            state=state,
            browser_binding_token=binding_token,
            authenticated_user=current_user,
        )
    except OAuthFlowError as err:
        logger.warning(
            "Google OAuth callback rejected: code=%s detail=%s", err.code, err.log_message
        )
        err_page = (
            "/settings/security"
            if current_user is not None
            and err.code
            in (
                "already_linked",
                "email_mismatch",
            )
            else "/login"
        )
        return _error_redirect(err.code, err_page)

    resp = RedirectResponse(
        url=f"{frontend_base}{redirect_to}",
        status_code=status.HTTP_302_FOUND,
    )
    resp.delete_cookie(
        key=OAUTH_TX_COOKIE_NAME,
        path="/",
        httponly=True,
        secure=settings.cookie_secure,
        samesite="lax",
    )

    if intent == "login":
        if old_token:
            await auth_service.revoke_session(db, old_token)
        client_ip = request.client.host if request.client else None
        user_agent = request.headers.get("user-agent")
        _, raw_token = await auth_service.create_session(
            db=db,
            user_id=user.id,
            ip_address=client_ip,
            user_agent=user_agent,
        )
        samesite_policy: Literal["lax", "strict", "none"] = "lax"
        if settings.cookie_samesite in ("lax", "strict", "none"):
            samesite_policy = settings.cookie_samesite  # type: ignore[assignment]
        resp.set_cookie(
            key=settings.session_cookie_name,
            value=raw_token,
            max_age=settings.session_expire_days * 86400,
            httponly=True,
            samesite=samesite_policy,
            secure=settings.cookie_secure,
            path="/",
        )

    return resp


@router.get(
    "/google/status",
    response_model=GoogleLinkStatusResponse,
    summary="Check whether Google OAuth is linked to the current account",
)
async def get_google_link_status(
    current_user: CurrentUser,
    db: DatabaseSession,
) -> GoogleLinkStatusResponse:
    """Return Google connection status and whether password login is configured."""
    res = await db.execute(
        select(OAuthIdentity.id).where(
            OAuthIdentity.user_id == current_user.id,
            OAuthIdentity.provider == "google",
        )
    )
    return GoogleLinkStatusResponse(
        google_connected=res.scalar_one_or_none() is not None,
        has_password=current_user.password_hash is not None,
    )


@router.post(
    "/google/link",
    response_model=GoogleLinkInitResponse,
    summary="Initiate explicit Google account linking for the authenticated user",
)
async def initiate_google_link(
    payload: GoogleLinkInitRequest,
    current_user: CurrentUser,
    response: Response,
    db: DatabaseSession,
) -> GoogleLinkInitResponse:
    """Verify current credentials and initiate a single-use Google linking transaction."""
    rate_limiter.check_and_record(f"oauth_link:{current_user.id}", limit=10, window_seconds=60)
    settings = get_settings()

    if current_user.password_hash is not None:
        if not payload.password or not verify_password(
            payload.password, current_user.password_hash
        ):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Current password verification is required to link Google.",
            )

    try:
        auth_url, binding_token = await oauth_service.initiate_transaction(
            db,
            intent="link",
            redirect_to="/settings/security?oauth=linked",
            link_user_id=current_user.id,
        )
    except OAuthFlowError as err:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Google authentication is currently unavailable.",
        ) from err

    response.set_cookie(
        key=OAUTH_TX_COOKIE_NAME,
        value=binding_token,
        max_age=settings.google_oauth_transaction_ttl_seconds,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
        path="/",
    )
    return GoogleLinkInitResponse(authorization_url=auth_url)


@router.delete(
    "/google/link",
    response_model=MessageResponse,
    summary="Disconnect Google authentication from the current account",
)
async def unlink_google(
    current_user: CurrentUser,
    db: DatabaseSession,
) -> MessageResponse:
    """Remove Google link only when another login method (password) exists."""
    if current_user.password_hash is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot disconnect Google from an account without a password.",
        )
    await db.execute(
        delete(OAuthIdentity).where(
            OAuthIdentity.user_id == current_user.id,
            OAuthIdentity.provider == "google",
        )
    )
    return MessageResponse(message="Google account disconnected.")
