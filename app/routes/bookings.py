import uuid
import httpx
from fastapi import APIRouter, HTTPException, Request, Header
from typing import Optional
from app.http_client import managed_http_client
from app.models.schemas import Booking
from app.database import supabase_headers, rest
from app.routes.auth import verify_token

router = APIRouter(prefix="/bookings", tags=["bookings"])


def _resolve_user(
    x_user_id: Optional[str],
    authorization: Optional[str],
    cookie_token: Optional[str] = None
) -> str:
    """Extract and cryptographically authenticate the caller's user ID."""
    token = None
    if authorization and authorization.startswith("Bearer "):
        candidate = authorization.split("Bearer ", 1)[1].strip()
        if candidate:
            token = candidate
    if not token and cookie_token and cookie_token.strip():
        token = cookie_token.strip()

    if token:
        try:
            authenticated_user_id = verify_token(token)
            if x_user_id and x_user_id.strip() and x_user_id.strip() != authenticated_user_id:
                raise HTTPException(status_code=403, detail="X-User-Id does not match authenticated token")
            return authenticated_user_id
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(status_code=401, detail="Invalid session token")

    # 2. Allow guest caller if explicitly marked (read-only)
    if x_user_id and x_user_id.strip() == "guest":
        return "guest"

    # 3. Reject unauthenticated access — NEVER trust unverified X-User-Id
    raise HTTPException(
        status_code=401,
        detail="Authentication required: valid session token or cookie must be provided"
    )


async def persist_booking(caller_id: str, booking: Booking) -> Booking:
    """Enforce ownership and persist a new booking to Supabase."""
    if caller_id == "guest":
        raise HTTPException(status_code=401, detail="Sign in required to save bookings")
    if booking.user_id != caller_id:
        raise HTTPException(status_code=403, detail="Cannot create booking for another user")
    booking.id = str(uuid.uuid4())

    async with managed_http_client(timeout=10.0, httpx_module=httpx) as client:
        r = await client.post(
            rest("bookings"),
            headers=supabase_headers(),
            json=booking.model_dump(),
        )
        if r.status_code not in (200, 201):
            raise HTTPException(status_code=500, detail="Failed to create booking")
        data = r.json()
        if isinstance(data, list) and data:
            return Booking(**data[0])
        return booking


async def fetch_user_bookings(caller_id: str, user_id: str) -> list[Booking]:
    """Enforce ownership and fetch bookings for a user from Supabase."""
    if user_id != caller_id:
        raise HTTPException(status_code=403, detail="Cannot access another user's bookings")

    async with managed_http_client(timeout=10.0, httpx_module=httpx) as client:
        r = await client.get(
            rest("bookings"),
            headers=supabase_headers(),
            params={"user_id": f"eq.{user_id}", "order": "id.desc"},
        )
        if r.status_code != 200:
            raise HTTPException(status_code=500, detail="Failed to fetch bookings")
        return [Booking(**row) for row in r.json()]


async def cancel_user_booking(caller_id: str, booking_id: str) -> Booking:
    """Enforce ownership and cancel a booking in Supabase."""
    if caller_id == "guest":
        raise HTTPException(status_code=401, detail="Sign in required to cancel bookings")

    async with managed_http_client(timeout=10.0, httpx_module=httpx) as client:
        lookup = await client.get(
            rest("bookings"),
            headers=supabase_headers(),
            params={"id": f"eq.{booking_id}", "select": "*"},
        )
        if lookup.status_code != 200:
            raise HTTPException(status_code=500, detail="Failed to fetch booking")
        rows = lookup.json()
        if not rows:
            raise HTTPException(status_code=404, detail="Booking not found")

        existing = rows[0]
        if str(existing.get("user_id")) != caller_id:
            raise HTTPException(status_code=403, detail="Cannot cancel another user's booking")

        updated = await client.patch(
            rest("bookings"),
            headers=supabase_headers(),
            params={"id": f"eq.{booking_id}", "user_id": f"eq.{caller_id}"},
            json={"status": "canceled"},
        )
        if updated.status_code not in (200, 204):
            raise HTTPException(status_code=500, detail="Failed to cancel booking")
        data = updated.json() if updated.status_code == 200 and updated.text else None
        if isinstance(data, list) and data:
            return Booking(**data[0])
        return Booking(**{**existing, "status": "canceled"})


@router.post("/", response_model=Booking)
async def create_booking(
    request: Request,
    booking: Booking,
    x_user_id: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
):
    caller_id = _resolve_user(x_user_id, authorization, request.cookies.get("session_token"))
    return await persist_booking(caller_id, booking)


@router.get("/{user_id}", response_model=list[Booking])
async def get_bookings(
    request: Request,
    user_id: str,
    x_user_id: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
):
    if user_id == "guest" or (x_user_id and x_user_id.strip() == "guest"):
        return []
    caller_id = _resolve_user(x_user_id, authorization, request.cookies.get("session_token"))
    return await fetch_user_bookings(caller_id, user_id)


@router.patch("/{booking_id}/cancel", response_model=Booking)
async def cancel_booking(
    request: Request,
    booking_id: str,
    x_user_id: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
):
    caller_id = _resolve_user(x_user_id, authorization, request.cookies.get("session_token"))
    return await cancel_user_booking(caller_id, booking_id)
