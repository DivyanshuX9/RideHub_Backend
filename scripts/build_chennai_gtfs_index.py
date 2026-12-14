"""Build a compact compressed JSON index from Chennai MTC GTFS (mtc-gtfs.zip)."""

import csv
import gzip
import io
import json
import sys
import zipfile
from collections import defaultdict
from pathlib import Path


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


if __name__ == "__main__":
    backend_dir = Path(__file__).resolve().parent.parent
    src_zip = Path(sys.argv[1]) if len(sys.argv) > 1 else backend_dir / "app" / "data" / "mtc-gtfs.zip"
    dst_gz = Path(sys.argv[2]) if len(sys.argv) > 2 else backend_dir / "app" / "data" / "chennai_mtc_index.json.gz"
    stats = build_index(src_zip, dst_gz)
    print(f"Built {dst_gz}: {stats}")
