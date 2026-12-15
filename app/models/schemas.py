from pydantic import BaseModel, Field
from typing import Optional


class RouteRequest(BaseModel):
    from_lat: float = Field(..., ge=-90, le=90)
    from_lon: float = Field(..., ge=-180, le=180)
    to_lat: float = Field(..., ge=-90, le=90)
    to_lon: float = Field(..., ge=-180, le=180)
    from_name: str = ""
    to_name: str = ""


class RouteResponse(BaseModel):
    distance_km: float
    duration_min: int
    polyline: list[list[float]]
    is_interstate: bool
    provider: Optional[str] = None


class SearchRequest(BaseModel):
    from_location: str = Field(..., min_length=1, max_length=200)
    to_location: str = Field(..., min_length=1, max_length=200)
    from_lat: Optional[float] = Field(None, ge=-90, le=90)
    from_lon: Optional[float] = Field(None, ge=-180, le=180)
    to_lat: Optional[float] = Field(None, ge=-90, le=90)
    to_lon: Optional[float] = Field(None, ge=-180, le=180)


class RideOption(BaseModel):
    id: str
    service: str
    type: str
    estimated_time: int
    estimated_price: float
    distance: float
    eco_friendly: bool
    is_public: bool = False
    operator: str = ""
    is_estimate: bool = True
    fare_note: str = ""
    redirect_url: str = ""
    redirect_label: str = ""


class BusStopInfo(BaseModel):
    stop_id: str
    name: str
    lat: float
    lon: float
    offset_min: int


class BusRouteMatch(BaseModel):
    route_number: str
    route_name: str
    from_stop: str
    to_stop: str
    walk_from_km: float
    walk_to_km: float
    next_departure: str
    wait_min: int
    headway_min: int
    ride_min: int
    fare: float
    stop_count: int
    is_transfer: bool = False
    transfer_stop_name: Optional[str] = None
    stops: list[BusStopInfo] = []


class MetroStationSummary(BaseModel):
    station_id: str
    name: str
    lines: list[str]
    lat: float
    lon: float
    walk_km: float
    walk_min: int
    next_departure: Optional[str] = None
    wait_min: Optional[int] = None
    headway_min: int = 8
    is_interchange: bool = False


class MetroCorridorNode(BaseModel):
    station_id: str
    name: str
    lines: list[str]
    lat: float
    lon: float
    is_interchange: bool = False


class UpcomingBusSummary(BaseModel):
    route_number: str
    route_name: str
    from_stop: str
    to_stop: Optional[str] = None
    walk_from_km: float
    walk_from_min: int
    next_departure: str
    wait_min: int
    headway_min: int
    ride_min: Optional[int] = None
    fare: Optional[float] = None
    stop_count: int = 0


class ModeEtaComparison(BaseModel):
    mode: str
    label: str
    available: bool
    total_eta_min: Optional[int] = None
    walk_min: int = 0
    wait_min: int = 0
    ride_min: int = 0
    transfer_min: int = 0
    fare: Optional[float] = None
    summary: str = ""
    feeder_bus_route: Optional[str] = None
    transfer_station: Optional[str] = None
    unavailable_reason: Optional[str] = None


class TransitSummary(BaseModel):
    in_chennai_coverage: bool
    nearest_metro_origin: Optional[MetroStationSummary] = None
    nearest_metro_dest: Optional[MetroStationSummary] = None
    metro_corridor_stations: list[MetroCorridorNode] = []
    upcoming_bus: Optional[UpcomingBusSummary] = None
    bus_only: ModeEtaComparison
    metro_only: ModeEtaComparison
    bus_plus_metro: ModeEtaComparison
    fastest_public_mode: Optional[str] = None


class Booking(BaseModel):
    id: Optional[str] = None
    user_id: str = Field(..., min_length=1, max_length=100)
    from_location: str = Field(..., min_length=1, max_length=200)
    to_location: str = Field(..., min_length=1, max_length=200)
    service: str = Field(..., min_length=1, max_length=50)
    ride_type: str = Field(..., min_length=1, max_length=50)
    price: float = Field(..., ge=0)
    distance: float = Field(..., ge=0)
    duration: int = Field(..., ge=0)
    status: str = "scheduled"
