import os
import sys
import time
from unittest.mock import patch

# Ensure backend root is on python path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app.models.schemas import RouteRequest, RouteResponse
from app.routes.route import (
    decode_polyline,
    decode_flexible_polyline,
    _fetch_tomtom_route,
    _fetch_here_route,
    _fetch_google_route,
    _fetch_osrm_route,
    _haversine,
    _extract_state,
    _is_provider_on_cooldown,
    _mark_provider_exhausted,
    _clear_provider_cooldown,
    get_routing_order,
    get_route,
    clear_route_cache,
)


class FakeResponse:
    def __init__(self, status_code, json_data=None, text=""):
        self.status_code = status_code
        self._json_data = json_data or {}
        self.text = text

    def json(self):
        return self._json_data


class MockClient:
    def __init__(self, handler):
        self.handler = handler

    async def get(self, url, params=None, headers=None, timeout=None):
        return self.handler("GET", url, params, headers, None)

    async def post(self, url, headers=None, json=None, timeout=None):
        return self.handler("POST", url, None, headers, json)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass


def run_coro(coro):
    """Deterministic coroutine runner that avoids Windows IOCP sandbox lockup."""
    stack = [coro]
    val = None
    while stack:
        current = stack[-1]
        try:
            val = current.send(val)
            if hasattr(val, "send"):
                stack.append(val)
                val = None
        except StopIteration as e:
            stack.pop()
            val = e.value
    return val


def test_polyline_decoding():
    print("\n--- Test Polyline Decoding ---", flush=True)
    # 1. Google encoded polyline
    google_enc = "_p~iF~ps|U_ulLnnqC_mqNvxq`@"
    coords = decode_polyline(google_enc)
    assert len(coords) == 3, f"Expected 3 points, got {len(coords)}"
    assert round(coords[0][0], 2) == 38.5
    assert round(coords[0][1], 2) == -120.2
    assert decode_polyline("") == []
    print("[PASS] Google polyline decoded accurately", flush=True)

    # 2. HERE flexible polyline
    here_enc = "BFoz5xJ67i1B1B7PzIhaxL7Y"
    coords_here = decode_flexible_polyline(here_enc)
    assert len(coords_here) == 4, f"Expected 4 points, got {len(coords_here)}"
    assert round(coords_here[0][0], 4) == 50.1023
    assert round(coords_here[0][1], 4) == 8.6982
    assert decode_flexible_polyline("") == []
    assert decode_flexible_polyline("invalid_!@#") == []
    print("[PASS] HERE flexible polyline decoded accurately", flush=True)


def test_state_extraction():
    print("\n--- Test State Extraction & Interstate Detection ---", flush=True)
    assert _extract_state("Connaught Place, New Delhi, Delhi, India") == "delhi"
    assert _extract_state("Cyber City, Gurugram, Haryana, India") == "haryana"
    assert _extract_state("") == ""
    print("[PASS] State extraction verified", flush=True)


def test_cooldown_mechanism():
    print("\n--- Test Circuit-Breaker Cooldown ---", flush=True)
    _clear_provider_cooldown("tomtom")
    assert not _is_provider_on_cooldown("tomtom")
    _mark_provider_exhausted("tomtom", "HTTP 429 Quota Exceeded")
    assert _is_provider_on_cooldown("tomtom")
    _clear_provider_cooldown("tomtom")
    assert not _is_provider_on_cooldown("tomtom")
    print("[PASS] Circuit-breaker cooldown activation and clearing verified", flush=True)


def test_tomtom_success():
    print("\n--- Test TomTom Routing Success ---", flush=True)
    req = RouteRequest(
        from_lat=28.6315, from_lon=77.2167,
        to_lat=28.4986, to_lon=77.0878,
        from_name="Delhi", to_name="Gurugram"
    )

    def handler(method, url, params, headers, body):
        return FakeResponse(200, {
            "routes": [{
                "summary": {"lengthInMeters": 28400, "travelTimeInSeconds": 2400},
                "legs": [{
                    "points": [
                        {"latitude": 28.6315, "longitude": 77.2167},
                        {"latitude": 28.4986, "longitude": 77.0878},
                    ]
                }]
            }]
        })

    client = MockClient(handler)
    with patch("app.routes.route.get_tomtom_key", return_value="fake_tomtom_key"):
        result = run_coro(_fetch_tomtom_route(client, req))
        assert result is not None
        dist_km, dur_min, poly = result
        assert dist_km == 28.4
        assert dur_min == 40
        assert len(poly) == 2
    print("[PASS] TomTom routing parsed length, duration, and coordinates correctly", flush=True)


def test_tomtom_exhaustion_triggers_cooldown():
    print("\n--- Test TomTom Exhaustion Marks Cooldown ---", flush=True)
    _clear_provider_cooldown("tomtom")
    req = RouteRequest(
        from_lat=28.6315, from_lon=77.2167,
        to_lat=28.4986, to_lon=77.0878,
    )

    def handler(method, url, params, headers, body):
        return FakeResponse(429, text="Developer Over Qps / Rate Limit Exceeded")

    client = MockClient(handler)
    with patch("app.routes.route.get_tomtom_key", return_value="fake_tomtom_key"):
        result = run_coro(_fetch_tomtom_route(client, req))
        assert result is None
        assert _is_provider_on_cooldown("tomtom") is True
    _clear_provider_cooldown("tomtom")
    print("[PASS] TomTom HTTP 429 marked provider as exhausted with cooldown", flush=True)


def test_here_success():
    print("\n--- Test HERE Routing Success ---", flush=True)
    req = RouteRequest(
        from_lat=28.6315, from_lon=77.2167,
        to_lat=28.4986, to_lon=77.0878,
    )

    def handler(method, url, params, headers, body):
        return FakeResponse(200, {
            "routes": [{
                "sections": [{
                    "summary": {"length": 25000, "duration": 2100},
                    "polyline": "BFoz5xJ67i1B1B7PzIhaxL7Y"
                }]
            }]
        })

    client = MockClient(handler)
    with patch("app.routes.route.get_here_key", return_value="fake_here_key"):
        result = run_coro(_fetch_here_route(client, req))
        assert result is not None
        dist_km, dur_min, poly = result
        assert dist_km == 25.0
        assert dur_min == 35
        assert len(poly) == 4
    print("[PASS] HERE routing parsed sections, duration, and decoded flexible polyline", flush=True)


def test_here_exhaustion_triggers_cooldown():
    print("\n--- Test HERE Exhaustion Marks Cooldown ---", flush=True)
    _clear_provider_cooldown("here")
    req = RouteRequest(
        from_lat=28.6315, from_lon=77.2167,
        to_lat=28.4986, to_lon=77.0878,
    )

    def handler(method, url, params, headers, body):
        return FakeResponse(403, text='{"title": "Forbidden", "cause": "Quota exceeded"}')

    client = MockClient(handler)
    with patch("app.routes.route.get_here_key", return_value="fake_here_key"):
        result = run_coro(_fetch_here_route(client, req))
        assert result is None
        assert _is_provider_on_cooldown("here") is True
    _clear_provider_cooldown("here")
    print("[PASS] HERE HTTP 403 quota exhaustion marked provider with cooldown", flush=True)


def test_failover_tomtom_exhausted_to_here():
    print("\n--- Test Failover: TomTom Exhausted -> HERE Overtakes ---", flush=True)
    clear_route_cache()
    _clear_provider_cooldown("tomtom")
    _clear_provider_cooldown("here")

    req = RouteRequest(
        from_lat=28.6315, from_lon=77.2167,
        to_lat=28.4986, to_lon=77.0878,
        from_name="Connaught Place, New Delhi, Delhi, India",
        to_name="Cyber City, Gurugram, Haryana, India"
    )

    def handler(method, url, params, headers, body):
        url_str = str(url)
        if "api.tomtom.com" in url_str:
            return FakeResponse(429, text="Developer Over Rate")
        if "router.hereapi.com" in url_str:
            return FakeResponse(200, {
                "routes": [{
                    "sections": [{
                        "summary": {"length": 26500, "duration": 2280},
                        "polyline": "BFoz5xJ67i1B1B7PzIhaxL7Y"
                    }]
                }]
            })
        return FakeResponse(404)

    mock_client_factory = lambda *args, **kwargs: MockClient(handler)

    with patch("app.routes.route.httpx.AsyncClient", mock_client_factory), \
         patch("app.routes.route.get_tomtom_key", return_value="fake_tomtom_key"), \
         patch("app.routes.route.get_here_key", return_value="fake_here_key"):

        res = run_coro(get_route(req))
        assert res.provider == "here", f"Expected provider 'here', got {res.provider}"
        assert res.distance_km == 26.5
        assert res.duration_min == 38
        assert res.is_interstate is True
        assert _is_provider_on_cooldown("tomtom") is True
    print("[PASS] Resilient failover confirmed: TomTom exhausted (429) -> HERE seamlessly overtook!", flush=True)


def test_failover_both_exhausted_to_haversine():
    print("\n--- Test Failover: Both Exhausted -> Haversine Degraded Fallback ---", flush=True)
    clear_route_cache()
    _clear_provider_cooldown("tomtom")
    _clear_provider_cooldown("here")

    req = RouteRequest(
        from_lat=28.6315, from_lon=77.2167,
        to_lat=28.4986, to_lon=77.0878,
    )

    def handler(method, url, params, headers, body):
        return FakeResponse(500, text="Service Unavailable")

    mock_client_factory = lambda *args, **kwargs: MockClient(handler)

    with patch("app.routes.route.httpx.AsyncClient", mock_client_factory), \
         patch("app.routes.route.get_tomtom_key", return_value="fake_tomtom_key"), \
         patch("app.routes.route.get_here_key", return_value="fake_here_key"):

        res = run_coro(get_route(req))
        assert res.provider == "haversine"
        assert res.distance_km > 0
        assert res.duration_min > 0
        assert len(res.polyline) == 2
    print("[PASS] Degraded fallback: Haversine safely resolved route when all external servers fail", flush=True)


def test_flexible_polyline_3d_and_edge_cases():
    print("\n--- Test Flexible Polyline 3D & Edge Cases ---", flush=True)
    # 3D polyline with level/elevation dimension
    enc_3d = "Bx4BmW23B0nyxx1yqg1T"
    coords = decode_flexible_polyline(enc_3d)
    assert len(coords) == 1, f"Expected 1 point, got {len(coords)}"
    assert round(coords[0][0], 1) == 35.5
    assert round(coords[0][1], 1) == 89.1

    # Truncated or incomplete string should not crash and return empty or partial valid
    assert decode_flexible_polyline("B") == []
    assert decode_flexible_polyline("B!") == []
    print("[PASS] Flexible polyline 3D and edge cases verified", flush=True)


def test_tomtom_401_auth_exhaustion():
    print("\n--- Test TomTom 401 Unauthorized Triggers Cooldown ---", flush=True)
    _clear_provider_cooldown("tomtom")
    req = RouteRequest(
        from_lat=28.6315, from_lon=77.2167,
        to_lat=28.4986, to_lon=77.0878,
    )

    def handler(method, url, params, headers, body):
        return FakeResponse(401, text="Forbidden: Invalid or expired API Key")

    client = MockClient(handler)
    with patch("app.routes.route.get_tomtom_key", return_value="bad_tomtom_key"):
        result = run_coro(_fetch_tomtom_route(client, req))
        assert result is None
        assert _is_provider_on_cooldown("tomtom") is True
    _clear_provider_cooldown("tomtom")
    print("[PASS] TomTom HTTP 401 properly trips circuit breaker cooldown", flush=True)


def test_provider_cooldown_cleared_on_recovery():
    print("\n--- Test Provider Cooldown Cleared on Success ---", flush=True)
    _mark_provider_exhausted("tomtom", "Forced initial cooldown")
    assert _is_provider_on_cooldown("tomtom") is True

    # Simulate cooldown expiry by advancing expiration to the past
    from app.routes.route import _provider_cooldowns
    _provider_cooldowns["tomtom"] = time.time() - 1.0
    assert not _is_provider_on_cooldown("tomtom")

    req = RouteRequest(
        from_lat=28.6315, from_lon=77.2167,
        to_lat=28.4986, to_lon=77.0878,
    )

    def handler(method, url, params, headers, body):
        return FakeResponse(200, {
            "routes": [{
                "summary": {"lengthInMeters": 15000, "travelTimeInSeconds": 1200},
                "legs": [{"points": [{"latitude": 28.6315, "longitude": 77.2167}]}]
            }]
        })

    client = MockClient(handler)
    with patch("app.routes.route.get_tomtom_key", return_value="valid_key"):
        result = run_coro(_fetch_tomtom_route(client, req))
        assert result is not None
        assert "tomtom" not in _provider_cooldowns  # explicitly cleared
    print("[PASS] Cooldown correctly cleared from tracker on recovery", flush=True)


def test_osrm_cooldown_on_all_mirrors_exhausted():
    print("\n--- Test OSRM Cooldown on All Mirrors Exhausted ---", flush=True)
    _clear_provider_cooldown("osrm")
    req = RouteRequest(
        from_lat=28.6315, from_lon=77.2167,
        to_lat=28.4986, to_lon=77.0878,
    )

    def handler(method, url, params, headers, body):
        return FakeResponse(429, text="Rate limit exceeded")

    client = MockClient(handler)
    result = run_coro(_fetch_osrm_route(client, req))
    assert result is None
    assert _is_provider_on_cooldown("osrm") is True
    _clear_provider_cooldown("osrm")
    print("[PASS] OSRM mirrors exhaustion trips OSRM circuit breaker", flush=True)


def test_full_failover_chain_cascading():
    print("\n--- Test Full Cascading Failover: TomTom -> HERE -> Google -> OSRM ---", flush=True)
    clear_route_cache()
    _clear_provider_cooldown("tomtom")
    _clear_provider_cooldown("here")
    _clear_provider_cooldown("google")
    _clear_provider_cooldown("osrm")

    req = RouteRequest(
        from_lat=28.6315, from_lon=77.2167,
        to_lat=28.4986, to_lon=77.0878,
    )

    # TomTom 429 -> HERE 403 -> Google 429 -> OSRM 200
    def handler(method, url, params, headers, body):
        url_str = str(url)
        if "api.tomtom.com" in url_str:
            return FakeResponse(429, text="TomTom QPS Exceeded")
        if "router.hereapi.com" in url_str:
            return FakeResponse(403, text="HERE Quota Exceeded")
        if "routes.googleapis.com" in url_str or "googleapis.com" in url_str:
            return FakeResponse(429, text="Google Over Rate")
        if "project-osrm.org" in url_str or "openstreetmap.de" in url_str:
            return FakeResponse(200, {
                "code": "Ok",
                "routes": [{
                    "distance": 31200,
                    "duration": 2500,
                    "geometry": {
                        "coordinates": [[77.2167, 28.6315], [77.0878, 28.4986]]
                    }
                }]
            })
        return FakeResponse(500)

    mock_client_factory = lambda *args, **kwargs: MockClient(handler)

    with patch("app.routes.route.httpx.AsyncClient", mock_client_factory), \
         patch("app.routes.route.get_tomtom_key", return_value="fake_tomtom_key"), \
         patch("app.routes.route.get_here_key", return_value="fake_here_key"), \
         patch("app.routes.route.get_google_maps_key", return_value="fake_google_key"):

        res = run_coro(get_route(req))
        assert res.provider == "osrm", f"Expected provider 'osrm', got {res.provider}"
        assert res.distance_km == 31.2
        assert res.duration_min == 42
        assert _is_provider_on_cooldown("tomtom") is True
        assert _is_provider_on_cooldown("here") is True
        assert _is_provider_on_cooldown("google") is True
        assert not _is_provider_on_cooldown("osrm")
    print("[PASS] Full cascading failover validated through 4 layers down to OSRM!", flush=True)


def test_provider_order_preference():
    print("\n--- Test Configurable Provider Order Preference ---", flush=True)
    with patch.dict(os.environ, {"ROUTING_PROVIDER_ORDER": "here,tomtom"}):
        order = get_routing_order()
        assert order[0] == "here"
        assert order[1] == "tomtom"
        assert "google" in order
        assert "osrm" in order
    print("[PASS] Custom provider ordering respected", flush=True)


def run_all():
    print("================ RUNNING ROUTING FAILOVER TESTS ================", flush=True)
    test_polyline_decoding()
    test_flexible_polyline_3d_and_edge_cases()
    test_state_extraction()
    test_cooldown_mechanism()
    test_tomtom_success()
    test_tomtom_exhaustion_triggers_cooldown()
    test_tomtom_401_auth_exhaustion()
    test_here_success()
    test_here_exhaustion_triggers_cooldown()
    test_failover_tomtom_exhausted_to_here()
    test_provider_cooldown_cleared_on_recovery()
    test_osrm_cooldown_on_all_mirrors_exhausted()
    test_full_failover_chain_cascading()
    test_failover_both_exhausted_to_haversine()
    test_provider_order_preference()
    print("\n================ ALL ROUTING FAILOVER TESTS PASSED ================", flush=True)


if __name__ == "__main__":
    run_all()


