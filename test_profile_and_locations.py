import asyncio
import copy
import json
import os
import sys
import uuid
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse
from unittest.mock import patch

os.environ.setdefault("DISABLE_SEARCH_LOGGING", "1")
os.environ.setdefault("SESSION_SECRET", "test_profile_locations_secret_32_bytes_seed")
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "test_service_key")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import httpx

from main import app
from app.routes import auth as auth_mod

_RealAsyncClient = httpx.AsyncClient


class FakeResponse:
    def __init__(self, status_code: int, json_data=None, text: str | None = None, headers: dict | None = None):
        self.status_code = status_code
        self._json_data = json_data
        if text is not None:
            self.text = text
        elif json_data is not None:
            self.text = json.dumps(json_data)
        else:
            self.text = ""
        self.headers = headers or {}

    @property
    def is_success(self) -> bool:
        return 200 <= self.status_code < 300

    def json(self):
        if self._json_data is None and self.text:
            return json.loads(self.text)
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


def make_client(base_url: str = "http://test") -> httpx.AsyncClient:
    return _RealAsyncClient(transport=httpx.ASGITransport(app=app), base_url=base_url)


class FakeSupabaseDB:
    """In-memory PostgREST + RPC emulator enforcing unique primary constraint."""

    def __init__(self):
        now = datetime.now(timezone.utc).isoformat()
        self.users: dict[str, dict] = {
            "11111111-1111-4111-8111-111111111111": {
                "id": "11111111-1111-4111-8111-111111111111",
                "username": "alice_chennai",
                "display_name": None,
                "created_at": now,
            },
            "22222222-2222-4222-8222-222222222222": {
                "id": "22222222-2222-4222-8222-222222222222",
                "username": "bob_bengaluru",
                "display_name": "Bob B",
                "created_at": now,
            },
        }
        self.saved_locations: list[dict] = []
        self.calls: list[tuple[str, str]] = []

    def _merge_params(self, url: str, params: dict | None) -> dict[str, str]:
        merged: dict[str, str] = {}
        qs = parse_qs(urlparse(url).query)
        for k, vals in qs.items():
            if vals:
                merged[k] = vals[0]
        if params:
            for k, v in params.items():
                merged[k] = str(v)
        return merged

    def _filter_rows(self, rows: list[dict], merged_params: dict[str, str]) -> list[dict]:
        out = rows
        for key, val in merged_params.items():
            if key in ("select", "order", "limit", "offset"):
                continue
            if isinstance(val, str) and val.startswith("eq."):
                target = val[3:]
                if target == "true":
                    out = [r for r in out if r.get(key) is True]
                elif target == "false":
                    out = [r for r in out if r.get(key) is False]
                else:
                    out = [r for r in out if str(r.get(key)) == target]
        return out

    def _sort_locations(self, rows: list[dict], order_expr: str | None) -> list[dict]:
        if not order_expr:
            return rows
        ordered = list(rows)
        for clause in reversed([c.strip() for c in order_expr.split(",") if c.strip()]):
            field, _, direction = clause.partition(".")
            reverse = direction.lower() == "desc"
            ordered.sort(key=lambda r: (r.get(field) is None, r.get(field)), reverse=reverse)
        return ordered

    def _has_other_primary(self, user_id: str, exclude_id: str | None = None) -> bool:
        return any(
            r["user_id"] == user_id and r.get("is_primary") is True and r["id"] != exclude_id
            for r in self.saved_locations
        )

    def handle(self, method: str, url: str, params, headers, json_body, data):
        path = urlparse(url).path
        self.calls.append((method, path))
        merged = self._merge_params(url, params)

        if path.endswith("/rest/v1/rpc/set_primary_saved_location") and method == "POST":
            p_uid = str((json_body or {}).get("p_user_id", ""))
            p_lid = str((json_body or {}).get("p_location_id", ""))
            target = next(
                (r for r in self.saved_locations if r["id"] == p_lid and r["user_id"] == p_uid),
                None,
            )
            if target is None:
                return FakeResponse(200, [])
            for r in self.saved_locations:
                if r["user_id"] == p_uid:
                    r["is_primary"] = False
            target["is_primary"] = True
            target["updated_at"] = datetime.now(timezone.utc).isoformat()
            return FakeResponse(200, [copy.deepcopy(target)])

        if path.endswith("/rest/v1/users"):
            rows = self._filter_rows(list(self.users.values()), merged)
            if method == "GET":
                return FakeResponse(200, copy.deepcopy(rows))
            if method == "PATCH":
                updated = []
                for r in rows:
                    real_row = self.users[r["id"]]
                    real_row.update(json_body or {})
                    updated.append(copy.deepcopy(real_row))
                return FakeResponse(200, updated)

        if path.endswith("/rest/v1/saved_locations"):
            rows = self._filter_rows(self.saved_locations, merged)
            if method == "GET":
                sorted_rows = self._sort_locations(rows, merged.get("order"))
                return FakeResponse(
                    200,
                    copy.deepcopy(sorted_rows),
                    headers={"Content-Range": f"0-{max(len(sorted_rows)-1, 0)}/{len(sorted_rows)}"},
                )
            if method == "POST":
                payload = dict(json_body or {})
                uid = str(payload.get("user_id", ""))
                is_primary = bool(payload.get("is_primary", False))
                if is_primary and self._has_other_primary(uid):
                    return FakeResponse(409, {"message": "duplicate key value violates unique constraint saved_locations_one_primary_per_user_idx"})
                now = datetime.now(timezone.utc).isoformat()
                new_row = {
                    "id": str(payload.get("id") or uuid.uuid4()),
                    "user_id": uid,
                    "label": payload["label"],
                    "address": payload["address"],
                    "lat": float(payload["lat"]),
                    "lon": float(payload["lon"]),
                    "is_primary": is_primary,
                    "created_at": payload.get("created_at") or now,
                    "updated_at": payload.get("updated_at") or now,
                }
                self.saved_locations.append(new_row)
                return FakeResponse(201, [copy.deepcopy(new_row)])
            if method == "PATCH":
                updated = []
                for r in rows:
                    patch_data = dict(json_body or {})
                    next_primary = patch_data.get("is_primary", r["is_primary"])
                    if next_primary is True and self._has_other_primary(r["user_id"], exclude_id=r["id"]):
                        return FakeResponse(409, {"message": "duplicate key value violates unique constraint saved_locations_one_primary_per_user_idx"})
                    r.update(patch_data)
                    updated.append(copy.deepcopy(r))
                return FakeResponse(200, updated)
            if method == "DELETE":
                deleted = [copy.deepcopy(r) for r in rows]
                delete_ids = {r["id"] for r in rows}
                self.saved_locations = [r for r in self.saved_locations if r["id"] not in delete_ids]
                return FakeResponse(200, deleted)

        return FakeResponse(404, {"message": f"Unhandled {method} {path}"})


async def test_profile_auth_and_x_user_id_guards():
    print("\n--- [M1] Auth 401 (guest/missing/invalid) & X-User-Id 403 mismatch guards ---", flush=True)
    db = FakeSupabaseDB()
    uid_a = "11111111-1111-4111-8111-111111111111"
    uid_b = "22222222-2222-4222-8222-222222222222"
    tok_a = auth_mod._make_token(uid_a)
    guest_tok = auth_mod._make_token("guest")
    legacy_tok = f"{uid_a}.deadbeef"
    sample_loc_id = str(uuid.uuid4())
    valid_loc_payload = {
        "label": "Home",
        "address": "Adyar, Chennai",
        "lat": 13.0067,
        "lon": 80.2572,
        "is_primary": True,
    }

    async with make_client() as client:
        with patch("httpx.AsyncClient", lambda *a, **kw: MockAsyncClient(db.handle)):
            # 1. Missing auth -> 401 on every profile endpoint
            for method, path, body in [
                ("GET", "/profile", None),
                ("PATCH", "/profile", {"display_name": "Alice"}),
                ("GET", "/profile/locations", None),
                ("POST", "/profile/locations", valid_loc_payload),
                ("PATCH", f"/profile/locations/{sample_loc_id}", {"label": "New"}),
                ("DELETE", f"/profile/locations/{sample_loc_id}", None),
            ]:
                r = await client.request(method, path, json=body)
                assert r.status_code == 401, f"{method} {path} without auth expected 401, got {r.status_code}: {r.text}"

            # 2. Guest / invalid / legacy tokens -> 401
            for hdrs in [
                {"X-User-Id": "guest"},
                {"Authorization": "Bearer guest"},
                {"Authorization": f"Bearer {guest_tok}"},
                {"Authorization": f"Bearer {legacy_tok}"},
                {"Authorization": "Bearer invalid.token.sig"},
            ]:
                r_g = await client.get("/profile", headers=hdrs)
                assert r_g.status_code == 401, f"Headers {hdrs} expected 401 on GET /profile, got {r_g.status_code}"
                r_p = await client.post("/profile/locations", headers=hdrs, json=valid_loc_payload)
                assert r_p.status_code == 401, f"Headers {hdrs} expected 401 on POST /profile/locations, got {r_p.status_code}"

            # 3. X-User-Id mismatch -> 403
            mismatch_headers = {"Authorization": f"Bearer {tok_a}", "X-User-Id": uid_b}
            for method, path, body in [
                ("GET", "/profile", None),
                ("PATCH", "/profile", {"display_name": "Spoofed"}),
                ("GET", "/profile/locations", None),
                ("POST", "/profile/locations", valid_loc_payload),
                ("PATCH", f"/profile/locations/{sample_loc_id}", {"label": "Spoofed"}),
                ("DELETE", f"/profile/locations/{sample_loc_id}", None),
            ]:
                r_403 = await client.request(method, path, headers=mismatch_headers, json=body)
                assert r_403.status_code == 403, f"{method} {path} mismatch expected 403, got {r_403.status_code}: {r_403.text}"

            # 4. Matching X-User-Id & empty Bearer + session_token cookie both succeed
            r_match = await client.get("/profile", headers={"Authorization": f"Bearer {tok_a}", "X-User-Id": uid_a})
            assert r_match.status_code == 200, f"Matching X-User-Id expected 200, got {r_match.text}"

            r_cookie = await client.get(
                "/profile",
                headers={"Authorization": "Bearer   "},
                cookies={"session_token": tok_a},
            )
            assert r_cookie.status_code == 200, f"Cookie fallback expected 200, got {r_cookie.text}"

            # 5. Deleted user in DB -> 401 or 404 (per SPEC.md §4.2)
            ghost_uid = str(uuid.uuid4())
            ghost_tok = auth_mod._make_token(ghost_uid)
            r_ghost = await client.get("/profile", headers={"Authorization": f"Bearer {ghost_tok}"})
            assert r_ghost.status_code in (401, 404), f"Deleted user expected 401/404, got {r_ghost.status_code}"

    print("[PASS] Profile 401/403 auth & X-User-Id guards verified", flush=True)


async def test_profile_get_patch_and_auth_me_shape_preserved():
    print("\n--- [M1] GET/PATCH /profile validation & GET /auth/me exact dict shape ---", flush=True)
    db = FakeSupabaseDB()
    uid = "11111111-1111-4111-8111-111111111111"
    tok = auth_mod._make_token(uid)
    headers = {"Authorization": f"Bearer {tok}"}

    async with make_client() as client:
        with patch("httpx.AsyncClient", lambda *a, **kw: MockAsyncClient(db.handle)):
            # 1. Initial GET /profile
            r0 = await client.get("/profile", headers=headers)
            assert r0.status_code == 200, r0.text
            p0 = r0.json()
            assert p0["id"] == uid
            assert p0["username"] == "alice_chennai"
            assert p0["display_name"] is None
            assert p0["saved_locations"] == []
            assert "created_at" in p0

            # 2. Valid PATCH /profile trims and collapses whitespace
            r_patch = await client.patch("/profile", headers=headers, json={"display_name": "  Alice   Dev  "})
            assert r_patch.status_code == 200, r_patch.text
            p1 = r_patch.json()
            assert p1["display_name"] == "Alice Dev"
            assert p1["username"] == "alice_chennai"
            assert db.users[uid]["display_name"] == "Alice Dev"

            # 3. Validation rejections: blank, whitespace-only, control-only, >60 chars
            for bad_name in ["", "   ", "\x00\x07\x1f\x7f", "A" * 61]:
                r_bad = await client.patch("/profile", headers=headers, json={"display_name": bad_name})
                assert r_bad.status_code in (400, 422), (
                    f"Expected 400/422 for display_name={bad_name!r}, got {r_bad.status_code}: {r_bad.text}"
                )

            # Embedded control char must either be rejected (400/422) or stripped so it is never persisted
            r_ctrl = await client.patch("/profile", headers=headers, json={"display_name": "Alice\x00Bob"})
            if r_ctrl.status_code == 200:
                assert "\x00" not in r_ctrl.json()["display_name"]
            else:
                assert r_ctrl.status_code in (400, 422)

            # 4. GET /auth/me exact dict shape remains untouched (no display_name or saved_locations)
            r_me = await client.get("/auth/me", headers=headers)
            assert r_me.status_code == 200, r_me.text
            assert r_me.json() == {
                "id": uid,
                "username": "alice_chennai",
                "authenticated": True,
                "session_token": tok,
            }

    print("[PASS] Profile GET/PATCH validation & /auth/me exact contract verified", flush=True)


async def test_saved_locations_crud_primary_toggle_and_cap():
    print("\n--- [M1] /profile/locations CRUD, is_primary toggle & 25-location cap ---", flush=True)
    db = FakeSupabaseDB()
    uid = "11111111-1111-4111-8111-111111111111"
    tok = auth_mod._make_token(uid)
    headers = {"Authorization": f"Bearer {tok}"}

    async with make_client() as client:
        with patch("httpx.AsyncClient", lambda *a, **kw: MockAsyncClient(db.handle)):
            # 1. Create Home (primary), Office (non-primary), custom Gym Spot
            r_home = await client.post(
                "/profile/locations",
                headers=headers,
                json={"label": "  Home  ", "address": "  Adyar,   Chennai  ", "lat": 13.0067, "lon": 80.2572, "is_primary": True},
            )
            assert r_home.status_code in (200, 201), r_home.text
            home = r_home.json()
            assert home["label"] == "Home"
            assert home["address"] == "Adyar, Chennai"
            assert home["is_primary"] is True
            assert home["user_id"] == uid

            r_office = await client.post(
                "/profile/locations",
                headers=headers,
                json={"label": "Office", "address": "Guindy, Chennai", "lat": 13.0068, "lon": 80.2206, "is_primary": False},
            )
            assert r_office.status_code in (200, 201), r_office.text
            office = r_office.json()
            assert office["is_primary"] is False

            r_custom = await client.post(
                "/profile/locations",
                headers=headers,
                json={"label": "Parents House", "address": "Anna Nagar, Chennai", "lat": 13.085, "lon": 80.2101},
            )
            assert r_custom.status_code in (200, 201), r_custom.text
            custom = r_custom.json()
            assert custom["is_primary"] is False

            # 2. List ordered with primary first
            r_list = await client.get("/profile/locations", headers=headers)
            assert r_list.status_code == 200
            locs = r_list.json()
            assert len(locs) == 3
            assert locs[0]["id"] == home["id"] and locs[0]["is_primary"] is True

            # 3. Toggle is_primary=True on Office via PATCH -> clears Home
            r_toggle = await client.patch(
                f"/profile/locations/{office['id']}",
                headers=headers,
                json={"is_primary": True},
            )
            assert r_toggle.status_code == 200, r_toggle.text
            assert r_toggle.json()["is_primary"] is True

            r_after_toggle = await client.get("/profile/locations", headers=headers)
            after_locs = r_after_toggle.json()
            primaries = [l for l in after_locs if l["is_primary"]]
            assert len(primaries) == 1 and primaries[0]["id"] == office["id"]

            # 4. Update label, address, coords on custom location
            r_upd = await client.patch(
                f"/profile/locations/{custom['id']}",
                headers=headers,
                json={"label": "Weekend Spot", "address": "Besant Nagar, Chennai", "lat": 13.0002, "lon": 80.2668},
            )
            assert r_upd.status_code == 200, r_upd.text
            upd = r_upd.json()
            assert upd["label"] == "Weekend Spot"
            assert upd["address"] == "Besant Nagar, Chennai"
            assert abs(upd["lat"] - 13.0002) < 1e-6 and abs(upd["lon"] - 80.2668) < 1e-6

            # 5. Create new location with is_primary=True -> replaces Office as primary
            r_new_prim = await client.post(
                "/profile/locations",
                headers=headers,
                json={"label": "Airport", "address": "Meenambakkam, Chennai", "lat": 12.9941, "lon": 80.1709, "is_primary": True},
            )
            assert r_new_prim.status_code in (200, 201), r_new_prim.text
            new_prim = r_new_prim.json()
            assert new_prim["is_primary"] is True

            locs_now = (await client.get("/profile/locations", headers=headers)).json()
            assert sum(1 for l in locs_now if l["is_primary"]) == 1
            assert next(l for l in locs_now if l["id"] == new_prim["id"])["is_primary"] is True

            # 6. Delete location
            r_del = await client.delete(f"/profile/locations/{custom['id']}", headers=headers)
            assert r_del.status_code == 200, r_del.text
            assert r_del.json() == {"deleted": True, "id": custom["id"]}

            # 7. Cap of 25 saved locations: add up to 25, 26th returns 400 and preserves primary
            current_count = len((await client.get("/profile/locations", headers=headers)).json())
            for i in range(current_count, 25):
                r_add = await client.post(
                    "/profile/locations",
                    headers=headers,
                    json={"label": f"Spot {i}", "address": f"Street {i}, Chennai", "lat": 13.01, "lon": 80.21},
                )
                assert r_add.status_code in (200, 201), f"Failed creating location #{i+1}: {r_add.text}"

            r_over_cap = await client.post(
                "/profile/locations",
                headers=headers,
                json={"label": "Overflow", "address": "Too Many", "lat": 13.02, "lon": 80.22, "is_primary": True},
            )
            assert r_over_cap.status_code == 400, f"Expected 400 over 25-cap, got {r_over_cap.status_code}: {r_over_cap.text}"

            # Existing primary must still be intact after failed 26th insert
            final_locs = (await client.get("/profile/locations", headers=headers)).json()
            assert len(final_locs) == 25
            assert sum(1 for l in final_locs if l["is_primary"]) == 1

    print("[PASS] Saved locations CRUD, primary swap invariant & 25-cap verified", flush=True)


async def test_saved_locations_idor_malformed_uuid_and_coord_validation():
    print("\n--- [M1] IDOR 404, malformed UUID 422 & coordinate validation 422 ---", flush=True)
    db = FakeSupabaseDB()
    uid_a = "11111111-1111-4111-8111-111111111111"
    uid_b = "22222222-2222-4222-8222-222222222222"
    tok_a = auth_mod._make_token(uid_a)
    tok_b = auth_mod._make_token(uid_b)
    headers_a = {"Authorization": f"Bearer {tok_a}"}
    headers_b = {"Authorization": f"Bearer {tok_b}"}

    async with make_client() as client:
        with patch("httpx.AsyncClient", lambda *a, **kw: MockAsyncClient(db.handle)):
            r_a = await client.post(
                "/profile/locations",
                headers=headers_a,
                json={"label": "Home", "address": "Adyar, Chennai", "lat": 13.0067, "lon": 80.2572, "is_primary": True},
            )
            assert r_a.status_code in (200, 201)
            loc_a_id = r_a.json()["id"]

            r_b = await client.post(
                "/profile/locations",
                headers=headers_b,
                json={"label": "B Home", "address": "Indiranagar, Bengaluru", "lat": 12.9784, "lon": 77.6408, "is_primary": True},
            )
            assert r_b.status_code in (200, 201)

            # 1. IDOR: User B cannot PATCH or DELETE User A's location (returns 404, leaves User B primary untouched)
            r_idor_patch = await client.patch(
                f"/profile/locations/{loc_a_id}",
                headers=headers_b,
                json={"label": "Hacked", "is_primary": True},
            )
            assert r_idor_patch.status_code == 404, f"Expected 404 on IDOR PATCH, got {r_idor_patch.status_code}"

            r_idor_del = await client.delete(f"/profile/locations/{loc_a_id}", headers=headers_b)
            assert r_idor_del.status_code == 404, f"Expected 404 on IDOR DELETE, got {r_idor_del.status_code}"

            # User A's row and User B's primary must both remain intact
            a_locs = (await client.get("/profile/locations", headers=headers_a)).json()
            b_locs = (await client.get("/profile/locations", headers=headers_b)).json()
            assert len(a_locs) == 1 and a_locs[0]["label"] == "Home" and a_locs[0]["is_primary"] is True
            assert len(b_locs) == 1 and b_locs[0]["is_primary"] is True

            # 2. Malformed UUID -> 422 before hitting Supabase
            calls_before = len(db.calls)
            for bad_id in ["not-a-uuid", "12345", "eq.1&select=*"]:
                r_mp = await client.patch(f"/profile/locations/{bad_id}", headers=headers_a, json={"label": "X"})
                assert r_mp.status_code == 422, f"PATCH {bad_id} expected 422, got {r_mp.status_code}"
                r_md = await client.delete(f"/profile/locations/{bad_id}", headers=headers_a)
                assert r_md.status_code == 422, f"DELETE {bad_id} expected 422, got {r_md.status_code}"
            assert len(db.calls) == calls_before, "Malformed UUID should fail validation before calling Supabase"

            # 3. Coordinate & field validation -> 422
            bad_creates = [
                {"label": "BadLatHi", "address": "Addr", "lat": 91.0, "lon": 80.0},
                {"label": "BadLatLo", "address": "Addr", "lat": -91.0, "lon": 80.0},
                {"label": "BadLonHi", "address": "Addr", "lat": 13.0, "lon": 181.0},
                {"label": "BadLonLo", "address": "Addr", "lat": 13.0, "lon": -181.0},
                {"label": "   ", "address": "Addr", "lat": 13.0, "lon": 80.0},
                {"label": "Home", "address": "   ", "lat": 13.0, "lon": 80.0},
                {"label": "L" * 51, "address": "Addr", "lat": 13.0, "lon": 80.0},
                {"label": "Home", "address": "A" * 301, "lat": 13.0, "lon": 80.0},
            ]
            for payload in bad_creates:
                r_bad = await client.post("/profile/locations", headers=headers_a, json=payload)
                assert r_bad.status_code == 422, f"Expected 422 for {payload}, got {r_bad.status_code}: {r_bad.text}"

            # Partial coords on PATCH -> 422
            r_half_lat = await client.patch(f"/profile/locations/{loc_a_id}", headers=headers_a, json={"lat": 13.1})
            assert r_half_lat.status_code == 422
            r_half_lon = await client.patch(f"/profile/locations/{loc_a_id}", headers=headers_a, json={"lon": 80.1})
            assert r_half_lon.status_code == 422

    print("[PASS] IDOR 404, malformed UUID 422 & coordinate validation verified", flush=True)


async def test_challenger_regressions_nan_bool_zwsp_newline_and_rpc_409():
    print("\n--- [M1 Regression] NaN/Inf 422, bool coord 422, zero-width 422, newline collapse & RPC 409 retry ---", flush=True)
    db = FakeSupabaseDB()
    uid = "11111111-1111-4111-8111-111111111111"
    tok = auth_mod._make_token(uid)
    headers = {"Authorization": f"Bearer {tok}"}
    raw_headers = {**headers, "Content-Type": "application/json"}

    async with make_client() as client:
        with patch("httpx.AsyncClient", lambda *a, **kw: MockAsyncClient(db.handle)):
            r_seed = await client.post(
                "/profile/locations",
                headers=headers,
                json={"label": "Home", "address": "Adyar, Chennai", "lat": 13.0067, "lon": 80.2572, "is_primary": False},
            )
            assert r_seed.status_code in (200, 201), r_seed.text
            loc_id = r_seed.json()["id"]

            # 1. NaN / Infinity / -Infinity in JSON body must return 422 (never 500)
            for bad_float in ("NaN", "Infinity", "-Infinity"):
                r_post_nan = await client.post(
                    "/profile/locations",
                    content=f'{{"label":"Test","address":"Addr","lat":{bad_float},"lon":80.0}}',
                    headers=raw_headers,
                )
                assert r_post_nan.status_code == 422, f"POST {bad_float} expected 422, got {r_post_nan.status_code}: {r_post_nan.text}"

                r_patch_nan = await client.patch(
                    f"/profile/locations/{loc_id}",
                    content=f'{{"lat":{bad_float},"lon":80.0}}',
                    headers=raw_headers,
                )
                assert r_patch_nan.status_code == 422, f"PATCH {bad_float} expected 422, got {r_patch_nan.status_code}: {r_patch_nan.text}"

            # 2. Boolean lat/lon must be rejected with 422 (not coerced to 1.0 / 0.0)
            for bool_val in ("true", "false"):
                r_post_bool = await client.post(
                    "/profile/locations",
                    content=f'{{"label":"Test","address":"Addr","lat":{bool_val},"lon":80.0}}',
                    headers=raw_headers,
                )
                assert r_post_bool.status_code == 422, f"POST bool lat={bool_val} expected 422, got {r_post_bool.status_code}"

                r_patch_bool = await client.patch(
                    f"/profile/locations/{loc_id}",
                    content=f'{{"lat":13.0,"lon":{bool_val}}}',
                    headers=raw_headers,
                )
                assert r_patch_bool.status_code == 422, f"PATCH bool lon={bool_val} expected 422, got {r_patch_bool.status_code}"

            # 3. Zero-width characters only -> 422 on profile and locations
            for zwsp in ("\u200b\u200b\ufeff\u2060", " \u200b \u200c "):
                r_prof_zw = await client.patch("/profile", headers=headers, json={"display_name": zwsp})
                assert r_prof_zw.status_code == 422, f"PATCH /profile zwsp expected 422, got {r_prof_zw.status_code}"

                r_loc_zw = await client.post(
                    "/profile/locations",
                    headers=headers,
                    json={"label": zwsp, "address": "Adyar, Chennai", "lat": 13.0, "lon": 80.0},
                )
                assert r_loc_zw.status_code == 422, f"POST /profile/locations zwsp label expected 422, got {r_loc_zw.status_code}"

            # 4. Newlines/tabs/carriage returns collapse to single spaces rather than joining words
            r_nl = await client.patch("/profile", headers=headers, json={"display_name": "Hello\nWorld\tTest\rName"})
            assert r_nl.status_code == 200, r_nl.text
            assert r_nl.json()["display_name"] == "Hello World Test Name"

        # 5. RPC 409 conflict retries once and succeeds
        rpc_attempts = 0
        orig_handle = db.handle

        def rpc_409_once_handler(method, url, params, hdrs, json_body, data):
            nonlocal rpc_attempts
            if urlparse(url).path.endswith("/rest/v1/rpc/set_primary_saved_location") and method == "POST":
                rpc_attempts += 1
                if rpc_attempts == 1:
                    return FakeResponse(409, {"message": "transient serialization conflict"})
            return orig_handle(method, url, params, hdrs, json_body, data)

        with patch("httpx.AsyncClient", lambda *a, **kw: MockAsyncClient(rpc_409_once_handler)):
            r_rpc = await client.patch(
                f"/profile/locations/{loc_id}",
                headers=headers,
                json={"is_primary": True},
            )
            assert r_rpc.status_code == 200, r_rpc.text
            assert rpc_attempts == 2, f"Expected 2 RPC attempts on 409 retry, got {rpc_attempts}"
            assert r_rpc.json()["is_primary"] is True

    print("[PASS] Challenger regressions (NaN/Inf, bool coords, zero-width, newline collapse, RPC 409) verified", flush=True)


async def run_all():
    print("================ RUNNING PROFILE & SAVED LOCATIONS TESTS (M1) ================", flush=True)
    await test_profile_auth_and_x_user_id_guards()
    await test_profile_get_patch_and_auth_me_shape_preserved()
    await test_saved_locations_crud_primary_toggle_and_cap()
    await test_saved_locations_idor_malformed_uuid_and_coord_validation()
    await test_challenger_regressions_nan_bool_zwsp_newline_and_rpc_409()
    print("\n================ ALL M1 PROFILE & LOCATIONS TESTS PASSED ================", flush=True)


if __name__ == "__main__":
    asyncio.run(run_all())
