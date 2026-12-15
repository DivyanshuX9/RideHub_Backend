"""Performance benchmark & optimization verification for RideHub backend."""

import asyncio
import os
import statistics
import sys
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

os.environ.setdefault("DISABLE_SEARCH_LOGGING", "1")
os.environ.setdefault("SESSION_SECRET", "test_session_secret_hmac_32_bytes_seed")
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "test_service_key")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import httpx
import main as main_mod
from app import chennai_gtfs, chennai_metro
from app.graphql_schema import schema
from app.models.schemas import RouteRequest, RouteResponse
from app.routes import route as route_mod

_IST = timezone(timedelta(hours=5, minutes=30))


def _pct(values_ms: list[float], p: float) -> float:
    s = sorted(values_ms)
    idx = min(len(s) - 1, max(0, int(round((p / 100.0) * (len(s) - 1)))))
    return s[idx]


async def benchmark_lifespan_preload():
    print("\n--- [PERF] Lifespan Preload vs Cold Index Load ---", flush=True)
    chennai_gtfs._INDEX = None
    chennai_metro._INDEX = None
    chennai_gtfs.clear_gtfs_cache()
    chennai_metro.clear_metro_cache()

    t0 = time.perf_counter()
    async with main_mod.lifespan(main_mod.app):
        preload_ms = (time.perf_counter() - t0) * 1000.0
        assert chennai_gtfs._INDEX is not None, "MTC GTFS index should be preloaded in lifespan"
        assert chennai_metro._INDEX is not None, "CMRL Metro index should be preloaded in lifespan"

        daytime_ist = datetime(2026, 12, 15, 9, 30, tzinfo=_IST)
        q0 = time.perf_counter()
        buses = chennai_gtfs.find_chennai_bus_routes(13.0815, 80.2730, 12.9810, 80.1643, now_ist=daytime_ist)
        summary = chennai_metro.compute_chennai_transit_summary(
            13.0815, 80.2730, 12.9810, 80.1643, now_ist=daytime_ist, bus_routes=buses
        )
        first_query_ms = (time.perf_counter() - q0) * 1000.0
        assert summary.in_chennai_coverage is True
        assert first_query_ms < 50.0, f"First query after lifespan preload took too long: {first_query_ms:.2f} ms"
        print(
            f"[PASS] Lifespan preload={preload_ms:.2f} ms; first query after startup={first_query_ms:.2f} ms (0 ms cold load)",
            flush=True,
        )


def benchmark_warm_transit_queries():
    print("\n--- [PERF] Warm Bus + CMRL Summary Latency (100 calls) ---", flush=True)
    chennai_gtfs._get_index()
    chennai_metro._get_index()

    # 1. Uncached-key (varying 5-min time buckets) to test precomputed schedule & bisect speed
    chennai_gtfs.clear_gtfs_cache()
    chennai_metro.clear_metro_cache()
    uncached_ms: list[float] = []
    base_dt = datetime(2026, 12, 15, 7, 0, tzinfo=_IST)
    for i in range(100):
        dt = base_dt + timedelta(minutes=i * 5)
        t0 = time.perf_counter()
        buses = chennai_gtfs.find_chennai_bus_routes(13.0815, 80.2730, 13.0418, 80.2341, now_ist=dt)
        chennai_metro.compute_chennai_transit_summary(
            13.0815, 80.2730, 13.0418, 80.2341, now_ist=dt, bus_routes=buses
        )
        uncached_ms.append((time.perf_counter() - t0) * 1000.0)

    # 2. Cached-key warm lookups over 100 calls
    warm_ms: list[float] = []
    fixed_dt = datetime(2026, 12, 15, 9, 30, tzinfo=_IST)
    for _ in range(100):
        t0 = time.perf_counter()
        buses = chennai_gtfs.find_chennai_bus_routes(13.0815, 80.2730, 13.0418, 80.2341, now_ist=fixed_dt)
        chennai_metro.compute_chennai_transit_summary(
            13.0815, 80.2730, 13.0418, 80.2341, now_ist=fixed_dt
        )
        warm_ms.append((time.perf_counter() - t0) * 1000.0)

    u_p50, u_p95 = _pct(uncached_ms, 50), _pct(uncached_ms, 95)
    w_p50, w_p95 = _pct(warm_ms, 50), _pct(warm_ms, 95)
    assert u_p95 < 50.0, f"Uncached GTFS+CMRL p95 too high: {u_p95:.2f} ms"
    assert w_p95 < 5.0, f"Cached GTFS+CMRL p95 too high: {w_p95:.2f} ms"
    print(
        f"[PASS] Uncached 100-call p50={u_p50:.2f} ms, p95={u_p95:.2f} ms | "
        f"Cached 100-call p50={w_p50:.3f} ms, p95={w_p95:.3f} ms",
        flush=True,
    )


async def benchmark_concurrent_graphql_and_gzip():
    print("\n--- [PERF] Concurrent GraphQL tripSearch & GZip Payload Compression ---", flush=True)
    chennai_gtfs.clear_gtfs_cache()
    chennai_metro.clear_metro_cache()
    route_mod.clear_route_cache()

    query = """
    query TripSearch($input: TripSearchInput!, $includePolyline: Boolean!) {
      tripSearch(input: $input) {
        route { distanceKm durationMin polyline @include(if: $includePolyline) }
        rides { id service type estimatedTime estimatedPrice fareNote }
        busRoutes { routeNumber fromStop toStop stopCount stops { stopId name lat lon offsetMin } }
        transitSummary {
          inChennaiCoverage
          fastestPublicMode
          nearestMetroOrigin { stationId name walkKm }
          nearestMetroDest { stationId name walkKm }
          metroCorridorStations { stationId name lines isInterchange }
          upcomingBus { routeNumber fromStop nextDeparture waitMin }
          busOnly { available totalEtaMin fare summary }
          metroOnly { available totalEtaMin fare summary }
          busPlusMetro { available totalEtaMin fare summary }
        }
      }
    }
    """

    async def delayed_route(req):
        await asyncio.sleep(0.025)
        return RouteResponse(
            distance_km=18.2,
            duration_min=36,
            polyline=[[req.from_lat + i * 0.001, req.from_lon + i * 0.001] for i in range(40)],
            is_interstate=False,
            provider="osrm",
        )

    with patch("app.graphql_schema.get_route", side_effect=delayed_route):
        t0 = time.perf_counter()
        results = await asyncio.gather(*[
            schema.execute(
                query,
                variable_values={
                    "input": {
                        "fromLocation": f"Origin {i}, Chennai",
                        "toLocation": f"Dest {i}, Chennai",
                        "fromLat": round(13.0815 - i * 0.002, 4),
                        "fromLon": 80.2730,
                        "toLat": round(12.9810 + i * 0.002, 4),
                        "toLon": 80.1643,
                    },
                    "includePolyline": True,
                },
            )
            for i in range(20)
        ])
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert all(r.errors is None for r in results)
        print(f"[PASS] 20 concurrent GraphQL tripSearch calls completed in {elapsed_ms:.1f} ms", flush=True)

    # Verify GZipMiddleware compresses >=500-byte transit summary response
    transport = httpx.ASGITransport(app=main_mod.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        r_plain = await client.get(
            "/transit/chennai/summary",
            params={"from_lat": 13.0815, "from_lon": 80.2730, "to_lat": 12.9810, "to_lon": 80.1643},
            headers={"Accept-Encoding": "identity"},
        )
        r_gzip = await client.get(
            "/transit/chennai/summary",
            params={"from_lat": 13.0815, "from_lon": 80.2730, "to_lat": 12.9810, "to_lon": 80.1643},
            headers={"Accept-Encoding": "gzip"},
        )
        assert r_plain.status_code == 200 and r_gzip.status_code == 200
        assert r_gzip.headers.get("content-encoding") == "gzip", (
            f"Expected gzip encoding, got {r_gzip.headers}"
        )
        raw_len = len(r_plain.content)
        # Note: httpx automatically decompresses r_gzip.content, so check Content-Length header
        gz_len = int(r_gzip.headers.get("content-length") or len(r_gzip.content))
        assert gz_len < raw_len, f"Expected gzip size ({gz_len}) < raw size ({raw_len})"
        ratio = (1.0 - gz_len / raw_len) * 100.0
        print(f"[PASS] GZipMiddleware active: raw={raw_len} B -> gzip={gz_len} B ({ratio:.1f}% smaller)", flush=True)


async def verify_route_cache_immutability():
    print("\n--- [PERF] Route Cache Tuple Storage & Mutation Isolation ---", flush=True)
    route_mod.clear_route_cache()
    route_mod._clear_provider_cooldown("osrm")

    class FakeResp:
        status_code = 200
        text = ""
        def json(self):
            return {
                "code": "Ok",
                "routes": [{
                    "distance": 12000,
                    "duration": 1200,
                    "geometry": {"coordinates": [[80.2707, 13.0827], [80.2341, 13.0418]]},
                }],
            }

    class FakeClient:
        async def get(self, *a, **kw):
            return FakeResp()
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False

    req = RouteRequest(from_lat=13.0827, from_lon=80.2707, to_lat=13.0418, to_lon=80.2341)
    with patch("app.routes.route.httpx.AsyncClient", lambda *a, **kw: FakeClient()), \
         patch("app.routes.route.get_tomtom_key", return_value=""), \
         patch("app.routes.route.get_here_key", return_value=""), \
         patch("app.routes.route.get_google_maps_key", return_value=""):
        r1 = await route_mod.get_route(req)
        orig = r1.polyline[0][0]
        r1.polyline[0][0] = -123.45
        r2 = await route_mod.get_route(req)
        assert r2.polyline[0][0] == orig
    print("[PASS] Route cache tuple storage preserves fresh list mutation isolation", flush=True)


if __name__ == "__main__":
    asyncio.run(benchmark_lifespan_preload())
    benchmark_warm_transit_queries()
    asyncio.run(benchmark_concurrent_graphql_and_gzip())
    asyncio.run(verify_route_cache_immutability())
    print("\n================ ALL PERF BENCHMARKS PASSED ================", flush=True)
