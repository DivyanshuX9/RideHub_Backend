import os
import hmac
import hashlib
import secrets
import bcrypt
import httpx
from urllib.parse import urlencode
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from slowapi import Limiter
from slowapi.util import get_remote_address
from app.database import supabase_headers, rest

limiter = Limiter(key_func=get_remote_address)

router = APIRouter(prefix="/auth", tags=["auth"])

GOOGLE_CLIENT_ID  = os.getenv("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET", "")
BACKEND_URL  = os.getenv("BACKEND_URL",  "https://ridehub-backend-o9o8.onrender.com")
FRONTEND_URL = os.getenv("FRONTEND_URL", "http://localhost:3000")
SESSION_SECRET = os.getenv("SESSION_SECRET", secrets.token_hex(32))


def _hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def _verify_password(password: str, hashed: str) -> bool:
    return bcrypt.checkpw(password.encode(), hashed.encode())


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
@limiter.limit("3/minute")
def signup(request: Request, body: AuthRequest):
    with httpx.Client() as client:
        r = client.get(rest("users"), headers=supabase_headers(),
                       params={"username": f"eq.{body.username}", "select": "id"})
        if r.status_code != 200:
            raise HTTPException(status_code=500, detail="Database error")
        if r.json():
            raise HTTPException(status_code=409, detail="Username already taken")
        r = client.post(rest("users"), headers=supabase_headers(),
                        json={"username": body.username, "password_hash": _hash_password(body.password)})
        if r.status_code not in (200, 201):
            raise HTTPException(status_code=500, detail="Failed to create user")
        user = r.json()[0]
        uid = str(user["id"])
        return {"id": uid, "username": user["username"], "session_token": _make_token(uid)}


@router.post("/login")
@limiter.limit("5/minute")
def login(request: Request, body: AuthRequest):
    with httpx.Client() as client:
        r = client.get(rest("users"), headers=supabase_headers(),
                       params={"username": f"eq.{body.username}", "select": "id,username,password_hash"})
        if r.status_code != 200:
            raise HTTPException(status_code=500, detail="Database error")
        rows = r.json()
        if not rows or not _verify_password(body.password, rows[0]["password_hash"]):
            raise HTTPException(status_code=401, detail="Invalid username or password")
        uid = str(rows[0]["id"])
        return {"id": uid, "username": rows[0]["username"], "session_token": _make_token(uid)}


@router.get("/google")
@limiter.limit("10/minute")
def google_login(request: Request):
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
def google_callback(code: str = None, error: str = None, state: str = None):
    if error:
        return RedirectResponse(f"{FRONTEND_URL}/login?error=oauth_denied")

    if not code:
        return RedirectResponse(f"{FRONTEND_URL}/login?error=oauth_failed")

    if not GOOGLE_CLIENT_ID or not GOOGLE_CLIENT_SECRET:
        return RedirectResponse(f"{FRONTEND_URL}/login?error=oauth_failed")

    try:
        with httpx.Client() as client:
            token_res = client.post("https://oauth2.googleapis.com/token", data={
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

            user_res = client.get("https://www.googleapis.com/oauth2/v2/userinfo",
                                  headers={"Authorization": f"Bearer {access_token}"})
            if not user_res.is_success:
                return RedirectResponse(f"{FRONTEND_URL}/login?error=oauth_failed")

            guser = user_res.json()
            email = guser.get("email", "")
            if not email:
                return RedirectResponse(f"{FRONTEND_URL}/login?error=oauth_failed")

            username = email.split("@")[0][:50]

            r = client.get(rest("users"), headers=supabase_headers(),
                           params={"username": f"eq.{username}", "select": "id,username"})
            rows = r.json()

            if rows:
                user = rows[0]
            else:
                r = client.post(rest("users"), headers=supabase_headers(),
                                json={"username": username, "password_hash": _hash_password(os.urandom(16).hex())})
                if r.status_code not in (200, 201):
                    return RedirectResponse(f"{FRONTEND_URL}/login?error=oauth_failed")
                user = r.json()[0]

            return RedirectResponse(
                f"{FRONTEND_URL}/login?google_id={user['id']}&google_username={user['username']}&session_token={_make_token(str(user['id']))}"
            )
    except Exception:
        return RedirectResponse(f"{FRONTEND_URL}/login?error=oauth_failed")
