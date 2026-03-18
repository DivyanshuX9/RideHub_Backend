from pydantic import BaseModel
from typing import Optional


class RouteRequest(BaseModel):
    from_lat: float
    from_lon: float
    to_lat: float
    to_lon: float
    from_name: str = ""
    to_name: str = ""


class RouteResponse(BaseModel):
    distance_km: float
    duration_min: int
    polyline: list[list[float]]   # [[lat, lon], ...]
    is_interstate: bool


class SearchRequest(BaseModel):
    from_location: str
    to_location: str
    from_lat: Optional[float] = None
    from_lon: Optional[float] = None
    to_lat: Optional[float] = None
    to_lon: Optional[float] = None


class RideOption(BaseModel):
    id: str
    service: str
    type: str
    estimated_time: int
    estimated_price: float
    distance: float
    eco_friendly: bool
    is_public: bool = False


class Booking(BaseModel):
    id: Optional[str] = None
    user_id: str
    from_location: str
    to_location: str
    service: str
    ride_type: str
    price: float
    distance: float
    duration: int
    status: str = "scheduled"
