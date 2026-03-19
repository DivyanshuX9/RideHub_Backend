import httpx
from fastapi import APIRouter, HTTPException
from passlib.context import CryptContext
from pydantic import BaseModel
from app.database import supabase_headers, rest

router = APIRouter(prefix="/auth", tags=["auth"])
pwd_ctx = CryptContext(schemes=["bcrypt"], deprecated="auto")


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
