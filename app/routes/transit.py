"""Public transit GTFS lookup endpoints."""

from typing import Optional
from fastapi import APIRouter, Query
from app.chennai_gtfs import find_chennai_bus_routes
from app.chennai_metro import compute_chennai_transit_summary
from app.models.schemas import BusRouteMatch, TransitSummary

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


@router.get("/chennai/summary", response_model=TransitSummary)
async def get_chennai_transit_summary(
    from_lat: float = Query(..., ge=-90, le=90),
    from_lon: float = Query(..., ge=-180, le=180),
    to_lat: float = Query(..., ge=-90, le=90),
    to_lon: float = Query(..., ge=-180, le=180),
    from_name: Optional[str] = Query(""),
    to_name: Optional[str] = Query(""),
):
    """Return nearest CMRL metro station, next MTC bus, and Bus/Metro/Bus+Metro ETA comparison."""
    return compute_chennai_transit_summary(
        from_lat=from_lat,
        from_lon=from_lon,
        to_lat=to_lat,
        to_lon=to_lon,
        from_name=from_name or "",
        to_name=to_name or "",
    )
