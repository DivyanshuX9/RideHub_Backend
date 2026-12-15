import os
import re
import math
import time
import logging
import threading
import httpx
from fastapi import APIRouter, HTTPException
from app.cache import AsyncSingleflightTTLCache
from app.http_client import managed_http_client
from app.models.schemas import RouteRequest, RouteResponse

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/route", tags=["route"])

# Routing providers and public OSRM mirrors
OSRM_HOSTS = [
    "https://router.project-osrm.org",
    "https://routing.openstreetmap.de/routed-car",
]

# In-memory circuit-breaker / cooldown tracker for exhausted or rate-limited providers
# Maps provider name -> expiration timestamp (epoch seconds)
_provider_cooldowns: dict[str, float] = {}
_cooldown_lock = threading.Lock()
COOLDOWN_SECONDS = float(os.getenv("ROUTING_COOLDOWN_SECONDS", "60.0"))

# Bounded TTL LRU + singleflight route cache (stores road geometry/metrics, never haversine)
_route_cache = AsyncSingleflightTTLCache(max_entries=2000, default_ttl=3600.0)


def clear_route_cache() -> None:
    _route_cache.clear()


_STATE_SYNONYMS: dict[str, str] = {
    # Union Territories & NCR
    "delhi": "delhi",
    "new delhi": "delhi",
    "nct of delhi": "delhi",
    "national capital territory of delhi": "delhi",
    "chandigarh": "chandigarh",
    "puducherry": "puducherry",
    "pondicherry": "puducherry",
    "jammu and kashmir": "jammu and kashmir",
    "jammu & kashmir": "jammu and kashmir",
    "ladakh": "ladakh",
    "andaman and nicobar islands": "andaman and nicobar islands",
    "dadra and nagar haveli and daman and diu": "dadra and nagar haveli and daman and diu",
    "lakshadweep": "lakshadweep",
    # Indian States
    "andhra pradesh": "andhra pradesh",
    "arunachal pradesh": "arunachal pradesh",
    "assam": "assam",
    "bihar": "bihar",
    "chhattisgarh": "chhattisgarh",
    "goa": "goa",
    "gujarat": "gujarat",
    "haryana": "haryana",
    "himachal pradesh": "himachal pradesh",
    "jharkhand": "jharkhand",
    "karnataka": "karnataka",
    "kerala": "kerala",
    "madhya pradesh": "madhya pradesh",
    "maharashtra": "maharashtra",
    "manipur": "manipur",
    "meghalaya": "meghalaya",
    "mizoram": "mizoram",
    "nagaland": "nagaland",
    "odisha": "odisha",
    "orissa": "odisha",
    "punjab": "punjab",
    "rajasthan": "rajasthan",
    "sikkim": "sikkim",
    "tamil nadu": "tamil nadu",
    "tamilnadu": "tamil nadu",
    "telangana": "telangana",
    "tripura": "tripura",
    "uttar pradesh": "uttar pradesh",
    "uttarakhand": "uttarakhand",
    "west bengal": "west bengal",
    # Major City -> State mappings (for 1-2 part names like "Airport, Chennai" or "Gurugram")
    "gurugram": "haryana",
    "gurgaon": "haryana",
    "faridabad": "haryana",
    "noida": "uttar pradesh",
    "greater noida": "uttar pradesh",
    "ghaziabad": "uttar pradesh",
    "lucknow": "uttar pradesh",
    "kanpur": "uttar pradesh",
    "chennai": "tamil nadu",
    "madras": "tamil nadu",
    "coimbatore": "tamil nadu",
    "madurai": "tamil nadu",
    "bengaluru": "karnataka",
    "bangalore": "karnataka",
    "mysuru": "karnataka",
    "mysore": "karnataka",
    "mumbai": "maharashtra",
    "bombay": "maharashtra",
    "pune": "maharashtra",
    "thane": "maharashtra",
    "navi mumbai": "maharashtra",
    "nagpur": "maharashtra",
    "hyderabad": "telangana",
    "secunderabad": "telangana",
    "kolkata": "west bengal",
    "calcutta": "west bengal",
    "kochi": "kerala",
    "thiruvananthapuram": "kerala",
    "ahmedabad": "gujarat",
    "surat": "gujarat",
    "vadodara": "gujarat",
    "jaipur": "rajasthan",
    "udaipur": "rajasthan",
    "visakhapatnam": "andhra pradesh",
    "vijayawada": "andhra pradesh",
    "bhubaneswar": "odisha",
    "patna": "bihar",
    "indore": "madhya pradesh",
    "bhopal": "madhya pradesh",
    "guwahati": "assam",
}


def get_google_maps_key() -> str:
    return (
        os.getenv("Google_map_api")
        or os.getenv("GOOGLE_MAPS_API_KEY")
        or os.getenv("GOOGLE_MAP_API")
        or ""
    ).strip()


def get_tomtom_key() -> str:
    return (
        os.getenv("TOMTOM_API_KEY")
        or os.getenv("TOM_TOM_API_KEY")
        or os.getenv("TOMTOM_KEY")
        or os.getenv("NEXT_PUBLIC_TOMTOM_API_KEY")
        or ""
    ).strip()


def get_here_key() -> str:
    return (
        os.getenv("HERE_API_KEY")
        or os.getenv("HERE_MAPS_API_KEY")
        or os.getenv("HERE_KEY")
        or os.getenv("NEXT_PUBLIC_HERE_API_KEY")
        or ""
    ).strip()


def _is_provider_on_cooldown(provider: str) -> bool:
    with _cooldown_lock:
        expiry = _provider_cooldowns.get(provider, 0.0)
        return time.time() < expiry


def _mark_provider_exhausted(provider: str, reason: str = ""):
    with _cooldown_lock:
        _provider_cooldowns[provider] = time.time() + COOLDOWN_SECONDS
    logger.warning(
        f"Routing provider '{provider}' marked exhausted/rate-limited for {COOLDOWN_SECONDS}s. Reason: {reason}"
    )


def _clear_provider_cooldown(provider: str):
    with _cooldown_lock:
        _provider_cooldowns.pop(provider, None)


def _extract_state(name: str) -> str:
    if not name:
        return ""
    parts = [p.strip().lower() for p in name.split(",") if p.strip()]
    # Scan right-to-left so country/pincode tokens are skipped and street/neighborhood
    # tokens never masquerade as state names.
    for part in reversed(parts):
        cleaned = re.sub(r"\b\d{5,6}\b", "", part).strip(" -.")
        if not cleaned or cleaned in ("india", "in"):
            continue
        if cleaned in _STATE_SYNONYMS:
            return _STATE_SYNONYMS[cleaned]
    return ""


def _haversine(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    R = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat / 2) ** 2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2) ** 2
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def decode_polyline(polyline_str: str) -> list[list[float]]:
    """Decode Google encoded polyline string to list of [lat, lon] coordinates."""
    if not polyline_str:
        return []
    try:
        index, lat, lng = 0, 0, 0
        coordinates: list[list[float]] = []
        length = len(polyline_str)
        while index < length:
            b, shift, result = 0, 0, 0
            while True:
                if index >= length:
                    return []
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
                if index >= length:
                    return []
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
    except Exception:
        return []


# HERE Flexible Polyline Decoding Specification Table
_HERE_DECODING_TABLE = [
    62, -1, -1, 52, 53, 54, 55, 56, 57, 58, 59, 60, 61, -1, -1, -1, -1,
    -1, -1, -1, 0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14,
    15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, -1, -1, -1, -1, 63,
    -1, 26, 27, 28, 29, 30, 31, 32, 33, 34, 35, 36, 37, 38, 39, 40,
    41, 42, 43, 44, 45, 46, 47, 48, 49, 50, 51,
]


def decode_flexible_polyline(encoded: str) -> list[list[float]]:
    """Decode HERE Flexible Polyline string into list of [lat, lon] coordinates."""
    if not encoded:
        return []

    def decode_char(char: str) -> int:
        char_val = ord(char)
        idx = char_val - 45
        if 0 <= idx < len(_HERE_DECODING_TABLE):
            val = _HERE_DECODING_TABLE[idx]
            if val >= 0:
                return val
        raise ValueError("Invalid flexible polyline character")

    def decode_unsigned_values():
        res = 0
        shift = 0
        for char in encoded:
            val = decode_char(char)
            res |= (val & 0x1F) << shift
            if (val & 0x20) == 0:
                yield res
                res = 0
                shift = 0
            else:
                shift += 5
        if shift > 0:
            raise ValueError("Incomplete flexible polyline sequence")

    try:
        decoder = decode_unsigned_values()
        version = next(decoder)
        if version != 1:
            logger.debug(f"Unsupported flexible polyline version: {version}")
            return []

        header = next(decoder)
        precision = header & 15
        third_dim = (header >> 4) & 7
        factor_degree = 10.0 ** precision

        last_lat = last_lng = 0
        coords: list[list[float]] = []

        while True:
            try:
                raw_lat = next(decoder)
            except StopIteration:
                break
            delta_lat = ~(raw_lat >> 1) if (raw_lat & 1) else (raw_lat >> 1)
            last_lat += delta_lat

            try:
                raw_lng = next(decoder)
            except StopIteration:
                break
            delta_lng = ~(raw_lng >> 1) if (raw_lng & 1) else (raw_lng >> 1)
            last_lng += delta_lng

            if third_dim:
                try:
                    next(decoder)
                except StopIteration:
                    break

            dec_places = max(5, precision)
            coords.append([round(last_lat / factor_degree, dec_places), round(last_lng / factor_degree, dec_places)])

        return coords
    except Exception as exc:
        logger.debug(f"Failed to decode flexible polyline: {exc}")
        return []


async def _fetch_tomtom_route(
    client: httpx.AsyncClient, payload: RouteRequest
) -> tuple[float, int, list[list[float]]] | None:
    """Attempt routing using TomTom Routing API."""
    key = get_tomtom_key()
    if not key:
        return None
    if _is_provider_on_cooldown("tomtom"):
        logger.info("TomTom is on cooldown (exhausted/rate-limited). Skipping.")
        return None

    try:
        url = (
            f"https://api.tomtom.com/routing/1/calculateRoute/"
            f"{payload.from_lat},{payload.from_lon}:{payload.to_lat},{payload.to_lon}/json"
        )
        params = {
            "key": key,
            "routeType": "fastest",
            "traffic": "true",
            "travelMode": "car",
        }
        res = await client.get(url, params=params, timeout=5.0)
        if res.status_code == 200:
            data = res.json()
            routes = data.get("routes")
            if routes and len(routes) > 0:
                r = routes[0]
                summary = r.get("summary", {})
                meters = summary.get("lengthInMeters", 0)
                seconds = summary.get("travelTimeInSeconds", 0)
                dist_km = round(meters / 1000.0, 2)
                dur_min = max(1, round(seconds / 60.0))

                points: list[list[float]] = []
                for leg in r.get("legs", []):
                    for pt in leg.get("points", []):
                        if "latitude" in pt and "longitude" in pt:
                            points.append([round(pt["latitude"], 5), round(pt["longitude"], 5)])

                if not points:
                    points = [[payload.from_lat, payload.from_lon], [payload.to_lat, payload.to_lon]]

                _clear_provider_cooldown("tomtom")
                return dist_km, dur_min, points

        # Quota, rate limit, or authentication exhaustion check
        if res.status_code in (429, 403, 401, 402):
            _mark_provider_exhausted("tomtom", f"HTTP {res.status_code}: {res.text[:120]}")
        else:
            logger.warning(f"TomTom routing returned HTTP {res.status_code}: {res.text[:120]}")

    except Exception as exc:
        logger.warning(f"TomTom routing attempt failed: {exc}")

    return None


async def _fetch_here_route(
    client: httpx.AsyncClient, payload: RouteRequest
) -> tuple[float, int, list[list[float]]] | None:
    """Attempt routing using HERE Routing API v8."""
    key = get_here_key()
    if not key:
        return None
    if _is_provider_on_cooldown("here"):
        logger.info("HERE is on cooldown (exhausted/rate-limited). Skipping.")
        return None

    try:
        url = "https://router.hereapi.com/v8/routes"
        params = {
            "transportMode": "car",
            "origin": f"{payload.from_lat},{payload.from_lon}",
            "destination": f"{payload.to_lat},{payload.to_lon}",
            "return": "summary,polyline",
            "apiKey": key,
        }
        res = await client.get(url, params=params, timeout=5.0)
        if res.status_code == 200:
            data = res.json()
            routes = data.get("routes")
            if routes and len(routes) > 0:
                r = routes[0]
                sections = r.get("sections", [])
                total_meters = sum(s.get("summary", {}).get("length", 0) for s in sections)
                total_seconds = sum(s.get("summary", {}).get("duration", 0) for s in sections)
                dist_km = round(total_meters / 1000.0, 2)
                dur_min = max(1, round(total_seconds / 60.0))

                points: list[list[float]] = []
                for s in sections:
                    enc = s.get("polyline")
                    if enc:
                        points.extend(decode_flexible_polyline(enc))

                if not points:
                    points = [[payload.from_lat, payload.from_lon], [payload.to_lat, payload.to_lon]]

                _clear_provider_cooldown("here")
                return dist_km, dur_min, points

        # Quota or rate limit exhaustion check
        if res.status_code in (429, 403, 401, 402):
            _mark_provider_exhausted("here", f"HTTP {res.status_code}: {res.text[:120]}")
        else:
            logger.warning(f"HERE routing returned HTTP {res.status_code}: {res.text[:120]}")

    except Exception as exc:
        logger.warning(f"HERE routing attempt failed: {exc}")

    return None


async def _fetch_google_route(
    client: httpx.AsyncClient, payload: RouteRequest
) -> tuple[float, int, list[list[float]]] | None:
    """Attempt routing using Google Maps Routes / Directions API."""
    key = get_google_maps_key()
    if not key or _is_provider_on_cooldown("google"):
        return None

    # Try Routes API (New) first
    try:
        routes_url = "https://routes.googleapis.com/directions/v2:computeRoutes"
        headers = {
            "Content-Type": "application/json",
            "X-Goog-Api-Key": key,
            "X-Goog-FieldMask": "routes.duration,routes.distanceMeters,routes.polyline.encodedPolyline",
        }
        body = {
            "origin": {"location": {"latLng": {"latitude": payload.from_lat, "longitude": payload.from_lon}}},
            "destination": {"location": {"latLng": {"latitude": payload.to_lat, "longitude": payload.to_lon}}},
            "travelMode": "DRIVE",
            "routingPreference": "TRAFFIC_AWARE",
        }
        res = await client.post(routes_url, headers=headers, json=body, timeout=5.0)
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
                _clear_provider_cooldown("google")
                return dist_km, dur_min, poly
        elif res.status_code in (429, 403, 401, 402):
            _mark_provider_exhausted("google", f"HTTP {res.status_code}: {res.text[:120]}")
    except Exception as exc:
        logger.debug(f"Google Routes API attempt failed: {exc}")

    # Fallback to Directions API (Legacy)
    try:
        dir_url = "https://maps.googleapis.com/maps/api/directions/json"
        dir_params = {
            "origin": f"{payload.from_lat},{payload.from_lon}",
            "destination": f"{payload.to_lat},{payload.to_lon}",
            "key": key,
        }
        res = await client.get(dir_url, params=dir_params, timeout=5.0)
        if res.status_code == 200:
            data = res.json()
            if data.get("status") == "OK" and data.get("routes"):
                leg = data["routes"][0]["legs"][0]
                dist_km = round(leg["distance"]["value"] / 1000.0, 2)
                dur_min = max(1, round(leg["duration"]["value"] / 60.0))
                enc = data["routes"][0].get("overview_polyline", {}).get("points", "")
                poly = decode_polyline(enc) if enc else [[payload.from_lat, payload.from_lon], [payload.to_lat, payload.to_lon]]
                _clear_provider_cooldown("google")
                return dist_km, dur_min, poly
            elif data.get("status") in ("OVER_QUERY_LIMIT", "REQUEST_DENIED"):
                _mark_provider_exhausted("google", f"Status: {data.get('status')}")
        elif res.status_code in (429, 403, 401, 402):
            _mark_provider_exhausted("google", f"HTTP {res.status_code}: {res.text[:120]}")
    except Exception as exc:
        logger.debug(f"Google Directions API attempt failed: {exc}")

    return None


async def _fetch_osrm_route(
    client: httpx.AsyncClient, payload: RouteRequest
) -> tuple[float, int, list[list[float]]] | None:
    """Fallback: Attempt routing using OpenStreetMap OSRM mirrors."""
    if _is_provider_on_cooldown("osrm"):
        logger.info("OSRM is on cooldown (exhausted/rate-limited). Skipping.")
        return None

    all_exhausted = True
    for host in OSRM_HOSTS:
        try:
            url = (
                f"{host}/route/v1/driving/{payload.from_lon},{payload.from_lat}"
                f";{payload.to_lon},{payload.to_lat}"
                f"?overview=full&geometries=geojson"
            )
            res = await client.get(url, timeout=5.0)
            if res.status_code == 200:
                data = res.json()
                if data.get("code") == "Ok" and data.get("routes"):
                    route = data["routes"][0]
                    dist_km = round(route["distance"] / 1000.0, 2)
                    dur_min = max(1, round(route["duration"] / 60.0))
                    poly = [[lat, lon] for lon, lat in route["geometry"]["coordinates"]]
                    _clear_provider_cooldown("osrm")
                    return dist_km, dur_min, poly
            elif res.status_code in (429, 503):
                continue
            else:
                all_exhausted = False
        except Exception:
            continue

    if all_exhausted:
        _mark_provider_exhausted("osrm", "All OSRM hosts failed or rate-limited")

    return None


PROVIDER_FETCHERS = {
    "tomtom": _fetch_tomtom_route,
    "here": _fetch_here_route,
    "google": _fetch_google_route,
    "osrm": _fetch_osrm_route,
}


def get_routing_order() -> list[str]:
    raw = os.getenv("ROUTING_PROVIDER_ORDER", "tomtom,here,google,osrm")
    providers = [p.strip().lower() for p in raw.split(",") if p.strip()]
    for fallback in ["tomtom", "here", "google", "osrm"]:
        if fallback not in providers:
            providers.append(fallback)
    return providers


async def _compute_route_geometry(
    payload: RouteRequest,
) -> tuple[float, int, tuple[tuple[float, float], ...], str]:
    route_data: tuple[float, int, list[list[float]]] | None = None
    active_provider: str = "haversine"

    provider_order = get_routing_order()

    async with managed_http_client(timeout=15.0, httpx_module=httpx) as client:
        for provider_name in provider_order:
            fetcher = PROVIDER_FETCHERS.get(provider_name)
            if not fetcher:
                continue

            result = await fetcher(client, payload)
            if result:
                route_data = result
                active_provider = provider_name
                break

    # Geometric fallback if all external routing providers fail or are exhausted
    if not route_data:
        h_dist = round(_haversine(payload.from_lat, payload.from_lon, payload.to_lat, payload.to_lon), 2)
        dist_km = max(0.5, round(h_dist * 1.25, 2))  # road factor
        dur_min = max(1, round((dist_km / 35.0) * 60))
        poly_tuple: tuple[tuple[float, float], ...] = (
            (float(payload.from_lat), float(payload.from_lon)),
            (float(payload.to_lat), float(payload.to_lon)),
        )
        active_provider = "haversine"
    else:
        dist_km, dur_min, poly = route_data
        poly_tuple = tuple((float(pt[0]), float(pt[1])) for pt in poly)

    return dist_km, dur_min, poly_tuple, active_provider


@router.post("/", response_model=RouteResponse)
async def get_route(payload: RouteRequest):
    cache_key = (
        f"{round(payload.from_lat, 4):.4f},{round(payload.from_lon, 4):.4f}"
        f"->{round(payload.to_lat, 4):.4f},{round(payload.to_lon, 4):.4f}"
    )

    dist_km, dur_min, poly_tuple, active_provider = await _route_cache.get_or_set(
        cache_key,
        lambda: _compute_route_geometry(payload),
        should_cache=lambda val: val[3] != "haversine",
    )
    poly = [[lat, lon] for lat, lon in poly_tuple]

    state_a = _extract_state(payload.from_name)
    state_b = _extract_state(payload.to_name)
    if state_a and state_b:
        is_interstate = state_a != state_b
    else:
        is_interstate = dist_km > 60.0

    return RouteResponse(
        distance_km=dist_km,
        duration_min=dur_min,
        polyline=poly,
        is_interstate=is_interstate,
        provider=active_provider,
    )
