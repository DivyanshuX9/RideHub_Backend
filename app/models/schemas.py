import math
import re
from pydantic import BaseModel, Field, field_validator, model_validator
from typing import Optional


_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200d\ufeff\u2060]")
_WHITESPACE_RE = re.compile(r"\s+")


def _sanitize_text(value: str, field_name: str, min_len: int, max_len: int) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    cleaned = value.replace("\r", " ").replace("\n", " ").replace("\t", " ")
    cleaned = _CONTROL_CHAR_RE.sub("", cleaned)
    cleaned = _ZERO_WIDTH_RE.sub("", cleaned)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    if len(cleaned) < min_len:
        raise ValueError(f"{field_name} must be at least {min_len} character(s)")
    if len(cleaned) > max_len:
        raise ValueError(f"{field_name} must be at most {max_len} characters")
    return cleaned


def _reject_bool_coord(value: object, field_name: str) -> object:
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be a finite number, not a boolean")
    return value


def _validate_finite_coord(value: float, field_name: str, min_val: float, max_val: float) -> float:
    if isinstance(value, bool) or not math.isfinite(value):
        raise ValueError(f"{field_name} must be a finite number")
    if value < min_val or value > max_val:
        raise ValueError(f"{field_name} must be between {min_val} and {max_val}")
    return float(value)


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


class SavedLocationCreate(BaseModel):
    label: str
    address: str
    lat: float
    lon: float
    is_primary: bool = False

    @field_validator("label")
    @classmethod
    def validate_label(cls, v: str) -> str:
        return _sanitize_text(v, "label", 1, 50)

    @field_validator("address")
    @classmethod
    def validate_address(cls, v: str) -> str:
        return _sanitize_text(v, "address", 1, 300)

    @field_validator("lat", "lon", mode="before")
    @classmethod
    def reject_bool_coords(cls, v: object, info) -> object:
        return _reject_bool_coord(v, info.field_name)

    @field_validator("lat")
    @classmethod
    def validate_lat(cls, v: float) -> float:
        return _validate_finite_coord(v, "lat", -90.0, 90.0)

    @field_validator("lon")
    @classmethod
    def validate_lon(cls, v: float) -> float:
        return _validate_finite_coord(v, "lon", -180.0, 180.0)


class SavedLocationUpdate(BaseModel):
    label: Optional[str] = None
    address: Optional[str] = None
    lat: Optional[float] = None
    lon: Optional[float] = None
    is_primary: Optional[bool] = None

    @field_validator("label")
    @classmethod
    def validate_label(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        return _sanitize_text(v, "label", 1, 50)

    @field_validator("address")
    @classmethod
    def validate_address(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        return _sanitize_text(v, "address", 1, 300)

    @field_validator("lat", "lon", mode="before")
    @classmethod
    def reject_bool_coords(cls, v: object, info) -> object:
        if v is None:
            return None
        return _reject_bool_coord(v, info.field_name)

    @field_validator("lat")
    @classmethod
    def validate_lat(cls, v: Optional[float]) -> Optional[float]:
        if v is None:
            return None
        return _validate_finite_coord(v, "lat", -90.0, 90.0)

    @field_validator("lon")
    @classmethod
    def validate_lon(cls, v: Optional[float]) -> Optional[float]:
        if v is None:
            return None
        return _validate_finite_coord(v, "lon", -180.0, 180.0)

    @model_validator(mode="after")
    def validate_paired_coords(self) -> "SavedLocationUpdate":
        if (self.lat is None) != (self.lon is None):
            raise ValueError("lat and lon must both be provided together when updating coordinates")
        return self


class SavedLocationResponse(BaseModel):
    id: str
    user_id: str
    label: str
    address: str
    lat: float
    lon: float
    is_primary: bool
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


class ProfileUpdateRequest(BaseModel):
    display_name: str

    @field_validator("display_name")
    @classmethod
    def validate_display_name(cls, v: str) -> str:
        return _sanitize_text(v, "display_name", 1, 60)


class ProfileResponse(BaseModel):
    id: str
    username: str
    display_name: Optional[str] = None
    created_at: Optional[str] = None
    saved_locations: list[SavedLocationResponse] = []
