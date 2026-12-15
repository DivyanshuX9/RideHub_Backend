"""Chennai Metro (CMRL) GTFS query engine and multimodal Bus/Metro ETA comparison."""

from __future__ import annotations

import bisect
import gzip
import json
import math
import threading
import time
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from app.chennai_gtfs import (
    _CHENNAI_COVERAGE_BBOX,
    _IST,
    _format_hhmm,
    _haversine_km,
    _in_chennai_coverage,
    find_chennai_bus_routes,
    find_next_upcoming_bus_at_stop,
)
from app.models.schemas import (
    MetroCorridorNode,
    MetroStationSummary,
    ModeEtaComparison,
    TransitSummary,
    UpcomingBusSummary,
)
from app.transit_data import _slab_fare, estimate_transit_option

_INDEX_PATH = Path(__file__).resolve().parent / "data" / "chennai_cmrl_index.json.gz"
_load_lock = threading.Lock()
_INDEX: Optional["_CMRLIndex"] = None

_CACHE_TTL_SEC = 120.0
_CACHE_MAX_ENTRIES = 1024
_summary_cache_lock = threading.Lock()
_SUMMARY_CACHE: OrderedDict[tuple, tuple[float, TransitSummary]] = OrderedDict()

_INTERCHANGE_TRANSFER_MIN = 5
_BUS_METRO_TRANSFER_MIN = 5
_METRO_MAX_WALK_KM = 2.5

# Priority interchange/feeder hubs on CMRL corridors
_HUB_STATION_IDS = ("104", "114", "113", "210", "211", "111", "112", "202")

# Embedded fallback station metadata (26 Blue + 17 Green = 41 physical stations)
_FALLBACK_STATIONS: list[tuple[str, str, list[str], float, float]] = [
    ("141", "Wimco Nagar Depot", ["Blue"], 13.18428, 80.30911),
    ("142", "Wimco Nagar", ["Blue"], 13.17899, 80.30716),
    ("143", "Thiruvottriyur", ["Blue"], 13.17227, 80.30536),
    ("144", "Thiruvottriyur Theradi", ["Blue"], 13.15983, 80.30234),
    ("145", "Kaladipet", ["Blue"], 13.15105, 80.29941),
    ("146", "Toll Gate", ["Blue"], 13.14352, 80.29632),
    ("147", "New Washermanpet", ["Blue"], 13.13477, 80.29296),
    ("148", "Tondiarpet", ["Blue"], 13.12381, 80.28820),
    ("149", "Sir Theagaraya College", ["Blue"], 13.11660, 80.28513),
    ("101", "Washermanpet", ["Blue"], 13.10722, 80.28079),
    ("102", "Mannadi", ["Blue"], 13.09542, 80.28609),
    ("103", "High Court", ["Blue"], 13.08707, 80.28503),
    ("104", "Central Metro", ["Blue", "Green"], 13.08143, 80.27291),
    ("105", "Government Estate", ["Blue"], 13.06956, 80.27284),
    ("106", "LIC", ["Blue"], 13.06455, 80.26610),
    ("107", "Thousand Lights", ["Blue"], 13.05836, 80.25852),
    ("108", "AG-DMS", ["Blue"], 13.04468, 80.24803),
    ("109", "Teynampet", ["Blue"], 13.03712, 80.24646),
    ("110", "Nandanam", ["Blue"], 13.03165, 80.24104),
    ("111", "Saidapet", ["Blue"], 13.02360, 80.22836),
    ("112", "Little Mount", ["Blue"], 13.01448, 80.22398),
    ("113", "Guindy", ["Blue"], 13.00917, 80.21303),
    ("114", "Alandur", ["Blue", "Green"], 13.00420, 80.20157),
    ("115", "OTA-Nanganallur Road", ["Blue"], 12.99997, 80.19416),
    ("116", "Meenambakkam", ["Blue"], 12.98775, 80.17659),
    ("117", "Chennai Airport", ["Blue"], 12.98098, 80.16425),
    ("202", "Egmore", ["Green"], 13.07897, 80.26095),
    ("203", "Nehru Park", ["Green"], 13.07861, 80.25009),
    ("204", "Kilpauk Medical College", ["Green"], 13.07746, 80.24263),
    ("205", "Pachaiyappa's College", ["Green"], 13.07539, 80.23338),
    ("206", "Shenoy Nagar", ["Green"], 13.07837, 80.22512),
    ("207", "Anna Nagar East", ["Green"], 13.08455, 80.21957),
    ("208", "Anna Nagar Tower", ["Green"], 13.08495, 80.20890),
    ("209", "Thirumangalam", ["Green"], 13.08521, 80.20154),
    ("210", "Koyambedu", ["Green"], 13.07336, 80.19487),
    ("211", "CMBT", ["Green"], 13.06848, 80.20395),
    ("212", "Arumbakkam", ["Green"], 13.06201, 80.21170),
    ("213", "Vadapalani", ["Green"], 13.05070, 80.21207),
    ("214", "Ashok Nagar", ["Green"], 13.03549, 80.21106),
    ("215", "Ekkattuthangal", ["Green"], 13.01652, 80.20528),
    ("217", "St. Thomas Mount", ["Green"], 12.99475, 80.19755),
]
_BLUE_ORDER = [
    "141", "142", "143", "144", "145", "146", "147", "148", "149", "101",
    "102", "103", "104", "105", "106", "107", "108", "109", "110", "111",
    "112", "113", "114", "115", "116", "117",
]
_GREEN_ORDER = [
    "104", "202", "203", "204", "205", "206", "207", "208", "209", "210",
    "211", "212", "213", "214", "215", "114", "217",
]


def clear_metro_cache() -> None:
    with _summary_cache_lock:
        _SUMMARY_CACHE.clear()


def _walk_min(walk_km: float) -> int:
    if walk_km < 0.05:
        return 0
    return max(1, round(walk_km * 12.0))


def _compute_headway(sorted_times: tuple[int, ...]) -> int:
    if len(sorted_times) < 2:
        return 8
    diffs = [b - a for a, b in zip(sorted_times, sorted_times[1:]) if 1 <= (b - a) <= 60]
    if not diffs:
        return 8
    diffs_sorted = sorted(diffs)
    median = diffs_sorted[len(diffs_sorted) // 2]
    return max(5, min(20, int(median)))


def _fallback_payload() -> dict:
    stops = {
        sid: [name, round(lat, 5), round(lon, 5), list(lines), len(lines) > 1]
        for sid, name, lines, lat, lon in _FALLBACK_STATIONS
    }
    departures: list[int] = []
    t = 5 * 60 + 30
    while t <= 23 * 60:
        departures.append(t)
        is_peak = (7 * 60 <= t <= 11 * 60) or (17 * 60 <= t <= 21 * 60)
        t += 7 if is_peak else 10

    patterns = [
        {
            "r": "CMRL_BLUE_SB",
            "n": "Blue Line",
            "l": "Wimco Nagar Depot - Chennai Airport",
            "line": "Blue",
            "d": 0,
            "s": list(_BLUE_ORDER),
            "o": [i * 2 for i in range(len(_BLUE_ORDER))],
            "t": {"WD": departures},
        },
        {
            "r": "CMRL_BLUE_NB",
            "n": "Blue Line",
            "l": "Chennai Airport - Wimco Nagar Depot",
            "line": "Blue",
            "d": 1,
            "s": list(reversed(_BLUE_ORDER)),
            "o": [i * 2 for i in range(len(_BLUE_ORDER))],
            "t": {"WD": departures},
        },
        {
            "r": "CMRL_GREEN_SB",
            "n": "Green Line",
            "l": "Central Metro - St. Thomas Mount",
            "line": "Green",
            "d": 0,
            "s": list(_GREEN_ORDER),
            "o": [i * 2 for i in range(len(_GREEN_ORDER))],
            "t": {"WD": departures},
        },
        {
            "r": "CMRL_GREEN_NB",
            "n": "Green Line",
            "l": "St. Thomas Mount - Central Metro",
            "line": "Green",
            "d": 1,
            "s": list(reversed(_GREEN_ORDER)),
            "o": [i * 2 for i in range(len(_GREEN_ORDER))],
            "t": {"WD": departures},
        },
    ]
    return {
        "source": "fallback",
        "stops": stops,
        "corridors": {"Blue": list(_BLUE_ORDER), "Green": list(_GREEN_ORDER)},
        "calendar": {"WD": [1, 1, 1, 1, 1, 1, 1]},
        "fare_slabs": [[2.0, 10.0], [5.0, 20.0], [12.0, 30.0], [21.0, 40.0], [9999.0, 50.0]],
        "patterns": patterns,
    }


def _ensure_complete_blue_corridor(patterns: list[dict]) -> list[dict]:
    """Ensure Wimco Nagar Depot (141) and Thiruvottriyur Theradi (144) are routable."""
    covered = {sid for pat in patterns for sid in pat.get("s", ())}
    if "141" in covered and "144" in covered:
        return patterns

    extended = list(patterns)
    # Find longest Blue Line southbound (142->117) and northbound (117->142) patterns
    sb_base = max(
        (p for p in patterns if p.get("s", [])[:2] == ["142", "143"] and "117" in p.get("s", [])),
        key=lambda p: len(p["s"]),
        default=None,
    )
    nb_base = max(
        (p for p in patterns if p.get("s", [])[-2:] == ["143", "142"] and "117" in p.get("s", [])),
        key=lambda p: len(p["s"]),
        default=None,
    )

    if sb_base is not None:
        sids = list(sb_base["s"])
        offs = list(sb_base["o"])
        # Insert 144 between 143 and 145, prepend 141 before 142
        if "144" not in sids and "143" in sids:
            idx_143 = sids.index("143")
            mid_off = offs[idx_143] + 2
            sids.insert(idx_143 + 1, "144")
            offs.insert(idx_143 + 1, mid_off)
            for k in range(idx_143 + 2, len(offs)):
                offs[k] = max(offs[k], offs[k - 1] + 2)
        if "141" not in sids:
            sids.insert(0, "141")
            offs = [0] + [o + 2 for o in offs]
        extended.append(
            {
                **sb_base,
                "r": f"{sb_base['r']}_FULL",
                "line": "Blue",
                "s": sids,
                "o": offs,
            }
        )

    if nb_base is not None:
        sids = list(nb_base["s"])
        offs = list(nb_base["o"])
        if "144" not in sids and "145" in sids:
            idx_145 = sids.index("145")
            mid_off = offs[idx_145] + 2
            sids.insert(idx_145 + 1, "144")
            offs.insert(idx_145 + 1, mid_off)
            for k in range(idx_145 + 2, len(offs)):
                offs[k] = max(offs[k], offs[k - 1] + 2)
        if "141" not in sids:
            sids.append("141")
            offs.append(offs[-1] + 2)
        extended.append(
            {
                **nb_base,
                "r": f"{nb_base['r']}_FULL",
                "line": "Blue",
                "s": sids,
                "o": offs,
            }
        )

    return extended


class _CMRLIndex:
    """In-memory Chennai Metro station and timetable index."""

    def __init__(self, payload: dict):
        self.stops: dict[str, tuple[str, float, float, tuple[str, ...], bool]] = {}
        for sid, val in payload.get("stops", {}).items():
            name = str(val[0])
            lat = float(val[1])
            lon = float(val[2])
            lines = tuple(val[3]) if len(val) > 3 and val[3] else ("Blue",)
            is_inter = bool(val[4]) if len(val) > 4 else (len(lines) > 1)
            self.stops[sid] = (name, lat, lon, lines, is_inter)

        self.corridors: dict[str, list[str]] = payload.get(
            "corridors", {"Blue": list(_BLUE_ORDER), "Green": list(_GREEN_ORDER)}
        )
        self.calendar: dict[str, list[int]] = payload.get("calendar", {})
        raw_slabs = payload.get("fare_slabs") or [[2.0, 10.0], [5.0, 20.0], [12.0, 30.0], [21.0, 40.0], [9999.0, 50.0]]
        self.fare_slabs: list[tuple[float, float]] = [(float(a), float(b)) for a, b in raw_slabs]
        self.patterns: list[dict] = _ensure_complete_blue_corridor(payload.get("patterns", []))

        stop_patterns: dict[str, list[tuple[int, int]]] = {}
        pattern_pos: list[dict[str, int]] = []
        # Precomputed per-pattern (sorted_starts_tuple, headway_min) ignoring expired 2021 dates
        pattern_schedules: list[tuple[tuple[tuple[int, ...], int], ...]] = []

        for idx, pat in enumerate(self.patterns):
            pos_map: dict[str, int] = {}
            for pos, sid in enumerate(pat["s"]):
                if sid not in pos_map:
                    pos_map[sid] = pos
                    stop_patterns.setdefault(sid, []).append((idx, pos))
            pattern_pos.append(pos_map)

            t_map = pat.get("t", {})
            all_starts = tuple(sorted({m for starts in t_map.values() for m in starts}))
            all_entry = (all_starts, _compute_headway(all_starts))

            weekday_entries: list[tuple[tuple[int, ...], int]] = []
            for wday in range(7):
                active_svcs = [
                    svc_id
                    for svc_id in t_map
                    if not (
                        (days := self.calendar.get(svc_id))
                        and len(days) == 7
                        and days[wday] == 0
                    )
                ]
                if active_svcs:
                    merged = tuple(sorted({m for svc in active_svcs for m in t_map[svc]}))
                    weekday_entries.append((merged, _compute_headway(merged)))
                else:
                    # Historical calendar fallback: never return empty departures on Sunday/expired dates
                    weekday_entries.append(all_entry)
            pattern_schedules.append(tuple(weekday_entries))

        self.stop_patterns = {k: tuple(v) for k, v in stop_patterns.items()}
        self.pattern_pos = tuple(pattern_pos)
        self.pattern_schedules = tuple(pattern_schedules)

        # Ordered corridor node list (Blue 26 + non-overlapping Green 15)
        seen: set[str] = set()
        corridor_nodes: list[MetroCorridorNode] = []
        for line_key in ("Blue", "Green"):
            for sid in self.corridors.get(line_key, []):
                if sid in seen or sid not in self.stops:
                    continue
                seen.add(sid)
                name, lat, lon, lines, is_inter = self.stops[sid]
                corridor_nodes.append(
                    MetroCorridorNode(
                        station_id=sid,
                        name=name,
                        lines=list(lines),
                        lat=lat,
                        lon=lon,
                        is_interchange=is_inter,
                    )
                )
        self.corridor_nodes: tuple[MetroCorridorNode, ...] = tuple(corridor_nodes)


def _get_index() -> _CMRLIndex:
    global _INDEX
    if _INDEX is not None:
        return _INDEX
    with _load_lock:
        if _INDEX is not None:
            return _INDEX
        payload: Optional[dict] = None
        if _INDEX_PATH.exists():
            try:
                with gzip.open(_INDEX_PATH, "rb") as gz:
                    payload = json.loads(gz.read().decode("utf-8"))
            except Exception:
                payload = None
        if payload is None:
            payload = _fallback_payload()
        _INDEX = _CMRLIndex(payload)
        return _INDEX


def _next_departure_for_pattern(
    index: _CMRLIndex,
    pat_idx: int,
    stop_offset_min: int,
    now_ist: datetime,
) -> tuple[Optional[str], Optional[int], int]:
    weekday_idx = now_ist.weekday()
    now_min = now_ist.hour * 60 + now_ist.minute
    sorted_starts, headway_min = index.pattern_schedules[pat_idx][weekday_idx]
    if not sorted_starts:
        return None, None, 8

    target_start = now_min - stop_offset_min
    pos = bisect.bisect_left(sorted_starts, target_start)
    if pos < len(sorted_starts):
        dep_min = sorted_starts[pos] + stop_offset_min
        wait_min = dep_min - now_min
    else:
        dep_min = sorted_starts[0] + stop_offset_min
        wait_min = (24 * 60 - now_min) + dep_min

    return _format_hhmm(dep_min), wait_min, headway_min


def _segment_distance_km(index: _CMRLIndex, sids: list[str], start_pos: int, end_pos: int) -> float:
    dist = 0.0
    for i in range(start_pos, end_pos):
        _, lat1, lon1, _, _ = index.stops[sids[i]]
        _, lat2, lon2, _, _ = index.stops[sids[i + 1]]
        dist += _haversine_km(lat1, lon1, lat2, lon2)
    return max(0.8, round(dist, 2))


def find_nearest_metro_station(
    lat: Optional[float],
    lon: Optional[float],
    now_ist: Optional[datetime] = None,
) -> Optional[MetroStationSummary]:
    if lat is None or lon is None or not _in_chennai_coverage(lat, lon):
        return None
    index = _get_index()
    ref_now = now_ist or datetime.now(_IST)

    nearest_sid: Optional[str] = None
    nearest_dist = 999999.0
    for sid, (_, slat, slon, _, _) in index.stops.items():
        d = _haversine_km(lat, lon, slat, slon)
        if d < nearest_dist:
            nearest_dist = d
            nearest_sid = sid

    if nearest_sid is None:
        return None

    name, slat, slon, lines, is_inter = index.stops[nearest_sid]
    best_dep: Optional[str] = None
    best_wait: Optional[int] = None
    best_headway = 8

    for pat_idx, pos in index.stop_patterns.get(nearest_sid, ()):
        pat = index.patterns[pat_idx]
        if pos >= len(pat["s"]) - 1:
            continue
        dep, wait_m, hw = _next_departure_for_pattern(index, pat_idx, int(pat["o"][pos]), ref_now)
        if wait_m is not None and (best_wait is None or wait_m < best_wait):
            best_wait = wait_m
            best_dep = dep
            best_headway = hw

    if best_dep is None:
        for pat_idx, pos in index.stop_patterns.get(nearest_sid, ()):
            pat = index.patterns[pat_idx]
            dep, wait_m, hw = _next_departure_for_pattern(index, pat_idx, int(pat["o"][pos]), ref_now)
            if wait_m is not None and (best_wait is None or wait_m < best_wait):
                best_wait = wait_m
                best_dep = dep
                best_headway = hw

    return MetroStationSummary(
        station_id=nearest_sid,
        name=name,
        lines=list(lines),
        lat=slat,
        lon=slon,
        walk_km=round(nearest_dist, 2),
        walk_min=_walk_min(nearest_dist),
        next_departure=best_dep,
        wait_min=best_wait,
        headway_min=best_headway,
        is_interchange=is_inter,
    )


def get_metro_corridor_stations() -> list[MetroCorridorNode]:
    index = _get_index()
    return [node.model_copy() for node in index.corridor_nodes]


def _best_direct_metro_leg(
    index: _CMRLIndex,
    origin_id: str,
    dest_id: str,
    ref_now: datetime,
) -> Optional[dict]:
    if origin_id == dest_id:
        return None
    best: Optional[tuple[int, dict]] = None
    for pat_idx, start_pos in index.stop_patterns.get(origin_id, ()):
        end_pos = index.pattern_pos[pat_idx].get(dest_id)
        if end_pos is None or end_pos <= start_pos:
            continue
        pat = index.patterns[pat_idx]
        ride_min = max(2, int(pat["o"][end_pos] - pat["o"][start_pos]))
        dep_str, wait_min, headway_min = _next_departure_for_pattern(
            index, pat_idx, int(pat["o"][start_pos]), ref_now
        )
        eff_wait = wait_min if wait_min is not None else headway_min
        score = eff_wait + ride_min
        if best is not None and score >= best[0]:
            continue
        dist_km = _segment_distance_km(index, pat["s"], start_pos, end_pos)
        best = (
            score,
            {
                "wait_min": eff_wait,
                "ride_min": ride_min,
                "transfer_min": 0,
                "dist_km": dist_km,
                "stops_count": end_pos - start_pos,
                "next_departure": dep_str,
                "headway_min": headway_min,
                "transfer_station": None,
                "line_label": f"{pat.get('line', 'Metro')} Line"
                if "/" not in str(pat.get("line", ""))
                else "Blue & Green Line",
            },
        )
    return best[1] if best else None


def find_metro_path(
    origin_id: str,
    dest_id: str,
    now_ist: Optional[datetime] = None,
) -> Optional[dict]:
    """Compute minimum-ETA CMRL path across direct trips and Central/Alandur interchanges."""
    if origin_id == dest_id:
        return None
    index = _get_index()
    ref_now = now_ist or datetime.now(_IST)

    candidates: list[tuple[int, int, dict]] = []

    direct = _best_direct_metro_leg(index, origin_id, dest_id, ref_now)
    if direct is not None:
        total_t = direct["wait_min"] + direct["ride_min"]
        fare = _slab_fare(direct["dist_km"], index.fare_slabs)
        candidates.append((total_t, 0, {**direct, "fare": round(fare, 2)}))

    for hub_id in ("104", "114"):
        if origin_id == hub_id or dest_id == hub_id:
            continue
        leg1 = _best_direct_metro_leg(index, origin_id, hub_id, ref_now)
        if leg1 is None:
            continue
        leg2_ref = ref_now + timedelta(minutes=leg1["wait_min"] + leg1["ride_min"] + _INTERCHANGE_TRANSFER_MIN)
        leg2 = _best_direct_metro_leg(index, hub_id, dest_id, leg2_ref)
        if leg2 is None:
            continue
        total_ride = leg1["ride_min"] + leg2["ride_min"]
        total_t = leg1["wait_min"] + total_ride + _INTERCHANGE_TRANSFER_MIN
        total_dist = leg1["dist_km"] + leg2["dist_km"]
        fare = _slab_fare(total_dist, index.fare_slabs)
        hub_name = index.stops[hub_id][0]
        l1 = leg1["line_label"].replace(" Line", "")
        l2 = leg2["line_label"].replace(" Line", "")
        line_label = f"{l1} → {l2} Line" if l1 != l2 else leg1["line_label"]
        candidates.append(
            (
                total_t,
                1,
                {
                    "wait_min": leg1["wait_min"],
                    "ride_min": total_ride,
                    "transfer_min": _INTERCHANGE_TRANSFER_MIN,
                    "dist_km": round(total_dist, 2),
                    "stops_count": leg1["stops_count"] + leg2["stops_count"],
                    "next_departure": leg1["next_departure"],
                    "headway_min": leg1["headway_min"],
                    "transfer_station": hub_name,
                    "line_label": line_label,
                    "fare": round(fare, 2),
                },
            )
        )

    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]))
    return candidates[0][2]


def _closest_hub_candidates(
    index: _CMRLIndex,
    lat: float,
    lon: float,
    primary_sid: str,
    exclude_sid: str,
    max_candidates: int = 3,
) -> list[str]:
    candidates: list[str] = []
    if primary_sid != exclude_sid:
        candidates.append(primary_sid)

    hub_dists: list[tuple[float, str]] = []
    for hid in _HUB_STATION_IDS:
        if hid == primary_sid or hid == exclude_sid or hid not in index.stops:
            continue
        _, hlat, hlon, _, _ = index.stops[hid]
        hub_dists.append((_haversine_km(lat, lon, hlat, hlon), hid))
    hub_dists.sort(key=lambda x: x[0])

    for _, hid in hub_dists:
        if len(candidates) >= max_candidates:
            break
        candidates.append(hid)
    return candidates


def compute_chennai_transit_summary(
    from_lat: Optional[float],
    from_lon: Optional[float],
    to_lat: Optional[float],
    to_lon: Optional[float],
    from_name: str = "",
    to_name: str = "",
    distance_km: Optional[float] = None,
    is_interstate: bool = False,
    now_ist: Optional[datetime] = None,
    bus_routes: Optional[list[dict]] = None,
) -> TransitSummary:
    """Compute nearest CMRL metro station, next MTC bus, and Bus/Metro/Bus+Metro ETA comparison."""
    has_coords = (
        from_lat is not None
        and from_lon is not None
        and to_lat is not None
        and to_lon is not None
    )
    in_chennai = bool(
        not is_interstate
        and has_coords
        and _in_chennai_coverage(from_lat, from_lon)  # type: ignore[arg-type]
        and _in_chennai_coverage(to_lat, to_lon)      # type: ignore[arg-type]
    )

    ref_now = now_ist or datetime.now(_IST)
    bucket_5m = (ref_now.hour * 60 + ref_now.minute) // 5
    cache_key = (
        round(from_lat, 3) if from_lat is not None else None,
        round(from_lon, 3) if from_lon is not None else None,
        round(to_lat, 3) if to_lat is not None else None,
        round(to_lon, 3) if to_lon is not None else None,
        is_interstate,
        ref_now.weekday() if in_chennai else None,
        bucket_5m if in_chennai else None,
        round(distance_km, 1) if (not in_chennai and distance_km is not None) else None,
        from_name if not in_chennai else "",
        to_name if not in_chennai else "",
    )
    if bus_routes is None:
        now_mono = time.monotonic()
        with _summary_cache_lock:
            hit = _SUMMARY_CACHE.get(cache_key)
            if hit is not None:
                exp, stored = hit
                if now_mono < exp:
                    _SUMMARY_CACHE.move_to_end(cache_key)
                    return stored.model_copy(deep=True)
                del _SUMMARY_CACHE[cache_key]

    if is_interstate:
        reason = "Public transit comparison is unavailable for inter-state routes"
        summary = TransitSummary(
            in_chennai_coverage=False,
            bus_only=ModeEtaComparison(mode="bus_only", label="Bus Only", available=False, unavailable_reason=reason),
            metro_only=ModeEtaComparison(mode="metro_only", label="Metro Only", available=False, unavailable_reason=reason),
            bus_plus_metro=ModeEtaComparison(mode="bus_plus_metro", label="Bus + Metro", available=False, unavailable_reason=reason),
            fastest_public_mode=None,
        )
        return summary

    if not in_chennai:
        if distance_km is not None and distance_km >= 0:
            est_dist = round(distance_km, 2)
        elif has_coords:
            h_d = _haversine_km(from_lat, from_lon, to_lat, to_lon)  # type: ignore[arg-type]
            est_dist = 0.0 if h_d <= 0 else max(0.5, round(h_d * 1.25, 2))
        else:
            est_dist = 10.0

        bus_est = estimate_transit_option(
            "Bus", est_dist, from_name, to_name, from_lat, from_lon, to_lat, to_lon
        )
        metro_est = estimate_transit_option(
            "Metro", est_dist, from_name, to_name, from_lat, from_lon, to_lat, to_lon
        )
        city_note = "City-level estimate (station-level GTFS schedules available in Chennai)"
        bus_cmp = ModeEtaComparison(
            mode="bus_only",
            label="Bus Only",
            available=True,
            total_eta_min=int(bus_est["eta_min"]),
            walk_min=0,
            wait_min=int(bus_est["headway_min"]),
            ride_min=max(1, int(bus_est["eta_min"]) - int(bus_est["headway_min"])),
            transfer_min=0,
            fare=float(bus_est["fare"]),
            summary=city_note,
        )
        metro_cmp = ModeEtaComparison(
            mode="metro_only",
            label="Metro Only",
            available=True,
            total_eta_min=int(metro_est["eta_min"]),
            walk_min=0,
            wait_min=int(metro_est["headway_min"]),
            ride_min=max(1, int(metro_est["eta_min"]) - int(metro_est["headway_min"])),
            transfer_min=0,
            fare=float(metro_est["fare"]),
            summary=city_note,
        )
        combo_cmp = ModeEtaComparison(
            mode="bus_plus_metro",
            label="Bus + Metro",
            available=False,
            unavailable_reason="Combined Bus + Metro routing requires Chennai GTFS station & stop data",
        )
        fastest = "metro_only" if (metro_cmp.total_eta_min or 9999) <= (bus_cmp.total_eta_min or 9999) else "bus_only"
        summary = TransitSummary(
            in_chennai_coverage=False,
            bus_only=bus_cmp,
            metro_only=metro_cmp,
            bus_plus_metro=combo_cmp,
            fastest_public_mode=fastest,
        )
        return summary

    # Chennai GTFS coverage path
    index = _get_index()
    nearest_origin = find_nearest_metro_station(from_lat, from_lon, ref_now)
    nearest_dest = find_nearest_metro_station(to_lat, to_lon, ref_now)
    corridor_nodes = get_metro_corridor_stations()

    matched_buses = (
        bus_routes
        if bus_routes is not None
        else find_chennai_bus_routes(from_lat, from_lon, to_lat, to_lon, now_ist=ref_now)
    )

    upcoming_bus: Optional[UpcomingBusSummary] = None
    if matched_buses:
        top_b = matched_buses[0]
        upcoming_bus = UpcomingBusSummary(
            route_number=top_b["route_number"],
            route_name=top_b["route_name"],
            from_stop=top_b["from_stop"],
            to_stop=top_b["to_stop"],
            walk_from_km=float(top_b["walk_from_km"]),
            walk_from_min=_walk_min(float(top_b["walk_from_km"])),
            next_departure=top_b["next_departure"],
            wait_min=int(top_b["wait_min"]),
            headway_min=int(top_b["headway_min"]),
            ride_min=int(top_b["ride_min"]),
            fare=float(top_b["fare"]),
            stop_count=int(top_b["stop_count"]),
        )
    else:
        stop_bus = find_next_upcoming_bus_at_stop(from_lat, from_lon, now_ist=ref_now, radius_km=1.5)
        if stop_bus:
            upcoming_bus = UpcomingBusSummary(**stop_bus)

    # 1. Bus Only
    if matched_buses:
        b = matched_buses[0]
        walk_b = _walk_min(float(b["walk_from_km"])) + _walk_min(float(b["walk_to_km"]))
        wait_b = int(b["wait_min"])
        ride_b = int(b["ride_min"])
        transfer_b = 5 if b.get("is_transfer") else 0
        bus_only = ModeEtaComparison(
            mode="bus_only",
            label="Bus Only",
            available=True,
            total_eta_min=walk_b + wait_b + ride_b,
            walk_min=walk_b,
            wait_min=wait_b,
            ride_min=max(1, ride_b - transfer_b),
            transfer_min=transfer_b,
            fare=float(b["fare"]),
            summary=f"MTC {b['route_number']} · {b['from_stop']} → {b['to_stop']} ({b['stop_count']} stops)",
            transfer_station=b.get("transfer_stop_name"),
        )
    else:
        bus_only = ModeEtaComparison(
            mode="bus_only",
            label="Bus Only",
            available=False,
            unavailable_reason="No direct or 1-transfer MTC bus route within walking distance",
        )

    # 2. Metro Only
    if nearest_origin is None or nearest_dest is None:
        metro_only = ModeEtaComparison(
            mode="metro_only",
            label="Metro Only",
            available=False,
            unavailable_reason="No CMRL Metro stations found near route",
        )
    elif nearest_origin.station_id == nearest_dest.station_id:
        metro_only = ModeEtaComparison(
            mode="metro_only",
            label="Metro Only",
            available=False,
            unavailable_reason=f"Origin and destination map to the same nearest metro station ({nearest_origin.name})",
        )
    elif nearest_origin.walk_km > _METRO_MAX_WALK_KM:
        metro_only = ModeEtaComparison(
            mode="metro_only",
            label="Metro Only",
            available=False,
            unavailable_reason=(
                f"Nearest metro ({nearest_origin.name}, {nearest_origin.walk_km:.1f} km away) "
                f"exceeds 2.5 km walk radius"
            ),
        )
    elif nearest_dest.walk_km > _METRO_MAX_WALK_KM:
        metro_only = ModeEtaComparison(
            mode="metro_only",
            label="Metro Only",
            available=False,
            unavailable_reason=(
                f"Nearest destination metro ({nearest_dest.name}, {nearest_dest.walk_km:.1f} km away) "
                f"exceeds 2.5 km walk radius"
            ),
        )
    else:
        m_path = find_metro_path(nearest_origin.station_id, nearest_dest.station_id, ref_now)
        if m_path is None:
            metro_only = ModeEtaComparison(
                mode="metro_only",
                label="Metro Only",
                available=False,
                unavailable_reason="No CMRL Metro path found between selected stations",
            )
        else:
            walk_m = nearest_origin.walk_min + nearest_dest.walk_min
            wait_m = int(m_path["wait_min"])
            ride_m = int(m_path["ride_min"])
            xfer_m = int(m_path["transfer_min"])
            xfer_note = f" via {m_path['transfer_station']}" if m_path.get("transfer_station") else ""
            metro_only = ModeEtaComparison(
                mode="metro_only",
                label="Metro Only",
                available=True,
                total_eta_min=walk_m + wait_m + ride_m + xfer_m,
                walk_min=walk_m,
                wait_min=wait_m,
                ride_min=ride_m,
                transfer_min=xfer_m,
                fare=float(m_path["fare"]),
                summary=(
                    f"CMRL {m_path['line_label']} · {nearest_origin.name} → {nearest_dest.name}"
                    f"{xfer_note} ({m_path['stops_count']} stops)"
                ),
                transfer_station=m_path.get("transfer_station"),
            )

    # 3. Combined Bus + Metro (bounded <= 3 hubs per direction)
    best_combo: Optional[tuple[int, ModeEtaComparison]] = None
    if nearest_origin is not None and nearest_dest is not None:
        # Direction A: Bus -> Metro (requires destination within 2.5 km of metro)
        if nearest_dest.walk_km <= _METRO_MAX_WALK_KM:
            hubs_a = _closest_hub_candidates(
                index, from_lat, from_lon, nearest_origin.station_id, nearest_dest.station_id, max_candidates=3  # type: ignore[arg-type]
            )
            for t_sid in hubs_a:
                m_leg = find_metro_path(t_sid, nearest_dest.station_id, ref_now)
                if m_leg is None or m_leg["stops_count"] < 1:
                    continue
                t_name, t_lat, t_lon, _, _ = index.stops[t_sid]
                feeders = find_chennai_bus_routes(
                    from_lat, from_lon, t_lat, t_lon, now_ist=ref_now, max_results=1
                )
                if not feeders:
                    continue
                fb = feeders[0]
                walk_c = _walk_min(float(fb["walk_from_km"])) + _walk_min(float(fb["walk_to_km"])) + nearest_dest.walk_min
                wait_c = int(fb["wait_min"]) + int(m_leg["wait_min"])
                ride_c = int(fb["ride_min"]) + int(m_leg["ride_min"])
                xfer_c = _BUS_METRO_TRANSFER_MIN + int(m_leg["transfer_min"])
                total_c = walk_c + wait_c + ride_c + xfer_c
                fare_c = round(float(fb["fare"]) + float(m_leg["fare"]), 2)
                cmp = ModeEtaComparison(
                    mode="bus_plus_metro",
                    label="Bus + Metro",
                    available=True,
                    total_eta_min=total_c,
                    walk_min=walk_c,
                    wait_min=wait_c,
                    ride_min=ride_c,
                    transfer_min=xfer_c,
                    fare=fare_c,
                    summary=(
                        f"MTC {fb['route_number']} to {t_name} ({fb['ride_min']} min) → "
                        f"CMRL {m_leg['line_label']} to {nearest_dest.name} ({m_leg['ride_min']} min)"
                    ),
                    feeder_bus_route=str(fb["route_number"]),
                    transfer_station=t_name,
                )
                if best_combo is None or total_c < best_combo[0]:
                    best_combo = (total_c, cmp)

        # Direction B: Metro -> Bus (requires origin within 2.5 km of metro)
        if nearest_origin.walk_km <= _METRO_MAX_WALK_KM:
            hubs_b = _closest_hub_candidates(
                index, to_lat, to_lon, nearest_dest.station_id, nearest_origin.station_id, max_candidates=3  # type: ignore[arg-type]
            )
            for t_sid in hubs_b:
                m_leg = find_metro_path(nearest_origin.station_id, t_sid, ref_now)
                if m_leg is None or m_leg["stops_count"] < 1:
                    continue
                t_name, t_lat, t_lon, _, _ = index.stops[t_sid]
                feeders = find_chennai_bus_routes(
                    t_lat, t_lon, to_lat, to_lon, now_ist=ref_now, max_results=1
                )
                if not feeders:
                    continue
                fb = feeders[0]
                walk_c = nearest_origin.walk_min + _walk_min(float(fb["walk_from_km"])) + _walk_min(float(fb["walk_to_km"]))
                wait_c = int(m_leg["wait_min"]) + int(fb["wait_min"])
                ride_c = int(m_leg["ride_min"]) + int(fb["ride_min"])
                xfer_c = _BUS_METRO_TRANSFER_MIN + int(m_leg["transfer_min"])
                total_c = walk_c + wait_c + ride_c + xfer_c
                fare_c = round(float(m_leg["fare"]) + float(fb["fare"]), 2)
                cmp = ModeEtaComparison(
                    mode="bus_plus_metro",
                    label="Bus + Metro",
                    available=True,
                    total_eta_min=total_c,
                    walk_min=walk_c,
                    wait_min=wait_c,
                    ride_min=ride_c,
                    transfer_min=xfer_c,
                    fare=fare_c,
                    summary=(
                        f"CMRL {m_leg['line_label']} to {t_name} ({m_leg['ride_min']} min) → "
                        f"MTC {fb['route_number']} to {fb['to_stop']} ({fb['ride_min']} min)"
                    ),
                    feeder_bus_route=str(fb["route_number"]),
                    transfer_station=t_name,
                )
                if best_combo is None or total_c < best_combo[0]:
                    best_combo = (total_c, cmp)

    if best_combo is not None:
        bus_plus_metro = best_combo[1]
    else:
        if nearest_origin and nearest_dest and nearest_origin.walk_km > _METRO_MAX_WALK_KM and nearest_dest.walk_km > _METRO_MAX_WALK_KM:
            unavail = "Both origin and destination are beyond 2.5 km from CMRL Metro stations"
        else:
            unavail = "No feeder MTC bus connection available to a CMRL Metro corridor station"
        bus_plus_metro = ModeEtaComparison(
            mode="bus_plus_metro",
            label="Bus + Metro",
            available=False,
            unavailable_reason=unavail,
        )

    avail_modes = [
        (m.total_eta_min, m.mode)
        for m in (metro_only, bus_only, bus_plus_metro)
        if m.available and m.total_eta_min is not None
    ]
    fastest_public_mode = min(avail_modes, key=lambda x: x[0])[1] if avail_modes else None

    result = TransitSummary(
        in_chennai_coverage=True,
        nearest_metro_origin=nearest_origin,
        nearest_metro_dest=nearest_dest,
        metro_corridor_stations=corridor_nodes,
        upcoming_bus=upcoming_bus,
        bus_only=bus_only,
        metro_only=metro_only,
        bus_plus_metro=bus_plus_metro,
        fastest_public_mode=fastest_public_mode,
    )

    if bus_routes is None:
        with _summary_cache_lock:
            _SUMMARY_CACHE[cache_key] = (time.monotonic() + _CACHE_TTL_SEC, result.model_copy(deep=True))
            _SUMMARY_CACHE.move_to_end(cache_key)
            while len(_SUMMARY_CACHE) > _CACHE_MAX_ENTRIES:
                _SUMMARY_CACHE.popitem(last=False)

    return result
