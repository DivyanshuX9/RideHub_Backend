import asyncio
import inspect
import os
import sys
import time
import hmac
import hashlib
from urllib.parse import urlparse, parse_qs
from unittest.mock import patch

os.environ.setdefault("DISABLE_SEARCH_LOGGING", "1")
os.environ.setdefault("SESSION_SECRET", "test_session_secret_hmac_32_bytes_seed")
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "test_service_key")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import httpx
from fastapi import HTTPException

from main import app
from app.graphql_schema import schema
from app.models.schemas import RouteRequest, SearchRequest, Booking
from app.routes import auth as auth_mod
from app.routes import route as route_mod
from app.routes import rides as rides_mod


class FakeResponse:
    def __init__(self, status_code: int, json_data=None, text: str = "", headers: dict | None = None):
        self.status_code = status_code
        self._json_data = json_data
        if text:
            self.text = text
        elif json_data is not None:
            import json
            self.text = json.dumps(json_data)
        else:
            self.text = ""
        self.headers = headers or {}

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
        if inspect.isawaitable(res):
            return await res
        return res

    async def get(self, url: str, params=None, headers=None, timeout=None):
        return await self.request("GET", url, params=params, headers=headers, timeout=timeout)

    async def post(self, url: str, params=None, headers=None, json=None, data=None, timeout=None):
        return await self.request("POST", url, params=params, headers=headers, json=json, data=data, timeout=timeout)

    async def patch(self, url: str, params=None, headers=None, json=None, timeout=None):
        return await self.request("PATCH", url, params=params, headers=headers, json=json, timeout=timeout)

    async def delete(self, url: str, params=None, headers=None, timeout=None):
        return await self.request("DELETE", url, params=params, headers=headers, timeout=timeout)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def aclose(self):
        return None


def make_asgi_client() -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(transport=transport, base_url="http://test")


def _clear_all_caches_and_cooldowns():
    if hasattr(auth_mod, "_rate_buckets"):
        auth_mod._rate_buckets.clear()
    if hasattr(route_mod, "clear_route_cache"):
        route_mod.clear_route_cache()
    for p in ("tomtom", "here", "google", "osrm"):
        route_mod._clear_provider_cooldown(p)
    try:
        from app.routes import geocode as geocode_mod
        if hasattr(geocode_mod, "clear_geocode_cache"):
            geocode_mod.clear_geocode_cache()
        if hasattr(geocode_mod, "_reset_nominatim_state"):
            geocode_mod._reset_nominatim_state()
    except ImportError:
        pass


# =====================================================================
# R1: Security & Bug Regression Acceptance Tests
# =====================================================================

async def test_legacy_two_part_token_rejected():
    print("\n--- [R1] Legacy 2-part token rejection & 3-part Bearer /auth/me ---", flush=True)
    secret = auth_mod.get_session_secret() if hasattr(auth_mod, "get_session_secret") else os.environ["SESSION_SECRET"]
    uid = "usr_legacy_victim"
    legacy_sig = hmac.new(secret.encode(), uid.encode(), hashlib.sha256).hexdigest()
    legacy_token = f"{uid}.{legacy_sig}"

    verifier = getattr(auth_mod, "verify_session_token", None) or auth_mod.verify_token
    rejected = False
    try:
        verifier(legacy_token)
    except HTTPException as exc:
        assert exc.status_code == 401
        rejected = True
    assert rejected, "Legacy 2-part session token without expiry must be rejected"

    valid_token = auth_mod._make_token(uid)
    async with make_asgi_client() as client:
        r_legacy = await client.get("/auth/me", headers={"Authorization": f"Bearer {legacy_token}"})
        assert r_legacy.status_code == 401, f"Expected 401 for legacy token, got {r_legacy.status_code}"

        r_ok = await client.get("/auth/me", headers={"Authorization": f"Bearer {valid_token}"})
        assert r_ok.status_code == 200, f"Expected 200 for valid Bearer token, got {r_ok.text}"
        body = r_ok.json()
        assert body["id"] == uid
        assert body["authenticated"] is True

        r_noauth = await client.get("/auth/me")
        assert r_noauth.status_code == 401

    print("[PASS] Legacy 2-part token rejected; Bearer /auth/me verified", flush=True)


async def test_auth_me_empty_bearer_and_oauth_open_redirect_defense():
    print("\n--- [R1] Empty Bearer fallback, /auth/me username hydration & OAuth open-redirect defense ---", flush=True)
    _clear_all_caches_and_cooldowns()
    from app.routes import bookings as bookings_mod

    uid = "usr_cookie_hydrate"
    valid_token = auth_mod._make_token(uid)
    assert bookings_mod._resolve_user(None, "Bearer   ", cookie_token=valid_token) == uid

    def handler(method, url, params, headers, json_body, data):
        if "/rest/v1/users" in url and method == "GET":
            return FakeResponse(200, [{"id": uid, "username": "alice_hydrated"}])
        if "oauth2.googleapis.com/token" in url:
            return FakeResponse(200, {"access_token": "google_access_tok"})
        if "googleapis.com/oauth2/v2/userinfo" in url:
            return FakeResponse(200, {"email": "Hydrated@Example.com", "verified_email": True})
        if "/rest/v1/users" in url and method == "POST":
            return FakeResponse(201, [{"id": "usr_oauth_2", "username": json_body["username"]}])
        return FakeResponse(404)

    async with make_asgi_client() as client:
        with patch("httpx.AsyncClient", lambda *a, **kw: MockAsyncClient(handler)):
            r_me = await client.get(
                "/auth/me",
                headers={"Authorization": "Bearer   "},
                cookies={"session_token": valid_token},
            )
            assert r_me.status_code == 200, f"Expected 200 on empty Bearer + cookie, got {r_me.text}"
            me_data = r_me.json()
            assert me_data["id"] == uid
            assert me_data["username"] == "alice_hydrated"
            assert me_data["authenticated"] is True
            assert me_data["session_token"] == valid_token

        with patch.object(auth_mod, "GOOGLE_CLIENT_ID", ""), \
             patch.object(auth_mod, "GOOGLE_CLIENT_SECRET", ""):
            r_unconf = await client.get(
                "/auth/google",
                params={"next_origin": "https://evil-attacker.example"},
                follow_redirects=False,
            )
            assert r_unconf.status_code in (302, 307)
            assert "evil-attacker.example" not in r_unconf.headers["location"]
            assert r_unconf.headers["location"].endswith("/login?error=google_not_configured")

        with patch.object(auth_mod, "GOOGLE_CLIENT_ID", "test_cid"), \
             patch.object(auth_mod, "GOOGLE_CLIENT_SECRET", "test_csec"), \
             patch("httpx.AsyncClient", lambda *a, **kw: MockAsyncClient(handler)):
            preview_origin = "https://ride-hub-git-fix-auth.vercel.app"
            r_preview = await client.get(
                "/auth/google",
                params={"next_origin": preview_origin},
                follow_redirects=False,
            )
            assert r_preview.status_code in (302, 307)
            state_preview = parse_qs(urlparse(r_preview.headers["location"]).query)["state"][0]
            assert auth_mod._extract_oauth_state_origin(state_preview) == preview_origin

            r_evil = await client.get(
                "/auth/google",
                params={"next_origin": "https://evil-ride-hub.vercel.app"},
                follow_redirects=False,
            )
            assert r_evil.status_code in (302, 307)
            state_evil = parse_qs(urlparse(r_evil.headers["location"]).query)["state"][0]
            extracted_evil = auth_mod._extract_oauth_state_origin(state_evil)
            assert extracted_evil != "https://evil-ride-hub.vercel.app"

    print("[PASS] Empty Bearer fallback, /auth/me hydration & OAuth open-redirect defense verified", flush=True)


async def test_signup_validation_rejects_bad_inputs():
    print("\n--- [R1] POST /auth/signup input validation ---", flush=True)
    _clear_all_caches_and_cooldowns()
    db_calls = 0

    def handler(method, url, params, headers, json_body, data):
        nonlocal db_calls
        db_calls += 1
        return FakeResponse(500, {"error": "should not hit supabase for invalid signup"})

    bad_payloads = [
        {"username": "g_attacker", "password": "ValidPassword123"},
        {"username": "G_UpperCase", "password": "ValidPassword123"},
        {"username": "bad user!", "password": "ValidPassword123"},
        {"username": "eq.admin&x=1", "password": "ValidPassword123"},
        {"username": "ab", "password": "ValidPassword123"},
        {"username": "valid_user1", "password": "short7"},
    ]

    async with make_asgi_client() as client:
        with patch("httpx.AsyncClient", lambda *a, **kw: MockAsyncClient(handler)):
            for payload in bad_payloads:
                res = await client.post("/auth/signup", json=payload)
                assert res.status_code in (400, 422), (
                    f"Expected 400/422 for {payload}, got {res.status_code}: {res.text}"
                )
    assert db_calls == 0, f"Invalid signup should fail validation before Supabase, saw {db_calls} DB calls"
    print("[PASS] Signup rejects g_ prefix, invalid chars, short usernames, and <8 char passwords", flush=True)


async def test_oauth_exchange_single_use_and_replay_protection():
    print("\n--- [R1] OAuth code exchange single-use & atomic replay rejection ---", flush=True)
    _clear_all_caches_and_cooldowns()

    created_users: dict[str, dict] = {}

    def handler(method, url, params, headers, json_body, data):
        if "oauth2.googleapis.com/token" in url:
            return FakeResponse(200, {"access_token": "google_access_tok"})
        if "googleapis.com/oauth2/v2/userinfo" in url:
            return FakeResponse(200, {"email": "Alice.Smith@Example.com", "verified_email": True})
        if "/rest/v1/users" in url and method == "GET":
            if params and "id" in params:
                target_id = params["id"].replace("eq.", "")
                u = created_users.get(target_id)
                return FakeResponse(200, [u] if u else [])
            return FakeResponse(200, [])
        if "/rest/v1/users" in url and method == "POST":
            user_row = {"id": "usr_oauth_1", "username": json_body["username"]}
            created_users["usr_oauth_1"] = user_row
            return FakeResponse(201, [user_row])
        return FakeResponse(404)

    async with make_asgi_client() as client:
        with patch.object(auth_mod, "GOOGLE_CLIENT_ID", "test_google_client_id"), \
             patch.object(auth_mod, "GOOGLE_CLIENT_SECRET", "test_google_client_secret"), \
             patch("httpx.AsyncClient", lambda *a, **kw: MockAsyncClient(handler)):
            r_login = await client.get("/auth/google", follow_redirects=False)
            assert r_login.status_code in (302, 307), f"Expected redirect, got {r_login.status_code}"
            loc = r_login.headers["location"]
            state = parse_qs(urlparse(loc).query)["state"][0]

            r_cb = await client.get(
                "/auth/google/callback",
                params={"code": "raw_google_code", "state": state},
                follow_redirects=False,
            )
            assert r_cb.status_code in (302, 307), f"Expected callback redirect, got {r_cb.status_code}"
            cb_loc = r_cb.headers["location"]
            assert "session_token=" not in cb_loc, "Callback redirect must never expose session_token in URL"
            cb_qs = parse_qs(urlparse(cb_loc).query)
            assert "oauth_code" in cb_qs and cb_qs["oauth_code"][0], f"Missing oauth_code in {cb_loc}"
            oauth_code = cb_qs["oauth_code"][0]

            # Concurrent race: 10 simultaneous exchange attempts with the same single-use oauth_code
            responses = await asyncio.gather(
                *[client.post("/auth/exchange", json={"code": oauth_code}) for _ in range(10)]
            )
            ok_resps = [r for r in responses if r.status_code == 200]
            rejected_resps = [r for r in responses if r.status_code == 401]
            assert len(ok_resps) == 1, f"Expected exactly 1 successful exchange, got {len(ok_resps)}"
            assert len(rejected_resps) == 9, f"Expected 9 replay rejections (401), got {[r.status_code for r in responses]}"

            exchanged = ok_resps[0].json()
            assert exchanged["id"] == "usr_oauth_1"
            assert exchanged["username"].startswith("g_"), f"Expected reserved g_ username, got {exchanged['username']}"
            assert exchanged["session_token"]
            assert auth_mod.verify_token(exchanged["session_token"]) == "usr_oauth_1"

            # Subsequent sequential replay must also return 401
            r_replay = await client.post("/auth/exchange", json={"code": oauth_code})
            assert r_replay.status_code == 401, f"Replay expected 401, got {r_replay.status_code}"

    print("[PASS] OAuth code exchange single-use & concurrent replay defense verified", flush=True)


async def test_guest_booking_rejected_and_cancel_idor():
    print("\n--- [R1] Guest booking 401 & PATCH /bookings/{id}/cancel IDOR ---", flush=True)
    bookings_db = {
        "bk-victim-1": {
            "id": "bk-victim-1",
            "user_id": "usr_victim",
            "from_location": "Central",
            "to_location": "Airport",
            "service": "Uber",
            "ride_type": "Uber Go",
            "price": 250.0,
            "distance": 18.0,
            "duration": 35,
            "status": "scheduled",
        },
        "bk-owner-1": {
            "id": "bk-owner-1",
            "user_id": "usr_owner",
            "from_location": "Guindy",
            "to_location": "Adyar",
            "service": "Ola",
            "ride_type": "Auto",
            "price": 110.0,
            "distance": 6.0,
            "duration": 18,
            "status": "scheduled",
        },
    }
    supabase_insert_calls = 0

    def handler(method, url, params, headers, json_body, data):
        nonlocal supabase_insert_calls
        if "/rest/v1/bookings" not in url:
            return FakeResponse(404)
        if method == "POST":
            supabase_insert_calls += 1
            return FakeResponse(201, [json_body])

        # Emulate PostgREST eq. filters for GET and PATCH
        rows = list(bookings_db.values())
        if params:
            for key, val in params.items():
                if isinstance(val, str) and val.startswith("eq."):
                    target = val[3:]
                    rows = [r for r in rows if str(r.get(key)) == target]

        if method == "GET":
            return FakeResponse(200, rows)
        if method == "PATCH":
            for r in rows:
                r.update(json_body or {})
            return FakeResponse(200, rows)
        return FakeResponse(405)

    attacker_token = auth_mod._make_token("usr_attacker")
    owner_token = auth_mod._make_token("usr_owner")

    async with make_asgi_client() as client:
        with patch("httpx.AsyncClient", lambda *a, **kw: MockAsyncClient(handler)):
            # Guest POST /bookings/ must return 401 and never call Supabase
            r_guest = await client.post(
                "/bookings/",
                headers={"X-User-Id": "guest"},
                json={
                    "user_id": "guest",
                    "from_location": "A",
                    "to_location": "B",
                    "service": "Uber",
                    "ride_type": "Uber Go",
                    "price": 100.0,
                    "distance": 5.0,
                    "duration": 15,
                    "status": "scheduled",
                },
            )
            assert r_guest.status_code == 401, f"Guest booking expected 401, got {r_guest.status_code}"
            assert supabase_insert_calls == 0, "Guest booking must not attempt Supabase insert"

            # GET /bookings/guest still returns []
            r_guest_list = await client.get("/bookings/guest")
            assert r_guest_list.status_code == 200
            assert r_guest_list.json() == []

            # Unauthenticated cancel -> 401
            r_unauth_cancel = await client.patch("/bookings/bk-victim-1/cancel")
            assert r_unauth_cancel.status_code == 401

            # Attacker IDOR cancel on victim's booking -> 403 or 404
            r_idor = await client.patch(
                "/bookings/bk-victim-1/cancel",
                headers={"Authorization": f"Bearer {attacker_token}"},
            )
            assert r_idor.status_code in (403, 404), f"Expected 403/404 for IDOR cancel, got {r_idor.status_code}"
            assert bookings_db["bk-victim-1"]["status"] == "scheduled"

            # Owner cancel succeeds -> 200 & status == canceled
            r_owner = await client.patch(
                "/bookings/bk-owner-1/cancel",
                headers={"Authorization": f"Bearer {owner_token}"},
            )
            assert r_owner.status_code == 200, f"Owner cancel failed: {r_owner.status_code} {r_owner.text}"
            assert r_owner.json()["status"] == "canceled"
            assert bookings_db["bk-owner-1"]["status"] == "canceled"

    print("[PASS] Guest booking 401 & booking cancel ownership/IDOR verified", flush=True)


async def test_decode_polyline_and_state_extraction():
    print("\n--- [R1] decode_polyline bounds safety & intra-city _extract_state ---", flush=True)
    malformed_inputs = ["", "_", "_p~i", "_p~iF", "_p~iF~ps|U_ulL", "?????", "~~~~~", "abc", "\x00\xff"]
    for s in malformed_inputs:
        res = route_mod.decode_polyline(s)
        assert isinstance(res, list), f"decode_polyline({s!r}) must return list"

    assert route_mod._extract_state("Connaught Place, Delhi") == "delhi"
    assert route_mod._extract_state("Airport, Delhi") == "delhi"
    assert route_mod._extract_state("Connaught Place, New Delhi, Delhi, India") == "delhi"
    assert route_mod._extract_state("Cyber City, Gurugram, Haryana, India") == "haryana"

    # Verify get_route treats 2-part intra-city names as is_interstate=False
    _clear_all_caches_and_cooldowns()
    req_intra = RouteRequest(
        from_lat=28.6315, from_lon=77.2167,
        to_lat=28.5562, to_lon=77.1000,
        from_name="Connaught Place, Delhi",
        to_name="Airport, Delhi",
    )
    with patch("httpx.AsyncClient", lambda *a, **kw: MockAsyncClient(lambda *args: FakeResponse(500))):
        res = await route_mod.get_route(req_intra)
        assert res.is_interstate is False, f"Expected is_interstate=False for intra-city Delhi, got {res.is_interstate}"

    print("[PASS] decode_polyline safe on malformed inputs; intra-city is_interstate=False", flush=True)


async def test_cors_rejects_evil_origin():
    print("\n--- [R1] CORS origin regex defense ---", flush=True)
    async with make_asgi_client() as client:
        r_evil = await client.options(
            "/health",
            headers={
                "Origin": "https://evil-ride-hub.vercel.app",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert r_evil.headers.get("access-control-allow-origin") != "https://evil-ride-hub.vercel.app", (
            "CORS must NOT allow https://evil-ride-hub.vercel.app"
        )

        r_valid = await client.options(
            "/health",
            headers={
                "Origin": "https://ride-hub-rho.vercel.app",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert r_valid.headers.get("access-control-allow-origin") == "https://ride-hub-rho.vercel.app"

        r_preview = await client.options(
            "/health",
            headers={
                "Origin": "https://ride-hub-git-main.vercel.app",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert r_preview.headers.get("access-control-allow-origin") == "https://ride-hub-git-main.vercel.app"

    print("[PASS] CORS rejects evil-ride-hub.vercel.app and allows trusted RideHub origins", flush=True)


# =====================================================================
# R2: Upgraded Estimator, Free City Transit & Redirect URLs
# =====================================================================

def test_upgraded_estimator_9_classes_redirects_and_transit():
    print("\n--- [R2] 9-class INR estimator, transit city operators & HTTPS redirects ---", flush=True)
    sig = inspect.signature(rides_mod.compute_ride_options)
    accepts_road_metrics = "distance_km" in sig.parameters and "duration_min" in sig.parameters
    assert accepts_road_metrics, "compute_ride_options must accept distance_km and duration_min from road routing"

    short_payload = SearchRequest(
        from_location="Chennai Central, Tamil Nadu",
        to_location="Egmore, Chennai, Tamil Nadu",
        from_lat=13.0827, from_lon=80.2707,
        to_lat=13.0732, to_lon=80.2609,
    )
    long_payload = SearchRequest(
        from_location="Chennai Central, Tamil Nadu",
        to_location="Chennai Airport, Tamil Nadu",
        from_lat=13.0827, from_lon=80.2707,
        to_lat=12.9816, to_lon=80.1637,
    )

    short_opts = rides_mod.compute_ride_options(short_payload, distance_km=2.5, duration_min=10)
    long_opts = rides_mod.compute_ride_options(long_payload, distance_km=22.0, duration_min=52)

    assert len(long_opts) == 9, f"Expected 9 ride options, got {len(long_opts)}"

    services_types = {(o.service.lower(), o.type.lower()) for o in long_opts}
    assert any(s == "rapido" for s, _ in services_types), "Missing Rapido"
    assert any(s == "ola" and "auto" in t for s, t in services_types), "Missing Ola Auto"
    assert any("namma yatri" in s and "auto" in t for s, t in services_types), "Missing Namma Yatri Auto"
    assert any(s == "ola" and "mini" in t for s, t in services_types), "Missing Ola Mini"
    assert any(s == "uber" and ("go" in t or "uberx" in t) for s, t in services_types), "Missing Uber Go/UberX"
    assert any(s == "ola" and "sedan" in t for s, t in services_types), "Missing Ola Prime Sedan"
    assert any(s == "uber" and "xl" in t for s, t in services_types), "Missing UberXL"
    assert any(s == "metro" for s, _ in services_types), "Missing Metro"
    assert any(s == "bus" for s, _ in services_types), "Missing Bus"

    short_by_key = {(o.service, o.type): o for o in short_opts}
    for opt in long_opts:
        assert opt.distance == 22.0, f"Expected road distance 22.0, got {opt.distance}"
        assert opt.is_estimate is True
        assert isinstance(opt.fare_note, str) and len(opt.fare_note.strip()) > 0, f"Missing fare_note on {opt.service}"
        assert isinstance(opt.operator, str) and len(opt.operator.strip()) > 0, f"Missing operator on {opt.service}"
        assert opt.redirect_url.startswith("https://"), f"Unsafe or missing redirect_url on {opt.service}: {opt.redirect_url}"
        assert isinstance(opt.redirect_label, str) and len(opt.redirect_label.strip()) > 0

        if opt.service.lower() == "uber":
            assert "m.uber.com" in opt.redirect_url
            assert "13.0827" in opt.redirect_url and "12.9816" in opt.redirect_url
        elif opt.service.lower() == "ola":
            assert "book.olacabs.com" in opt.redirect_url
            assert "13.0827" in opt.redirect_url and "12.9816" in opt.redirect_url
        elif opt.service.lower() in ("metro", "bus"):
            assert "google.com/maps/dir" in opt.redirect_url
            assert "travelmode=transit" in opt.redirect_url
            assert "origin=" in opt.redirect_url and "destination=" in opt.redirect_url

        # Pricing scales upward for longer road distance & duration on private rides
        if not opt.is_public:
            s_opt = short_by_key[(opt.service, opt.type)]
            assert opt.estimated_price > s_opt.estimated_price, (
                f"{opt.service} {opt.type} price did not scale: short={s_opt.estimated_price}, long={opt.estimated_price}"
            )

    # City-specific transit operator detection
    city_cases = [
        (
            SearchRequest(
                from_location="Chennai Central, Chennai", to_location="Chennai Airport, Chennai",
                from_lat=13.0827, from_lon=80.2707, to_lat=12.9816, to_lon=80.1637,
            ),
            "cmrl", "mtc",
        ),
        (
            SearchRequest(
                from_location="Connaught Place, Delhi", to_location="IGI Airport, Delhi",
                from_lat=28.6315, from_lon=77.2167, to_lat=28.5562, to_lon=77.1000,
            ),
            "dmrc", "dtc",
        ),
        (
            SearchRequest(
                from_location="MG Road, Bengaluru", to_location="Indiranagar, Bengaluru",
                from_lat=12.9756, from_lon=77.6066, to_lat=12.9784, to_lon=77.6408,
            ),
            "namma metro", "bmtc",
        ),
    ]
    for req, expected_metro, expected_bus in city_cases:
        opts = rides_mod.compute_ride_options(req, distance_km=12.0, duration_min=30)
        metro = next(o for o in opts if o.service.lower() == "metro")
        bus = next(o for o in opts if o.service.lower() == "bus")
        assert expected_metro in metro.operator.lower(), f"Expected {expected_metro} in {metro.operator}"
        assert expected_bus in bus.operator.lower(), f"Expected {expected_bus} in {bus.operator}"

    # Zero-distance & identical-coordinate regression: must preserve distance == 0.0 and return min fares
    zero_explicit = rides_mod.compute_ride_options(
        SearchRequest(from_location="A", to_location="A"),
        distance_km=0.0,
        duration_min=0,
    )
    assert len(zero_explicit) == 9
    assert all(o.distance == 0.0 for o in zero_explicit), (
        f"Expected distance == 0.0 for explicit zero distance, got {[o.distance for o in zero_explicit]}"
    )
    assert all(o.estimated_price > 0 for o in zero_explicit)

    zero_coords = rides_mod.compute_ride_options(
        SearchRequest(
            from_location="A",
            to_location="A",
            from_lat=13.0827,
            from_lon=80.2707,
            to_lat=13.0827,
            to_lon=80.2707,
        )
    )
    assert len(zero_coords) == 9
    assert all(o.distance == 0.0 for o in zero_coords), (
        f"Expected distance == 0.0 for identical coords, got {[o.distance for o in zero_coords]}"
    )
    assert all(o.estimated_price > 0 for o in zero_coords)

    print("[PASS] 9-class INR estimator, HTTPS redirects, and Chennai/Delhi/Bengaluru transit verified", flush=True)


# =====================================================================
# R4: Geocode Proxy, Caching, Singleflight & Concurrent Search Isolation
# =====================================================================

async def test_geocode_proxy_caching_singleflight_and_photon_fallback():
    print("\n--- [R4] /geocode proxy caching, singleflight & Photon fallback ---", flush=True)
    _clear_all_caches_and_cooldowns()
    nominatim_calls = 0
    photon_calls = 0
    rate_limit_nominatim = False

    async def handler(method, url, params, headers, json_body, data):
        nonlocal nominatim_calls, photon_calls
        if "nominatim.openstreetmap.org" in url:
            nominatim_calls += 1
            await asyncio.sleep(0.03)
            if rate_limit_nominatim:
                return FakeResponse(429, text="Rate limited")
            if "/reverse" in url:
                return FakeResponse(200, {
                    "place_id": 501,
                    "display_name": "Guindy, Chennai, Tamil Nadu, India",
                    "lat": str(params.get("lat", "13.0101")),
                    "lon": str(params.get("lon", "80.2101")),
                })
            q = (params or {}).get("q", "Query")
            return FakeResponse(200, [{
                "place_id": 101,
                "display_name": f"{q}, Chennai, India",
                "lat": "13.0827",
                "lon": "80.2707",
            }])

        if "photon.komoot.io" in url:
            photon_calls += 1
            await asyncio.sleep(0.01)
            q = (params or {}).get("q", "PhotonPlace")
            return FakeResponse(200, {
                "features": [{
                    "properties": {
                        "osm_id": 909,
                        "name": f"{q} Photon",
                        "city": "Chennai",
                        "state": "Tamil Nadu",
                        "country": "India",
                    },
                    "geometry": {"coordinates": [80.1637, 12.9816]},
                }]
            })
        return FakeResponse(404)

    async with make_asgi_client() as client:
        with patch("httpx.AsyncClient", lambda *a, **kw: MockAsyncClient(handler)):
            # 1. Repeated /geocode/search caches response (upstream called once)
            r1 = await client.get("/geocode/search", params={"q": "Guindy Metro Station"})
            r2 = await client.get("/geocode/search", params={"q": "  guindy   metro station  "})
            assert r1.status_code == 200 and r2.status_code == 200
            assert len(r1.json()) == 1 and r1.json() == r2.json()
            assert (nominatim_calls + photon_calls) == 1, (
                f"Expected 1 upstream call for cached search, got nom={nominatim_calls}, photon={photon_calls}"
            )

            # 2. Repeated /geocode/reverse with 4-decimal rounding caches response
            rev1 = await client.get("/geocode/reverse", params={"lat": 13.01011, "lon": 80.21011})
            rev2 = await client.get("/geocode/reverse", params={"lat": 13.01012, "lon": 80.21012})
            assert rev1.status_code == 200 and rev2.status_code == 200
            assert rev1.json()["display_name"] == rev2.json()["display_name"]
            assert (nominatim_calls + photon_calls) == 2, (
                f"Expected 1 extra upstream call for reverse, got nom={nominatim_calls}, photon={photon_calls}"
            )

            # 3. Singleflight: 20 concurrent identical queries -> 1 upstream call
            before_sf = nominatim_calls + photon_calls
            sf_resps = await asyncio.gather(
                *[client.get("/geocode/search", params={"q": "Singleflight Airport 999"}) for _ in range(20)]
            )
            after_sf = nominatim_calls + photon_calls
            assert all(r.status_code == 200 for r in sf_resps)
            assert all(r.json() == sf_resps[0].json() for r in sf_resps)
            assert after_sf - before_sf == 1, f"Singleflight expected 1 upstream call, got {after_sf - before_sf}"

            # 4. Photon fallback when Nominatim rate-limits without blocking distinct concurrent queries
            from app.routes import geocode as geocode_mod
            if hasattr(geocode_mod, "_reset_nominatim_state"):
                geocode_mod._reset_nominatim_state()
            rate_limit_nominatim = True
            photon_before = photon_calls
            t0 = time.perf_counter()
            distinct_resps = await asyncio.gather(
                *[client.get("/geocode/search", params={"q": f"Distinct Place {i}"}) for i in range(6)]
            )
            elapsed = time.perf_counter() - t0
            assert all(r.status_code == 200 for r in distinct_resps)
            for i, r in enumerate(distinct_resps):
                items = r.json()
                assert len(items) >= 1
                assert f"Distinct Place {i}" in items[0]["display_name"]
                assert "lat" in items[0] and "lon" in items[0] and "display_name" in items[0]
            assert photon_calls - photon_before == 6, (
                f"Expected Photon fallback for all 6 distinct queries, got {photon_calls - photon_before}"
            )
            assert elapsed < 2.0, f"Distinct concurrent queries blocked too long ({elapsed:.2f}s)"

    print("[PASS] Geocode proxy caching, singleflight, and non-blocking Photon fallback verified", flush=True)


TRIP_SEARCH_GQL = """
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
  }
}
"""


async def test_concurrent_20_distinct_searches_isolation_and_deepcopy():
    print("\n--- [R4] 20 concurrent distinct searches isolation & deepcopy cache safety ---", flush=True)
    _clear_all_caches_and_cooldowns()

    # Build 20 distinct (origin, destination) pairs with unique lat increments
    pairs = []
    for i in range(20):
        from_lat = round(13.0000 + i * 0.01, 4)
        from_lon = 80.2000
        to_lat = round(13.0500 + i * 0.025, 4)
        to_lon = round(80.2500 + i * 0.01, 4)
        expected_km = round(5.0 + i * 2.5, 2)
        expected_min = 10 + i * 3
        pairs.append({
            "idx": i,
            "from_name": f"Origin_{i}, Chennai",
            "to_name": f"Dest_{i}, Chennai",
            "from_lat": from_lat,
            "from_lon": from_lon,
            "to_lat": to_lat,
            "to_lon": to_lon,
            "expected_km": expected_km,
            "expected_min": expected_min,
        })

    async def handler(method, url, params, headers, json_body, data):
        # Parse OSRM URL: .../driving/{from_lon},{from_lat};{to_lon},{to_lat}?...
        if "project-osrm.org" in url or "openstreetmap.de" in url:
            await asyncio.sleep(0.01)
            coords_part = url.split("/driving/")[1].split("?")[0]
            p_from, p_to = coords_part.split(";")
            flon, flat = [float(x) for x in p_from.split(",")]
            tlon, tlat = [float(x) for x in p_to.split(",")]
            matched = next(
                p for p in pairs
                if abs(p["from_lat"] - flat) < 1e-4 and abs(p["to_lat"] - tlat) < 1e-4
            )
            return FakeResponse(200, {
                "code": "Ok",
                "routes": [{
                    "distance": matched["expected_km"] * 1000.0,
                    "duration": matched["expected_min"] * 60.0,
                    "geometry": {"coordinates": [[flon, flat], [tlon, tlat]]},
                }],
            })
        return FakeResponse(404)

    with patch("httpx.AsyncClient", lambda *a, **kw: MockAsyncClient(handler)), \
         patch("app.routes.route.get_tomtom_key", return_value=""), \
         patch("app.routes.route.get_here_key", return_value=""), \
         patch("app.routes.route.get_google_maps_key", return_value=""):
        results = await asyncio.gather(*[
            schema.execute(
                TRIP_SEARCH_GQL,
                variable_values={
                    "input": {
                        "fromLocation": p["from_name"],
                        "toLocation": p["to_name"],
                        "fromLat": p["from_lat"],
                        "fromLon": p["from_lon"],
                        "toLat": p["to_lat"],
                        "toLon": p["to_lon"],
                    },
                    "includePolyline": True,
                },
            )
            for p in pairs
        ])

        for p, res in zip(pairs, results):
            assert res.errors is None, f"Pair {p['idx']} GraphQL error: {res.errors}"
            ts = res.data["tripSearch"]
            route_info = ts["route"]
            assert route_info["provider"] == "osrm"
            assert route_info["distanceKm"] == p["expected_km"], (
                f"Pair {p['idx']} cross-contamination: expected {p['expected_km']}, got {route_info['distanceKm']}"
            )
            assert route_info["durationMin"] == p["expected_min"]
            assert route_info["isInterstate"] is False
            assert abs(route_info["polyline"][0][0] - p["from_lat"]) < 1e-4
            assert abs(route_info["polyline"][-1][0] - p["to_lat"]) < 1e-4

            rides = ts["rides"]
            assert len(rides) == 9
            assert all(r["distance"] == p["expected_km"] for r in rides)
            assert all(r["redirectUrl"].startswith("https://") for r in rides)

        # Deepcopy immutability check on cached route
        p0 = pairs[0]
        req0 = RouteRequest(
            from_lat=p0["from_lat"], from_lon=p0["from_lon"],
            to_lat=p0["to_lat"], to_lon=p0["to_lon"],
            from_name=p0["from_name"], to_name=p0["to_name"],
        )
        r_cached_1 = await route_mod.get_route(req0)
        orig_lat = r_cached_1.polyline[0][0]
        r_cached_1.polyline[0][0] = -999.0  # Mutate caller object
        r_cached_2 = await route_mod.get_route(req0)
        assert r_cached_2.polyline[0][0] == orig_lat, "Cache mutation bleed detected across reads!"

    print("[PASS] 20 concurrent distinct searches isolated & cache deepcopy immutability verified", flush=True)


async def test_route_cache_skips_haversine_and_computes_interstate_per_request():
    print("\n--- [R4] Route cache hits, skips haversine, and computes is_interstate per request ---", flush=True)
    _clear_all_caches_and_cooldowns()
    upstream_calls = 0
    fail_upstream = False

    def handler(method, url, params, headers, json_body, data):
        nonlocal upstream_calls
        upstream_calls += 1
        if fail_upstream:
            return FakeResponse(500, text="Upstream down")
        if "project-osrm.org" in url or "openstreetmap.de" in url:
            return FakeResponse(200, {
                "code": "Ok",
                "routes": [{
                    "distance": 18400,
                    "duration": 1620,
                    "geometry": {"coordinates": [[77.2167, 28.6315], [77.0878, 28.4986]]},
                }],
            })
        return FakeResponse(500)

    with patch("httpx.AsyncClient", lambda *a, **kw: MockAsyncClient(handler)), \
         patch("app.routes.route.get_tomtom_key", return_value=""), \
         patch("app.routes.route.get_here_key", return_value=""), \
         patch("app.routes.route.get_google_maps_key", return_value=""):
        # 1. Successful route cached; is_interstate computed per request
        req_intra = RouteRequest(
            from_lat=28.6315, from_lon=77.2167,
            to_lat=28.4986, to_lon=77.0878,
            from_name="Connaught Place, Delhi",
            to_name="Dwarka, Delhi",
        )
        req_inter = RouteRequest(
            from_lat=28.6315, from_lon=77.2167,
            to_lat=28.4986, to_lon=77.0878,
            from_name="Connaught Place, New Delhi, Delhi, India",
            to_name="Cyber City, Gurugram, Haryana, India",
        )
        res1 = await route_mod.get_route(req_intra)
        res2 = await route_mod.get_route(req_inter)
        assert res1.provider == "osrm" and res2.provider == "osrm"
        assert res1.is_interstate is False
        assert res2.is_interstate is True
        assert upstream_calls == 1, f"Expected 1 upstream call for cached coords, got {upstream_calls}"

        # 2. Haversine degraded fallback must NOT be cached
        _clear_all_caches_and_cooldowns()
        upstream_calls = 0
        fail_upstream = True
        req_fail = RouteRequest(
            from_lat=19.0760, from_lon=72.8777,
            to_lat=19.1136, to_lon=72.8697,
            from_name="Mumbai", to_name="Andheri, Mumbai",
        )
        res_hav = await route_mod.get_route(req_fail)
        assert res_hav.provider == "haversine"

        # Now recover upstream and clear OSRM cooldown
        fail_upstream = False
        route_mod._clear_provider_cooldown("osrm")
        res_rec = await route_mod.get_route(req_fail)
        assert res_rec.provider == "osrm", f"Expected recovery to osrm (haversine not cached), got {res_rec.provider}"

    print("[PASS] Route cache hits, haversine non-caching, and per-request is_interstate verified", flush=True)


async def run_all_async():
    await test_legacy_two_part_token_rejected()
    await test_auth_me_empty_bearer_and_oauth_open_redirect_defense()
    await test_signup_validation_rejects_bad_inputs()
    await test_oauth_exchange_single_use_and_replay_protection()
    await test_guest_booking_rejected_and_cancel_idor()
    await test_decode_polyline_and_state_extraction()
    await test_cors_rejects_evil_origin()
    test_upgraded_estimator_9_classes_redirects_and_transit()
    await test_geocode_proxy_caching_singleflight_and_photon_fallback()
    await test_concurrent_20_distinct_searches_isolation_and_deepcopy()
    await test_route_cache_skips_haversine_and_computes_interstate_per_request()


def main():
    print("================ RUNNING ACCEPTANCE & CONCURRENCY TESTS ================", flush=True)
    asyncio.run(run_all_async())
    print("\n================ ALL ACCEPTANCE & CONCURRENCY TESTS PASSED ================", flush=True)


if __name__ == "__main__":
    main()
