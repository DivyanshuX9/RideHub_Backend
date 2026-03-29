import math
import httpx
from fastapi import APIRouter, HTTPException, Request
from slowapi import Limiter
from slowapi.util import get_remote_address
from app.models.schemas import SearchRequest, RideOption
from app.database import supabase_headers, rest

router = APIRouter(prefix="/rides", tags=["rides"])
limiter = Limiter(key_func=get_remote_address)

RIDE_CATALOG = [
    {"id": "1", "service": "Uber",   "type": "UberX",  "base": 30.0, "per_km": 12.0, "speed": 35, "eco": False, "public": False},
    {"id": "2", "service": "Uber",   "type": "UberXL", "base": 50.0, "per_km": 16.0, "speed": 32, "eco": False, "public": False},
    {"id": "3", "service": "Ola",    "type": "Mini",   "base": 25.0, "per_km": 10.0, "speed": 35, "eco": False, "public": False},
    {"id": "4", "service": "Ola",    "type": "Sedan",  "base": 40.0, "per_km": 14.0, "speed": 33, "eco": False, "public": False},
    {"id": "5", "service": "Rapido", "type": "Bike",   "base": 15.0, "per_km":  7.0, "speed": 40, "eco": True,  "public": False},
    {"id": "6", "service": "Metro",  "type": "Public", "base":  5.0, "per_km":  2.0, "speed": 45, "eco": True,  "public": True},
    {"id": "7", "service": "Bus",    "type": "Public", "base":  3.0, "per_km":  1.5, "speed": 25, "eco": True,  "public": True},
]


def _haversine(lat1, lon1, lat2, lon2) -> float:
    R = 6371
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat/2)**2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon/2)**2
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


@router.post("/search", response_model=list[RideOption])
@limiter.limit("30/minute")
def search_rides(request: Request, payload: SearchRequest):
    if not payload.from_location or not payload.to_location:
        raise HTTPException(status_code=400, detail="Both locations required")

    if payload.from_lat and payload.from_lon and payload.to_lat and payload.to_lon:
        distance = round(_haversine(payload.from_lat, payload.from_lon, payload.to_lat, payload.to_lon), 2)
    else:
        distance = 10.0

    results = []
    for ride in RIDE_CATALOG:
        price = round(ride["base"] + ride["per_km"] * distance, 2)
        eta = max(1, round((distance / ride["speed"]) * 60))
        results.append(RideOption(
            id=ride["id"], service=ride["service"], type=ride["type"],
            estimated_time=eta, estimated_price=price, distance=distance,
            eco_friendly=ride["eco"], is_public=ride["public"],
        ))

    # Log search (best effort)
    try:
        with httpx.Client() as client:
            client.post(rest("searches"), headers=supabase_headers(),
                        json={"from_location": payload.from_location, "to_location": payload.to_location})
    except Exception:
        pass

    return results
