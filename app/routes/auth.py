import asyncio
import base64
import hashlib
import hmac
import os
import re
import secrets
import threading
import time
import weakref
from collections import OrderedDict, deque
from urllib.parse import urlencode, urlparse
import httpx
from fastapi import APIRouter, Header, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field, field_validator
from app.database import rest, supabase_headers
from app.http_client import managed_http_client

router = APIRouter(prefix="/auth", tags=["auth"])

GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET", "")
BACKEND_URL = os.getenv("BACKEND_URL", "https://backend-six-snowy-71.vercel.app").strip().rstrip("/")
FRONTEND_URL = os.getenv("FRONTEND_URL", "https://ride-hub-rho.vercel.app").strip().rstrip("/")

_EPHEMERAL_SECRET = secrets.token_hex(32)


def get_session_secret() -> str:
    return (os.getenv("SESSION_SECRET") or "").strip() or _EPHEMERAL_SECRET


SESSION_SECRET = get_session_secret()


_VERCEL_PREVIEW_RE = re.compile(r"^https://ride-hub(-[a-z0-9-]+)?\.vercel\.app$")


def _extract_origin(url: str) -> tuple[str, str]:
    parsed = urlparse(url)
    return parsed.scheme.lower(), parsed.netloc.lower()


def _normalize_origin(raw: str | None) -> str | None:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip().rstrip("/")
    if not s:
        return None
    parsed = urlparse(s)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https") or not parsed.netloc:
        return None
    if parsed.path not in ("", "/") or parsed.params or parsed.query or parsed.fragment:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    return f"{scheme}://{parsed.netloc.lower()}"


def _is_prod_env() -> bool:
    return (
        os.getenv("ENVIRONMENT", "").strip().lower() == "production"
        or os.getenv("VERCEL", "").strip() == "1"
        or os.getenv("RENDER", "").strip() == "1"
    )


def _is_trusted_frontend_origin(origin: str | None) -> bool:
    norm = _normalize_origin(origin)
    if not norm:
        return False
    frontend_norm = _normalize_origin(FRONTEND_URL)
    if frontend_norm and norm == frontend_norm:
        return True
    allowed_env = os.getenv("ALLOWED_ORIGINS", "")
    allowed_set = {
        o for o in (_normalize_origin(item) for item in allowed_env.split(",")) if o
    }
    if norm in allowed_set:
        return True
    if _VERCEL_PREVIEW_RE.match(norm):
        return True
    if not _is_prod_env() and norm in ("http://localhost:3000", "http://127.0.0.1:3000"):
        return True
    return False


def _resolve_trusted_frontend(next_origin: str | None) -> str:
    norm = _normalize_origin(next_origin)
    if norm and _is_trusted_frontend_origin(norm):
        return norm
    return _normalize_origin(FRONTEND_URL) or FRONTEND_URL.strip().rstrip("/")


def _effective_backend_url(request: Request) -> str:
    if (
        os.getenv("VERCEL", "").strip() != "1"
        and os.getenv("RENDER", "").strip() != "1"
        and (request.url.hostname or "").lower() == "localhost"
        and request.url.port == 8000
    ):
        return "http://localhost:8000"
    return BACKEND_URL.strip().rstrip("/")


def _cookie_settings(request: Request) -> tuple[bool, str]:
    forwarded_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    is_https = (
        request.url.scheme.lower() == "https"
        or forwarded_proto == "https"
        or (
            BACKEND_URL.strip().lower().startswith("https")
            and (os.getenv("VERCEL", "").strip() == "1" or os.getenv("RENDER", "").strip() == "1")
        )
    )
    if not is_https:
        return False, "lax"

    backend_origin = _normalize_origin(_effective_backend_url(request))
    req_origin = _normalize_origin(request.headers.get("origin"))
    if req_origin:
        samesite = "none" if req_origin != backend_origin else "lax"
    else:
        frontend_origin = _normalize_origin(FRONTEND_URL)
        samesite = "none" if (frontend_origin and frontend_origin != backend_origin) else "lax"
    return True, samesite


IS_SECURE_COOKIE = BACKEND_URL.startswith("https")
_COOKIE_SAMESITE = (
    "none"
    if (
        BACKEND_URL.startswith("https")
        and FRONTEND_URL.startswith("https")
        and _extract_origin(BACKEND_URL) != _extract_origin(FRONTEND_URL)
    )
    else "lax"
)

_MAX_RATE_BUCKETS = 5000
_rate_buckets: OrderedDict[str, deque[float]] = OrderedDict()
_rate_data_lock = threading.Lock()
_rate_loop_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)

_MAX_CONSUMED_NONCES = 5000
_consumed_oauth_nonces: OrderedDict[str, float] = OrderedDict()
_nonce_data_lock = threading.Lock()
_nonce_loop_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)


def _get_loop_lock(
    mapping: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock],
    guard: threading.Lock,
) -> asyncio.Lock | None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    with guard:
        lock = mapping.get(loop)
        if lock is None:
            lock = asyncio.Lock()
            mapping[loop] = lock
        return lock


def _client_ip(request: Request) -> str:
    real_ip = (request.headers.get("x-real-ip") or "").strip()
    if real_ip:
        return real_ip
    forwarded_for = (request.headers.get("x-forwarded-for") or "").strip()
    if forwarded_for:
        parts = [p.strip() for p in forwarded_for.split(",") if p.strip()]
        if parts:
            return parts[-1]
    return request.client.host if request.client else "unknown"


def _consume_rate_bucket(bucket_key: str, limit: int, window_seconds: int, now: float) -> None:
    bucket = _rate_buckets.get(bucket_key)
    if bucket is None:
        bucket = deque()
        _rate_buckets[bucket_key] = bucket
    else:
        _rate_buckets.move_to_end(bucket_key)

    while bucket and now - bucket[0] > window_seconds:
        bucket.popleft()
    if len(bucket) >= limit:
        raise HTTPException(status_code=429, detail="Too many attempts. Please try again later.")
    bucket.append(now)

    while len(_rate_buckets) > _MAX_RATE_BUCKETS:
        _rate_buckets.popitem(last=False)


async def _check_rate_limit(
    request: Request,
    key: str,
    limit: int,
    window_seconds: int,
    username: str | None = None,
) -> None:
    ip = _client_ip(request)
    keys = [f"{key}:ip:{ip}"]
    if username is not None and username.strip():
        keys.append(f"{key}:user:{username.strip().lower()}")

    async_lock = _get_loop_lock(_rate_loop_locks, _rate_data_lock)
    if async_lock is not None:
        async with async_lock:
            now = time.monotonic()
            with _rate_data_lock:
                for b_key in keys:
                    _consume_rate_bucket(b_key, limit, window_seconds, now)
    else:
        now = time.monotonic()
        with _rate_data_lock:
            for b_key in keys:
                _consume_rate_bucket(b_key, limit, window_seconds, now)


async def _supabase_request(method: str, path: str, params: dict | None = None, body: dict | None = None):
    url = rest(path)
    async with managed_http_client(timeout=10.0, httpx_module=httpx) as client:
        try:
            res = await client.request(
                method=method,
                url=url,
                params=params,
                json=body,
                headers=supabase_headers(),
            )
            raw = res.text
            data = None
            if raw and res.status_code in (200, 201):
                try:
                    data = res.json()
                except ValueError:
                    data = None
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


def _make_oauth_state(frontend_origin: str | None = None) -> str:
    """Generate a signed CSRF state with timestamp and optional base64url frontend origin."""
    secret = get_session_secret()
    ts = str(int(time.time()))
    nonce = secrets.token_hex(8)
    if frontend_origin:
        origin_b64 = base64.urlsafe_b64encode(frontend_origin.encode("utf-8")).decode("ascii").rstrip("=")
        sig = hmac.new(
            secret.encode(),
            f"{ts}:{nonce}:{origin_b64}".encode(),
            hashlib.sha256,
        ).hexdigest()[:16]
        return f"{ts}.{nonce}.{origin_b64}.{sig}"
    sig = hmac.new(secret.encode(), f"{ts}:{nonce}".encode(), hashlib.sha256).hexdigest()[:16]
    return f"{ts}.{nonce}.{sig}"


def _verify_oauth_state(state: str | None) -> bool:
    """Verify that the OAuth state is authentic and not expired (15 minute validity)."""
    if not state or not isinstance(state, str):
        return False
    parts = state.split(".")
    if len(parts) == 3:
        ts, nonce, sig = parts
        signed_payload = f"{ts}:{nonce}"
    elif len(parts) == 4:
        ts, nonce, origin_b64, sig = parts
        if not origin_b64:
            return False
        signed_payload = f"{ts}:{nonce}:{origin_b64}"
    else:
        return False
    try:
        created_at = int(ts)
        if time.time() - created_at > 900 or created_at > time.time() + 60:
            return False
    except ValueError:
        return False
    secret = get_session_secret()
    expected = hmac.new(secret.encode(), signed_payload.encode(), hashlib.sha256).hexdigest()[:16]
    return hmac.compare_digest(expected, sig)


def _extract_oauth_state_origin(state: str | None) -> str | None:
    """Extract and re-validate frontend origin from a verified 4-part OAuth state."""
    if not _verify_oauth_state(state):
        return None
    parts = state.split(".")
    if len(parts) != 4:
        return None
    origin_b64 = parts[2]
    try:
        padded = origin_b64 + "=" * (-len(origin_b64) % 4)
        decoded = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
    except Exception:
        return None
    norm = _normalize_origin(decoded)
    if norm and _is_trusted_frontend_origin(norm):
        return norm
    return None


def _make_oauth_code(user_id: str, max_age: int = 60) -> str:
    """Create a short-lived single-use HMAC-signed OAuth exchange code: <user_id>.<exp>.<nonce>.<sig>."""
    secret = get_session_secret()
    exp = int(time.time()) + max_age
    nonce = secrets.token_hex(12)
    payload = f"oauth:{user_id}:{exp}:{nonce}"
    sig = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{user_id}.{exp}.{nonce}.{sig}"


def _verify_oauth_code(code: str) -> tuple[str, float, str]:
    if not code or not code.strip():
        raise HTTPException(status_code=401, detail="Missing OAuth code")
    parts = code.strip().rsplit(".", 3)
    if len(parts) != 4 or any(not p for p in parts):
        raise HTTPException(status_code=401, detail="Invalid OAuth code format")
    user_id, exp_str, nonce, sig = parts
    try:
        exp = int(exp_str)
    except ValueError:
        raise HTTPException(status_code=401, detail="Invalid OAuth code")
    if time.time() > exp:
        raise HTTPException(status_code=401, detail="OAuth code expired")
    secret = get_session_secret()
    expected = hmac.new(
        secret.encode(),
        f"oauth:{user_id}:{exp_str}:{nonce}".encode(),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(expected, sig):
        raise HTTPException(status_code=401, detail="Invalid OAuth code signature")
    return user_id, float(exp), nonce


async def _consume_oauth_nonce(nonce: str, exp: float) -> None:
    def _check_and_mark() -> None:
        now = time.time()
        expired = [k for k, v in _consumed_oauth_nonces.items() if now > v]
        for k in expired:
            del _consumed_oauth_nonces[k]
        if nonce in _consumed_oauth_nonces:
            raise HTTPException(status_code=401, detail="OAuth code already used")
        _consumed_oauth_nonces[nonce] = exp
        while len(_consumed_oauth_nonces) > _MAX_CONSUMED_NONCES:
            _consumed_oauth_nonces.popitem(last=False)

    async_lock = _get_loop_lock(_nonce_loop_locks, _nonce_data_lock)
    if async_lock is not None:
        async with async_lock:
            with _nonce_data_lock:
                _check_and_mark()
    else:
        with _nonce_data_lock:
            _check_and_mark()


def _make_token(user_id: str, max_age: int = 30 * 86400) -> str:
    """Create an HMAC-signed session token with expiration: <user_id>.<expiry>.<signature>"""
    secret = get_session_secret()
    exp = int(time.time()) + max_age
    payload = f"{user_id}:{exp}"
    sig = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{user_id}.{exp}.{sig}"


def verify_token(token: str) -> str:
    """Verify HMAC token and expiration, returning user_id or raising 401."""
    if not token or not token.strip():
        raise HTTPException(status_code=401, detail="Missing session token")
    parts = token.strip().split(".")

    if len(parts) != 3:
        raise HTTPException(status_code=401, detail="Invalid session token format")

    user_id, exp_str, sig = parts
    try:
        exp = int(exp_str)
        if time.time() > exp:
            raise HTTPException(status_code=401, detail="Session expired")
    except ValueError:
        raise HTTPException(status_code=401, detail="Invalid session token")

    secret = get_session_secret()
    expected = hmac.new(secret.encode(), f"{user_id}:{exp_str}".encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, sig):
        raise HTTPException(status_code=401, detail="Invalid session token")
    return user_id


def _set_session_cookie(response: Response, token: str, request: Request | None = None) -> None:
    if request is not None:
        secure, samesite = _cookie_settings(request)
    else:
        secure, samesite = IS_SECURE_COOKIE, _COOKIE_SAMESITE
    response.set_cookie(
        key="session_token",
        value=token,
        max_age=30 * 86400,
        httponly=True,
        secure=secure,
        samesite=samesite,
        path="/",
    )


def _google_username_for_email(email: str) -> str:
    norm = email.strip().lower()
    digest = hashlib.sha256(norm.encode()).hexdigest()[:12]
    local = norm.split("@", 1)[0]
    sanitized = re.sub(r"[^a-zA-Z0-9_.-]", "_", local).strip("_.-") or "user"
    return f"g_{digest}_{sanitized}"[:50]


class SignupRequest(BaseModel):
    username: str = Field(..., min_length=3, max_length=50, pattern=r"^[a-zA-Z0-9_.-]{3,50}$")
    password: str = Field(..., min_length=8, max_length=128)

    @field_validator("username")
    @classmethod
    def reject_reserved_prefix(cls, v: str) -> str:
        if v.lower().startswith("g_"):
            raise ValueError("Username cannot start with reserved prefix 'g_'")
        return v


class AuthRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=50)
    password: str = Field(..., min_length=1, max_length=128)

    @field_validator("username", mode="before")
    @classmethod
    def strip_username(cls, v: object) -> object:
        if isinstance(v, str):
            return v.strip()
        return v


class ExchangeRequest(BaseModel):
    code: str = Field(..., min_length=1, max_length=512)


@router.post("/signup")
async def signup(request: Request, response: Response, body: SignupRequest):
    await _check_rate_limit(request, "signup", limit=5, window_seconds=60, username=body.username)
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
    if status == 409:
        raise HTTPException(status_code=409, detail="Username already taken")
    if status not in (200, 201) or not created:
        raise HTTPException(status_code=500, detail="Failed to create user")
    user = created[0]
    uid = str(user["id"])
    token = _make_token(uid)
    _set_session_cookie(response, token, request)
    return {"id": uid, "username": user["username"], "session_token": token}


@router.post("/login")
async def login(request: Request, response: Response, body: AuthRequest):
    await _check_rate_limit(request, "login", limit=5, window_seconds=60, username=body.username)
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
    _set_session_cookie(response, token, request)
    return {"id": uid, "username": rows[0]["username"], "session_token": token}


@router.get("/google")
async def google_login(request: Request, next_origin: str | None = None):
    await _check_rate_limit(request, "google", limit=20, window_seconds=60)
    trusted_frontend = _resolve_trusted_frontend(next_origin)
    client_id = (GOOGLE_CLIENT_ID or "").strip()
    client_secret = (GOOGLE_CLIENT_SECRET or "").strip()
    if not client_id or not client_secret:
        return RedirectResponse(f"{trusted_frontend}/login?error=google_not_configured")

    state = _make_oauth_state(trusted_frontend) if next_origin is not None else _make_oauth_state()
    effective_backend = _effective_backend_url(request)
    params = urlencode({
        "client_id": client_id,
        "redirect_uri": f"{effective_backend}/auth/google/callback",
        "response_type": "code",
        "scope": "openid email profile",
        "access_type": "offline",
        "state": state,
    })
    return RedirectResponse(f"https://accounts.google.com/o/oauth2/v2/auth?{params}")


@router.get("/google/callback")
async def google_callback(
    request: Request,
    code: str | None = None,
    error: str | None = None,
    state: str | None = None,
):
    frontend_origin = _extract_oauth_state_origin(state) or (_normalize_origin(FRONTEND_URL) or FRONTEND_URL)

    if error:
        return RedirectResponse(f"{frontend_origin}/login?error=oauth_denied")

    if not code:
        return RedirectResponse(f"{frontend_origin}/login?error=oauth_missing_code")

    if not _verify_oauth_state(state):
        return RedirectResponse(f"{frontend_origin}/login?error=invalid_state")

    client_id = (GOOGLE_CLIENT_ID or "").strip()
    client_secret = (GOOGLE_CLIENT_SECRET or "").strip()
    if not client_id or not client_secret:
        return RedirectResponse(f"{frontend_origin}/login?error=oauth_not_configured")

    effective_backend = _effective_backend_url(request)

    try:
        async with managed_http_client(timeout=10.0, httpx_module=httpx) as client:
            token_res = await client.post(
                "https://oauth2.googleapis.com/token",
                data={
                    "code": code,
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "redirect_uri": f"{effective_backend}/auth/google/callback",
                    "grant_type": "authorization_code",
                },
            )
            if not token_res.is_success:
                return RedirectResponse(f"{frontend_origin}/login?error=oauth_token_failed")

            token_data = token_res.json()
            access_token = token_data.get("access_token") if isinstance(token_data, dict) else None
            if not access_token:
                return RedirectResponse(f"{frontend_origin}/login?error=oauth_no_access_token")

            user_res = await client.get(
                "https://www.googleapis.com/oauth2/v2/userinfo",
                headers={"Authorization": f"Bearer {access_token}"},
            )
            if not user_res.is_success:
                return RedirectResponse(f"{frontend_origin}/login?error=oauth_userinfo_failed")

            guser = user_res.json()
            if not isinstance(guser, dict):
                return RedirectResponse(f"{frontend_origin}/login?error=oauth_userinfo_failed")
            email = guser.get("email", "")
            if not email or guser.get("verified_email") is not True:
                return RedirectResponse(f"{frontend_origin}/login?error=oauth_email_unverified")

            username = _google_username_for_email(email)

            status, rows = await _supabase_request(
                "GET",
                "users",
                params={"username": f"eq.{username}", "select": "id,username"},
            )
            if status != 200:
                return RedirectResponse(f"{frontend_origin}/login?error=oauth_db_failed")

            if rows:
                user = rows[0]
            else:
                status, created = await _supabase_request(
                    "POST",
                    "users",
                    body={"username": username, "password_hash": _hash_password(secrets.token_hex(24))},
                )
                if status == 409:
                    status, rows = await _supabase_request(
                        "GET",
                        "users",
                        params={"username": f"eq.{username}", "select": "id,username"},
                    )
                    if status != 200 or not rows:
                        return RedirectResponse(f"{frontend_origin}/login?error=oauth_db_failed")
                    user = rows[0]
                elif status not in (200, 201) or not created:
                    return RedirectResponse(f"{frontend_origin}/login?error=oauth_db_failed")
                else:
                    user = created[0]

            oauth_code = _make_oauth_code(str(user["id"]), max_age=60)
            query = urlencode({"oauth_code": oauth_code})
            return RedirectResponse(f"{frontend_origin}/login?{query}")
    except Exception:
        return RedirectResponse(f"{frontend_origin}/login?error=oauth_exception")


@router.post("/exchange")
async def exchange_oauth_code(request: Request, response: Response, body: ExchangeRequest):
    await _check_rate_limit(request, "exchange", limit=20, window_seconds=60)
    user_id, exp, nonce = _verify_oauth_code(body.code)
    await _consume_oauth_nonce(nonce, exp)

    status, rows = await _supabase_request(
        "GET",
        "users",
        params={"id": f"eq.{user_id}", "select": "id,username"},
    )
    if status != 200 or not rows:
        raise HTTPException(status_code=401, detail="User not found for OAuth code")

    user = rows[0]
    uid = str(user["id"])
    token = _make_token(uid)
    _set_session_cookie(response, token, request)
    return {"id": uid, "username": user["username"], "session_token": token}


@router.post("/logout")
async def logout(request: Request, response: Response):
    secure, samesite = _cookie_settings(request)
    response.delete_cookie(
        key="session_token",
        path="/",
        samesite=samesite,
        secure=secure,
    )
    return {"authenticated": False}


@router.get("/me")
async def get_current_user(request: Request, authorization: str | None = Header(default=None)):
    token = None
    if authorization and authorization.startswith("Bearer "):
        candidate = authorization.split("Bearer ", 1)[1].strip()
        if candidate:
            token = candidate
    if not token and "session_token" in request.cookies:
        cookie_val = (request.cookies.get("session_token") or "").strip()
        if cookie_val:
            token = cookie_val
    if not token:
        raise HTTPException(status_code=401, detail="Not authenticated")
    user_id = verify_token(token)

    try:
        async with managed_http_client(timeout=2.0, httpx_module=httpx) as client:
            res = await client.get(
                rest("users"),
                params={"id": f"eq.{user_id}", "select": "id,username"},
                headers=supabase_headers(),
            )
        if res.status_code == 200 and res.text:
            rows = res.json()
            if isinstance(rows, list):
                if len(rows) == 0:
                    raise HTTPException(status_code=401, detail="User not found")
                row = rows[0]
                if isinstance(row, dict) and row.get("username"):
                    return {
                        "id": user_id,
                        "username": row["username"],
                        "authenticated": True,
                        "session_token": token,
                    }
    except HTTPException:
        raise
    except Exception:
        pass

    return {"id": user_id, "authenticated": True, "session_token": token}
