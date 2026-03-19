import hashlib
import httpx
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from app.database import supabase_headers, rest

router = APIRouter(prefix="/auth", tags=["auth"])


def _hash(password: str) -> str:
    return hashlib.sha256(password.encode()).hexdigest()


class AuthRequest(BaseModel):
    username: str
    password: str


@router.post("/signup")
def signup(body: AuthRequest):
    with httpx.Client() as client:
        # Check existing
        r = client.get(rest("users"), headers=supabase_headers(),
                       params={"username": f"eq.{body.username}", "select": "id"})
        if r.json():
            raise HTTPException(status_code=409, detail="Username already taken")
        # Insert
        r = client.post(rest("users"), headers=supabase_headers(),
                        json={"username": body.username, "password_hash": _hash(body.password)})
        if r.status_code not in (200, 201):
            raise HTTPException(status_code=500, detail=r.text)
        user = r.json()[0]
        return {"id": str(user["id"]), "username": user["username"]}


@router.post("/login")
def login(body: AuthRequest):
    with httpx.Client() as client:
        r = client.get(rest("users"), headers=supabase_headers(),
                       params={"username": f"eq.{body.username}",
                               "password_hash": f"eq.{_hash(body.password)}",
                               "select": "id,username"})
        rows = r.json()
        if not rows:
            raise HTTPException(status_code=401, detail="Invalid username or password")
        return {"id": str(rows[0]["id"]), "username": rows[0]["username"]}
