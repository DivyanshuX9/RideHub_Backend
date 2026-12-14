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
