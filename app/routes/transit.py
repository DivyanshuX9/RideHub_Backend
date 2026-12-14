"""Public transit GTFS lookup endpoints."""

from fastapi import APIRouter, Query
from app.chennai_gtfs import find_chennai_bus_routes
from app.models.schemas import BusRouteMatch

router = APIRouter(prefix="/transit", tags=["transit"])


@router.get("/chennai/bus-routes", response_model=list[BusRouteMatch])
async def get_chennai_bus_routes(
    from_lat: float = Query(..., ge=-90, le=90),
    from_lon: float = Query(..., ge=-180, le=180),
    to_lat: float = Query(..., ge=-90, le=90),
    to_lon: float = Query(..., ge=-180, le=180),
    limit: int = Query(5, ge=1, le=10),
):
    """Return matching Chennai MTC bus routes, next departures, and stop-by-stop coordinates."""
    return find_chennai_bus_routes(
        from_lat=from_lat,
        from_lon=from_lon,
        to_lat=to_lat,
        to_lon=to_lon,
        max_results=limit,
    )
