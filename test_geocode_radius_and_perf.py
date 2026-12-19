import asyncio
import json
import math
import os
import sys
import time
from unittest.mock import patch

os.environ.setdefault("DISABLE_SEARCH_LOGGING", "1")
os.environ.setdefault("SESSION_SECRET", "test_geocode_radius_secret_32_bytes_seed")
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "test_service_key")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import httpx

from main import app
from app.routes import geocode as geocode_mod

_RealAsyncClient = httpx.AsyncClient


class FakeResponse:
    def __init__(self, status_code: int, json_data=None, text: str | None = None):
        self.status_code = status_code
        self._json_data = json_data
        if text is not None:
            self.text = text
        elif json_data is not None:
            self.text = json.dumps(json_data)
        else:
            self.text = ""

    @property
    def is_success(self) -> bool:
        return 200 <= self.status_code < 300

    def json(self):
        return self._json_data if self._json_data is not None else {}


class MockAsyncClient:
    def __init__(self, handler):
        self.handler = handler

    async def request(self, method: str, url: str, params=None, headers=None, json=None, data=None, timeout=None):
        res = self.handler(method.upper(), str(url), params, headers, json, data)
        if asyncio.iscoroutine(res):
            return await res
        return res

    async def get(self, url: str, params=None, headers=None, timeout=None):
        return await self.request("GET", url, params=params, headers=headers, timeout=timeout)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def aclose(self):
        return None


def make_client() -> httpx.AsyncClient:
    return _RealAsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def _reset_state():
    geocode_mod.clear_geocode_cache()
    geocode_mod._reset_nominatim_state()


def _photon_feature(osm_id: int, name: str, lat: float, lon: float, city: str = "Chennai", country: str = "India") -> dict:
    return {
        "properties": {
            "osm_id": osm_id,
            "osm_type": "N",
            "name": name,
            "city": city,
            "country": country,
        },
        "geometry": {"coordinates": [lon, lat]},
    }


async def test_local_airport_within_50km_single_phase_and_headers():
    print("\n--- [M2] 'airport' from Chennai returns <=50km local sorted & skips global fallback ---", flush=True)
    _reset_state()
    upstream_calls: list[dict] = []

    async def handler(method, url, params, headers, json_body, data):
        p = dict(params or {})
        upstream_calls.append({"url": url, "params": p})
        if "photon.komoot.io" in url:
            # Return intentionally unsorted: 15.8 km, 14.3 km, plus a >50 km outlier (285 km)
            return FakeResponse(200, {
                "features": [
                    _photon_feature(1001, "Chennai International Airport", 12.9941, 80.1709),
                    _photon_feature(1002, "Meenambakkam Airport Metro", 12.9875, 80.1765),
                    _photon_feature(1003, "Kempegowda International Airport", 13.1986, 77.7066, city="Bengaluru"),
                ]
            })
        return FakeResponse(500)

    async with make_client() as client:
        with patch("httpx.AsyncClient", lambda *a, **kw: MockAsyncClient(handler)):
            r1 = await client.get("/geocode/search", params={"q": "airport", "lat": 13.0827, "lon": 80.2707})
            assert r1.status_code == 200, r1.text
            assert r1.headers.get("x-geocode-cache") == "MISS"
            assert r1.headers.get("x-geocode-scope") == "local"
            items = r1.json()
            assert len(items) == 2, f"Expected 2 local items <=50km (outlier filtered), got {items}"
            assert all(it["scope"] == "local" for it in items)
            assert all(it["distance_km"] <= 50.0 for it in items)
            assert items[0]["distance_km"] <= items[1]["distance_km"], f"Expected ascending distance sort: {items}"
            assert len(upstream_calls) == 1, f"Expected single Phase 1 call without global fallback, got {upstream_calls}"
            assert "bbox" in upstream_calls[0]["params"], "Phase 1 Photon query should include bbox"

            # Second identical query -> HIT, 0 additional upstream calls
            r2 = await client.get("/geocode/search", params={"q": "  Airport ", "lat": 13.0827, "lon": 80.2707})
            assert r2.status_code == 200
            assert r2.headers.get("x-geocode-cache") == "HIT"
            assert r2.headers.get("x-geocode-scope") == "local"
            assert r2.json() == items
            assert len(upstream_calls) == 1

    print("[PASS] Local 50km airport search, sorting, single-phase & cache headers verified", flush=True)


async def test_out_of_radius_eiffel_tower_falls_back_to_global():
    print("\n--- [M2] 'Eiffel Tower' from Chennai triggers Phase 2 global fallback ---", flush=True)
    _reset_state()
    upstream_calls: list[dict] = []

    async def handler(method, url, params, headers, json_body, data):
        p = dict(params or {})
        upstream_calls.append({"url": url, "params": p})
        if "photon.komoot.io" in url:
            if "bbox" in p:
                return FakeResponse(200, {"features": []})
            return FakeResponse(200, {
                "features": [
                    _photon_feature(2001, "Eiffel Tower", 48.8584, 2.2945, city="Paris", country="France"),
                ]
            })
        if "nominatim.openstreetmap.org" in url:
            if p.get("bounded") == 1 or "viewbox" in p:
                return FakeResponse(200, [])
            return FakeResponse(200, [{
                "place_id": 2001,
                "display_name": "Eiffel Tower, Paris, France",
                "lat": "48.8584",
                "lon": "2.2945",
            }])
        return FakeResponse(404)

    async with make_client() as client:
        with patch("httpx.AsyncClient", lambda *a, **kw: MockAsyncClient(handler)):
            r = await client.get("/geocode/search", params={"q": "Eiffel Tower", "lat": 13.0827, "lon": 80.2707})
            assert r.status_code == 200, r.text
            assert r.headers.get("x-geocode-cache") == "MISS"
            assert r.headers.get("x-geocode-scope") == "global"
            items = r.json()
            assert len(items) == 1
            assert items[0]["scope"] == "global"
            assert items[0]["distance_km"] > 50.0
            assert "Eiffel Tower" in items[0]["display_name"]
            assert len(upstream_calls) >= 2, f"Expected Phase 1 bounded + Phase 2 global calls, got {upstream_calls}"

    print("[PASS] Out-of-radius Phase 2 global fallback verified", flush=True)


async def test_geocode_validation_uncentered_compat_and_polar_bbox():
    print("\n--- [M2] Coordinate validation 422, uncentered compat & polar bbox edge case ---", flush=True)
    _reset_state()
    seen_bboxes: list[str] = []

    async def handler(method, url, params, headers, json_body, data):
        p = dict(params or {})
        if "bbox" in p:
            seen_bboxes.append(p["bbox"])
        if "photon.komoot.io" in url:
            if str(p.get("q", "")).lower().startswith("polar"):
                return FakeResponse(200, {
                    "features": [
                        _photon_feature(3001, "Polar Research Camp", 89.6, 12.0, city="Arctic", country="Intl"),
                    ]
                })
            return FakeResponse(200, {
                "features": [
                    _photon_feature(3002, "Guindy Metro Station", 13.009, 80.213),
                ]
            })
        return FakeResponse(404)

    async with make_client() as client:
        with patch("httpx.AsyncClient", lambda *a, **kw: MockAsyncClient(handler)):
            # 1. Validation 422 checks
            bad_queries = [
                {"q": "airport", "lat": 13.08},
                {"q": "airport", "lon": 80.27},
                {"q": "airport", "lat": "nan", "lon": 80.27},
                {"q": "airport", "lat": 13.08, "lon": "inf"},
                {"q": "airport", "lat": 90.5, "lon": 80.27},
                {"q": "airport", "lat": -90.5, "lon": 80.27},
                {"q": "airport", "lat": 13.08, "lon": 180.5},
                {"q": "airport", "lat": 13.08, "lon": -180.5},
                {"q": "airport", "lat": 13.08, "lon": 80.27, "radius_km": 0},
                {"q": "airport", "lat": 13.08, "lon": 80.27, "radius_km": 501},
            ]
            for params in bad_queries:
                r_bad = await client.get("/geocode/search", params=params)
                assert r_bad.status_code == 422, f"Expected 422 for {params}, got {r_bad.status_code}: {r_bad.text}"

            # 2. Uncentered backward compatibility (omits distance_km & scope)
            r_uncentered = await client.get("/geocode/search", params={"q": "Guindy Metro Station"})
            assert r_uncentered.status_code == 200
            assert r_uncentered.headers.get("x-geocode-scope") == "none"
            unc_items = r_uncentered.json()
            assert len(unc_items) == 1
            assert "distance_km" not in unc_items[0]
            assert "scope" not in unc_items[0]

            # 3. Polar bounding box edge case (lat=89.5)
            r_polar = await client.get("/geocode/search", params={"q": "PolarStation", "lat": 89.5, "lon": 10.0})
            assert r_polar.status_code == 200, r_polar.text
            polar_items = r_polar.json()
            assert len(polar_items) == 1
            assert polar_items[0]["scope"] == "local"
            assert polar_items[0]["distance_km"] <= 50.0
            for bbox_str in seen_bboxes:
                min_lon, min_lat, max_lon, max_lat = [float(x) for x in bbox_str.split(",")]
                assert -180.0 <= min_lon <= max_lon <= 180.0, f"Invalid lon bbox: {bbox_str}"
                assert -90.0 <= min_lat <= max_lat <= 90.0, f"Invalid lat bbox: {bbox_str}"

    print("[PASS] Validation 422, uncentered compatibility & polar bbox verified", flush=True)


async def test_limit_slicing_and_005_deg_cache_bucketing():
    print("\n--- [M2] limit slicing shares warm cache & 0.05 deg bucketing ---", flush=True)
    _reset_state()
    upstream_count = 0

    features = [
        _photon_feature(4000 + i, f"Chennai Hub {i}", 13.0827 + i * 0.005, 80.2707 + i * 0.005)
        for i in range(8)
    ]

    async def handler(method, url, params, headers, json_body, data):
        nonlocal upstream_count
        upstream_count += 1
        return FakeResponse(200, {"features": features})

    async with make_client() as client:
        with patch("httpx.AsyncClient", lambda *a, **kw: MockAsyncClient(handler)):
            # 1. Cold call with limit=2 caches up to 15 results and slices to 2
            r_lim2 = await client.get("/geocode/search", params={"q": "Chennai Hub", "lat": 13.081, "lon": 80.271, "limit": 2})
            assert r_lim2.status_code == 200
            assert r_lim2.headers.get("x-geocode-cache") == "MISS"
            assert len(r_lim2.json()) == 2
            assert upstream_count == 1

            # 2. Different limit=5 on same coords -> warm HIT, returns 5, 0 extra upstream calls
            r_lim5 = await client.get("/geocode/search", params={"q": "Chennai Hub", "lat": 13.081, "lon": 80.271, "limit": 5})
            assert r_lim5.status_code == 200
            assert r_lim5.headers.get("x-geocode-cache") == "HIT"
            assert len(r_lim5.json()) == 5
            assert upstream_count == 1

            # 3. Different limit=1 -> warm HIT, returns 1
            r_lim1 = await client.get("/geocode/search", params={"q": "Chennai Hub", "lat": 13.081, "lon": 80.271, "limit": 1})
            assert r_lim1.status_code == 200
            assert r_lim1.headers.get("x-geocode-cache") == "HIT"
            assert len(r_lim1.json()) == 1
            assert upstream_count == 1

            # 4. Nearby coordinates in same 0.05 deg grid bucket (13.099, 80.261 -> bucket 13.10, 80.25) -> HIT
            r_bucket = await client.get("/geocode/search", params={"q": "Chennai Hub", "lat": 13.099, "lon": 80.261, "limit": 3})
            assert r_bucket.status_code == 200
            assert r_bucket.headers.get("x-geocode-cache") == "HIT"
            assert len(r_bucket.json()) == 3
            assert upstream_count == 1

    print("[PASS] Limit slicing & 0.05 deg cache bucketing verified", flush=True)


async def test_warm_cached_search_latency_p95_under_5ms():
    print("\n--- [M2] Warm cached /geocode/search p95 < 5 ms vs 80ms upstream ---", flush=True)
    _reset_state()

    async def slow_handler(method, url, params, headers, json_body, data):
        await asyncio.sleep(0.08)
        return FakeResponse(200, {
            "features": [
                _photon_feature(5001, "Chennai Central", 13.0827, 80.2707),
                _photon_feature(5002, "Egmore Station", 13.0732, 80.2609),
            ]
        })

    async with make_client() as client:
        with patch("httpx.AsyncClient", lambda *a, **kw: MockAsyncClient(slow_handler)):
            t_cold_0 = time.perf_counter()
            r_cold = await client.get("/geocode/search", params={"q": "Central", "lat": 13.0827, "lon": 80.2707})
            cold_ms = (time.perf_counter() - t_cold_0) * 1000.0
            assert r_cold.status_code == 200
            assert r_cold.headers.get("x-geocode-cache") == "MISS"
            assert cold_ms >= 75.0, f"Expected simulated upstream delay >=75ms, got {cold_ms:.2f}ms"

            # Brief warmup hits before timing 50 warm requests
            for _ in range(3):
                await client.get("/geocode/search", params={"q": "Central", "lat": 13.0827, "lon": 80.2707})

            samples_ms: list[float] = []
            for _ in range(50):
                t0 = time.perf_counter()
                r_warm = await client.get("/geocode/search", params={"q": "Central", "lat": 13.0827, "lon": 80.2707})
                dt_ms = (time.perf_counter() - t0) * 1000.0
                assert r_warm.status_code == 200
                assert r_warm.headers.get("x-geocode-cache") == "HIT"
                samples_ms.append(dt_ms)

            samples_ms.sort()
            p95_idx = min(len(samples_ms) - 1, math.ceil(0.95 * len(samples_ms)) - 1)
            p95_ms = samples_ms[p95_idx]
            print(f"Cold={cold_ms:.2f}ms | Warm p50={samples_ms[24]:.3f}ms | Warm p95={p95_ms:.3f}ms", flush=True)
            assert p95_ms < 5.0, f"Expected warm cached p95 < 5.0 ms, got {p95_ms:.3f} ms"

    print("[PASS] Warm cached /geocode/search p95 < 5 ms verified", flush=True)


async def test_antimeridian_bbox_omission_and_query_zero_width_sanitization():
    print("\n--- [M2 Regression] Antimeridian (0, 179.9)->(0, -179.8) & zero-width query sanitization ---", flush=True)
    _reset_state()
    recorded_params: list[dict] = []

    async def handler(method, url, params, headers, json_body, data):
        p = dict(params or {})
        recorded_params.append(p)
        if "photon.komoot.io" in url:
            return FakeResponse(200, {
                "features": [
                    _photon_feature(6001, "Taveuni Ferry", 0.0, -179.8, city="Fiji", country="Fiji"),
                ]
            })
        return FakeResponse(500)

    assert geocode_mod._bounding_box(0.0, 179.9, 50.0) is None, "Antimeridian crossing must omit bbox"
    assert geocode_mod._bounding_box(0.0, -179.9, 50.0) is None, "Negative antimeridian crossing must omit bbox"

    async with make_client() as client:
        with patch("httpx.AsyncClient", lambda *a, **kw: MockAsyncClient(handler)):
            r_anti = await client.get("/geocode/search", params={"q": "Ferry", "lat": 0.0, "lon": 179.9, "radius_km": 50.0})
            assert r_anti.status_code == 200, r_anti.text
            assert r_anti.headers.get("x-geocode-scope") == "local"
            items = r_anti.json()
            assert len(items) == 1
            assert items[0]["scope"] == "local"
            assert items[0]["distance_km"] <= 50.0
            assert "bbox" not in recorded_params[0], "Phase 1 must omit bbox when crossing antimeridian"

            # Zero-width characters only -> 422
            for bad_q in ("\u200b\u200b\ufeff\u2060", " \u200b \u200c "):
                r_zw = await client.get("/geocode/search", params={"q": bad_q})
                assert r_zw.status_code == 422, f"Expected 422 for zero-width q={bad_q!r}, got {r_zw.status_code}"

            # Embedded newline/tab collapses to space rather than joining words
            r_nl = await client.get("/geocode/search", params={"q": "Air\nport\tFerry"})
            assert r_nl.status_code == 200, r_nl.text
            assert recorded_params[-1].get("q") == "Air port Ferry"

    print("[PASS] Antimeridian 50km local search & zero-width/newline query sanitization verified", flush=True)


async def run_all():
    print("================ RUNNING GEOCODE 50KM RADIUS & PERF TESTS (M2) ================", flush=True)
    await test_local_airport_within_50km_single_phase_and_headers()
    await test_out_of_radius_eiffel_tower_falls_back_to_global()
    await test_geocode_validation_uncentered_compat_and_polar_bbox()
    await test_limit_slicing_and_005_deg_cache_bucketing()
    await test_warm_cached_search_latency_p95_under_5ms()
    await test_antimeridian_bbox_omission_and_query_zero_width_sanitization()
    print("\n================ ALL M2 GEOCODE RADIUS & PERF TESTS PASSED ================", flush=True)


if __name__ == "__main__":
    asyncio.run(run_all())
