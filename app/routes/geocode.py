import math
import os
import re
import threading
import time
from typing import Any, Optional
import httpx
from fastapi import APIRouter, HTTPException, Query

from app.cache import AsyncSingleflightTTLCache
from app.http_client import managed_http_client

router = APIRouter(prefix="/geocode", tags=["geocode"])

NOMINATIM_BASE_URL = "https://nominatim.openstreetmap.org"
PHOTON_SEARCH_URL = "https://photon.komoot.io/api/"
PHOTON_REVERSE_URL = "https://photon.komoot.io/reverse"

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_WHITESPACE_RE = re.compile(r"\s+")

search_cache = AsyncSingleflightTTLCache(max_entries=2000, default_ttl=3600.0)
reverse_cache = AsyncSingleflightTTLCache(max_entries=2000, default_ttl=86400.0)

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
    cleaned = _CONTROL_CHAR_RE.sub("", raw_q or "")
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
        })
    return out


async def _fetch_search_upstream(
    q: str, lat: Optional[float], lon: Optional[float], limit: int
) -> tuple[bool, list[dict[str, Any]]]:
    headers = {
        "User-Agent": get_geocode_user_agent(),
        "Accept-Language": "en",
    }

    async with managed_http_client(timeout=4.0, httpx_module=httpx) as client:
        # 1. Try Nominatim when non-blocking slot is available
        if _try_acquire_nominatim_slot():
            try:
                params: dict[str, Any] = {
                    "q": q,
                    "format": "jsonv2",
                    "limit": limit,
                    "addressdetails": 1,
                }
                res = await client.get(
                    f"{NOMINATIM_BASE_URL}/search",
                    params=params,
                    headers=headers,
                    timeout=4.0,
                )
                if res.status_code == 200:
                    return True, _normalize_nominatim_items(res.json())[:limit]
                if res.status_code in (429, 503):
                    _mark_nominatim_cooldown()
            except Exception:
                pass

        # 2. Fall back to Photon (Komoot) immediately
        try:
            photon_params: dict[str, Any] = {
                "q": q,
                "limit": limit,
                "lang": "en",
            }
            if lat is not None and lon is not None:
                photon_params["lat"] = round(lat, 4)
                photon_params["lon"] = round(lon, 4)
            res = await client.get(
                PHOTON_SEARCH_URL,
                params=photon_params,
                headers={"User-Agent": get_geocode_user_agent()},
                timeout=4.0,
            )
            if res.status_code == 200:
                return True, _normalize_photon_features(res.json())[:limit]
        except Exception:
            pass

    return False, []


async def _fetch_reverse_upstream(lat: float, lon: float) -> tuple[bool, dict[str, Any]]:
    headers = {
        "User-Agent": get_geocode_user_agent(),
        "Accept-Language": "en",
    }

    async with managed_http_client(timeout=4.0, httpx_module=httpx) as client:
        # 1. Try Nominatim reverse when slot is available
        if _try_acquire_nominatim_slot():
            try:
                res = await client.get(
                    f"{NOMINATIM_BASE_URL}/reverse",
                    params={"lat": lat, "lon": lon, "format": "jsonv2"},
                    headers=headers,
                    timeout=4.0,
                )
                if res.status_code == 200:
                    row = res.json()
                    if isinstance(row, dict) and row.get("display_name"):
                        return True, {
                            "place_id": str(row.get("place_id") or f"nom:{lat:.4f},{lon:.4f}"),
                            "display_name": str(row["display_name"]).strip(),
                            "lat": float(row.get("lat", lat)),
                            "lon": float(row.get("lon", lon)),
                        }
                elif res.status_code in (429, 503):
                    _mark_nominatim_cooldown()
            except Exception:
                pass

        # 2. Fall back to Photon reverse
        try:
            res = await client.get(
                PHOTON_REVERSE_URL,
                params={"lat": lat, "lon": lon, "lang": "en"},
                headers={"User-Agent": get_geocode_user_agent()},
                timeout=4.0,
            )
            if res.status_code == 200:
                items = _normalize_photon_features(res.json())
                if items:
                    return True, items[0]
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
    q: str = Query(..., min_length=1, max_length=250),
    lat: Optional[float] = Query(default=None),
    lon: Optional[float] = Query(default=None),
    limit: int = Query(default=5, ge=1, le=10),
) -> list[dict[str, Any]]:
    clean_q = _sanitize_query(q)
    _validate_coords(lat, lon, required=False)

    lat_bucket = f"{round(lat, 2):.2f}" if lat is not None else ""
    lon_bucket = f"{round(lon, 2):.2f}" if lon is not None else ""
    cache_key = f"s:{clean_q.lower()}:{lat_bucket}:{lon_bucket}:{limit}"

    ok, items = await search_cache.get_or_set(
        cache_key,
        lambda: _fetch_search_upstream(clean_q, lat, lon, limit),
        should_cache=lambda result: bool(result[0]),
    )
    return items


@router.get("/reverse")
async def geocode_reverse(
    lat: float = Query(...),
    lon: float = Query(...),
) -> dict[str, Any]:
    _validate_coords(lat, lon, required=True)
    r_lat = round(lat, 4)
    r_lon = round(lon, 4)
    cache_key = f"r:{r_lat:.4f}:{r_lon:.4f}"

    ok, item = await reverse_cache.get_or_set(
        cache_key,
        lambda: _fetch_reverse_upstream(r_lat, r_lon),
        should_cache=lambda result: bool(result[0]),
    )
    return item
