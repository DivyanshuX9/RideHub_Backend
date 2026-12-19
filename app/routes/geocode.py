import math
import os
import re
import threading
import time
from typing import Any, Optional
import httpx
from fastapi import APIRouter, HTTPException, Query, Response

from app.cache import AsyncSingleflightTTLCache
from app.http_client import managed_http_client

router = APIRouter(prefix="/geocode", tags=["geocode"])

NOMINATIM_BASE_URL = "https://nominatim.openstreetmap.org"
PHOTON_SEARCH_URL = "https://photon.komoot.io/api/"
PHOTON_REVERSE_URL = "https://photon.komoot.io/reverse"

_NEWLINE_TAB_RE = re.compile(r"[\r\n\t]")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f\u200b-\u200d\ufeff\u2060]")
_WHITESPACE_RE = re.compile(r"\s+")
_EARTH_RADIUS_KM = 6371.0
_CACHE_RESULT_LIMIT = 15

search_cache = AsyncSingleflightTTLCache(max_entries=3000, default_ttl=3600.0)
reverse_cache = AsyncSingleflightTTLCache(max_entries=3000, default_ttl=86400.0)

_nominatim_gate_lock = threading.Lock()
_last_nominatim_ts: float = 0.0
_nominatim_cooldown_until: float = 0.0
_NOMINATIM_MIN_INTERVAL = 1.0
_NOMINATIM_COOLDOWN_SECONDS = 60.0


def get_geocode_user_agent() -> str:
    return (
        os.getenv("GEOCODE_USER_AGENT")
        or "RideHub/1.0 (+https://ride-hub-rho.vercel.app)"
    ).strip()


def clear_geocode_cache() -> None:
    search_cache.clear()
    reverse_cache.clear()


def _reset_nominatim_state() -> None:
    global _last_nominatim_ts, _nominatim_cooldown_until
    with _nominatim_gate_lock:
        _last_nominatim_ts = 0.0
        _nominatim_cooldown_until = 0.0


def _try_acquire_nominatim_slot() -> bool:
    """Non-blocking polite 1 req/sec spacing & 429 cooldown gate."""
    global _last_nominatim_ts
    now = time.monotonic()
    with _nominatim_gate_lock:
        if now < _nominatim_cooldown_until:
            return False
        if _last_nominatim_ts > 0.0 and (now - _last_nominatim_ts) < _NOMINATIM_MIN_INTERVAL:
            return False
        _last_nominatim_ts = now
        return True


def _mark_nominatim_cooldown() -> None:
    global _nominatim_cooldown_until
    with _nominatim_gate_lock:
        _nominatim_cooldown_until = time.monotonic() + _NOMINATIM_COOLDOWN_SECONDS


def _sanitize_query(raw_q: str) -> str:
    cleaned = _NEWLINE_TAB_RE.sub(" ", raw_q or "")
    cleaned = _CONTROL_CHAR_RE.sub("", cleaned)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    if len(cleaned) < 2 or len(cleaned) > 200:
        raise HTTPException(
            status_code=422,
            detail="Query 'q' must be between 2 and 200 characters after trimming",
        )
    return cleaned


def _validate_coords(lat: Optional[float], lon: Optional[float], required: bool = False) -> None:
    if (lat is None) != (lon is None):
        raise HTTPException(status_code=422, detail="Both 'lat' and 'lon' must be provided together")
    if required and (lat is None or lon is None):
        raise HTTPException(status_code=422, detail="Both 'lat' and 'lon' are required")
    if lat is not None and (not math.isfinite(lat) or lat < -90.0 or lat > 90.0):
        raise HTTPException(status_code=422, detail="'lat' must be finite and between -90 and 90")
    if lon is not None and (not math.isfinite(lon) or lon < -180.0 or lon > 180.0):
        raise HTTPException(status_code=422, detail="'lon' must be finite and between -180 and 180")


def _normalize_nominatim_items(rows: Any) -> list[dict[str, Any]]:
    if not isinstance(rows, list):
        return []
    out: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            lat = float(row["lat"])
            lon = float(row["lon"])
        except (KeyError, TypeError, ValueError):
            continue
        if not (math.isfinite(lat) and math.isfinite(lon)):
            continue
        display_name = str(row.get("display_name") or "").strip()
        if not display_name:
            continue
        place_id = str(row.get("place_id") or f"nom:{lat:.5f},{lon:.5f}")
        out.append({
            "place_id": place_id,
            "display_name": display_name,
            "lat": lat,
            "lon": lon,
            "_osm_key": str(row.get("class") or row.get("category") or "").strip().lower(),
            "_osm_value": str(row.get("type") or "").strip().lower(),
        })
    return out


def _format_photon_display_name(props: dict[str, Any]) -> str:
    parts: list[str] = []
    for key in ("name", "street", "district", "locality", "city", "county", "state", "country"):
        val = props.get(key)
        if isinstance(val, str):
            val_clean = val.strip()
            if val_clean and val_clean not in parts:
                parts.append(val_clean)
    return ", ".join(parts)


def _normalize_photon_features(data: Any) -> list[dict[str, Any]]:
    if not isinstance(data, dict):
        return []
    features = data.get("features")
    if not isinstance(features, list):
        return []
    out: list[dict[str, Any]] = []
    for feat in features:
        if not isinstance(feat, dict):
            continue
        geom = feat.get("geometry") or {}
        coords = geom.get("coordinates")
        if not isinstance(coords, list) or len(coords) < 2:
            continue
        try:
            lon = float(coords[0])
            lat = float(coords[1])
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(lat) and math.isfinite(lon)):
            continue
        props = feat.get("properties") or {}
        display_name = _format_photon_display_name(props)
        if not display_name:
            display_name = f"{lat:.4f}, {lon:.4f}"
        osm_id = props.get("osm_id")
        osm_type = props.get("osm_type", "N")
        place_id = f"photon:{osm_type}{osm_id}" if osm_id is not None else f"photon:{lat:.5f},{lon:.5f}"
        out.append({
            "place_id": place_id,
            "display_name": display_name,
            "lat": lat,
            "lon": lon,
            "_osm_key": str(props.get("osm_key") or "").strip().lower(),
            "_osm_value": str(props.get("osm_value") or "").strip().lower(),
        })
    return out


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lon2 - lon1)
    a = (
        math.sin(d_phi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2.0) ** 2
    )
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))
    return _EARTH_RADIUS_KM * c


def _bounding_box(
    lat: float, lon: float, radius_km: float
) -> Optional[tuple[float, float, float, float]]:
    delta_lat = radius_km / 111.32
    raw_cos = abs(math.cos(math.radians(lat)))
    if raw_cos < 1e-6:
        return None
    delta_lon = radius_km / (111.32 * raw_cos)
    if delta_lon >= 180.0 or (lon - delta_lon) < -180.0 or (lon + delta_lon) > 180.0:
        return None
    min_lat = max(-90.0, lat - delta_lat)
    max_lat = min(90.0, lat + delta_lat)
    min_lon = lon - delta_lon
    max_lon = lon + delta_lon
    return (min_lon, min_lat, max_lon, max_lat)


def _deduplicate_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    deduped: list[dict[str, Any]] = []
    seen_place_ids: set[str] = set()
    by_name: dict[str, list[tuple[float, float]]] = {}
    for item in items:
        pid = item["place_id"]
        if pid in seen_place_ids:
            continue
        name_key = item["display_name"].strip().lower()
        coords_list = by_name.get(name_key)
        if coords_list and any(
            _haversine_km(clat, clon, item["lat"], item["lon"]) < 0.15
            for clat, clon in coords_list
        ):
            continue
        seen_place_ids.add(pid)
        by_name.setdefault(name_key, []).append((item["lat"], item["lon"]))
        deduped.append(item)
    return deduped


_ROAD_HINT_RE = re.compile(
    r"\b(road|rd|street|st|lane|ln|avenue|ave|marg|highway|bypass|expressway|service road|colony|nagar)\b",
    re.IGNORECASE,
)


def _relevance_tier(item: dict[str, Any], query: str) -> int:
    q_low = (query or "").strip().lower()
    osm_key = item.get("_osm_key", "")
    osm_val = item.get("_osm_value", "")
    primary_name = (item.get("display_name") or "").split(",", 1)[0].strip().lower()

    if "airport" in q_low or "aerodrome" in q_low:
        if osm_key == "aeroway" and osm_val in ("aerodrome", "terminal", "helipad"):
            return 0
        if osm_key == "military" and osm_val == "airfield":
            return 0
        if osm_key == "highway" or _ROAD_HINT_RE.search(primary_name):
            return 2
        return 1

    if any(k in q_low for k in ("metro", "railway", "train station", "bus stand", "bus stop", "bus station")):
        if osm_key in ("railway", "public_transport") or osm_val in ("station", "halt", "bus_station", "bus_stop"):
            return 0
        if osm_key == "highway" or _ROAD_HINT_RE.search(primary_name):
            return 2
        return 1

    if osm_key == "highway":
        return 1
    return 0


def _annotate_and_filter_items(
    items: list[dict[str, Any]],
    center_lat: float,
    center_lon: float,
    radius_km: float,
    local_only: bool,
    query: str = "",
) -> list[dict[str, Any]]:
    ranked: list[tuple[int, int, float, dict[str, Any]]] = []
    for item in items:
        raw_dist = _haversine_km(center_lat, center_lon, item["lat"], item["lon"])
        if local_only and raw_dist > radius_km:
            continue
        is_local = raw_dist <= radius_km
        tier = _relevance_tier(item, query)
        public_item = {
            "place_id": item["place_id"],
            "display_name": item["display_name"],
            "lat": item["lat"],
            "lon": item["lon"],
            "distance_km": round(raw_dist, 2),
            "scope": "local" if is_local else "global",
        }
        ranked.append((0 if is_local else 1, tier, raw_dist, public_item))
    ranked.sort(key=lambda x: (x[0], x[1], x[2]))
    return _deduplicate_items([entry[3] for entry in ranked])


async def _fetch_search_upstream(
    q: str,
    lat: Optional[float],
    lon: Optional[float],
    limit: int = _CACHE_RESULT_LIMIT,
    radius_km: float = 50.0,
) -> tuple[bool, list[dict[str, Any]]]:
    nominatim_headers = {
        "User-Agent": get_geocode_user_agent(),
        "Accept-Language": "en",
    }
    photon_headers = {"User-Agent": get_geocode_user_agent()}

    async with managed_http_client(timeout=3.0, httpx_module=httpx) as client:
        if lat is not None and lon is not None:
            bbox = _bounding_box(lat, lon, radius_km)
            phase1_limit = min(max(limit * 3, 15), 40)

            # Phase 1: Local radius_km search (Photon-first)
            phase1_photon_ok = False
            try:
                photon_params: dict[str, Any] = {
                    "q": q,
                    "lat": round(lat, 4),
                    "lon": round(lon, 4),
                    "location_bias_scale": 0.1,
                    "limit": phase1_limit,
                    "lang": "en",
                }
                if bbox is not None:
                    min_lon, min_lat, max_lon, max_lat = bbox
                    photon_params["bbox"] = (
                        f"{min_lon:.4f},{min_lat:.4f},{max_lon:.4f},{max_lat:.4f}"
                    )
                res = await client.get(
                    PHOTON_SEARCH_URL,
                    params=photon_params,
                    headers=photon_headers,
                    timeout=2.5,
                )
                if res.status_code == 200:
                    phase1_photon_ok = True
                    candidates = _normalize_photon_features(res.json())
                    local_results = _annotate_and_filter_items(
                        candidates, lat, lon, radius_km, local_only=True, query=q
                    )
                    if local_results:
                        return True, local_results[:limit]
            except Exception:
                pass

            # Nominatim bounded=1 fallback only if Photon failed in Phase 1
            if not phase1_photon_ok and _try_acquire_nominatim_slot():
                try:
                    nom_params: dict[str, Any] = {
                        "q": q,
                        "format": "jsonv2",
                        "limit": phase1_limit,
                        "addressdetails": 1,
                    }
                    if bbox is not None:
                        min_lon, min_lat, max_lon, max_lat = bbox
                        nom_params["viewbox"] = (
                            f"{min_lon:.4f},{max_lat:.4f},{max_lon:.4f},{min_lat:.4f}"
                        )
                        nom_params["bounded"] = 1
                    res = await client.get(
                        f"{NOMINATIM_BASE_URL}/search",
                        params=nom_params,
                        headers=nominatim_headers,
                        timeout=3.0,
                    )
                    if res.status_code == 200:
                        candidates = _normalize_nominatim_items(res.json())
                        local_results = _annotate_and_filter_items(
                            candidates, lat, lon, radius_km, local_only=True, query=q
                        )
                        if local_results:
                            return True, local_results[:limit]
                    elif res.status_code in (429, 503):
                        _mark_nominatim_cooldown()
                except Exception:
                    pass

            # Phase 2: Global fallback (only when Phase 1 yields 0 results within radius_km)
            phase2_limit = min(max(limit * 2, 10), 25)
            phase2_photon_ok = False
            try:
                global_photon_params: dict[str, Any] = {
                    "q": q,
                    "lat": round(lat, 4),
                    "lon": round(lon, 4),
                    "location_bias_scale": 0.3,
                    "limit": phase2_limit,
                    "lang": "en",
                }
                res = await client.get(
                    PHOTON_SEARCH_URL,
                    params=global_photon_params,
                    headers=photon_headers,
                    timeout=2.5,
                )
                if res.status_code == 200:
                    phase2_photon_ok = True
                    candidates = _normalize_photon_features(res.json())
                    if candidates:
                        annotated = _annotate_and_filter_items(
                            candidates, lat, lon, radius_km, local_only=False, query=q
                        )
                        return True, annotated[:limit]
            except Exception:
                pass

            phase2_nom_ok = False
            if _try_acquire_nominatim_slot():
                try:
                    nom_global_params: dict[str, Any] = {
                        "q": q,
                        "format": "jsonv2",
                        "limit": phase2_limit,
                        "addressdetails": 1,
                    }
                    res = await client.get(
                        f"{NOMINATIM_BASE_URL}/search",
                        params=nom_global_params,
                        headers=nominatim_headers,
                        timeout=3.0,
                    )
                    if res.status_code == 200:
                        phase2_nom_ok = True
                        candidates = _normalize_nominatim_items(res.json())
                        if candidates:
                            annotated = _annotate_and_filter_items(
                                candidates, lat, lon, radius_km, local_only=False, query=q
                            )
                            return True, annotated[:limit]
                    elif res.status_code in (429, 503):
                        _mark_nominatim_cooldown()
                except Exception:
                    pass

            return (phase2_photon_ok or phase2_nom_ok), []

        # Un-centered global query (lat and lon omitted): Photon-first, Nominatim fallback
        photon_ok = False
        try:
            res = await client.get(
                PHOTON_SEARCH_URL,
                params={"q": q, "limit": limit, "lang": "en"},
                headers=photon_headers,
                timeout=2.5,
            )
            if res.status_code == 200:
                photon_ok = True
                items = _deduplicate_items(_normalize_photon_features(res.json()))
                if items:
                    return True, items[:limit]
        except Exception:
            pass

        nom_ok = False
        if _try_acquire_nominatim_slot():
            try:
                res = await client.get(
                    f"{NOMINATIM_BASE_URL}/search",
                    params={
                        "q": q,
                        "format": "jsonv2",
                        "limit": limit,
                        "addressdetails": 1,
                    },
                    headers=nominatim_headers,
                    timeout=3.0,
                )
                if res.status_code == 200:
                    nom_ok = True
                    items = _deduplicate_items(_normalize_nominatim_items(res.json()))
                    if items:
                        return True, items[:limit]
                elif res.status_code in (429, 503):
                    _mark_nominatim_cooldown()
            except Exception:
                pass

        return (photon_ok or nom_ok), []


async def _fetch_reverse_upstream(lat: float, lon: float) -> tuple[bool, dict[str, Any]]:
    nominatim_headers = {
        "User-Agent": get_geocode_user_agent(),
        "Accept-Language": "en",
    }

    async with managed_http_client(timeout=3.0, httpx_module=httpx) as client:
        # 1. Try Photon reverse first (low latency, no 1 req/s lock)
        try:
            res = await client.get(
                PHOTON_REVERSE_URL,
                params={"lat": lat, "lon": lon, "lang": "en"},
                headers={"User-Agent": get_geocode_user_agent()},
                timeout=2.5,
            )
            if res.status_code == 200:
                items = _normalize_photon_features(res.json())
                if items:
                    return True, items[0]
        except Exception:
            pass

        # 2. Fall back to Nominatim reverse when slot is available
        if _try_acquire_nominatim_slot():
            try:
                res = await client.get(
                    f"{NOMINATIM_BASE_URL}/reverse",
                    params={"lat": lat, "lon": lon, "format": "jsonv2"},
                    headers=nominatim_headers,
                    timeout=3.0,
                )
                if res.status_code == 200:
                    row = res.json()
                    if isinstance(row, dict) and row.get("display_name"):
                        try:
                            out_lat = float(row.get("lat", lat))
                            out_lon = float(row.get("lon", lon))
                            if not (math.isfinite(out_lat) and math.isfinite(out_lon)):
                                out_lat, out_lon = lat, lon
                        except (TypeError, ValueError):
                            out_lat, out_lon = lat, lon
                        return True, {
                            "place_id": str(row.get("place_id") or f"nom:{lat:.4f},{lon:.4f}"),
                            "display_name": str(row["display_name"]).strip(),
                            "lat": out_lat,
                            "lon": out_lon,
                        }
                elif res.status_code in (429, 503):
                    _mark_nominatim_cooldown()
            except Exception:
                pass

    # 3. Graceful coordinate fallback (not marked cacheable)
    return False, {
        "place_id": f"coord:{lat:.4f},{lon:.4f}",
        "display_name": f"{lat:.4f}, {lon:.4f}",
        "lat": lat,
        "lon": lon,
    }


@router.get("/search")
async def geocode_search(
    response: Response,
    q: str = Query(..., min_length=1, max_length=250),
    lat: Optional[float] = Query(default=None),
    lon: Optional[float] = Query(default=None),
    limit: int = Query(default=5, ge=1, le=10),
    radius_km: float = Query(default=50.0, gt=0, le=500),
) -> list[dict[str, Any]]:
    clean_q = _sanitize_query(q)
    _validate_coords(lat, lon, required=False)
    if not math.isfinite(radius_km) or radius_km <= 0.0 or radius_km > 500.0:
        raise HTTPException(
            status_code=422,
            detail="'radius_km' must be finite and greater than 0 up to 500",
        )

    lat_bucket = f"{(round(lat * 20.0) / 20.0) + 0.0:.2f}" if lat is not None else ""
    lon_bucket = f"{(round(lon * 20.0) / 20.0) + 0.0:.2f}" if lon is not None else ""
    cache_key = f"s:{clean_q.lower()}:{lat_bucket}:{lon_bucket}:{radius_km:.1f}"

    cache_hit = True

    async def _fetcher() -> tuple[bool, list[dict[str, Any]]]:
        nonlocal cache_hit
        cache_hit = False
        return await _fetch_search_upstream(
            clean_q, lat, lon, _CACHE_RESULT_LIMIT, radius_km
        )

    _ok, items = await search_cache.get_or_set(
        cache_key,
        _fetcher,
        should_cache=lambda result: bool(result[0]),
    )
    sliced = items[:limit]

    if lat is None or lon is None or not sliced:
        scope_header = "none"
    else:
        scope_header = (
            "local" if any(item.get("scope") == "local" for item in sliced) else "global"
        )

    response.headers["X-Geocode-Cache"] = "HIT" if cache_hit else "MISS"
    response.headers["X-Geocode-Scope"] = scope_header
    return sliced


@router.get("/reverse")
async def geocode_reverse(
    response: Response,
    lat: float = Query(...),
    lon: float = Query(...),
) -> dict[str, Any]:
    _validate_coords(lat, lon, required=True)
    r_lat = round(lat, 4) + 0.0
    r_lon = round(lon, 4) + 0.0
    cache_key = f"r:{r_lat:.4f}:{r_lon:.4f}"

    cache_hit = True

    async def _fetcher() -> tuple[bool, dict[str, Any]]:
        nonlocal cache_hit
        cache_hit = False
        return await _fetch_reverse_upstream(r_lat, r_lon)

    _ok, item = await reverse_cache.get_or_set(
        cache_key,
        _fetcher,
        should_cache=lambda result: bool(result[0]),
    )
    response.headers["X-Geocode-Cache"] = "HIT" if cache_hit else "MISS"
    return item
