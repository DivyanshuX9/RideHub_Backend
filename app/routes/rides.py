import os
import math
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import urlencode
import httpx
from fastapi import APIRouter, HTTPException, Request, BackgroundTasks
from app.http_client import managed_http_client
from app.models.schemas import RideOption, RouteRequest, SearchRequest, TransitSummary
from app.database import supabase_headers, rest
from app.routes.route import get_route
from app.transit_data import estimate_transit_option
from app.chennai_gtfs import _in_chennai_coverage, find_chennai_bus_routes
from app.chennai_metro import compute_chennai_transit_summary

router = APIRouter(prefix="/rides", tags=["rides"])

_IST = timezone(timedelta(hours=5, minutes=30))

RIDE_CATALOG = [
    {"id": "1", "service": "Rapido",      "type": "Bike",        "operator": "Rapido",             "base": 15.0, "per_km":  6.5, "per_min": 1.0, "min_fare":  25.0, "speed": 38, "eco": True,  "public": False},
    {"id": "2", "service": "Ola",         "type": "Auto",        "operator": "Ola Auto",           "base": 30.0, "per_km": 12.0, "per_min": 1.2, "min_fare":  35.0, "speed": 28, "eco": False, "public": False},
    {"id": "3", "service": "Namma Yatri", "type": "Auto",        "operator": "Namma Yatri (ONDC)", "base": 28.5, "per_km": 11.4, "per_min": 1.1, "min_fare":  33.0, "speed": 28, "eco": True,  "public": False},
    {"id": "4", "service": "Ola",         "type": "Mini",        "operator": "Ola Cabs",           "base": 40.0, "per_km": 13.5, "per_min": 1.5, "min_fare":  55.0, "speed": 32, "eco": False, "public": False},
    {"id": "5", "service": "Uber",        "type": "Uber Go",     "operator": "Uber",               "base": 45.0, "per_km": 14.0, "per_min": 1.6, "min_fare":  60.0, "speed": 32, "eco": False, "public": False},
    {"id": "6", "service": "Ola",         "type": "Prime Sedan", "operator": "Ola Cabs",           "base": 55.0, "per_km": 16.5, "per_min": 1.8, "min_fare":  75.0, "speed": 31, "eco": False, "public": False},
    {"id": "7", "service": "Uber",        "type": "UberXL",      "operator": "Uber",               "base": 80.0, "per_km": 21.0, "per_min": 2.2, "min_fare": 110.0, "speed": 29, "eco": False, "public": False},
    {"id": "8", "service": "Metro",       "type": "Public",      "operator": "Metro",              "base": 10.0, "per_km":  2.0, "per_min": 0.0, "min_fare":  10.0, "speed": 38, "eco": True,  "public": True},
    {"id": "9", "service": "Bus",         "type": "Public",      "operator": "City Bus",           "base":  5.0, "per_km":  1.2, "per_min": 0.0, "min_fare":   5.0, "speed": 22, "eco": True,  "public": True},
]


def _haversine(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    R = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat / 2) ** 2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2) ** 2
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _ist_time_factor(now_ist: Optional[datetime] = None) -> tuple[float, str, bool]:
    dt = now_ist or datetime.now(_IST)
    mins = dt.hour * 60 + dt.minute
    # Peak hours: 08:30-11:00 and 17:30-21:00 IST
    if (8 * 60 + 30 <= mins <= 11 * 60) or (17 * 60 + 30 <= mins <= 21 * 60):
        return 1.15, "Estimated fare · Peak-hour adjustment included", False
    # Late night: 23:00-05:00 IST
    if mins >= 23 * 60 or mins < 5 * 60:
        return 1.25, "Estimated fare · Night-hour charge included", True
    return 1.0, "Estimated fare · Off-peak rate", False


def _build_redirect(service: str, payload: SearchRequest) -> tuple[str, str]:
    svc = service.lower()
    has_from = payload.from_lat is not None and payload.from_lon is not None
    has_to = payload.to_lat is not None and payload.to_lon is not None

    if svc == "uber":
        params: dict[str, str] = {
            "action": "setPickup",
            "pickup[formatted_address]": payload.from_location,
            "dropoff[formatted_address]": payload.to_location,
        }
        if has_from:
            params["pickup[latitude]"] = f"{payload.from_lat:.6f}"
            params["pickup[longitude]"] = f"{payload.from_lon:.6f}"
        if has_to:
            params["dropoff[latitude]"] = f"{payload.to_lat:.6f}"
            params["dropoff[longitude]"] = f"{payload.to_lon:.6f}"
        return f"https://m.uber.com/ul/?{urlencode(params)}", "Book on Uber"

    if svc == "ola":
        params = {
            "pickup_name": payload.from_location,
            "drop_name": payload.to_location,
            "utm_source": "ridehub",
        }
        if has_from:
            params["lat"] = f"{payload.from_lat:.6f}"
            params["lng"] = f"{payload.from_lon:.6f}"
        if has_to:
            params["drop_lat"] = f"{payload.to_lat:.6f}"
            params["drop_lng"] = f"{payload.to_lon:.6f}"
        return f"https://book.olacabs.com/?{urlencode(params)}", "Book on Ola"

    if svc == "rapido":
        return "https://www.rapido.bike/", "Book on Rapido"

    if svc == "namma yatri":
        return "https://nammayatri.in/", "Book on Namma Yatri"

    origin_val = f"{payload.from_lat:.6f},{payload.from_lon:.6f}" if has_from else payload.from_location
    dest_val = f"{payload.to_lat:.6f},{payload.to_lon:.6f}" if has_to else payload.to_location
    transit_params = urlencode({
        "api": "1",
        "origin": origin_val,
        "destination": dest_val,
        "travelmode": "transit",
    })
    return f"https://www.google.com/maps/dir/?{transit_params}", "View Transit Route"


async def _log_search(from_loc: str, to_loc: str):
    if os.getenv("DISABLE_SEARCH_LOGGING", "").lower() in ("1", "true"):
        return
    try:
        async with managed_http_client(timeout=2.0, httpx_module=httpx) as client:
            await client.post(
                rest("searches"),
                headers=supabase_headers(),
                json={"from_location": from_loc, "to_location": to_loc},
            )
    except Exception:
        pass


def _format_bus_gtfs_note(top: dict) -> str:
    wait_min = int(top.get("wait_min") or 0)
    headway = int(top.get("headway_min") or 15)
    next_dep = top.get("next_departure") or "Scheduled"
    if wait_min <= 90:
        timing = f"Next {next_dep} ({wait_min} min)"
    else:
        timing = f"Next {next_dep} · ~{headway} min headway"
    return (
        f"MTC {top['route_number']} · {top['from_stop']} → {top['to_stop']} · "
        f"{timing} · {top['stop_count']} stops"
    )


def compute_ride_options(
    payload: SearchRequest,
    distance_km: Optional[float] = None,
    duration_min: Optional[int] = None,
    is_interstate: bool = False,
    now_ist: Optional[datetime] = None,
    bus_routes: Optional[list[dict]] = None,
    transit_summary: Optional[TransitSummary] = None,
) -> list[RideOption]:
    if not payload.from_location or not payload.to_location:
        raise HTTPException(status_code=400, detail="Both locations required")

    if distance_km is not None and distance_km >= 0:
        distance = round(distance_km, 2)
    elif (
        payload.from_lat is not None
        and payload.from_lon is not None
        and payload.to_lat is not None
        and payload.to_lon is not None
    ):
        h_dist = _haversine(payload.from_lat, payload.from_lon, payload.to_lat, payload.to_lon)
        distance = 0.0 if h_dist <= 0 else max(0.5, round(h_dist * 1.25, 2))
    else:
        distance = 10.0

    multiplier, time_note, is_night = _ist_time_factor(now_ist)
    has_coords = (
        payload.from_lat is not None
        and payload.from_lon is not None
        and payload.to_lat is not None
        and payload.to_lon is not None
    )
    in_chennai = bool(
        not is_interstate
        and has_coords
        and _in_chennai_coverage(payload.from_lat, payload.from_lon)  # type: ignore[arg-type]
        and _in_chennai_coverage(payload.to_lat, payload.to_lon)      # type: ignore[arg-type]
    )

    matched_bus_routes = bus_routes
    if matched_bus_routes is None and in_chennai:
        matched_bus_routes = find_chennai_bus_routes(
            from_lat=payload.from_lat,
            from_lon=payload.from_lon,
            to_lat=payload.to_lat,
            to_lon=payload.to_lon,
            now_ist=now_ist,
        )

    cmrl_summary = transit_summary
    if cmrl_summary is None and in_chennai and distance > 0:
        cmrl_summary = compute_chennai_transit_summary(
            from_lat=payload.from_lat,
            from_lon=payload.from_lon,
            to_lat=payload.to_lat,
            to_lon=payload.to_lon,
            from_name=payload.from_location,
            to_name=payload.to_location,
            distance_km=distance,
            is_interstate=is_interstate,
            now_ist=now_ist,
            bus_routes=matched_bus_routes,
        )

    results: list[RideOption] = []

    for ride in RIDE_CATALOG:
        if is_interstate and ride["public"]:
            continue

        redirect_url, redirect_label = _build_redirect(ride["service"], payload)

        if ride["public"]:
            transit = estimate_transit_option(
                kind=ride["service"],
                distance_km=distance,
                from_name=payload.from_location,
                to_name=payload.to_location,
                from_lat=payload.from_lat,
                from_lon=payload.from_lon,
                to_lat=payload.to_lat,
                to_lon=payload.to_lon,
                is_night=is_night,
            )
            ride_type = ride["type"]
            eta_min = transit["eta_min"]
            fare_amt = transit["fare"]
            fare_note = transit["fare_note"]
            if ride["service"] == "Bus" and matched_bus_routes:
                top_bus = matched_bus_routes[0]
                ride_type = f"MTC {top_bus['route_number']}"
                eta_min = max(2, int(top_bus["ride_min"]) + min(int(top_bus["wait_min"]), int(top_bus["headway_min"])))
                fare_amt = float(top_bus["fare"])
                fare_note = _format_bus_gtfs_note(top_bus)
            elif ride["service"] == "Metro" and cmrl_summary is not None and cmrl_summary.in_chennai_coverage:
                m_only = cmrl_summary.metro_only
                orig_st = cmrl_summary.nearest_metro_origin
                if m_only.available and m_only.total_eta_min is not None and m_only.fare is not None:
                    eta_min = max(2, int(m_only.total_eta_min))
                    fare_amt = max(10.0, float(m_only.fare))
                    dep_part = (
                        f" · Next {orig_st.next_departure}"
                        if orig_st and orig_st.next_departure
                        else ""
                    )
                    fare_note = f"{m_only.summary}{dep_part}"
                elif orig_st is not None:
                    fare_note = (
                        f"CMRL Metro · Nearest: {orig_st.name} ({orig_st.walk_km:.1f} km)"
                        + (f" · {m_only.unavailable_reason}" if m_only.unavailable_reason else "")
                    )

            results.append(
                RideOption(
                    id=ride["id"],
                    service=ride["service"],
                    type=ride_type,
                    estimated_time=eta_min,
                    estimated_price=fare_amt,
                    distance=distance,
                    eco_friendly=ride["eco"],
                    is_public=True,
                    operator=transit["operator"],
                    is_estimate=True,
                    fare_note=fare_note,
                    redirect_url=redirect_url,
                    redirect_label=redirect_label,
                )
            )
            continue

        if duration_min is not None and duration_min >= 0:
            # Adjust slightly by vehicle class speed vs standard car (32 km/h)
            eta = max(1, round(duration_min * (32.0 / ride["speed"])))
        else:
            eta = max(1, round((distance / ride["speed"]) * 60))

        raw_fare = (ride["base"] + ride["per_km"] * distance + ride["per_min"] * eta) * multiplier
        min_fare = ride["min_fare"] * multiplier
        price = round(max(min_fare, raw_fare), 2)

        fare_note = time_note
        if ride["service"] == "Namma Yatri":
            fare_note = f"{time_note} · Zero-commission ONDC"

        results.append(
            RideOption(
                id=ride["id"],
                service=ride["service"],
                type=ride["type"],
                estimated_time=eta,
                estimated_price=price,
                distance=distance,
                eco_friendly=ride["eco"],
                is_public=False,
                operator=ride["operator"],
                is_estimate=True,
                fare_note=fare_note,
                redirect_url=redirect_url,
                redirect_label=redirect_label,
            )
        )

    return results


@router.post("/search", response_model=list[RideOption])
async def search_rides(request: Request, payload: SearchRequest, background_tasks: BackgroundTasks):
    distance_km: Optional[float] = None
    duration_min: Optional[int] = None
    is_interstate = False

    if (
        payload.from_lat is not None
        and payload.from_lon is not None
        and payload.to_lat is not None
        and payload.to_lon is not None
    ):
        route_res = await get_route(
            RouteRequest(
                from_lat=payload.from_lat,
                from_lon=payload.from_lon,
                to_lat=payload.to_lat,
                to_lon=payload.to_lon,
                from_name=payload.from_location,
                to_name=payload.to_location,
            )
        )
        distance_km = route_res.distance_km
        duration_min = route_res.duration_min
        is_interstate = route_res.is_interstate

    results = compute_ride_options(
        payload,
        distance_km=distance_km,
        duration_min=duration_min,
        is_interstate=is_interstate,
    )

    # Asynchronously log search in background without blocking caller
    background_tasks.add_task(_log_search, payload.from_location, payload.to_location)

    return results
