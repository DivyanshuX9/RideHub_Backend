# Google OAuth Setup Guide

## Current Status
- Backend OAuth routes implemented (`/auth/google`, `/auth/google/callback`, and single-use `POST /auth/exchange`)
- Production backend deployed on Vercel (`https://backend-six-snowy-71.vercel.app`)
- Production frontend deployed on Vercel (`https://ride-hub-rho.vercel.app`)
- When `GOOGLE_CLIENT_ID` or `GOOGLE_CLIENT_SECRET` is omitted, `GET /auth/google` redirects cleanly to `{trusted_frontend}/login?error=google_not_configured`

## To Enable Google Login

### Step 1: Get Google OAuth Credentials
1. Go to [Google Cloud Console](https://console.cloud.google.com/)
2. Create a new project or select an existing one
3. Configure the **OAuth consent screen** (External or Internal) with `openid`, `email`, and `profile` scopes
4. Go to **APIs & Services → Credentials → Create Credentials → OAuth client ID**
5. Choose **Web application**
6. Add **Authorized JavaScript origins**:
   - `https://ride-hub-rho.vercel.app`
   - `http://localhost:3000` (for local development)
7. Add **Authorized redirect URIs**:
   - `https://backend-six-snowy-71.vercel.app/auth/google/callback`
   - `http://localhost:8000/auth/google/callback` (for local development)
8. Copy the **Client ID** (`*.apps.googleusercontent.com`) and **Client Secret**

### Step 2: Configure Environment Variables
Add these values to your Vercel Project Settings (**Environment Variables**) and your local gitignored `backend/.env`:

| Key | Local Value | Production (Vercel) Value |
|---|---|---|
| `GOOGLE_CLIENT_ID` | `<client-id>.apps.googleusercontent.com` | `<client-id>.apps.googleusercontent.com` |
| `GOOGLE_CLIENT_SECRET` | `<client-secret>` | `<client-secret>` |
| `BACKEND_URL` | `http://localhost:8000` | `https://backend-six-snowy-71.vercel.app` |
| `FRONTEND_URL` | `http://localhost:3000` | `https://ride-hub-rho.vercel.app` |
| `ALLOWED_ORIGINS` | `http://localhost:3000,http://127.0.0.1:3000` | `https://ride-hub-rho.vercel.app` |
| `SESSION_SECRET` | random 64-hex string | random 64-hex string (required in prod) |

Redeploy Vercel after updating environment variables.

## How the Flow Works
1. Frontend navigates to `{API_URL}/auth/google?next_origin=<window.location.origin>`
2. Backend validates `next_origin` against trusted frontend origins (`FRONTEND_URL`, `ALLOWED_ORIGINS`, `https://ride-hub*.vercel.app`, and local dev `:3000`), encodes it into an HMAC-signed `state`, and redirects to Google's OAuth 2.0 consent screen with an allowlisted `redirect_uri`
3. User approves; Google redirects to `{effective_backend}/auth/google/callback?code=...&state=...`
4. Backend verifies `state`, exchanges the authorization code for an access token, verifies `verified_email == true`, and finds or creates the `g_<hash>_<name>` user in Supabase (re-fetching cleanly on concurrent `409` inserts)
5. Backend redirects to `{trusted_frontend}/login?oauth_code=<short-lived-hmac-code>` (never exposing `session_token` in the URL)
6. Frontend calls `POST /auth/exchange` with `{"code": oauth_code}` to obtain `session_token` and set the `HttpOnly` `session_token` cookie

> **Serverless note:** Single-use `oauth_code` replay tracking (`_consumed_oauth_nonces`) is enforced per warm Python worker instance within the 60-second code TTL because no `oauth_nonces` table is provisioned in Supabase migrations.

## Troubleshooting
- **`?error=google_not_configured`**: `GOOGLE_CLIENT_ID` or `GOOGLE_CLIENT_SECRET` is empty on the backend
- **`redirect_uri_mismatch`**: Ensure both `https://backend-six-snowy-71.vercel.app/auth/google/callback` and `http://localhost:8000/auth/google/callback` are registered in Google Cloud Console, and `BACKEND_URL` matches your active backend origin
- **`?error=invalid_state`**: OAuth `state` expired (>15 minutes) or `SESSION_SECRET` changed between `/auth/google` and `/auth/google/callback`
- **`?error=oauth_denied`**: User cancelled consent on Google
- **`?error=oauth_failed`**: Token exchange failed, user email is unverified, or Supabase user lookup/creation failed
