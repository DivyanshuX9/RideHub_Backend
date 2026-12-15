"""Chennai MTC static GTFS query engine (open data via ungalsoththu/ChennaiGTFS)."""

from __future__ import annotations

import bisect
import copy
import gzip
import json
import math
import threading
import time
from collections import OrderedDict, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from app.transit_data import CITY_TRANSIT_PROFILES, _slab_fare

_IST = timezone(timedelta(hours=5, minutes=30))
_CHENNAI_COVERAGE_BBOX = (12.55, 79.75, 13.50, 80.50)
_GRID_CELL_DEG = 0.01  # ~1.1 km
_INDEX_PATH = Path(__file__).resolve().parent / "data" / "chennai_mtc_index.json.gz"

_load_lock = threading.Lock()
_INDEX: Optional["_GTFSIndex"] = None

_CACHE_TTL_SEC = 120.0
_CACHE_MAX_ENTRIES = 1024
_bus_cache_lock = threading.Lock()
_BUS_ROUTE_CACHE: OrderedDict[tuple, tuple[float, list[dict]]] = OrderedDict()


def clear_gtfs_cache() -> None:
    with _bus_cache_lock:
        _BUS_ROUTE_CACHE.clear()


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2) ** 2
    )
    return r * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _in_chennai_coverage(lat: float, lon: float) -> bool:
    min_lat, min_lon, max_lat, max_lon = _CHENNAI_COVERAGE_BBOX
    return min_lat <= lat <= max_lat and min_lon <= lon <= max_lon


def _format_hhmm(minutes_from_midnight: int) -> str:
    mins = minutes_from_midnight % (24 * 60)
    hour = mins // 60
    minute = mins % 60
    suffix = "AM" if hour < 12 else "PM"
    hour12 = hour % 12 or 12
    return f"{hour12}:{minute:02d} {suffix}"


def _compute_headway(sorted_times: tuple[int, ...]) -> int:
    if len(sorted_times) < 2:
        return 20
    diffs = [b - a for a, b in zip(sorted_times, sorted_times[1:]) if 1 <= (b - a) <= 120]
    headway_min = int(round(sum(diffs) / len(diffs))) if diffs else 20
    return max(5, min(60, headway_min))


class _GTFSIndex:
    """Immutable in-memory spatial and schedule index for Chennai MTC buses."""

    def __init__(self, payload: dict):
        # stops: stop_id -> (name, lat, lon)
        self.stops: dict[str, tuple[str, float, float]] = {
            sid: (str(val[0]), float(val[1]), float(val[2]))
            for sid, val in payload.get("stops", {}).items()
        }
        self.calendar: dict[str, list[int]] = payload.get("calendar", {})
        self.patterns: list[dict] = payload.get("patterns", [])

        # Spatial grid cell -> list of stop_ids
        grid: dict[tuple[int, int], list[str]] = defaultdict(list)
        for sid, (_, lat, lon) in self.stops.items():
            cell = (int(math.floor(lat / _GRID_CELL_DEG)), int(math.floor(lon / _GRID_CELL_DEG)))
            grid[cell].append(sid)
        self.grid = dict(grid)

        # stop_id -> tuple of (pattern_idx, stop_pos)
        stop_patterns: dict[str, list[tuple[int, int]]] = defaultdict(list)
        # pattern_idx -> {stop_id: first_pos}
        pattern_pos: list[dict[str, int]] = []
        # pattern_idx -> tuple[7] of (sorted_start_mins_tuple, headway_min)
        pattern_schedules: list[tuple[tuple[tuple[int, ...], int], ...]] = []

        for idx, pat in enumerate(self.patterns):
            pos_map: dict[str, int] = {}
            for pos, sid in enumerate(pat["s"]):
                if sid not in pos_map:
                    pos_map[sid] = pos
                    stop_patterns[sid].append((idx, pos))
            pattern_pos.append(pos_map)

            t_map = pat.get("t", {})
            memo_by_svcs: dict[tuple[str, ...], tuple[tuple[int, ...], int]] = {}
            all_starts: Optional[tuple[tuple[int, ...], int]] = None
            weekday_entries: list[tuple[tuple[int, ...], int]] = []

            for wday in range(7):
                active_svcs = tuple(
                    svc_id
                    for svc_id in t_map
                    if not (
                        (days := self.calendar.get(svc_id))
                        and len(days) == 7
                        and days[wday] == 0
                    )
                )
                if active_svcs:
                    cached = memo_by_svcs.get(active_svcs)
                    if cached is None:
                        merged = sorted({m for svc in active_svcs for m in t_map[svc]})
                        tup = tuple(merged)
                        cached = (tup, _compute_headway(tup))
                        memo_by_svcs[active_svcs] = cached
                    weekday_entries.append(cached)
                else:
                    if all_starts is None:
                        merged = sorted({m for starts in t_map.values() for m in starts})
                        tup = tuple(merged)
                        all_starts = (tup, _compute_headway(tup))
                    weekday_entries.append(all_starts)
            pattern_schedules.append(tuple(weekday_entries))

        self.stop_patterns = {k: tuple(v) for k, v in stop_patterns.items()}
        self.pattern_pos = tuple(pattern_pos)
        self.pattern_schedules = tuple(pattern_schedules)

    def nearby_stops(self, lat: float, lon: float, radius_km: float = 1.5, limit: int = 16) -> list[tuple[str, float]]:
        cell_lat = int(math.floor(lat / _GRID_CELL_DEG))
        cell_lon = int(math.floor(lon / _GRID_CELL_DEG))
        cell_span = max(1, int(math.ceil(radius_km / 1.0)) + 1)

        hits: list[tuple[str, float]] = []
        for dlat in range(-cell_span, cell_span + 1):
            for dlon in range(-cell_span, cell_span + 1):
                for sid in self.grid.get((cell_lat + dlat, cell_lon + dlon), ()):
                    _, slat, slon = self.stops[sid]
                    dist = _haversine_km(lat, lon, slat, slon)
                    if dist <= radius_km:
                        hits.append((sid, dist))
        hits.sort(key=lambda item: item[1])
        return hits[:limit]


def _get_index() -> Optional[_GTFSIndex]:
    global _INDEX
    if _INDEX is not None:
        return _INDEX
    with _load_lock:
        if _INDEX is not None:
            return _INDEX
        if not _INDEX_PATH.exists():
            return None
        with gzip.open(_INDEX_PATH, "rb") as gz:
            payload = json.loads(gz.read().decode("utf-8"))
        _INDEX = _GTFSIndex(payload)
        return _INDEX


def _active_departures_for_stop(
    index: _GTFSIndex,
    pattern: dict,
    stop_offset_min: int,
    now_ist: datetime,
    pat_idx: Optional[int] = None,
) -> tuple[Optional[str], Optional[int], int]:
    """Return (next_departure_str, wait_min, headway_min) in IST using O(log N) bisect."""
    weekday_idx = now_ist.weekday()  # Mon=0 .. Sun=6
    now_min = now_ist.hour * 60 + now_ist.minute

    if pat_idx is not None and pat_idx < len(index.pattern_schedules):
        sorted_starts, headway_min = index.pattern_schedules[pat_idx][weekday_idx]
    else:
        t_map = pattern.get("t", {})
        starts = [
            m
            for svc_id, trip_starts in t_map.items()
            if not (
                (days := index.calendar.get(svc_id))
                and len(days) == 7
                and days[weekday_idx] == 0
            )
            for m in trip_starts
        ]
        if not starts:
            starts = [m for trip_starts in t_map.values() for m in trip_starts]
        sorted_starts = tuple(sorted(set(starts)))
        headway_min = _compute_headway(sorted_starts)

    if not sorted_starts:
        return None, None, 15

    target_start = now_min - stop_offset_min
    pos = bisect.bisect_left(sorted_starts, target_start)
    if pos < len(sorted_starts):
        dep_min = sorted_starts[pos] + stop_offset_min
        wait_min = dep_min - now_min
    else:
        # Next service tomorrow morning
        dep_min = sorted_starts[0] + stop_offset_min
        wait_min = (24 * 60 - now_min) + dep_min

    return _format_hhmm(dep_min), wait_min, headway_min


def _build_stop_sequence(
    index: _GTFSIndex,
    pattern: dict,
    start_pos: int,
    end_pos: int,
) -> tuple[list[dict], float]:
    sids = pattern["s"]
    offs = pattern["o"]
    base_off = offs[start_pos]
    stops_out: list[dict] = []
    route_dist_km = 0.0
    prev_coords: Optional[tuple[float, float]] = None

    for i in range(start_pos, end_pos + 1):
        sid = sids[i]
        name, slat, slon = index.stops[sid]
        if prev_coords is not None:
            route_dist_km += _haversine_km(prev_coords[0], prev_coords[1], slat, slon)
        prev_coords = (slat, slon)
        stops_out.append(
            {
                "stop_id": sid,
                "name": name,
                "lat": slat,
                "lon": slon,
                "offset_min": max(0, int(offs[i] - base_off)),
            }
        )
    return stops_out, max(0.5, round(route_dist_km, 2))


def _walk_min(walk_km: float) -> int:
    if walk_km < 0.05:
        return 0
    return max(1, round(walk_km * 12.0))


def find_next_upcoming_bus_at_stop(
    from_lat: Optional[float],
    from_lon: Optional[float],
    now_ist: Optional[datetime] = None,
    radius_km: float = 1.5,
) -> Optional[dict]:
    """Find the soonest upcoming MTC bus departing from a stop within radius_km."""
    if from_lat is None or from_lon is None or not _in_chennai_coverage(from_lat, from_lon):
        return None
    index = _get_index()
    if index is None:
        return None

    ref_now = now_ist or datetime.now(_IST)
    nearby = index.nearby_stops(from_lat, from_lon, radius_km=radius_km, limit=10)
    if not nearby:
        return None

    best_score: Optional[float] = None
    best_summary: Optional[dict] = None

    for sid, walk_km in nearby:
        walk_m = _walk_min(walk_km)
        stop_name = index.stops[sid][0]
        for pat_idx, start_pos in index.stop_patterns.get(sid, ()):
            pat = index.patterns[pat_idx]
            sids = pat["s"]
            if start_pos >= len(sids) - 1:
                continue  # Terminal alighting stop only
            next_dep, wait_min, headway_min = _active_departures_for_stop(
                index, pat, int(pat["o"][start_pos]), ref_now, pat_idx=pat_idx
            )
            if next_dep is None:
                continue
            eff_wait = wait_min if wait_min is not None else headway_min
            score = walk_m + eff_wait
            if best_score is not None and score >= best_score:
                continue
            terminus_name = index.stops[sids[-1]][0]
            best_score = score
            best_summary = {
                "route_number": pat["n"],
                "route_name": pat["l"] or f"{stop_name} - {terminus_name}",
                "from_stop": stop_name,
                "to_stop": terminus_name,
                "walk_from_km": round(walk_km, 2),
                "walk_from_min": walk_m,
                "next_departure": next_dep,
                "wait_min": eff_wait,
                "headway_min": headway_min,
                "ride_min": None,
                "fare": None,
                "stop_count": max(0, len(sids) - start_pos),
            }

    return best_summary


def find_chennai_bus_routes(
    from_lat: Optional[float],
    from_lon: Optional[float],
    to_lat: Optional[float],
    to_lon: Optional[float],
    now_ist: Optional[datetime] = None,
    max_results: int = 5,
) -> list[dict]:
    """Find matching Chennai MTC bus routes with next departures and stop-by-stop paths."""
    if from_lat is None or from_lon is None or to_lat is None or to_lon is None:
        return []
    if not (_in_chennai_coverage(from_lat, from_lon) and _in_chennai_coverage(to_lat, to_lon)):
        return []
    if _haversine_km(from_lat, from_lon, to_lat, to_lon) < 0.15:
        return []

    index = _get_index()
    if index is None:
        return []

    ref_now = now_ist or datetime.now(_IST)
    bucket_5m = (ref_now.hour * 60 + ref_now.minute) // 5
    cache_key = (
        round(from_lat, 3),
        round(from_lon, 3),
        round(to_lat, 3),
        round(to_lon, 3),
        ref_now.weekday(),
        bucket_5m,
        max_results,
    )
    now_mono = time.monotonic()
    with _bus_cache_lock:
        hit = _BUS_ROUTE_CACHE.get(cache_key)
        if hit is not None:
            exp, stored = hit
            if now_mono < exp:
                _BUS_ROUTE_CACHE.move_to_end(cache_key)
                return copy.deepcopy(stored)
            del _BUS_ROUTE_CACHE[cache_key]

    board_stops = index.nearby_stops(from_lat, from_lon, radius_km=1.4, limit=14)
    if not board_stops:
        board_stops = index.nearby_stops(from_lat, from_lon, radius_km=2.8, limit=14)

    alight_stops = index.nearby_stops(to_lat, to_lon, radius_km=1.4, limit=14)
    if not alight_stops:
        alight_stops = index.nearby_stops(to_lat, to_lon, radius_km=2.8, limit=14)

    if not board_stops or not alight_stops:
        return []

    bus_slabs = CITY_TRANSIT_PROFILES["chennai"]["bus"]["slabs"]

    # Track best match per route_short_name so variants don't crowd the list
    best_by_route: dict[str, tuple[float, dict]] = {}

    for b_sid, walk_from_km in board_stops:
        for pat_idx, start_pos in index.stop_patterns.get(b_sid, ()):
            pos_map = index.pattern_pos[pat_idx]
            pat = index.patterns[pat_idx]

            best_end_pos: Optional[int] = None
            best_alight_walk = 999.0
            for a_sid, walk_to_km in alight_stops:
                end_pos = pos_map.get(a_sid)
                if end_pos is not None and end_pos > start_pos:
                    if walk_to_km < best_alight_walk:
                        best_alight_walk = walk_to_km
                        best_end_pos = end_pos

            if best_end_pos is None:
                continue

            ride_min = max(2, int(pat["o"][best_end_pos] - pat["o"][start_pos]))
            if ride_min <= 0:
                ride_min = max(2, (best_end_pos - start_pos) * 2)

            walk_min = (walk_from_km + best_alight_walk) * 12.0  # ~5 km/h walk
            next_dep, wait_min, headway_min = _active_departures_for_stop(
                index, pat, int(pat["o"][start_pos]), ref_now, pat_idx=pat_idx
            )
            effective_wait = wait_min if wait_min is not None else headway_min
            score = ride_min + walk_min + effective_wait

            short_name = pat["n"]
            existing = best_by_route.get(short_name)
            if existing is not None and existing[0] <= score:
                continue

            stops_along, bus_dist_km = _build_stop_sequence(index, pat, start_pos, best_end_pos)
            fare = _slab_fare(bus_dist_km, bus_slabs)
            board_name = index.stops[b_sid][0]
            alight_name = index.stops[pat["s"][best_end_pos]][0]

            candidate = {
                "route_number": short_name,
                "route_name": pat["l"] or f"{board_name} - {alight_name}",
                "from_stop": board_name,
                "to_stop": alight_name,
                "walk_from_km": round(walk_from_km, 2),
                "walk_to_km": round(best_alight_walk, 2),
                "next_departure": next_dep or "Scheduled",
                "wait_min": wait_min if wait_min is not None else headway_min,
                "headway_min": headway_min,
                "ride_min": ride_min,
                "fare": round(fare, 2),
                "stop_count": len(stops_along),
                "is_transfer": False,
                "transfer_stop_name": None,
                "stops": stops_along,
            }
            best_by_route[short_name] = (score, candidate)

    if best_by_route:
        ranked = sorted(best_by_route.values(), key=lambda x: x[0])
        result = [item[1] for item in ranked[:max_results]]
    else:
        # 1-transfer fallback when no single direct MTC bus links the stops
        result = _find_one_transfer_route(index, board_stops[:6], alight_stops[:6], bus_slabs, ref_now)

    with _bus_cache_lock:
        _BUS_ROUTE_CACHE[cache_key] = (time.monotonic() + _CACHE_TTL_SEC, copy.deepcopy(result))
        _BUS_ROUTE_CACHE.move_to_end(cache_key)
        while len(_BUS_ROUTE_CACHE) > _CACHE_MAX_ENTRIES:
            _BUS_ROUTE_CACHE.popitem(last=False)

    return result


def _find_one_transfer_route(
    index: _GTFSIndex,
    board_stops: list[tuple[str, float]],
    alight_stops: list[tuple[str, float]],
    bus_slabs: list[tuple[float, float]],
    ref_now: datetime,
) -> list[dict]:
    # Map reachable downstream stops from boarding stops: transfer_sid -> (pat1_idx, start_pos, mid_pos, walk1)
    first_leg: dict[str, tuple[int, int, int, float, str]] = {}
    for b_sid, walk1 in board_stops:
        for pat_idx, start_pos in index.stop_patterns.get(b_sid, ())[:25]:
            sids = index.patterns[pat_idx]["s"]
            for mid_pos in range(start_pos + 1, min(len(sids), start_pos + 35)):
                t_sid = sids[mid_pos]
                if t_sid not in first_leg or walk1 < first_leg[t_sid][3]:
                    first_leg[t_sid] = (pat_idx, start_pos, mid_pos, walk1, b_sid)

    best_transfer: Optional[tuple[float, dict]] = None
    for a_sid, walk2 in alight_stops:
        for pat2_idx, end_pos in index.stop_patterns.get(a_sid, ())[:25]:
            sids2 = index.patterns[pat2_idx]["s"]
            for mid2_pos in range(max(0, end_pos - 35), end_pos):
                t_sid = sids2[mid2_pos]
                leg1 = first_leg.get(t_sid)
                if not leg1:
                    continue
                pat1_idx, start_pos, mid1_pos, walk1, b_sid = leg1
                if pat1_idx == pat2_idx:
                    continue
                pat1 = index.patterns[pat1_idx]
                pat2 = index.patterns[pat2_idx]
                if pat1["n"] == pat2["n"]:
                    continue

                ride1 = max(2, int(pat1["o"][mid1_pos] - pat1["o"][start_pos]))
                ride2 = max(2, int(pat2["o"][end_pos] - pat2["o"][mid2_pos]))
                next_dep, wait_min, headway_min = _active_departures_for_stop(
                    index, pat1, int(pat1["o"][start_pos]), ref_now, pat_idx=pat1_idx
                )
                effective_wait = wait_min if wait_min is not None else headway_min
                total_score = ride1 + ride2 + 8 + (walk1 + walk2) * 12.0 + effective_wait
                if best_transfer is not None and best_transfer[0] <= total_score:
                    continue

                stops1, dist1 = _build_stop_sequence(index, pat1, start_pos, mid1_pos)
                stops2, dist2 = _build_stop_sequence(index, pat2, mid2_pos, end_pos)
                # Adjust offsets for leg 2 sequentially after transfer wait (~5 min)
                leg2_base = ride1 + 5
                for st in stops2:
                    st["offset_min"] += leg2_base
                combined_stops = stops1 + stops2[1:]

                fare = _slab_fare(dist1, bus_slabs) + _slab_fare(dist2, bus_slabs)
                transfer_name = index.stops[t_sid][0]
                board_name = index.stops[b_sid][0]
                alight_name = index.stops[a_sid][0]

                best_transfer = (
                    total_score,
                    {
                        "route_number": f"{pat1['n']} → {pat2['n']}",
                        "route_name": f"{board_name} → {transfer_name} → {alight_name}",
                        "from_stop": board_name,
                        "to_stop": alight_name,
                        "walk_from_km": round(walk1, 2),
                        "walk_to_km": round(walk2, 2),
                        "next_departure": next_dep or "Scheduled",
                        "wait_min": wait_min if wait_min is not None else headway_min,
                        "headway_min": headway_min,
                        "ride_min": ride1 + 5 + ride2,
                        "fare": round(fare, 2),
                        "stop_count": len(combined_stops),
                        "is_transfer": True,
                        "transfer_stop_name": transfer_name,
                        "stops": combined_stops,
                    },
                )

    return [best_transfer[1]] if best_transfer else []
