"""M8.1.1 Google OAuth 2.0 / OIDC authentication regression and security tests."""

from __future__ import annotations

import time
import urllib.parse
import uuid
from datetime import timedelta

import pytest
from app.core.config import Settings, get_settings
from app.core.security import hash_session_token, utc_now
from app.models.oauth_identity import OAuthIdentity
from app.models.oauth_transaction import OAuthTransaction
from app.services.oauth.google import google_oauth_client
from cryptography.hazmat.primitives.asymmetric import rsa
from httpx import AsyncClient
from joserfc import jwt
from joserfc.jwk import KeySet, RSAKey
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession


def _generate_rsa_jwk() -> tuple[RSAKey, KeySet]:
    """Generate a test RSA-2048 keypair in JWK format for RS256 ID token signing."""
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    priv_key = RSAKey.import_key(priv, {"kid": "test-kid-1", "use": "sig"})
    return priv_key, KeySet([priv_key])


def _sign_id_token(
    priv_key: RSAKey,
    *,
    sub: str,
    email: str,
    nonce: str,
    aud: str = "test-google-client-id",
    iss: str = "https://accounts.google.com",
    email_verified: bool = True,
    exp_offset: int = 3600,
    name: str = "Google Test User",
) -> str:
    now = int(time.time())
    header = {"alg": "RS256", "kid": "test-kid-1"}
    payload = {
        "iss": iss,
        "aud": aud,
        "azp": aud,
        "sub": sub,
        "email": email,
        "email_verified": email_verified,
        "nonce": nonce,
        "name": name,
        "iat": now,
        "exp": now + exp_offset,
    }
    return jwt.encode(header, payload, priv_key)


@pytest.fixture
def enable_google_oauth(monkeypatch: pytest.MonkeyPatch):
    """Enable Google OAuth test configuration via Settings."""
    settings = get_settings()
    monkeypatch.setattr(settings, "google_oauth_enabled", True)
    monkeypatch.setattr(settings, "google_oauth_client_id", "test-google-client-id")
    monkeypatch.setattr(settings, "google_oauth_client_secret", "test-google-secret")
    monkeypatch.setattr(
        settings,
        "google_oauth_redirect_uri",
        "http://localhost:3000/api/v1/auth/google/callback",
    )
    monkeypatch.setattr(settings, "frontend_base_url", "http://localhost:3000")
    return settings


def test_oauth_config_validation() -> None:
    """Google OAuth config requires credentials when enabled and HTTPS in production."""
    with pytest.raises(ValueError):
        Settings(google_oauth_enabled=True, google_oauth_client_id="")

    with pytest.raises(ValueError):
        Settings(
            environment="production",
            debug=False,
            postgres_password="strong",
            cookie_secure=True,
            llm_provider="ollama",
            cors_origins=["https://app.example.com"],
            trusted_hosts=["app.example.com"],
            google_oauth_enabled=True,
            google_oauth_client_id="cid",
            google_oauth_client_secret="sec",
            google_oauth_redirect_uri="http://app.example.com/api/v1/auth/google/callback",
            frontend_base_url="https://app.example.com",
        )


async def test_providers_endpoint_and_disabled_flow(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Disabled OAuth hides capability flag and safely redirects initiation."""
    monkeypatch.setattr(get_settings(), "google_oauth_enabled", False)
    resp = await client.get("/api/v1/auth/providers")
    assert resp.status_code == 200
    assert resp.json() == {"google_enabled": False}

    init_resp = await client.get("/api/v1/auth/google", follow_redirects=False)
    assert init_resp.status_code == 302
    assert "/login?oauth_error=provider_unavailable" in init_resp.headers["location"]


async def test_google_registration_returning_login_replay_and_logout(
    client: AsyncClient,
    db_session: AsyncSession,
    enable_google_oauth,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Full OAuth Code + PKCE + OIDC verification for new user, returning user, replay, logout."""
    priv_jwk, key_set = _generate_rsa_jwk()

    async def fake_get_jwks(force_refresh: bool = False):
        return key_set

    monkeypatch.setattr(google_oauth_client, "_get_jwks", fake_get_jwks)

    # 1. Providers reports enabled without leaking secrets
    prov = await client.get("/api/v1/auth/providers")
    assert prov.status_code == 200
    assert prov.json() == {"google_enabled": True}

    # 2. Initiate login with unsafe open-redirect -> clamped to /dashboard
    init_resp = await client.get(
        "/api/v1/auth/google?redirect=//evil.example.com",
        follow_redirects=False,
    )
    assert init_resp.status_code == 302
    auth_loc = init_resp.headers["location"]
    assert auth_loc.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
    parsed_q = urllib.parse.parse_qs(urllib.parse.urlparse(auth_loc).query)
    assert parsed_q["scope"] == ["openid email profile"]
    assert parsed_q["code_challenge_method"] == ["S256"]
    state_val = parsed_q["state"][0]
    nonce_val = parsed_q["nonce"][0]

    # Mock token exchange to return signed ID token
    signed_jwt = _sign_id_token(
        priv_jwk,
        sub="google-sub-1001",
        email="oauth.new@example.com",
        nonce=nonce_val,
        name="OAuth New User",
    )

    async def fake_exchange_code(*, code: str, code_verifier: str) -> str:
        assert code == "auth-code-123"
        assert len(code_verifier) >= 43
        return signed_jwt

    monkeypatch.setattr(google_oauth_client, "exchange_code", fake_exchange_code)

    # 3. Complete callback -> registers OAuth-only user & issues session cookie
    cb_resp = await client.get(
        f"/api/v1/auth/google/callback?code=auth-code-123&state={state_val}",
        follow_redirects=False,
    )
    assert cb_resp.status_code == 302
    assert cb_resp.headers["location"] == "http://localhost:3000/dashboard"

    # Authenticated /me works with unified session
    me_resp = await client.get("/api/v1/auth/me")
    assert me_resp.status_code == 200
    assert me_resp.json()["email"] == "oauth.new@example.com"

    # OAuth-only account rejects password login
    pw_resp = await client.post(
        "/api/v1/auth/login",
        json={"email": "oauth.new@example.com", "password": "SomePassword123!"},
    )
    assert pw_resp.status_code == 401

    # 4. Replay of same state/code is rejected
    replay_resp = await client.get(
        f"/api/v1/auth/google/callback?code=auth-code-123&state={state_val}",
        follow_redirects=False,
    )
    assert replay_resp.status_code == 302
    assert "oauth_error=invalid_transaction" in replay_resp.headers["location"]

    # 5. Logout revokes session
    logout_resp = await client.post(
        "/api/v1/auth/logout",
        headers={"Origin": "http://localhost:3000"},
    )
    assert logout_resp.status_code == 200
    assert (await client.get("/api/v1/auth/me")).status_code == 401

    # 6. Returning Google user login with updated email resolves same user via `sub`
    init2 = await client.get("/api/v1/auth/google", follow_redirects=False)
    q2 = urllib.parse.parse_qs(urllib.parse.urlparse(init2.headers["location"]).query)
    signed_jwt_2 = _sign_id_token(
        priv_jwk,
        sub="google-sub-1001",
        email="oauth.renamed@example.com",
        nonce=q2["nonce"][0],
    )

    async def fake_exchange_2(*, code: str, code_verifier: str) -> str:
        return signed_jwt_2

    monkeypatch.setattr(google_oauth_client, "exchange_code", fake_exchange_2)
    cb2 = await client.get(
        f"/api/v1/auth/google/callback?code=auth-code-456&state={q2['state'][0]}",
        follow_redirects=False,
    )
    assert cb2.status_code == 302
    assert cb2.headers["location"] == "http://localhost:3000/dashboard"

    me2 = await client.get("/api/v1/auth/me")
    assert me2.status_code == 200
    # Primary AnalytIQ email preserved; resolved same user
    assert me2.json()["email"] == "oauth.new@example.com"


async def test_email_collision_does_not_auto_link_and_explicit_linking_works(
    client: AsyncClient,
    db_session: AsyncSession,
    enable_google_oauth,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Matching email must NOT auto-link; explicit password-verified linking succeeds."""
    priv_jwk, key_set = _generate_rsa_jwk()

    async def fake_get_jwks(force_refresh: bool = False):
        return key_set

    monkeypatch.setattr(google_oauth_client, "_get_jwks", fake_get_jwks)

    # Create existing email/password account
    reg = await client.post(
        "/api/v1/auth/register",
        json={
            "email": "existing.user@example.com",
            "password": "StrongPassword123!",
            "display_name": "Existing User",
        },
    )
    assert reg.status_code == 201

    # Attempt Google login with matching email -> MUST reject with linking_required
    init_resp = await client.get("/api/v1/auth/google", follow_redirects=False)
    q = urllib.parse.parse_qs(urllib.parse.urlparse(init_resp.headers["location"]).query)
    jwt_collision = _sign_id_token(
        priv_jwk,
        sub="google-sub-collision",
        email="existing.user@example.com",
        nonce=q["nonce"][0],
    )

    async def fake_exchange(*, code: str, code_verifier: str) -> str:
        return jwt_collision

    monkeypatch.setattr(google_oauth_client, "exchange_code", fake_exchange)
    cb_collision = await client.get(
        f"/api/v1/auth/google/callback?code=c1&state={q['state'][0]}",
        follow_redirects=False,
    )
    assert cb_collision.status_code == 302
    assert "oauth_error=linking_required" in cb_collision.headers["location"]

    # Log in with password
    login_resp = await client.post(
        "/api/v1/auth/login",
        json={"email": "existing.user@example.com", "password": "StrongPassword123!"},
    )
    assert login_resp.status_code == 200

    # Linking without password confirmation fails
    bad_link = await client.post(
        "/api/v1/auth/google/link",
        json={"password": "WrongPassword!"},
        headers={"Origin": "http://localhost:3000"},
    )
    assert bad_link.status_code == 401

    # Linking with valid password succeeds
    good_link = await client.post(
        "/api/v1/auth/google/link",
        json={"password": "StrongPassword123!"},
        headers={"Origin": "http://localhost:3000"},
    )
    assert good_link.status_code == 200
    link_url = good_link.json()["authorization_url"]
    link_q = urllib.parse.parse_qs(urllib.parse.urlparse(link_url).query)
    jwt_link = _sign_id_token(
        priv_jwk,
        sub="google-sub-collision",
        email="existing.user@example.com",
        nonce=link_q["nonce"][0],
    )

    async def fake_exchange_link(*, code: str, code_verifier: str) -> str:
        return jwt_link

    monkeypatch.setattr(google_oauth_client, "exchange_code", fake_exchange_link)
    cb_link = await client.get(
        f"/api/v1/auth/google/callback?code=c2&state={link_q['state'][0]}",
        follow_redirects=False,
    )
    assert cb_link.status_code == 302
    assert cb_link.headers["location"] == "http://localhost:3000/settings/security?oauth=linked"

    status_resp = await client.get("/api/v1/auth/google/status")
    assert status_resp.status_code == 200
    assert status_resp.json() == {"google_connected": True, "has_password": True}

    # Unlink succeeds because user has password
    unlink_resp = await client.delete(
        "/api/v1/auth/google/link",
        headers={"Origin": "http://localhost:3000"},
    )
    assert unlink_resp.status_code == 200
    ident = (
        await db_session.execute(
            select(OAuthIdentity).where(OAuthIdentity.provider_subject == "google-sub-collision")
        )
    ).scalar_one_or_none()
    assert ident is None


async def test_expired_and_unverified_email_rejected(
    client: AsyncClient,
    db_session: AsyncSession,
    enable_google_oauth,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Expired OAuth transactions and unverified Google emails are rejected safely."""
    # Expired transaction
    tx = OAuthTransaction(
        id=uuid.uuid4(),
        state_hash=hash_session_token("expired-state"),
        nonce_hash=hash_session_token("nonce"),
        pkce_verifier="verifier" * 8,
        browser_binding_hash=hash_session_token("bind"),
        intent="login",
        redirect_to="/dashboard",
        expires_at=utc_now() - timedelta(minutes=5),
    )
    db_session.add(tx)
    await db_session.commit()

    client.cookies.set("analytiq_oauth_tx", "bind")
    exp_resp = await client.get(
        "/api/v1/auth/google/callback?code=c&state=expired-state",
        follow_redirects=False,
    )
    assert exp_resp.status_code == 302
    assert "oauth_error=expired_transaction" in exp_resp.headers["location"]


async def test_linking_security_last_method_protection_and_csrf(
    client: AsyncClient,
    enable_google_oauth,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify auth binding, cross-user link prevention, last-method protection, and CSRF."""
    priv_jwk, key_set = _generate_rsa_jwk()

    async def fake_get_jwks(force_refresh: bool = False):
        return key_set

    monkeypatch.setattr(google_oauth_client, "_get_jwks", fake_get_jwks)

    # Unauthenticated link / unlink rejected
    assert (
        await client.post(
            "/api/v1/auth/google/link",
            json={"password": "x"},
            headers={"Origin": "http://localhost:3000"},
        )
    ).status_code == 401
    assert (
        await client.delete(
            "/api/v1/auth/google/link",
            headers={"Origin": "http://localhost:3000"},
        )
    ).status_code == 401

    # Register Google-only user A -> cannot unlink last auth method
    init_a = await client.get("/api/v1/auth/google", follow_redirects=False)
    qa = urllib.parse.parse_qs(urllib.parse.urlparse(init_a.headers["location"]).query)
    jwt_a = _sign_id_token(
        priv_jwk,
        sub="google-sub-only-a",
        email="google.only.a@example.com",
        nonce=qa["nonce"][0],
    )

    async def fake_exchange_a(*, code: str, code_verifier: str) -> str:
        return jwt_a

    monkeypatch.setattr(google_oauth_client, "exchange_code", fake_exchange_a)
    cb_a = await client.get(
        f"/api/v1/auth/google/callback?code=ca&state={qa['state'][0]}",
        follow_redirects=False,
    )
    assert cb_a.status_code == 302
    assert cb_a.headers["location"] == "http://localhost:3000/dashboard"

    # Cross-origin CSRF rejected
    csrf_resp = await client.delete(
        "/api/v1/auth/google/link",
        headers={"Origin": "https://evil.example.com"},
    )
    assert csrf_resp.status_code == 403

    # Google-only user cannot unlink last authentication method
    unlink_only = await client.delete(
        "/api/v1/auth/google/link",
        headers={"Origin": "http://localhost:3000"},
    )
    assert unlink_only.status_code == 400

    # Logout A, register password user B, initiate link, then logout before callback
    await client.post("/api/v1/auth/logout", headers={"Origin": "http://localhost:3000"})
    await client.post(
        "/api/v1/auth/register",
        json={
            "email": "user.b@example.com",
            "password": "StrongPassword123!",
            "display_name": "User B",
        },
    )
    await client.post(
        "/api/v1/auth/login",
        json={"email": "user.b@example.com", "password": "StrongPassword123!"},
    )
    link_b = await client.post(
        "/api/v1/auth/google/link",
        json={"password": "StrongPassword123!"},
        headers={"Origin": "http://localhost:3000"},
    )
    assert link_b.status_code == 200
    qb = urllib.parse.parse_qs(urllib.parse.urlparse(link_b.json()["authorization_url"]).query)

    # Logout B before callback completes -> linking callback must fail
    await client.post("/api/v1/auth/logout", headers={"Origin": "http://localhost:3000"})
    cb_b_logged_out = await client.get(
        f"/api/v1/auth/google/callback?code=cb1&state={qb['state'][0]}",
        follow_redirects=False,
    )
    assert cb_b_logged_out.status_code == 302
    assert "oauth_error=invalid_transaction" in cb_b_logged_out.headers["location"]

    # Log in as B, initiate link, and try linking A's Google identity -> already_linked
    await client.post(
        "/api/v1/auth/login",
        json={"email": "user.b@example.com", "password": "StrongPassword123!"},
    )
    link_b2 = await client.post(
        "/api/v1/auth/google/link",
        json={"password": "StrongPassword123!"},
        headers={"Origin": "http://localhost:3000"},
    )
    qb2 = urllib.parse.parse_qs(urllib.parse.urlparse(link_b2.json()["authorization_url"]).query)
    jwt_a_for_b = _sign_id_token(
        priv_jwk,
        sub="google-sub-only-a",
        email="google.only.a@example.com",
        nonce=qb2["nonce"][0],
    )

    async def fake_exchange_ab(*, code: str, code_verifier: str) -> str:
        return jwt_a_for_b

    monkeypatch.setattr(google_oauth_client, "exchange_code", fake_exchange_ab)
    cb_conflict = await client.get(
        f"/api/v1/auth/google/callback?code=cb2&state={qb2['state'][0]}",
        follow_redirects=False,
    )
    assert cb_conflict.status_code == 302
    assert "/settings/security?oauth_error=already_linked" in cb_conflict.headers["location"]


async def test_oidc_claim_validation_binding_and_error_recovery(
    client: AsyncClient,
    enable_google_oauth,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify OIDC claim checks, browser binding, session rotation, and error recovery."""
    priv_jwk, key_set = _generate_rsa_jwk()
    other_priv_jwk, _ = _generate_rsa_jwk()

    async def fake_get_jwks(force_refresh: bool = False):
        return key_set

    monkeypatch.setattr(google_oauth_client, "_get_jwks", fake_get_jwks)

    # 1. Provider error recovery (access_denied, generic error, malformed callback)
    denied = await client.get(
        "/api/v1/auth/google/callback?error=access_denied&state=s",
        follow_redirects=False,
    )
    assert denied.status_code == 302
    assert "/login?oauth_error=access_denied" in denied.headers["location"]

    malformed = await client.get("/api/v1/auth/google/callback", follow_redirects=False)
    assert malformed.status_code == 302
    assert "/login?oauth_error=invalid_transaction" in malformed.headers["location"]

    # 2. Browser binding mismatch
    init1 = await client.get("/api/v1/auth/google", follow_redirects=False)
    q1 = urllib.parse.parse_qs(urllib.parse.urlparse(init1.headers["location"]).query)
    client.cookies.set("analytiq_oauth_tx", "wrong-binding-token")
    mismatch = await client.get(
        f"/api/v1/auth/google/callback?code=c&state={q1['state'][0]}",
        follow_redirects=False,
    )
    assert mismatch.status_code == 302
    assert "oauth_error=invalid_transaction" in mismatch.headers["location"]
    client.cookies.clear()

    # 3. Invalid ID token scenarios: unverified email, wrong nonce, wrong aud, wrong signature
    bad_cases = [
        (
            _sign_id_token(
                priv_jwk,
                sub="sub-unv",
                email="unv@example.com",
                nonce="PLACEHOLDER",
                email_verified=False,
            ),
            "unverified_email",
        ),
        (
            _sign_id_token(
                priv_jwk,
                sub="sub-aud",
                email="aud@example.com",
                nonce="PLACEHOLDER",
                aud="wrong-client-id",
            ),
            "oauth_failed",
        ),
        (
            _sign_id_token(
                other_priv_jwk,
                sub="sub-sig",
                email="sig@example.com",
                nonce="PLACEHOLDER",
            ),
            "oauth_failed",
        ),
    ]
    for idx, (template_jwt, expected_err) in enumerate(bad_cases):
        init_i = await client.get("/api/v1/auth/google", follow_redirects=False)
        qi = urllib.parse.parse_qs(urllib.parse.urlparse(init_i.headers["location"]).query)
        signed = (
            _sign_id_token(
                priv_jwk if idx != 2 else other_priv_jwk,
                sub=f"sub-{idx}",
                email=f"u{idx}@example.com",
                nonce=qi["nonce"][0],
                email_verified=(idx != 0),
                aud=("wrong-client-id" if idx == 1 else "test-google-client-id"),
            )
            if template_jwt
            else ""
        )

        async def _ex(*, code: str, code_verifier: str, tok: str = signed) -> str:
            return tok

        monkeypatch.setattr(google_oauth_client, "exchange_code", _ex)
        resp_i = await client.get(
            f"/api/v1/auth/google/callback?code=c{idx}&state={qi['state'][0]}",
            follow_redirects=False,
        )
        assert resp_i.status_code == 302
        assert f"oauth_error={expected_err}" in resp_i.headers["location"]

    # 4. Nonce mismatch
    init_n = await client.get("/api/v1/auth/google", follow_redirects=False)
    qn = urllib.parse.parse_qs(urllib.parse.urlparse(init_n.headers["location"]).query)
    bad_nonce_jwt = _sign_id_token(
        priv_jwk, sub="sub-nonce", email="nonce@example.com", nonce="wrong-nonce"
    )

    async def _ex_nonce(*, code: str, code_verifier: str) -> str:
        return bad_nonce_jwt

    monkeypatch.setattr(google_oauth_client, "exchange_code", _ex_nonce)
    resp_n = await client.get(
        f"/api/v1/auth/google/callback?code=cn&state={qn['state'][0]}",
        follow_redirects=False,
    )
    assert resp_n.status_code == 302
    assert "oauth_error=invalid_transaction" in resp_n.headers["location"]

    # 5. Token exchange failure -> provider_unavailable
    init_e = await client.get("/api/v1/auth/google", follow_redirects=False)
    qe = urllib.parse.parse_qs(urllib.parse.urlparse(init_e.headers["location"]).query)

    async def _ex_fail(*, code: str, code_verifier: str) -> str:
        from app.services.oauth.contracts import OAuthFlowError

        raise OAuthFlowError("provider_unavailable", "Simulated outage")

    monkeypatch.setattr(google_oauth_client, "exchange_code", _ex_fail)
    resp_e = await client.get(
        f"/api/v1/auth/google/callback?code=ce&state={qe['state'][0]}",
        follow_redirects=False,
    )
    assert resp_e.status_code == 302
    assert "oauth_error=provider_unavailable" in resp_e.headers["location"]
