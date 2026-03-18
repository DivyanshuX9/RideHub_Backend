from fastapi import APIRouter, HTTPException
from app.models.schemas import Booking
from app.database import get_connection
import uuid

router = APIRouter(prefix="/bookings", tags=["bookings"])


@router.post("/", response_model=Booking)
def create_booking(booking: Booking):
    booking.id = str(uuid.uuid4())
    try:
        conn = get_connection()
        cur = conn.cursor()
        cur.execute(
            """INSERT INTO bookings (id, user_id, from_location, to_location, service, ride_type, price, distance, duration, status)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            (booking.id, booking.user_id, booking.from_location, booking.to_location,
             booking.service, booking.ride_type, booking.price, booking.distance,
             booking.duration, booking.status),
        )
        conn.commit()
        cur.close()
        conn.close()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    return booking


@router.get("/{user_id}", response_model=list[Booking])
def get_bookings(user_id: str):
    try:
        conn = get_connection()
        cur = conn.cursor()
        cur.execute("SELECT * FROM bookings WHERE user_id = %s ORDER BY id DESC", (user_id,))
        rows = cur.fetchall()
        cols = [desc[0] for desc in cur.description]
        cur.close()
        conn.close()
        return [Booking(**dict(zip(cols, row))) for row in rows]
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
