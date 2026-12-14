"""Tests for Chennai MTC static GTFS query engine, REST endpoint, GraphQL busRoutes, and concurrency."""

import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

os.environ.setdefault("DISABLE_SEARCH_LOGGING", "1")
os.environ.setdefault("SESSION_SECRET", "test_session_secret_hmac_32_bytes_seed")
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "test_service_key")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import httpx
from main import app
from app.chennai_gtfs import find_chennai_bus_routes
from app.graphql_schema import schema
from app.models.schemas import SearchRequest
from app.routes.rides import compute_ride_options

_IST = timezone(timedelta(hours=5, minutes=30))


def test_chennai_direct_and_transfer_bus_routes():
    print("\n--- Test Chennai MTC GTFS Direct & 1-Transfer Routes ---", flush=True)
    daytime_ist = datetime(2026, 12, 15, 9, 30, tzinfo=_IST)

    direct = find_chennai_bus_routes(13.0827, 80.2707, 13.0418, 80.2341, now_ist=daytime_ist)
    assert len(direct) >= 1, "Expected Chennai Central -> T. Nagar MTC bus routes"
    first = direct[0]
    assert first["route_number"]
    assert first["from_stop"] and first["to_stop"]
    assert first["stop_count"] >= 2
    assert len(first["stops"]) == first["stop_count"]
    assert first["fare"] >= 5.0
    assert first["wait_min"] >= 0

    # Non-Chennai coords should return [] immediately
    delhi = find_chennai_bus_routes(28.6315, 77.2167, 28.5562, 77.1000, now_ist=daytime_ist)
    assert delhi == [], f"Expected empty list outside Chennai, got {delhi}"

    # 1-transfer fallback check (Adyar -> Airport)
    adyar_airport = find_chennai_bus_routes(13.0012, 80.2565, 12.9816, 80.1637, now_ist=daytime_ist)
    assert len(adyar_airport) >= 1, "Expected Adyar -> Airport route (direct or 1-transfer)"
    print(f"[PASS] Direct ({len(direct)} routes) & Adyar->Airport ({adyar_airport[0]['route_number']}) verified", flush=True)


def test_compute_ride_options_enriches_chennai_bus():
    print("\n--- Test compute_ride_options Enriches Chennai Bus Card ---", flush=True)
    payload = SearchRequest(
        from_location="Chennai Central, Chennai",
        to_location="T. Nagar, Chennai",
        from_lat=13.0827,
        from_lon=80.2707,
        to_lat=13.0418,
        to_lon=80.2341,
    )
    opts = compute_ride_options(payload, distance_km=7.2, duration_min=22)
    bus_opt = next((o for o in opts if o.service == "Bus"), None)
    assert bus_opt is not None
    assert "MTC" in bus_opt.type
    assert "stops" in bus_opt.fare_note
    assert bus_opt.operator == "MTC Bus"
    print(f"[PASS] Bus card enriched: type={bus_opt.type}, note={bus_opt.fare_note}", flush=True)


async def test_transit_endpoint_and_graphql_concurrent_isolation():
    print("\n--- Test REST /transit/chennai/bus-routes & GraphQL Concurrent Isolation ---", flush=True)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        r_chennai, r_delhi = await asyncio.gather(
            client.get(
                "/transit/chennai/bus-routes",
                params={"from_lat": 13.0827, "from_lon": 80.2707, "to_lat": 13.0418, "to_lon": 80.2341},
            ),
            client.get(
                "/transit/chennai/bus-routes",
                params={"from_lat": 28.6315, "from_lon": 77.2167, "to_lat": 28.5562, "to_lon": 77.1000},
            ),
        )
        assert r_chennai.status_code == 200
        assert r_delhi.status_code == 200
        chennai_data = r_chennai.json()
        delhi_data = r_delhi.json()
        assert len(chennai_data) >= 1
        assert delhi_data == []

    # GraphQL tripSearch with busRoutes
    query = """
    query TripSearch($input: TripSearchInput!, $includePolyline: Boolean!) {
      tripSearch(input: $input) {
        route {
          distanceKm
          polyline @include(if: $includePolyline)
        }
        rides { id service type fareNote }
        busRoutes {
          routeNumber
          fromStop
          toStop
          stopCount
          stops { stopId name lat lon offsetMin }
        }
      }
    }
    """
    with patch("app.graphql_schema.get_route") as mock_route:
        from app.models.schemas import RouteResponse

        async def fake_route(req):
            return RouteResponse(
                distance_km=7.2,
                duration_min=22,
                polyline=[[req.from_lat, req.from_lon], [req.to_lat, req.to_lon]],
                is_interstate=False,
                provider="osrm",
            )

        mock_route.side_effect = fake_route
        res_a, res_b = await asyncio.gather(
            schema.execute(
                query,
                variable_values={
                    "input": {
                        "fromLocation": "Chennai Central, Chennai",
                        "toLocation": "T. Nagar, Chennai",
                        "fromLat": 13.0827,
                        "fromLon": 80.2707,
                        "toLat": 13.0418,
                        "toLon": 80.2341,
                    },
                    "includePolyline": False,
                },
            ),
            schema.execute(
                query,
                variable_values={
                    "input": {
                        "fromLocation": "Connaught Place, Delhi",
                        "toLocation": "Airport, Delhi",
                        "fromLat": 28.6315,
                        "fromLon": 77.2167,
                        "toLat": 28.5562,
                        "toLon": 77.1000,
                    },
                    "includePolyline": False,
                },
            ),
        )
        assert res_a.errors is None and res_b.errors is None
        assert len(res_a.data["tripSearch"]["busRoutes"]) >= 1
        assert res_b.data["tripSearch"]["busRoutes"] == []

    print("[PASS] REST endpoint & concurrent GraphQL busRoutes isolation verified", flush=True)


if __name__ == "__main__":
    test_chennai_direct_and_transfer_bus_routes()
    test_compute_ride_options_enriches_chennai_bus()
    asyncio.run(test_transit_endpoint_and_graphql_concurrent_isolation())
    print("\n================ ALL CHENNAI GTFS TESTS PASSED ================", flush=True)
