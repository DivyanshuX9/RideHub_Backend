"""Build compact compressed JSON indexes from Chennai MTC & CMRL GTFS feeds."""

import argparse
import csv
import gzip
import io
import json
import sys
import urllib.request
import zipfile
from collections import defaultdict
from pathlib import Path
from typing import Optional

CMRL_GTFS_URLS = (
    "https://raw.githubusercontent.com/ungalsoththu/ChennaiGTFS/main/data/cmrl-gtfs.zip",
    "https://raw.githubusercontent.com/ungalsoththu/ChennaiGTFS/main/cmrl-gtfs.zip",
)

# Canonical 26 Blue Line + 17 Green Line physical stations (41 unique stations, 2 interchanges)
CMRL_FALLBACK_STATIONS: list[tuple[str, str, list[str], float, float]] = [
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

CMRL_BLUE_ORDER = [
    "141", "142", "143", "144", "145", "146", "147", "148", "149", "101",
    "102", "103", "104", "105", "106", "107", "108", "109", "110", "111",
    "112", "113", "114", "115", "116", "117",
]

CMRL_GREEN_ORDER = [
    "104", "202", "203", "204", "205", "206", "207", "208", "209", "210",
    "211", "212", "213", "214", "215", "114", "217",
]

_CMRL_CANONICAL_META = {
    sid: (name, lines, lat, lon)
    for sid, name, lines, lat, lon in CMRL_FALLBACK_STATIONS
}


def _parse_minutes(time_str: str) -> int:
    parts = time_str.strip().split(":")
    if len(parts) < 2:
        return 0
    return int(parts[0]) * 60 + int(parts[1])


def build_index(zip_path: Path, out_path: Path) -> dict:
    with zipfile.ZipFile(zip_path, "r") as zf:
        stops_raw: dict[str, list] = {}
        with io.TextIOWrapper(zf.open("stops.txt"), encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                sid = row["stop_id"].strip()
                stops_raw[sid] = [
                    row["stop_name"].strip(),
                    round(float(row["stop_lat"]), 5),
                    round(float(row["stop_lon"]), 5),
                ]

        routes_raw: dict[str, tuple[str, str]] = {}
        with io.TextIOWrapper(zf.open("routes.txt"), encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                rid = row["route_id"].strip()
                routes_raw[rid] = (
                    row["route_short_name"].strip(),
                    row["route_long_name"].strip(),
                )

        calendar: dict[str, list[int]] = {}
        with io.TextIOWrapper(zf.open("calendar.txt"), encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                sid = row["service_id"].strip()
                calendar[sid] = [
                    int(row[d])
                    for d in (
                        "monday",
                        "tuesday",
                        "wednesday",
                        "thursday",
                        "friday",
                        "saturday",
                        "sunday",
                    )
                ]

        trip_meta: dict[str, tuple[str, int, str]] = {}
        with io.TextIOWrapper(zf.open("trips.txt"), encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                tid = row["trip_id"].strip()
                rid = row["route_id"].strip()
                did = int(row.get("direction_id") or 0)
                service_id = (row.get("service_id") or "Regular").strip()
                trip_meta[tid] = (rid, did, service_id)

        trip_stops: dict[str, list[tuple[int, str, int]]] = defaultdict(list)
        with io.TextIOWrapper(zf.open("stop_times.txt"), encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                tid = row["trip_id"].strip()
                seq = int(row["stop_sequence"])
                stop_id = row["stop_id"].strip()
                dep_min = _parse_minutes(row["departure_time"])
                trip_stops[tid].append((seq, stop_id, dep_min))

    by_route_dir: dict[tuple[str, int], list[tuple[str, list[tuple[int, str, int]]]]] = defaultdict(list)
    for tid, pts in trip_stops.items():
        if tid not in trip_meta:
            continue
        pts.sort(key=lambda x: x[0])
        rid, did, service_id = trip_meta[tid]
        by_route_dir[(rid, did)].append((service_id, pts))

    patterns: list[dict] = []
    used_stops: set[str] = set()
    for (rid, did), trips_list in by_route_dir.items():
        _, canon_pts = max(trips_list, key=lambda x: len(x[1]))
        base_min = canon_pts[0][2]
        filtered_pts = [p for p in canon_pts if p[1] in stops_raw]
        if len(filtered_pts) < 2:
            continue

        sids = [p[1] for p in filtered_pts]
        offs = [max(0, p[2] - base_min) for p in filtered_pts]
        used_stops.update(sids)

        deps_by_service: dict[str, set[int]] = defaultdict(set)
        for service_id, pts in trips_list:
            deps_by_service[service_id].add(pts[0][2])

        short_name, long_name = routes_raw.get(rid, (rid, ""))
        patterns.append(
            {
                "r": rid,
                "n": short_name,
                "l": long_name,
                "d": did,
                "s": sids,
                "o": offs,
                "t": {svc: sorted(vals) for svc, vals in deps_by_service.items()},
            }
        )

    payload = {
        "stops": {sid: stops_raw[sid] for sid in used_stops},
        "calendar": calendar,
        "patterns": patterns,
    }
    raw_bytes = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(out_path, "wb", compresslevel=9) as gz:
        gz.write(raw_bytes)

    return {
        "patterns": len(patterns),
        "stops": len(payload["stops"]),
        "compressed_bytes": out_path.stat().st_size,
    }


def _build_cmrl_fallback_payload() -> dict:
    """Deterministic fallback CMRL index (26 Blue + 17 Green stations, 2 interchanges)."""
    stops: dict[str, list] = {}
    for sid, name, lines, lat, lon in CMRL_FALLBACK_STATIONS:
        stops[sid] = [name, round(lat, 5), round(lon, 5), list(lines), len(lines) > 1]

    # Typical CMRL headway: every 7-8 min peak (07:00-11:00, 17:00-21:00), 10-12 min off-peak (05:30-23:00)
    departures: list[int] = []
    t = 5 * 60 + 30
    while t <= 23 * 60:
        departures.append(t)
        is_peak = (7 * 60 <= t <= 11 * 60) or (17 * 60 <= t <= 21 * 60)
        t += 7 if is_peak else 10

    def _offsets(count: int, step_min: int = 2) -> list[int]:
        return [i * step_min for i in range(count)]

    blue_fwd = list(CMRL_BLUE_ORDER)
    blue_rev = list(reversed(CMRL_BLUE_ORDER))
    green_fwd = list(CMRL_GREEN_ORDER)
    green_rev = list(reversed(CMRL_GREEN_ORDER))

    patterns = [
        {
            "r": "CMRL_BLUE_SB",
            "n": "Blue Line",
            "l": "Wimco Nagar Depot - Chennai Airport",
            "line": "Blue",
            "d": 0,
            "s": blue_fwd,
            "o": _offsets(len(blue_fwd), 2),
            "t": {"WD": departures},
        },
        {
            "r": "CMRL_BLUE_NB",
            "n": "Blue Line",
            "l": "Chennai Airport - Wimco Nagar Depot",
            "line": "Blue",
            "d": 1,
            "s": blue_rev,
            "o": _offsets(len(blue_rev), 2),
            "t": {"WD": departures},
        },
        {
            "r": "CMRL_GREEN_SB",
            "n": "Green Line",
            "l": "Central Metro - St. Thomas Mount",
            "line": "Green",
            "d": 0,
            "s": green_fwd,
            "o": _offsets(len(green_fwd), 2),
            "t": {"WD": departures},
        },
        {
            "r": "CMRL_GREEN_NB",
            "n": "Green Line",
            "l": "St. Thomas Mount - Central Metro",
            "line": "Green",
            "d": 1,
            "s": green_rev,
            "o": _offsets(len(green_rev), 2),
            "t": {"WD": departures},
        },
    ]
    return {
        "source": "fallback",
        "stops": stops,
        "corridors": {
            "Blue": list(CMRL_BLUE_ORDER),
            "Green": list(CMRL_GREEN_ORDER),
        },
        "calendar": {"WD": [1, 1, 1, 1, 1, 1, 1]},
        "fare_slabs": [[2.0, 10.0], [5.0, 20.0], [12.0, 30.0], [21.0, 40.0], [9999.0, 50.0]],
        "patterns": patterns,
    }


def _infer_cmrl_line(route_color: str, short_name: str, station_ids: list[str]) -> str:
    c = (route_color or "").strip().upper()
    if c == "000092":
        return "Blue"
    if c == "00A700":
        return "Green"
    blue_only = set(CMRL_BLUE_ORDER) - {"104", "114"}
    green_only = set(CMRL_GREEN_ORDER) - {"104", "114"}
    has_blue = any(s in blue_only for s in station_ids)
    has_green = any(s in green_only for s in station_ids)
    if has_blue and has_green:
        return "Blue/Green"
    if has_green:
        return "Green"
    if has_blue or "SWN" in short_name or "SAP" in short_name:
        return "Blue"
    return "Green"


def build_cmrl_payload_from_zip(zf: zipfile.ZipFile) -> dict:
    parent_map: dict[str, str] = {}
    raw_parents: dict[str, tuple[str, float, float]] = {}
    with io.TextIOWrapper(zf.open("stops.txt"), encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            sid = row["stop_id"].strip()
            ps = (row.get("parent_station") or "").strip()
            loc_type = (row.get("location_type") or "").strip()
            lat = round(float(row["stop_lat"]), 5)
            lon = round(float(row["stop_lon"]), 5)
            name = row["stop_name"].strip()
            if loc_type == "1" or not ps:
                raw_parents[sid] = (name, lat, lon)
                parent_map[sid] = sid
            else:
                parent_map[sid] = ps

    routes_raw: dict[str, tuple[str, str, str]] = {}
    with io.TextIOWrapper(zf.open("routes.txt"), encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            rid = row["route_id"].strip()
            routes_raw[rid] = (
                row.get("route_short_name", "").strip(),
                row.get("route_long_name", "").strip(),
                row.get("route_color", "").strip(),
            )

    calendar: dict[str, list[int]] = {}
    with io.TextIOWrapper(zf.open("calendar.txt"), encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            sid = row["service_id"].strip()
            calendar[sid] = [
                int(row[d])
                for d in (
                    "monday",
                    "tuesday",
                    "wednesday",
                    "thursday",
                    "friday",
                    "saturday",
                    "sunday",
                )
            ]

    trip_meta: dict[str, tuple[str, int, str]] = {}
    with io.TextIOWrapper(zf.open("trips.txt"), encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            tid = row["trip_id"].strip()
            rid = row["route_id"].strip()
            did = int(row.get("direction_id") or 0)
            service_id = (row.get("service_id") or "WD").strip()
            trip_meta[tid] = (rid, did, service_id)

    trip_stops: dict[str, list[tuple[int, str, int]]] = defaultdict(list)
    with io.TextIOWrapper(zf.open("stop_times.txt"), encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            tid = row["trip_id"].strip()
            seq = int(row["stop_sequence"])
            raw_sid = row["stop_id"].strip()
            sid = parent_map.get(raw_sid, raw_sid)
            dep_min = _parse_minutes(row["departure_time"])
            trip_stops[tid].append((seq, sid, dep_min))

    # Group by (route_id, direction_id, tuple(station_ids)) to preserve exact sub-patterns
    by_pat: dict[tuple[str, int, tuple[str, ...]], list[tuple[str, list[tuple[int, str, int]]]]] = defaultdict(list)
    for tid, pts in trip_stops.items():
        if tid not in trip_meta:
            continue
        pts.sort(key=lambda x: x[0])
        dedup_pts: list[tuple[int, str, int]] = []
        for p in pts:
            if not dedup_pts or dedup_pts[-1][1] != p[1]:
                dedup_pts.append(p)
        if len(dedup_pts) < 2:
            continue
        rid, did, service_id = trip_meta[tid]
        sids_key = tuple(p[1] for p in dedup_pts)
        by_pat[(rid, did, sids_key)].append((service_id, dedup_pts))

    patterns: list[dict] = []
    for (rid, did, sids_key), trips_list in by_pat.items():
        _, canon_pts = trips_list[0]
        base_min = canon_pts[0][2]
        sids = list(sids_key)
        offs = [max(0, p[2] - base_min) for p in canon_pts]
        deps_by_service: dict[str, set[int]] = defaultdict(set)
        for service_id, pts in trips_list:
            deps_by_service[service_id].add(pts[0][2])

        short_name, long_name, route_color = routes_raw.get(rid, (rid, "", ""))
        line = _infer_cmrl_line(route_color, short_name, sids)
        patterns.append(
            {
                "r": rid,
                "n": short_name or line,
                "l": long_name,
                "line": line,
                "d": did,
                "s": sids,
                "o": offs,
                "t": {svc: sorted(vals) for svc, vals in deps_by_service.items()},
            }
        )

    # Ensure all 41 canonical stations (including 141 Wimco Nagar Depot & 144 Thiruvottriyur Theradi) are included
    stops: dict[str, list] = {}
    for sid, (cname, lines, clat, clon) in _CMRL_CANONICAL_META.items():
        raw_info = raw_parents.get(sid)
        lat = raw_info[1] if raw_info else clat
        lon = raw_info[2] if raw_info else clon
        stops[sid] = [cname, round(lat, 5), round(lon, 5), list(lines), len(lines) > 1]

    for sid, (name, lat, lon) in raw_parents.items():
        if sid not in stops:
            stops[sid] = [name.title(), lat, lon, ["Blue"], False]

    return {
        "source": "cmrl-gtfs.zip",
        "stops": stops,
        "corridors": {
            "Blue": list(CMRL_BLUE_ORDER),
            "Green": list(CMRL_GREEN_ORDER),
        },
        "calendar": calendar or {"WD": [1, 1, 1, 1, 1, 1, 0]},
        "fare_slabs": [[2.0, 10.0], [5.0, 20.0], [12.0, 30.0], [21.0, 40.0], [9999.0, 50.0]],
        "patterns": patterns,
    }


def build_cmrl_index(
    zip_path: Optional[Path],
    out_path: Path,
    download_urls: tuple[str, ...] = CMRL_GTFS_URLS,
) -> dict:
    payload: Optional[dict] = None
    if zip_path is not None and zip_path.exists():
        with zipfile.ZipFile(zip_path, "r") as zf:
            payload = build_cmrl_payload_from_zip(zf)
    else:
        for url in download_urls:
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "RideHub-GTFS-Builder/1.0"})
                with urllib.request.urlopen(req, timeout=20) as resp:
                    zip_bytes = resp.read()
                with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
                    payload = build_cmrl_payload_from_zip(zf)
                break
            except Exception as exc:
                print(f"[WARN] Could not fetch {url}: {exc}", file=sys.stderr)

    if payload is None:
        print("[WARN] Falling back to deterministic CMRL Blue+Green corridor dataset", file=sys.stderr)
        payload = _build_cmrl_fallback_payload()

    raw_bytes = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(out_path, "wb", compresslevel=9) as gz:
        gz.write(raw_bytes)

    return {
        "source": payload.get("source"),
        "patterns": len(payload["patterns"]),
        "stops": len(payload["stops"]),
        "compressed_bytes": out_path.stat().st_size,
    }


if __name__ == "__main__":
    backend_dir = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(description="Build Chennai MTC and/or CMRL GTFS indexes.")
    parser.add_argument("--mtc", action="store_true", help="Build MTC bus index")
    parser.add_argument("--cmrl", action="store_true", help="Build CMRL metro index")
    parser.add_argument("--zip", type=Path, default=None, help="Optional local GTFS zip path")
    parser.add_argument("--out", type=Path, default=None, help="Optional output .json.gz path")
    args, unknown = parser.parse_known_args()

    # Preserve legacy positional CLI usage: build_chennai_gtfs_index.py [src_zip] [dst_gz]
    if not args.mtc and not args.cmrl:
        src_zip = Path(unknown[0]) if len(unknown) > 0 else backend_dir / "app" / "data" / "mtc-gtfs.zip"
        dst_gz = Path(unknown[1]) if len(unknown) > 1 else backend_dir / "app" / "data" / "chennai_mtc_index.json.gz"
        stats = build_index(src_zip, dst_gz)
        print(f"Built {dst_gz}: {stats}")
    else:
        if args.mtc:
            src_zip = args.zip or (backend_dir / "app" / "data" / "mtc-gtfs.zip")
            dst_gz = args.out or (backend_dir / "app" / "data" / "chennai_mtc_index.json.gz")
            stats = build_index(src_zip, dst_gz)
            print(f"Built MTC {dst_gz}: {stats}")
        if args.cmrl:
            dst_gz = args.out or (backend_dir / "app" / "data" / "chennai_cmrl_index.json.gz")
            stats = build_cmrl_index(args.zip, dst_gz)
            print(f"Built CMRL {dst_gz}: {stats}")
