import os
import math
import logging
import httpx
from fastapi import APIRouter, HTTPException
from app.models.schemas import RouteRequest, RouteResponse

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/route", tags=["route"])

# Google Maps API key from environment (support various naming conventions)
GOOGLE_MAPS_KEY = (
    os.getenv("Google_map_api")
    or os.getenv("GOOGLE_MAPS_API_KEY")
    or os.getenv("GOOGLE_MAP_API")
    or ""
).strip()

OSRM_HOSTS = [
    "https://router.project-osrm.org",
    "https://routing.openstreetmap.de/routed-car",
]


def _extract_state(name: str) -> str:
    parts = [p.strip() for p in name.split(",")]
    return parts[-2].lower() if len(parts) >= 2 else ""


def _haversine(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    R = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat / 2) ** 2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2) ** 2
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def decode_polyline(polyline_str: str) -> list[list[float]]:
    """Decode Google encoded polyline string to list of [lat, lon] coordinates."""
    index, lat, lng = 0, 0, 0
    coordinates = []
    length = len(polyline_str)
    while index < length:
        b, shift, result = 0, 0, 0
        while True:
            b = ord(polyline_str[index]) - 63
            index += 1
            result |= (b & 0x1F) << shift
            shift += 5
            if b < 0x20:
                break
        dlat = ~(result >> 1) if (result & 1) else (result >> 1)
        lat += dlat
        shift, result = 0, 0
        while True:
            b = ord(polyline_str[index]) - 63
            index += 1
            result |= (b & 0x1F) << shift
            shift += 5
            if b < 0x20:
                break
        dlng = ~(result >> 1) if (result & 1) else (result >> 1)
        lng += dlng
        coordinates.append([round(lat * 1e-5, 5), round(lng * 1e-5, 5)])
    return coordinates


async def _fetch_google_route(
    client: httpx.AsyncClient, payload: RouteRequest
) -> tuple[float, int, list[list[float]]] | None:
    """Attempt routing using Google Maps Routes / Directions API."""
    if not GOOGLE_MAPS_KEY:
        return None

    # Try Routes API (New) first
    try:
        routes_url = "https://routes.googleapis.com/directions/v2:computeRoutes"
        headers = {
            "Content-Type": "application/json",
            "X-Goog-Api-Key": GOOGLE_MAPS_KEY,
            "X-Goog-FieldMask": "routes.duration,routes.distanceMeters,routes.polyline.encodedPolyline",
        }
        body = {
            "origin": {"location": {"latLng": {"latitude": payload.from_lat, "longitude": payload.from_lon}}},
            "destination": {"location": {"latLng": {"latitude": payload.to_lat, "longitude": payload.to_lon}}},
            "travelMode": "DRIVE",
            "routingPreference": "TRAFFIC_AWARE",
        }
        res = await client.post(routes_url, headers=headers, json=body, timeout=6.0)
        if res.status_code == 200:
            data = res.json()
            routes = data.get("routes")
            if routes and len(routes) > 0:
                r = routes[0]
                meters = r.get("distanceMeters", 0)
                dur_str = r.get("duration", "0s").rstrip("s")
                seconds = float(dur_str) if dur_str else 0
                enc = r.get("polyline", {}).get("encodedPolyline", "")
                poly = decode_polyline(enc) if enc else [[payload.from_lat, payload.from_lon], [payload.to_lat, payload.to_lon]]
                dist_km = round(meters / 1000.0, 2)
                dur_min = max(1, round(seconds / 60.0))
                return dist_km, dur_min, poly
    except Exception as exc:
        logger.debug(f"Google Routes API attempt failed: {exc}")

    # Fallback to Directions API (Legacy)
    try:
        dir_url = (
            f"https://maps.googleapis.com/maps/api/directions/json"
            f"?origin={payload.from_lat},{payload.from_lon}"
            f"&destination={payload.to_lat},{payload.to_lon}"
            f"&key={GOOGLE_MAPS_KEY}"
        )
        res = await client.get(dir_url, timeout=6.0)
        if res.status_code == 200:
            data = res.json()
            if data.get("status") == "OK" and data.get("routes"):
                leg = data["routes"][0]["legs"][0]
                dist_km = round(leg["distance"]["value"] / 1000.0, 2)
                dur_min = max(1, round(leg["duration"]["value"] / 60.0))
                enc = data["routes"][0].get("overview_polyline", {}).get("points", "")
                poly = decode_polyline(enc) if enc else [[payload.from_lat, payload.from_lon], [payload.to_lat, payload.to_lon]]
                return dist_km, dur_min, poly
    except Exception as exc:
        logger.debug(f"Google Directions API attempt failed: {exc}")

    return None


async def _fetch_osrm_route(
    client: httpx.AsyncClient, payload: RouteRequest
) -> tuple[float, int, list[list[float]]] | None:
    """Fallback: Attempt routing using OpenStreetMap OSRM mirrors."""
    for host in OSRM_HOSTS:
        try:
            url = (
                f"{host}/route/v1/driving/{payload.from_lon},{payload.from_lat}"
                f";{payload.to_lon},{payload.to_lat}"
                f"?overview=full&geometries=geojson"
            )
            res = await client.get(url, timeout=7.0)
            if res.status_code == 200:
                data = res.json()
                if data.get("code") == "Ok" and data.get("routes"):
                    route = data["routes"][0]
                    dist_km = round(route["distance"] / 1000.0, 2)
                    dur_min = max(1, round(route["duration"] / 60.0))
                    poly = [[lat, lon] for lon, lat in route["geometry"]["coordinates"]]
                    return dist_km, dur_min, poly
        except Exception:
            continue
    return None


@router.post("/", response_model=RouteResponse)
async def get_route(payload: RouteRequest):
    async with httpx.AsyncClient(timeout=10.0) as client:
        # 1. Try Google Maps if configured
        route_data = await _fetch_google_route(client, payload)

        # 2. Fall back to Leaflet/OSRM routing
        if not route_data:
            route_data = await _fetch_osrm_route(client, payload)

    # 3. Geometric fallback if external routing servers are unreachable
    if not route_data:
        h_dist = round(_haversine(payload.from_lat, payload.from_lon, payload.to_lat, payload.to_lon), 2)
        dist_km = max(0.5, round(h_dist * 1.25, 2))  # road factor
        dur_min = max(1, round((dist_km / 35.0) * 60))
        poly = [[payload.from_lat, payload.from_lon], [payload.to_lat, payload.to_lon]]
    else:
        dist_km, dur_min, poly = route_data

    state_a = _extract_state(payload.from_name)
    state_b = _extract_state(payload.to_name)
    is_interstate = bool(state_a and state_b and state_a != state_b)

    return RouteResponse(
        distance_km=dist_km,
        duration_min=dur_min,
        polyline=poly,
        is_interstate=is_interstate,
    )


@router.get("/config")
async def get_route_config():
    """Safe configuration endpoint: NEVER exposes raw secrets or sensitive environment variables."""
    return {
        "google_maps_configured": bool(GOOGLE_MAPS_KEY),
        "fallback_provider": "leaflet",
    }
