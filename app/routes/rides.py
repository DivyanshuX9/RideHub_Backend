import os
import math
import httpx
from fastapi import APIRouter, HTTPException, Request, BackgroundTasks
from app.models.schemas import SearchRequest, RideOption
from app.database import supabase_headers, rest

router = APIRouter(prefix="/rides", tags=["rides"])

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


async def _log_search(from_loc: str, to_loc: str):
    if os.getenv("DISABLE_SEARCH_LOGGING", "").lower() in ("1", "true"):
        return
    try:
        async with httpx.AsyncClient(timeout=2.0) as client:
            await client.post(
                rest("searches"),
                headers=supabase_headers(),
                json={"from_location": from_loc, "to_location": to_loc},
            )
    except Exception:
        pass


def compute_ride_options(payload: SearchRequest) -> list[RideOption]:
    if not payload.from_location or not payload.to_location:
        raise HTTPException(status_code=400, detail="Both locations required")

    if payload.from_lat is not None and payload.from_lon is not None and payload.to_lat is not None and payload.to_lon is not None:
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
    return results


@router.post("/search", response_model=list[RideOption])
async def search_rides(request: Request, payload: SearchRequest, background_tasks: BackgroundTasks):
    results = compute_ride_options(payload)

    # Asynchronously log search in background without blocking caller
    background_tasks.add_task(_log_search, payload.from_location, payload.to_location)

    return results
