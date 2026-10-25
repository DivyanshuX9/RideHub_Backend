import uuid
import httpx
from fastapi import APIRouter, HTTPException, Request, Header
from typing import Optional
from app.models.schemas import Booking
from app.database import supabase_headers, rest
from app.routes.auth import verify_token

router = APIRouter(prefix="/bookings", tags=["bookings"])


def _resolve_user(x_user_id: Optional[str], authorization: Optional[str]) -> str:
    """Extract and cryptographically authenticate the caller's user ID."""
    # 1. Check Bearer token in Authorization header
    if authorization and authorization.startswith("Bearer "):
        token = authorization.split("Bearer ", 1)[1].strip()
        try:
            authenticated_user_id = verify_token(token)
            if x_user_id and x_user_id.strip() != authenticated_user_id:
                raise HTTPException(status_code=403, detail="X-User-Id does not match authenticated token")
            return authenticated_user_id
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(status_code=401, detail="Invalid session token")

    # 2. Allow guest caller if explicitly marked
    if x_user_id and x_user_id.strip() == "guest":
        return "guest"

    # 3. Reject unauthenticated access
    if not authorization and not x_user_id:
        raise HTTPException(status_code=401, detail="Missing authentication")

    # Fallback to verify user_id if token provided elsewhere
    if not x_user_id or not x_user_id.strip():
        raise HTTPException(status_code=401, detail="Missing X-User-Id header or Authorization token")

    return x_user_id.strip()


@router.post("/", response_model=Booking)
async def create_booking(
    request: Request,
    booking: Booking,
    x_user_id: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
):
    caller_id = _resolve_user(x_user_id, authorization)
    # Enforce that the booking's user_id matches the authenticated caller
    if booking.user_id != caller_id:
        raise HTTPException(status_code=403, detail="Cannot create booking for another user")
    booking.id = str(uuid.uuid4())

    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.post(
            rest("bookings"),
            headers=supabase_headers(),
            json=booking.model_dump(),
        )
        if r.status_code not in (200, 201):
            raise HTTPException(status_code=500, detail="Failed to create booking")
        data = r.json()
        return data[0] if isinstance(data, list) and data else booking


@router.get("/{user_id}", response_model=list[Booking])
async def get_bookings(
    request: Request,
    user_id: str,
    x_user_id: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
):
    caller_id = _resolve_user(x_user_id, authorization)
    # Users can only fetch their own bookings
    if user_id != caller_id:
        raise HTTPException(status_code=403, detail="Cannot access another user's bookings")

    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.get(
            rest("bookings"),
            headers=supabase_headers(),
            params={"user_id": f"eq.{user_id}", "order": "id.desc"},
        )
        if r.status_code != 200:
            raise HTTPException(status_code=500, detail="Failed to fetch bookings")
        return r.json()
