import os
import sys
from unittest.mock import patch

os.environ.setdefault("DISABLE_SEARCH_LOGGING", "1")
os.environ.setdefault("SESSION_SECRET", "test_session_secret_hmac_32_bytes_seed")
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "test_service_key")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from starlette.requests import Request
from app.graphql_schema import schema
from app.routes.auth import _make_token
from app.routes.route import _clear_provider_cooldown, clear_route_cache


class FakeResponse:
    def __init__(self, status_code, json_data=None, text=""):
        self.status_code = status_code
        self._json_data = json_data if json_data is not None else {}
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
    """Deterministic coroutine runner compatible with Windows sandbox."""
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


def make_request(headers: dict[str, str] | None = None) -> Request:
    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1"))
        for k, v in (headers or {}).items()
    ]
    return Request({"type": "http", "method": "POST", "path": "/graphql", "headers": raw_headers})


TRIP_SEARCH_QUERY = """
query TripSearch($input: TripSearchInput!, $includePolyline: Boolean!) {
  tripSearch(input: $input) {
    route {
      distanceKm
      durationMin
      isInterstate
      provider
      polyline @include(if: $includePolyline)
    }
    rides {
      id
      service
      type
      estimatedTime
      estimatedPrice
      distance
      ecoFriendly
      isPublic
      operator
      isEstimate
      fareNote
      redirectUrl
      redirectLabel
    }
    transitSummary {
      inChennaiCoverage
      fastestPublicMode
      nearestMetroOrigin { stationId name lines walkKm walkMin nextDeparture waitMin headwayMin isInterchange }
      nearestMetroDest { stationId name lines walkKm walkMin nextDeparture waitMin headwayMin isInterchange }
      metroCorridorStations { stationId name lines lat lon isInterchange }
      upcomingBus { routeNumber routeName fromStop toStop walkFromKm walkFromMin nextDeparture waitMin headwayMin }
      busOnly { mode label available totalEtaMin walkMin waitMin rideMin transferMin fare summary unavailableReason }
      metroOnly { mode label available totalEtaMin walkMin waitMin rideMin transferMin fare summary unavailableReason }
      busPlusMetro { mode label available totalEtaMin walkMin waitMin rideMin transferMin fare summary feederBusRoute transferStation unavailableReason }
    }
  }
}
"""

BOOKINGS_QUERY = """
query MyBookings($userId: String) {
  bookings(userId: $userId) {
    id
    userId
    fromLocation
    toLocation
    service
    rideType
    price
    distance
    duration
    status
  }
}
"""

CREATE_BOOKING_MUTATION = """
mutation CreateBooking($input: CreateBookingInput!) {
  createBooking(input: $input) {
    id
    userId
    fromLocation
    toLocation
    service
    rideType
    price
    distance
    duration
    status
  }
}
"""

CANCEL_BOOKING_MUTATION = """
mutation CancelBooking($bookingId: String!) {
  cancelBooking(bookingId: $bookingId) {
    id
    userId
    status
  }
}
"""


def test_graphql_trip_search_with_and_without_polyline():
    print("\n--- Test GraphQL tripSearch Query (@include polyline) ---", flush=True)
    clear_route_cache()
    _clear_provider_cooldown("tomtom")
    _clear_provider_cooldown("here")
    _clear_provider_cooldown("google")
    _clear_provider_cooldown("osrm")

    def handler(method, url, params, headers, body):
        if "router.hereapi.com" in str(url):
            return FakeResponse(200, {
                "routes": [{
                    "sections": [{
                        "summary": {"length": 18500, "duration": 1500},
                        "polyline": "BFoz5xJ67i1B1B7PzIhaxL7Y",
                    }]
                }]
            })
        return FakeResponse(404)

    mock_factory = lambda *args, **kwargs: MockClient(handler)
    variables = {
        "input": {
            "fromLocation": "Chennai Central, Tamil Nadu, India",
            "toLocation": "Chennai Airport, Tamil Nadu, India",
            "fromLat": 13.0827,
            "fromLon": 80.2707,
            "toLat": 12.9816,
            "toLon": 80.1637,
        },
        "includePolyline": True,
    }

    with patch("app.routes.route.httpx.AsyncClient", mock_factory), \
         patch("app.routes.route.get_tomtom_key", return_value=""), \
         patch("app.routes.route.get_here_key", return_value="fake_here_key"), \
         patch("app.routes.route.get_google_maps_key", return_value=""):
        res_with = run_coro(schema.execute(TRIP_SEARCH_QUERY, variable_values=variables))
        assert res_with.errors is None, f"Unexpected errors: {res_with.errors}"
        data = res_with.data["tripSearch"]
        assert data["route"]["provider"] == "here"
        assert data["route"]["distanceKm"] == 18.5
        assert len(data["route"]["polyline"]) == 4
        assert len(data["rides"]) == 9
        assert data["transitSummary"] is not None
        assert data["transitSummary"]["inChennaiCoverage"] is True
        assert data["transitSummary"]["metroOnly"]["available"] is True
        assert len(data["transitSummary"]["metroCorridorStations"]) == 41
        for ride in data["rides"]:
            assert ride["operator"]
            assert ride["isEstimate"] is True
            assert ride["fareNote"]
            assert ride["redirectUrl"].startswith("https://")
            assert ride["redirectLabel"]

        # Now omit polyline via @include(if: false)
        variables["includePolyline"] = False
        res_without = run_coro(schema.execute(TRIP_SEARCH_QUERY, variable_values=variables))
        assert res_without.errors is None
        assert "polyline" not in res_without.data["tripSearch"]["route"]
        assert len(res_without.data["tripSearch"]["rides"]) == 9
        assert res_without.data["tripSearch"]["transitSummary"] is not None
        assert res_without.data["tripSearch"]["transitSummary"]["metroOnly"]["available"] is True

    print("[PASS] GraphQL tripSearch returns combined route + rides + transitSummary and respects @include(if: $includePolyline)", flush=True)


def test_graphql_bookings_auth_and_idor():
    print("\n--- Test GraphQL bookings Query & IDOR Defense ---", flush=True)
    token = _make_token("usr_gql_1")

    # 1. Guest returns []
    guest_res = run_coro(
        schema.execute(
            BOOKINGS_QUERY,
            variable_values={"userId": "guest"},
            context_value={"request": make_request({"X-User-Id": "guest"})},
        )
    )
    assert guest_res.errors is None
    assert guest_res.data["bookings"] == []

    # 2. Unauthenticated non-guest rejected
    unauth_res = run_coro(
        schema.execute(
            BOOKINGS_QUERY,
            variable_values={"userId": "usr_victim"},
            context_value={"request": make_request({"X-User-Id": "usr_victim"})},
        )
    )
    assert unauth_res.errors is not None

    # 3. Spoofed X-User-Id with valid attacker token rejected
    spoof_res = run_coro(
        schema.execute(
            BOOKINGS_QUERY,
            variable_values={"userId": "usr_victim"},
            context_value={"request": make_request({"X-User-Id": "usr_victim", "Authorization": f"Bearer {token}"})},
        )
    )
    assert spoof_res.errors is not None

    # 4. Authenticated owner fetch succeeds
    def handler(method, url, params, headers, body):
        return FakeResponse(200, [{
            "id": "bk-101",
            "user_id": "usr_gql_1",
            "from_location": "Central",
            "to_location": "Airport",
            "service": "Uber",
            "ride_type": "UberX",
            "price": 246.0,
            "distance": 18.0,
            "duration": 31,
            "status": "scheduled",
        }])

    with patch("app.routes.bookings.httpx.AsyncClient", lambda *a, **kw: MockClient(handler)):
        ok_res = run_coro(
            schema.execute(
                BOOKINGS_QUERY,
                variable_values={"userId": "usr_gql_1"},
                context_value={"request": make_request({"X-User-Id": "usr_gql_1", "Authorization": f"Bearer {token}"})},
            )
        )
        assert ok_res.errors is None, f"Unexpected errors: {ok_res.errors}"
        assert len(ok_res.data["bookings"]) == 1
        assert ok_res.data["bookings"][0]["id"] == "bk-101"

    print("[PASS] GraphQL bookings query enforces auth/IDOR and returns typed bookings", flush=True)


def test_graphql_create_booking_mutation():
    print("\n--- Test GraphQL createBooking Mutation ---", flush=True)
    token = _make_token("usr_gql_1")

    def handler(method, url, params, headers, body):
        return FakeResponse(201, [body])

    variables = {
        "input": {
            "userId": "usr_gql_1",
            "fromLocation": "Velachery",
            "toLocation": "Tidel Park",
            "service": "Rapido",
            "rideType": "Bike",
            "price": 64.0,
            "distance": 7.0,
            "duration": 11,
            "status": "scheduled",
        }
    }

    with patch("app.routes.bookings.httpx.AsyncClient", lambda *a, **kw: MockClient(handler)):
        res = run_coro(
            schema.execute(
                CREATE_BOOKING_MUTATION,
                variable_values=variables,
                context_value={"request": make_request({"X-User-Id": "usr_gql_1", "Authorization": f"Bearer {token}"})},
            )
        )
        assert res.errors is None, f"Unexpected errors: {res.errors}"
        created = res.data["createBooking"]
        assert created["userId"] == "usr_gql_1"
        assert created["service"] == "Rapido"
        assert created["id"]

        # Mismatched user_id must fail
        bad_vars = {"input": {**variables["input"], "userId": "usr_other"}}
        bad_res = run_coro(
            schema.execute(
                CREATE_BOOKING_MUTATION,
                variable_values=bad_vars,
                context_value={"request": make_request({"X-User-Id": "usr_gql_1", "Authorization": f"Bearer {token}"})},
            )
        )
        assert bad_res.errors is not None

    print("[PASS] GraphQL createBooking mutation persists and rejects cross-user writes", flush=True)


def test_graphql_cancel_booking_mutation():
    print("\n--- Test GraphQL cancelBooking Mutation & IDOR Defense ---", flush=True)
    owner_token = _make_token("usr_gql_owner")
    attacker_token = _make_token("usr_gql_attacker")

    booking_row = {
        "id": "bk-cancel-1",
        "user_id": "usr_gql_owner",
        "from_location": "Guindy",
        "to_location": "Tidel Park",
        "service": "Uber",
        "ride_type": "Uber Go",
        "price": 145.0,
        "distance": 8.2,
        "duration": 20,
        "status": "scheduled",
    }

    class CancelMockClient(MockClient):
        async def patch(self, url, params=None, headers=None, json=None, timeout=None):
            return self.handler("PATCH", url, params, headers, json)

    def handler(method, url, params, headers, body):
        if method == "GET":
            return FakeResponse(200, [dict(booking_row)])
        if method == "PATCH":
            updated = {**booking_row, **(body or {})}
            return FakeResponse(200, [updated])
        return FakeResponse(404)

    with patch("app.routes.bookings.httpx.AsyncClient", lambda *a, **kw: CancelMockClient(handler)):
        # 1. Unauthenticated must fail
        unauth_res = run_coro(
            schema.execute(
                CANCEL_BOOKING_MUTATION,
                variable_values={"bookingId": "bk-cancel-1"},
                context_value={"request": make_request({})},
            )
        )
        assert unauth_res.errors is not None

        # 2. Attacker cannot cancel owner's booking
        idor_res = run_coro(
            schema.execute(
                CANCEL_BOOKING_MUTATION,
                variable_values={"bookingId": "bk-cancel-1"},
                context_value={"request": make_request({"Authorization": f"Bearer {attacker_token}"})},
            )
        )
        assert idor_res.errors is not None

        # 3. Owner cancels successfully
        ok_res = run_coro(
            schema.execute(
                CANCEL_BOOKING_MUTATION,
                variable_values={"bookingId": "bk-cancel-1"},
                context_value={"request": make_request({"Authorization": f"Bearer {owner_token}"})},
            )
        )
        assert ok_res.errors is None, f"Unexpected errors: {ok_res.errors}"
        assert ok_res.data["cancelBooking"]["id"] == "bk-cancel-1"
        assert ok_res.data["cancelBooking"]["status"] == "canceled"

    print("[PASS] GraphQL cancelBooking mutation enforces ownership and cancels booking", flush=True)


def test_fastapi_mounts_graphql():
    print("\n--- Test FastAPI App Mounts /graphql ---", flush=True)
    from main import app
    paths = {r.path for r in app.routes}
    assert "/graphql" in paths, f"Expected /graphql route in {paths}"
    print("[PASS] FastAPI app exposes /graphql endpoint", flush=True)


def run_all():
    print("================ RUNNING GRAPHQL TESTS ================", flush=True)
    test_graphql_trip_search_with_and_without_polyline()
    test_graphql_bookings_auth_and_idor()
    test_graphql_create_booking_mutation()
    test_graphql_cancel_booking_mutation()
    test_fastapi_mounts_graphql()
    print("\n================ ALL GRAPHQL TESTS PASSED ================", flush=True)


if __name__ == "__main__":
    run_all()
