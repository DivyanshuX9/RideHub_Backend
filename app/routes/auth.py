import os
import hmac
import hashlib
import json
import secrets
import time
import httpx
from collections import defaultdict, deque
from urllib.parse import urlencode
from urllib.error import HTTPError, URLError
from urllib.request import Request as UrlRequest, urlopen
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from app.database import supabase_headers, rest

router = APIRouter(prefix="/auth", tags=["auth"])

GOOGLE_CLIENT_ID  = os.getenv("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET", "")
BACKEND_URL  = os.getenv("BACKEND_URL",  "https://backend-six-snowy-71.vercel.app").strip().rstrip("/")
FRONTEND_URL = os.getenv("FRONTEND_URL", "https://ride-hub-rho.vercel.app").strip().rstrip("/")
SESSION_SECRET = os.getenv("SESSION_SECRET") or "ridehub_session_secret_fixed_hmac_seed_2026"
_rate_buckets = defaultdict(deque)
IS_SECURE_COOKIE = FRONTEND_URL.startswith("https")


def _client_ip(request: Request) -> str:
    forwarded_for = request.headers.get("x-forwarded-for", "")
    if forwarded_for:
        return forwarded_for.split(",", 1)[0].strip()
    return request.client.host if request.client else "unknown"


def _check_rate_limit(request: Request, key: str, limit: int, window_seconds: int) -> None:
    now = time.monotonic()
    bucket_key = f"{key}:{_client_ip(request)}"
    bucket = _rate_buckets[bucket_key]
    while bucket and now - bucket[0] > window_seconds:
        bucket.popleft()
    if len(bucket) >= limit:
        raise HTTPException(status_code=429, detail="Too many attempts. Please try again later.")
    bucket.append(now)

    # Periodic cleanup to prevent unbounded memory growth
    if len(_rate_buckets) > 5000:
        dead_keys = [k for k, q in _rate_buckets.items() if not q or now - q[-1] > window_seconds]
        for k in dead_keys[:1000]:
            del _rate_buckets[k]


async def _supabase_request(method: str, path: str, params: dict | None = None, body: dict | None = None):
    url = rest(path)
    async with httpx.AsyncClient(timeout=10.0) as client:
        try:
            res = await client.request(
                method=method,
                url=url,
                params=params,
                json=body,
                headers=supabase_headers(),
            )
            raw = res.text
            data = res.json() if raw and res.status_code in (200, 201) else None
            return res.status_code, data
        except httpx.RequestError:
            raise HTTPException(status_code=503, detail="Database connection unavailable")


def _hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    key = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 260000).hex()
    return f"{salt}:{key}"


def _verify_password(password: str, stored: str) -> bool:
    try:
        salt, key = stored.split(":")
        expected = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 260000).hex()
        return hmac.compare_digest(expected, key)
    except Exception:
        return False


def _make_oauth_state() -> str:
    """Generate a signed CSRF state with timestamp."""
    ts = str(int(time.time()))
    nonce = secrets.token_hex(8)
    sig = hmac.new(SESSION_SECRET.encode(), f"{ts}:{nonce}".encode(), hashlib.sha256).hexdigest()[:16]
    return f"{ts}.{nonce}.{sig}"


def _verify_oauth_state(state: str | None) -> bool:
    """Verify that the OAuth state is authentic and not expired (15 minute validity)."""
    if not state:
        return False
    parts = state.split(".")
    if len(parts) != 3:
        return False
    ts, nonce, sig = parts
    try:
        created_at = int(ts)
        if time.time() - created_at > 900 or created_at > time.time() + 60:
            return False
    except ValueError:
        return False
    expected = hmac.new(SESSION_SECRET.encode(), f"{ts}:{nonce}".encode(), hashlib.sha256).hexdigest()[:16]
    return hmac.compare_digest(expected, sig)


def _make_token(user_id: str, max_age: int = 30 * 86400) -> str:
    """Create an HMAC-signed session token with expiration: <user_id>.<expiry>.<signature>"""
    exp = int(time.time()) + max_age
    payload = f"{user_id}:{exp}"
    sig = hmac.new(SESSION_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{user_id}.{exp}.{sig}"


def verify_token(token: str) -> str:
    """Verify HMAC token and expiration, returning user_id or raising 401."""
    if not token or not token.strip():
        raise HTTPException(status_code=401, detail="Missing session token")
    parts = token.strip().split(".")
    
    # New format: <user_id>.<exp>.<sig>
    if len(parts) == 3:
        user_id, exp_str, sig = parts
        try:
            exp = int(exp_str)
            if time.time() > exp:
                raise HTTPException(status_code=401, detail="Session expired")
        except ValueError:
            raise HTTPException(status_code=401, detail="Invalid session token")
        expected = hmac.new(SESSION_SECRET.encode(), f"{user_id}:{exp_str}".encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, sig):
            raise HTTPException(status_code=401, detail="Invalid session token")
        return user_id

    # Legacy format fallback: <user_id>.<sig>
    if len(parts) == 2:
        user_id, sig = parts
        expected = hmac.new(SESSION_SECRET.encode(), user_id.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, sig):
            raise HTTPException(status_code=401, detail="Invalid session token")
        return user_id

    raise HTTPException(status_code=401, detail="Invalid session token format")


class AuthRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=50)
    password: str = Field(..., min_length=1, max_length=128)


@router.post("/signup")
async def signup(request: Request, response: Response, body: AuthRequest):
    _check_rate_limit(request, "signup", limit=5, window_seconds=60)
    status, rows = await _supabase_request(
        "GET",
        "users",
        params={"username": f"eq.{body.username}", "select": "id"},
    )
    if status != 200:
        raise HTTPException(status_code=500, detail="Database error")
    if rows:
        raise HTTPException(status_code=409, detail="Username already taken")

    status, created = await _supabase_request(
        "POST",
        "users",
        body={"username": body.username, "password_hash": _hash_password(body.password)},
    )
    if status not in (200, 201) or not created:
        raise HTTPException(status_code=500, detail="Failed to create user")
    user = created[0]
    uid = str(user["id"])
    token = _make_token(uid)
    response.set_cookie(
        key="session_token",
        value=token,
        max_age=30 * 86400,
        httponly=True,
        secure=IS_SECURE_COOKIE,
        samesite="lax",
        path="/",
    )
    return {"id": uid, "username": user["username"], "session_token": token}


@router.post("/login")
async def login(request: Request, response: Response, body: AuthRequest):
    _check_rate_limit(request, "login", limit=5, window_seconds=60)
    status, rows = await _supabase_request(
        "GET",
        "users",
        params={"username": f"eq.{body.username}", "select": "id,username,password_hash"},
    )
    if status != 200:
        raise HTTPException(status_code=500, detail="Database error")
    if not rows or not _verify_password(body.password, rows[0]["password_hash"]):
        raise HTTPException(status_code=401, detail="Invalid username or password")
    uid = str(rows[0]["id"])
    token = _make_token(uid)
    response.set_cookie(
        key="session_token",
        value=token,
        max_age=30 * 86400,
        httponly=True,
        secure=IS_SECURE_COOKIE,
        samesite="lax",
        path="/",
    )
    return {"id": uid, "username": rows[0]["username"], "session_token": token}


@router.get("/google")
async def google_login(request: Request):
    _check_rate_limit(request, "google", limit=20, window_seconds=60)
    if not GOOGLE_CLIENT_ID or not GOOGLE_CLIENT_SECRET:
        raise HTTPException(status_code=501, detail="Google OAuth not configured")

    state = _make_oauth_state()
    params = urlencode({
        "client_id": GOOGLE_CLIENT_ID,
        "redirect_uri": f"{BACKEND_URL}/auth/google/callback",
        "response_type": "code",
        "scope": "openid email profile",
        "access_type": "offline",
        "state": state,
    })
    return RedirectResponse(f"https://accounts.google.com/o/oauth2/v2/auth?{params}")


@router.get("/google/callback")
async def google_callback(code: str = None, error: str = None, state: str = None):
    if error:
        return RedirectResponse(f"{FRONTEND_URL}/login?error=oauth_denied")

    if not code:
        return RedirectResponse(f"{FRONTEND_URL}/login?error=oauth_failed")

    # Cryptographically verify the OAuth state parameter against CSRF
    if not _verify_oauth_state(state):
        return RedirectResponse(f"{FRONTEND_URL}/login?error=invalid_state")

    if not GOOGLE_CLIENT_ID or not GOOGLE_CLIENT_SECRET:
        return RedirectResponse(f"{FRONTEND_URL}/login?error=oauth_failed")

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            token_res = await client.post("https://oauth2.googleapis.com/token", data={
                "code": code,
                "client_id": GOOGLE_CLIENT_ID,
                "client_secret": GOOGLE_CLIENT_SECRET,
                "redirect_uri": f"{BACKEND_URL}/auth/google/callback",
                "grant_type": "authorization_code",
            })
            if not token_res.is_success:
                return RedirectResponse(f"{FRONTEND_URL}/login?error=oauth_failed")

            access_token = token_res.json().get("access_token")
            if not access_token:
                return RedirectResponse(f"{FRONTEND_URL}/login?error=oauth_failed")

            user_res = await client.get("https://www.googleapis.com/oauth2/v2/userinfo",
                                        headers={"Authorization": f"Bearer {access_token}"})
            if not user_res.is_success:
                return RedirectResponse(f"{FRONTEND_URL}/login?error=oauth_failed")

            guser = user_res.json()
            email = guser.get("email", "")
            if not email:
                return RedirectResponse(f"{FRONTEND_URL}/login?error=oauth_failed")

            username = email.split("@")[0][:50]

            status, rows = await _supabase_request(
                "GET",
                "users",
                params={"username": f"eq.{username}", "select": "id,username"},
            )
            if status != 200:
                return RedirectResponse(f"{FRONTEND_URL}/login?error=oauth_failed")

            if rows:
                user = rows[0]
            else:
                status, created = await _supabase_request(
                    "POST",
                    "users",
                    body={"username": username, "password_hash": _hash_password(os.urandom(16).hex())},
                )
                if status not in (200, 201) or not created:
                    return RedirectResponse(f"{FRONTEND_URL}/login?error=oauth_failed")
                user = created[0]

            token = _make_token(str(user["id"]))
            redirect_resp = RedirectResponse(
                f"{FRONTEND_URL}/login?google_id={user['id']}&google_username={user['username']}&session_token={token}"
            )
            redirect_resp.set_cookie(
                key="session_token",
                value=token,
                max_age=30 * 86400,
                httponly=True,
                secure=IS_SECURE_COOKIE,
                samesite="lax",
                path="/",
            )
            return redirect_resp
    except Exception:
        return RedirectResponse(f"{FRONTEND_URL}/login?error=oauth_failed")


@router.get("/me")
async def get_current_user(request: Request, authorization: str | None = None):
    token = None
    if authorization and authorization.startswith("Bearer "):
        token = authorization.split("Bearer ", 1)[1].strip()
    elif "session_token" in request.cookies:
        token = request.cookies.get("session_token")
    if not token:
        raise HTTPException(status_code=401, detail="Not authenticated")
    user_id = verify_token(token)
    return {"id": user_id, "authenticated": True}

