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
from app.chennai_gtfs import find_chennai_bus_routes, find_next_upcoming_bus_at_stop
from app.chennai_metro import (
    compute_chennai_transit_summary,
    find_metro_path,
    find_nearest_metro_station,
    get_metro_corridor_stations,
)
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


def test_cmrl_metro_corridors_and_historical_calendar():
    print("\n--- Test CMRL Metro Corridors, Nearest Station & Historical Calendar ---", flush=True)
    stations = get_metro_corridor_stations()
    assert len(stations) == 41, f"Expected 41 physical CMRL stations, got {len(stations)}"
    blue_count = sum(1 for s in stations if "Blue" in s.lines)
    green_count = sum(1 for s in stations if "Green" in s.lines)
    interchanges = [s.name for s in stations if s.is_interchange]
    assert blue_count == 26, f"Expected 26 Blue Line stations, got {blue_count}"
    assert green_count == 17, f"Expected 17 Green Line stations, got {green_count}"
    assert set(interchanges) == {"Central Metro", "Alandur"}, f"Unexpected interchanges: {interchanges}"

    # Verify both weekday and Sunday (expired 2021 calendar) yield non-empty departures
    weekday_ist = datetime(2026, 12, 15, 9, 30, tzinfo=_IST)
    sunday_ist = datetime(2026, 12, 20, 9, 30, tzinfo=_IST)  # Sunday
    for dt in (weekday_ist, sunday_ist):
        st = find_nearest_metro_station(13.0827, 80.2707, now_ist=dt)
        assert st is not None
        assert st.station_id == "104"
        assert st.next_departure is not None, f"Missing departure on {dt.strftime('%A')}"
        assert st.wait_min is not None and st.wait_min >= 0

    # Direct Blue Line & Green->Blue interchange path
    direct_path = find_metro_path("104", "117", now_ist=weekday_ist)
    assert direct_path is not None and direct_path["ride_min"] > 0 and direct_path["fare"] >= 10.0

    # Anna Nagar East (Green 207) -> Saidapet (Blue 111) requires interchange (Central or Alandur)
    xfer_path = find_metro_path("207", "111", now_ist=weekday_ist)
    assert xfer_path is not None
    assert xfer_path["transfer_min"] == 5
    assert xfer_path["transfer_station"] in ("Central Metro", "Alandur")
    print(f"[PASS] CMRL 41 stations, historical calendar, & interchange ({xfer_path['transfer_station']}) verified", flush=True)


def test_chennai_transit_summary_modes_and_constraints():
    print("\n--- Test Transit Summary: Bus-Only, Metro-Only, Bus+Metro & Constraints ---", flush=True)
    daytime_ist = datetime(2026, 12, 15, 9, 30, tzinfo=_IST)

    # 1. Central -> Airport (both within walk radius of Metro & MTC bus)
    s1 = compute_chennai_transit_summary(
        13.0815, 80.2730, 12.9810, 80.1643,
        from_name="Central Metro, Chennai", to_name="Chennai Airport, Chennai",
        now_ist=daytime_ist,
    )
    assert s1.in_chennai_coverage is True
    assert s1.nearest_metro_origin and s1.nearest_metro_origin.station_id == "104"
    assert s1.nearest_metro_dest and s1.nearest_metro_dest.station_id == "117"
    assert s1.metro_only.available is True and (s1.metro_only.total_eta_min or 0) > 0
    assert s1.bus_only.available is True and (s1.bus_only.total_eta_min or 0) > 0
    assert s1.upcoming_bus is not None and s1.upcoming_bus.route_number
    assert s1.fastest_public_mode in ("bus_only", "metro_only", "bus_plus_metro")

    # 2. Same-station mapping -> metro_only unavailable
    s_same = compute_chennai_transit_summary(
        13.0815, 80.2730, 13.0827, 80.2707,
        from_name="Central Gate 1", to_name="Central Gate 2",
        now_ist=daytime_ist,
    )
    assert s_same.metro_only.available is False
    assert "same nearest metro station" in (s_same.metro_only.unavailable_reason or "").lower()

    # 3. Outside 2.5 km walk radius on origin (Sholinganallur OMR -> Guindy) -> metro_only unavailable, bus_plus_metro available
    s_omr = compute_chennai_transit_summary(
        12.9010, 80.2279, 13.0091, 80.2130,
        from_name="Sholinganallur, Chennai", to_name="Guindy, Chennai",
        now_ist=daytime_ist,
    )
    assert s_omr.in_chennai_coverage is True
    assert s_omr.metro_only.available is False
    assert "2.5 km" in (s_omr.metro_only.unavailable_reason or "")
    assert s_omr.bus_plus_metro.available is True
    assert s_omr.bus_plus_metro.feeder_bus_route
    assert s_omr.upcoming_bus is not None

    # 4. Non-Chennai intra-city (Delhi) -> city-level bus_only & metro_only, bus_plus_metro unavailable
    s_delhi = compute_chennai_transit_summary(
        28.6315, 77.2167, 28.5562, 77.1000,
        from_name="Connaught Place, Delhi", to_name="Airport, Delhi",
        distance_km=18.0,
        now_ist=daytime_ist,
    )
    assert s_delhi.in_chennai_coverage is False
    assert s_delhi.bus_only.available is True and s_delhi.metro_only.available is True
    assert s_delhi.bus_plus_metro.available is False

    # 5. Interstate -> all 3 unavailable
    s_inter = compute_chennai_transit_summary(
        13.0827, 80.2707, 12.9716, 77.5946,
        from_name="Chennai, Tamil Nadu", to_name="Bengaluru, Karnataka",
        distance_km=345.0,
        is_interstate=True,
        now_ist=daytime_ist,
    )
    assert s_inter.in_chennai_coverage is False
    assert not s_inter.bus_only.available and not s_inter.metro_only.available and not s_inter.bus_plus_metro.available

    # 6. Upcoming bus fallback check near stop
    up_bus = find_next_upcoming_bus_at_stop(13.0827, 80.2707, now_ist=daytime_ist, radius_km=1.5)
    assert up_bus is not None and up_bus["route_number"]
    print("[PASS] Transit summary rules (Chennai, walk>2.5km, same-station, non-Chennai, interstate) verified", flush=True)


def test_chennai_bus_ranking_prefers_soonest_over_evening_trip():
    print("\n--- Regression Test: Chennai Bus Ranking Does Not Pick 10-Hour-Away Evening Bus at 09:15 IST ---", flush=True)
    morning_ist = datetime(2026, 12, 15, 9, 15, tzinfo=_IST)
    routes = find_chennai_bus_routes(13.0827, 80.2707, 13.0418, 80.2341, now_ist=morning_ist)
    assert len(routes) >= 2
    assert routes[0]["wait_min"] <= 90, (
        f"Expected an active morning bus with wait <= 90 min, got {routes[0]['route_number']} "
        f"departing at {routes[0]['next_departure']} (wait_min={routes[0]['wait_min']})"
    )
    summary = compute_chennai_transit_summary(
        13.0827, 80.2707, 13.0418, 80.2341,
        from_name="Chennai Central", to_name="T. Nagar",
        now_ist=morning_ist,
    )
    assert summary.bus_only.available is True
    assert (summary.bus_only.total_eta_min or 999) <= 150, (
        f"Expected realistic morning bus_only ETA <= 150 min, got {summary.bus_only.total_eta_min} "
        f"({summary.bus_only.summary}, wait_min={summary.bus_only.wait_min})"
    )
    print(f"[PASS] Morning bus ranking verified: {routes[0]['route_number']} wait={routes[0]['wait_min']}m", flush=True)


async def test_transit_summary_rest_and_graphql():
    print("\n--- Test REST /transit/chennai/summary & GraphQL transitSummary ---", flush=True)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        r_ok = await client.get(
            "/transit/chennai/summary",
            params={"from_lat": 13.0815, "from_lon": 80.2730, "to_lat": 12.9810, "to_lon": 80.1643},
        )
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["in_chennai_coverage"] is True
        assert len(body["metro_corridor_stations"]) == 41
        assert body["metro_only"]["available"] is True

        r_bad = await client.get(
            "/transit/chennai/summary",
            params={"from_lat": 95.0, "from_lon": 80.2730, "to_lat": 12.9810, "to_lon": 80.1643},
        )
        assert r_bad.status_code == 422

    query = """
    query TripSearch($input: TripSearchInput!, $includePolyline: Boolean!) {
      tripSearch(input: $input) {
        route {
          distanceKm
          polyline @include(if: $includePolyline)
        }
        rides { id service type fareNote }
        transitSummary {
          inChennaiCoverage
          fastestPublicMode
          nearestMetroOrigin { stationId name lines walkKm }
          nearestMetroDest { stationId name lines walkKm }
          metroCorridorStations { stationId name lines isInterchange }
          upcomingBus { routeNumber fromStop nextDeparture waitMin }
          busOnly { available totalEtaMin fare summary }
          metroOnly { available totalEtaMin fare summary unavailableReason }
          busPlusMetro { available totalEtaMin fare feederBusRoute transferStation }
        }
      }
    }
    """
    with patch("app.graphql_schema.get_route") as mock_route:
        from app.models.schemas import RouteResponse

        async def fake_route(req):
            return RouteResponse(
                distance_km=18.2,
                duration_min=36,
                polyline=[[req.from_lat, req.from_lon], [req.to_lat, req.to_lon]],
                is_interstate=False,
                provider="osrm",
            )

        mock_route.side_effect = fake_route
        res = await schema.execute(
            query,
            variable_values={
                "input": {
                    "fromLocation": "Chennai Central, Chennai",
                    "toLocation": "Chennai Airport, Chennai",
                    "fromLat": 13.0815,
                    "fromLon": 80.2730,
                    "toLat": 12.9810,
                    "toLon": 80.1643,
                },
                "includePolyline": False,
            },
        )
        assert res.errors is None, f"Unexpected GraphQL errors: {res.errors}"
        ts = res.data["tripSearch"]["transitSummary"]
        assert ts is not None
        assert ts["inChennaiCoverage"] is True
        assert len(ts["metroCorridorStations"]) == 41
        assert ts["metroOnly"]["available"] is True
        assert len(res.data["tripSearch"]["rides"]) == 9
        metro_ride = next(r for r in res.data["tripSearch"]["rides"] if r["service"] == "Metro")
        assert "CMRL" in metro_ride["fareNote"]
    print("[PASS] REST /transit/chennai/summary & GraphQL transitSummary verified", flush=True)


if __name__ == "__main__":
    test_chennai_direct_and_transfer_bus_routes()
    test_compute_ride_options_enriches_chennai_bus()
    test_cmrl_metro_corridors_and_historical_calendar()
    test_chennai_transit_summary_modes_and_constraints()
    test_chennai_bus_ranking_prefers_soonest_over_evening_trip()
    asyncio.run(test_transit_endpoint_and_graphql_concurrent_isolation())
    asyncio.run(test_transit_summary_rest_and_graphql())
    print("\n================ ALL CHENNAI GTFS TESTS PASSED ================", flush=True)
