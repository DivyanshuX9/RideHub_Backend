import httpx
from fastapi import APIRouter, HTTPException
from app.models.schemas import RouteRequest, RouteResponse

router = APIRouter(prefix="/route", tags=["route"])

OSRM_BASE = "http://router.project-osrm.org/route/v1/driving"


def _extract_state(name: str) -> str:
    parts = [p.strip() for p in name.split(",")]
    return parts[-2].lower() if len(parts) >= 2 else ""


@router.post("/", response_model=RouteResponse)
async def get_route(payload: RouteRequest):
    url = (
        f"{OSRM_BASE}/{payload.from_lon},{payload.from_lat}"
        f";{payload.to_lon},{payload.to_lat}"
        f"?overview=full&geometries=geojson"
    )

    async with httpx.AsyncClient(timeout=10) as client:
        try:
            res = await client.get(url)
            data = res.json()
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"OSRM error: {e}")

    if data.get("code") != "Ok" or not data.get("routes"):
        raise HTTPException(status_code=404, detail="No route found")

    route = data["routes"][0]
    distance_km = round(route["distance"] / 1000, 2)
    duration_min = max(1, round(route["duration"] / 60))

    # GeoJSON coords are [lon, lat] — flip to [lat, lon]
    poly = [[lat, lon] for lon, lat in route["geometry"]["coordinates"]]

    state_a = _extract_state(payload.from_name)
    state_b = _extract_state(payload.to_name)
    is_interstate = bool(state_a and state_b and state_a != state_b)

    return RouteResponse(
        distance_km=distance_km,
        duration_min=duration_min,
        polyline=poly,
        is_interstate=is_interstate,
    )
