import uuid
import httpx
from fastapi import APIRouter, HTTPException, Request, Header
from typing import Optional
from slowapi import Limiter
from slowapi.util import get_remote_address
from app.models.schemas import Booking
from app.database import supabase_headers, rest

router = APIRouter(prefix="/bookings", tags=["bookings"])
limiter = Limiter(key_func=get_remote_address)


def _resolve_user(x_user_id: Optional[str]) -> str:
    """Extract and validate the caller's user ID from the request header."""
    if not x_user_id or not x_user_id.strip():
        raise HTTPException(status_code=401, detail="Missing X-User-Id header")
    return x_user_id.strip()


@router.post("/", response_model=Booking)
@limiter.limit("10/minute")
def create_booking(
    request: Request,
    booking: Booking,
    x_user_id: Optional[str] = Header(default=None),
):
    caller_id = _resolve_user(x_user_id)
    # Enforce that the booking's user_id matches the authenticated caller
    if booking.user_id != caller_id:
        raise HTTPException(status_code=403, detail="Cannot create booking for another user")
    booking.id = str(uuid.uuid4())
    with httpx.Client() as client:
        r = client.post(rest("bookings"), headers=supabase_headers(),
                        json=booking.model_dump())
        if r.status_code not in (200, 201):
            raise HTTPException(status_code=500, detail="Failed to create booking")
        return r.json()[0]


@router.get("/{user_id}", response_model=list[Booking])
@limiter.limit("30/minute")
def get_bookings(
    request: Request,
    user_id: str,
    x_user_id: Optional[str] = Header(default=None),
):
    caller_id = _resolve_user(x_user_id)
    # Users can only fetch their own bookings
    if user_id != caller_id:
        raise HTTPException(status_code=403, detail="Cannot access another user's bookings")
    with httpx.Client() as client:
        r = client.get(rest("bookings"), headers=supabase_headers(),
                       params={"user_id": f"eq.{user_id}", "order": "id.desc"})
        if r.status_code != 200:
            raise HTTPException(status_code=500, detail="Failed to fetch bookings")
        return r.json()
