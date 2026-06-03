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
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from app.database import supabase_headers, rest

router = APIRouter(prefix="/auth", tags=["auth"])

GOOGLE_CLIENT_ID  = os.getenv("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET", "")
BACKEND_URL  = os.getenv("BACKEND_URL",  "https://backend-six-snowy-71.vercel.app").strip().rstrip("/")
FRONTEND_URL = os.getenv("FRONTEND_URL", "https://ride-hub-rho.vercel.app").strip().rstrip("/")
SESSION_SECRET = os.getenv("SESSION_SECRET", secrets.token_hex(32))
_rate_buckets = defaultdict(deque)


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


def _supabase_request(method: str, path: str, params: dict | None = None, body: dict | None = None):
    url = rest(path)
    if params:
        url = f"{url}?{urlencode(params)}"

    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = UrlRequest(url, data=data, headers=supabase_headers(), method=method)
    try:
        with urlopen(req, timeout=10) as response:
            raw = response.read().decode("utf-8")
            return response.status, json.loads(raw) if raw else None
    except HTTPError as exc:
        return exc.code, None
    except URLError:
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


def _make_token(user_id: str) -> str:
    """Create an HMAC-signed session token: <user_id>.<signature>"""
    sig = hmac.new(SESSION_SECRET.encode(), user_id.encode(), hashlib.sha256).hexdigest()
    return f"{user_id}.{sig}"


def verify_token(token: str) -> str:
    """Verify token and return user_id, or raise 401."""
    try:
        user_id, sig = token.rsplit(".", 1)
    except ValueError:
        raise HTTPException(status_code=401, detail="Invalid session token")
    expected = hmac.new(SESSION_SECRET.encode(), user_id.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, sig):
        raise HTTPException(status_code=401, detail="Invalid session token")
    return user_id


class AuthRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=50)
    password: str = Field(..., min_length=1, max_length=128)


@router.post("/signup")
async def signup(request: Request, body: AuthRequest):
    _check_rate_limit(request, "signup", limit=5, window_seconds=60)
    status, rows = _supabase_request(
        "GET",
        "users",
        params={"username": f"eq.{body.username}", "select": "id"},
    )
    if status != 200:
        raise HTTPException(status_code=500, detail="Database error")
    if rows:
        raise HTTPException(status_code=409, detail="Username already taken")

    status, created = _supabase_request(
        "POST",
        "users",
        body={"username": body.username, "password_hash": _hash_password(body.password)},
    )
    if status not in (200, 201) or not created:
        raise HTTPException(status_code=500, detail="Failed to create user")
    user = created[0]
    uid = str(user["id"])
    return {"id": uid, "username": user["username"], "session_token": _make_token(uid)}


@router.post("/login")
async def login(request: Request, body: AuthRequest):
    _check_rate_limit(request, "login", limit=5, window_seconds=60)
    status, rows = _supabase_request(
        "GET",
        "users",
        params={"username": f"eq.{body.username}", "select": "id,username,password_hash"},
    )
    if status != 200:
        raise HTTPException(status_code=500, detail="Database error")
    if not rows or not _verify_password(body.password, rows[0]["password_hash"]):
        raise HTTPException(status_code=401, detail="Invalid username or password")
    uid = str(rows[0]["id"])
    return {"id": uid, "username": rows[0]["username"], "session_token": _make_token(uid)}


@router.get("/google")
async def google_login(request: Request):
    _check_rate_limit(request, "google", limit=20, window_seconds=60)
    if not GOOGLE_CLIENT_ID or not GOOGLE_CLIENT_SECRET:
        raise HTTPException(status_code=501, detail="Google OAuth not configured")

    state = secrets.token_urlsafe(16)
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

            status, rows = _supabase_request(
                "GET",
                "users",
                params={"username": f"eq.{username}", "select": "id,username"},
            )
            if status != 200:
                return RedirectResponse(f"{FRONTEND_URL}/login?error=oauth_failed")

            if rows:
                user = rows[0]
            else:
                status, created = _supabase_request(
                    "POST",
                    "users",
                    body={"username": username, "password_hash": _hash_password(os.urandom(16).hex())},
                )
                if status not in (200, 201) or not created:
                    return RedirectResponse(f"{FRONTEND_URL}/login?error=oauth_failed")
                user = created[0]

            return RedirectResponse(
                f"{FRONTEND_URL}/login?google_id={user['id']}&google_username={user['username']}&session_token={_make_token(str(user['id']))}"
            )
    except Exception:
        return RedirectResponse(f"{FRONTEND_URL}/login?error=oauth_failed")
