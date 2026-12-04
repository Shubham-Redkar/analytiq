# Google OAuth 2.0 Setup Guide for AnalytIQ

This guide explains how to configure Google OAuth 2.0 / OpenID Connect for AnalytIQ in local development and production.

---

## 1. Google Cloud Console Configuration

1. Open [Google Cloud Console](https://console.cloud.google.com/) and create or select a project.
2. Navigate to **Google Auth Platform** (or **APIs & Services → OAuth consent screen**):
   - **Branding:** Set App name (`AnalytIQ`), user support email, and developer contact email.
   - **Audience:** Select **External** (for personal Google accounts during testing and public release).
   - **Test users (Testing mode):** While the app is in **Testing** status, add the Google email addresses that are allowed to sign in.
   - **Data Access / Scopes:** Add only the non-sensitive OpenID Connect scopes:
     - `openid`
     - `.../auth/userinfo.email` (`email`)
     - `.../auth/userinfo.profile` (`profile`)
     - Do **not** request Gmail, Drive, Calendar, or offline refresh scopes.
3. Navigate to **Clients → Create Client** (or **Credentials → Create Credentials → OAuth client ID**):
   - **Application type:** `Web application`
   - **Name:** `AnalytIQ Web Client`
   - **Authorized JavaScript origins:** Not required for server-side Authorization Code flow, or optionally `http://localhost:3000` for local development.
   - **Authorized redirect URIs (must match scheme, host, port, and path exactly):**
     - Local development:
       ```text
       http://localhost:3000/api/v1/auth/google/callback
       ```
     - Production (example):
       ```text
       https://your-domain.example/api/v1/auth/google/callback
       ```
   > **Important:** Use `http://localhost:3000` consistently in the browser during local development. Do not mix `localhost` and `127.0.0.1`, as cookies are host-bound.
4. Copy the generated **Client ID** and **Client Secret**. Never commit these values or downloaded JSON files to Git.

---

## 2. Backend Environment Configuration

Add the following variables to your untracked local `backend/.env` file:

```env
GOOGLE_OAUTH_ENABLED=true
GOOGLE_OAUTH_CLIENT_ID=<your-google-client-id>
GOOGLE_OAUTH_CLIENT_SECRET=<your-google-client-secret>
GOOGLE_OAUTH_REDIRECT_URI=http://localhost:3000/api/v1/auth/google/callback
GOOGLE_OAUTH_TRANSACTION_TTL_SECONDS=600
FRONTEND_BASE_URL=http://localhost:3000
```

- Keep `GOOGLE_OAUTH_CLIENT_SECRET` strictly in `backend/.env` — never place it in `frontend/.env*` or `NEXT_PUBLIC_*` variables.
- When `ENVIRONMENT=production`, AnalytIQ enforces `https://` for both `GOOGLE_OAUTH_REDIRECT_URI` and `FRONTEND_BASE_URL`.

---

## 3. Restart & Verification

1. Restart the FastAPI backend so the updated environment variables take effect.
2. Open `http://localhost:3000/login` or `http://localhost:3000/register` — the **Continue with Google** button appears automatically when `GET /api/v1/auth/providers` returns `{"google_enabled": true}`.
3. Verify:
   - New Google account registration creates an AnalytIQ user and opens `/dashboard`.
   - Returning Google sign-in resolves the same account.
   - Matching-email existing password accounts prompt explicit sign-in and linking via **Account Security** (`/settings/security`).

---

## 4. Publishing & Billing Notes

- Standard OpenID Connect sign-in (`openid`, `email`, `profile`) uses free non-sensitive scopes and does **not** require Gemini API billing or paid Google Cloud services.
- When moving from **Testing** mode (up to 100 test users) to **In production** for general public access, publish the app under **Google Auth Platform → Audience**.
