# Google OAuth Setup Guide

## Current Status
- ✅ Backend OAuth routes implemented (`/auth/google` and `/auth/google/callback`)
- ✅ Frontend Google button added (currently disabled)
- ⏳ Waiting for Google OAuth credentials

## To Enable Google Login

### Step 1: Get Google OAuth Credentials
1. Go to [Google Cloud Console](https://console.cloud.google.com/)
2. Create a new project or select existing one
3. Enable **Google+ API** (APIs & Services → Library → search "Google+")
4. Go to **Credentials** → **Create OAuth 2.0 Client ID**
5. Choose **Web application**
6. Add authorized redirect URIs:
   - `https://ridehub-backend-o9o8.onrender.com/auth/google/callback`
   - `http://localhost:8000/auth/google/callback` (for local dev)
7. Copy the **Client ID** and **Client Secret**

### Step 2: Add to Render Environment
Go to Render Dashboard → `ridehub-backend-o9o8` → **Environment** tab and add:

| Key | Value |
|---|---|
| `GOOGLE_CLIENT_ID` | Paste from Google Cloud Console |
| `GOOGLE_CLIENT_SECRET` | Paste from Google Cloud Console |
| `FRONTEND_URL` | `https://ride-hub-rho.vercel.app` |

Render will auto-redeploy after saving.

### Step 3: Enable Frontend Button
Once backend is deployed with credentials, uncomment the Google button in `app/login/page.tsx`:
- Remove `disabled` attribute from the Google button
- Change text from "Coming Soon" to "Continue with Google"

### Step 4: Test
1. Go to login page
2. Click "Continue with Google"
3. You'll be redirected to Google login
4. After auth, you'll be logged in automatically

## How It Works
1. Frontend redirects to `backend/auth/google`
2. Backend redirects to Google OAuth consent screen
3. User approves, Google redirects to `backend/auth/google/callback?code=...`
4. Backend exchanges code for access token
5. Backend fetches user info from Google
6. Backend creates/finds user in Supabase
7. Backend redirects to frontend with `?google_id=&google_username=`
8. Frontend auto-logs in via localStorage

## Troubleshooting
- **422 Unprocessable Entity**: Missing `GOOGLE_CLIENT_ID` or `GOOGLE_CLIENT_SECRET`
- **Redirect URI mismatch**: Ensure exact match in Google Cloud Console
- **No email in response**: User didn't grant email permission (rare)
