import os
import httpx
from fastapi import APIRouter, HTTPException
from fastapi.responses import RedirectResponse
from passlib.context import CryptContext
from pydantic import BaseModel
from app.database import supabase_headers, rest

router = APIRouter(prefix="/auth", tags=["auth"])
pwd_ctx = CryptContext(schemes=["bcrypt"], deprecated="auto")

GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET", "")
FRONTEND_URL = os.getenv("FRONTEND_URL", "http://localhost:3000")


class AuthRequest(BaseModel):
    username: str
    password: str


@router.post("/signup")
def signup(body: AuthRequest):
    with httpx.Client() as client:
        r = client.get(rest("users"), headers=supabase_headers(),
                       params={"username": f"eq.{body.username}", "select": "id"})
        if r.status_code != 200:
            raise HTTPException(status_code=500, detail=r.text)
        if r.json():
            raise HTTPException(status_code=409, detail="Username already taken")
        r = client.post(rest("users"), headers=supabase_headers(),
                        json={"username": body.username, "password_hash": pwd_ctx.hash(body.password)})
        if r.status_code not in (200, 201):
            raise HTTPException(status_code=500, detail=r.text)
        user = r.json()[0]
        return {"id": str(user["id"]), "username": user["username"]}


@router.post("/login")
def login(body: AuthRequest):
    with httpx.Client() as client:
        r = client.get(rest("users"), headers=supabase_headers(),
                       params={"username": f"eq.{body.username}", "select": "id,username,password_hash"})
        if r.status_code != 200:
            raise HTTPException(status_code=500, detail=r.text)
        rows = r.json()
        if not rows or not pwd_ctx.verify(body.password, rows[0]["password_hash"]):
            raise HTTPException(status_code=401, detail="Invalid username or password")
        return {"id": str(rows[0]["id"]), "username": rows[0]["username"]}


@router.get("/google")
def google_login():
    if not GOOGLE_CLIENT_ID:
        raise HTTPException(status_code=501, detail="Google OAuth not configured")
    params = (
        f"client_id={GOOGLE_CLIENT_ID}"
        f"&redirect_uri={FRONTEND_URL.rstrip('/')}/api/auth/google/callback"
        f"&response_type=code"
        f"&scope=openid%20email%20profile"
        f"&access_type=offline"
    )
    return RedirectResponse(f"https://accounts.google.com/o/oauth2/v2/auth?{params}")


@router.get("/google/callback")
def google_callback(code: str):
    if not GOOGLE_CLIENT_ID:
        raise HTTPException(status_code=501, detail="Google OAuth not configured")
    with httpx.Client() as client:
        # Exchange code for token
        token_res = client.post("https://oauth2.googleapis.com/token", data={
            "code": code,
            "client_id": GOOGLE_CLIENT_ID,
            "client_secret": GOOGLE_CLIENT_SECRET,
            "redirect_uri": f"{FRONTEND_URL.rstrip('/')}/api/auth/google/callback",
            "grant_type": "authorization_code",
        })
        if not token_res.is_success:
            raise HTTPException(status_code=400, detail="Failed to exchange code")
        access_token = token_res.json().get("access_token")

        # Get user info
        user_res = client.get("https://www.googleapis.com/oauth2/v2/userinfo",
                              headers={"Authorization": f"Bearer {access_token}"})
        if not user_res.is_success:
            raise HTTPException(status_code=400, detail="Failed to get user info")
        guser = user_res.json()
        username = guser.get("email", "").split("@")[0]

        # Upsert user
        r = client.get(rest("users"), headers=supabase_headers(),
                       params={"username": f"eq.{username}", "select": "id,username"})
        rows = r.json()
        if rows:
            user = rows[0]
        else:
            r = client.post(rest("users"), headers=supabase_headers(),
                            json={"username": username, "password_hash": pwd_ctx.hash(os.urandom(16).hex())})
            user = r.json()[0]

    # Redirect to frontend with user info as query params
    return RedirectResponse(
        f"{FRONTEND_URL}/login?google_id={user['id']}&google_username={user['username']}"
    )
