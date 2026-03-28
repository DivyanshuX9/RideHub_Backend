import uuid
import httpx
from fastapi import APIRouter, HTTPException
from app.models.schemas import Booking
from app.database import supabase_headers, rest

router = APIRouter(prefix="/bookings", tags=["bookings"])


@router.post("/", response_model=Booking)
def create_booking(booking: Booking):
    booking.id = str(uuid.uuid4())
    with httpx.Client() as client:
        r = client.post(rest("bookings"), headers=supabase_headers(),
                        json=booking.model_dump())
        if r.status_code not in (200, 201):
            raise HTTPException(status_code=500, detail="Failed to create booking")
        return r.json()[0]


@router.get("/{user_id}", response_model=list[Booking])
def get_bookings(user_id: str):
    with httpx.Client() as client:
        r = client.get(rest("bookings"), headers=supabase_headers(),
                       params={"user_id": f"eq.{user_id}", "order": "id.desc"})
        if r.status_code != 200:
            raise HTTPException(status_code=500, detail="Failed to fetch bookings")
        return r.json()
