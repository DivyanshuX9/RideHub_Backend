import asyncio
import base64
import hashlib
import hmac
import json
import os
import sys
import time
from urllib.parse import parse_qs, urlparse
from unittest.mock import patch

os.environ.setdefault("DISABLE_SEARCH_LOGGING", "1")
os.environ.setdefault("SESSION_SECRET", "test_auth_flows_secret_32_bytes_min_seed")
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "test_service_key")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import httpx
from fastapi import HTTPException

from main import app
from app.routes import auth as auth_mod
from app.routes import bookings as bookings_mod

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

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def aclose(self):
        return None


def make_client(base_url: str = "http://test") -> httpx.AsyncClient:
    return _RealAsyncClient(transport=httpx.ASGITransport(app=app), base_url=base_url)


def _reset_auth_state():
    auth_mod._rate_buckets.clear()
    auth_mod._consumed_oauth_nonces.clear()


async def test_supabase_malformed_json_guarded():
    print("\n--- [Auth] _supabase_request malformed JSON guard ---", flush=True)
    _reset_auth_state()

    def handler(method, url, params, headers, json_body, data):
        return FakeResponse(200, json_data=None, text="<html>not json</html>")

    with patch("httpx.AsyncClient", lambda *a, **kw: MockAsyncClient(handler)):
        status, data = await auth_mod._supabase_request("GET", "users")
        assert status == 200
        assert data is None
    print("[PASS] Malformed upstream JSON safely returns None without crashing", flush=True)


async def test_signup_409_race_and_login_trimming():
    print("\n--- [Auth] Signup 409 insert race & Login username trimming ---", flush=True)
    _reset_auth_state()

    pw_hash = auth_mod._hash_password("ValidPass123")

    def handler(method, url, params, headers, json_body, data):
        if "/rest/v1/users" in url and method == "GET":
            if params and "select" in params and "password_hash" in params["select"]:
                assert params["username"] == "eq.alice_trimmed", f"Expected trimmed username, got {params}"
                return FakeResponse(200, [{"id": "usr_trim", "username": "alice_trimmed", "password_hash": pw_hash}])
            return FakeResponse(200, [])
        if "/rest/v1/users" in url and method == "POST":
            return FakeResponse(409, {"message": "duplicate key value violates unique constraint"})
        return FakeResponse(404)

    async with make_client() as client:
        with patch("httpx.AsyncClient", lambda *a, **kw: MockAsyncClient(handler)):
            r_signup = await client.post("/auth/signup", json={"username": "race_user", "password": "ValidPassword123"})
            assert r_signup.status_code == 409, f"Expected 409 on insert race, got {r_signup.status_code}: {r_signup.text}"
            assert r_signup.json()["detail"] == "Username already taken"

            r_login = await client.post("/auth/login", json={"username": "  alice_trimmed  ", "password": "ValidPass123"})
            assert r_login.status_code == 200, f"Expected 200 for trimmed login, got {r_login.text}"
            assert r_login.json()["username"] == "alice_trimmed"

            r_blank = await client.post("/auth/login", json={"username": "   ", "password": "ValidPass123"})
            assert r_blank.status_code == 422, f"Expected 422 for whitespace-only username, got {r_blank.status_code}"

    print("[PASS] Signup 409 race returns 409; Login trims username cleanly", flush=True)


async def test_google_not_configured_redirects():
    print("\n--- [Auth] GET /auth/google unconfigured redirects cleanly ---", flush=True)
    _reset_auth_state()

    async with make_client() as client:
        with patch.object(auth_mod, "GOOGLE_CLIENT_ID", ""), \
             patch.object(auth_mod, "GOOGLE_CLIENT_SECRET", ""), \
             patch.object(auth_mod, "FRONTEND_URL", "https://ride-hub-rho.vercel.app"):
            r1 = await client.get("/auth/google", follow_redirects=False)
            assert r1.status_code in (302, 307)
            assert r1.headers["location"] == "https://ride-hub-rho.vercel.app/login?error=google_not_configured"

            with patch.dict(os.environ, {"ENVIRONMENT": "development", "VERCEL": "", "RENDER": ""}):
                r2 = await client.get("/auth/google", params={"next_origin": "http://localhost:3000"}, follow_redirects=False)
                assert r2.status_code in (302, 307)
                assert r2.headers["location"] == "http://localhost:3000/login?error=google_not_configured"

            r3 = await client.get("/auth/google", params={"next_origin": "https://evil.example.com"}, follow_redirects=False)
            assert r3.status_code in (302, 307)
            assert r3.headers["location"] == "https://ride-hub-rho.vercel.app/login?error=google_not_configured"

    print("[PASS] Unconfigured Google OAuth redirects to trusted frontend ?error=google_not_configured", flush=True)


async def test_oauth_state_3part_4part_and_origin_validation():
    print("\n--- [Auth] OAuth state 3-part/4-part & strict origin validation ---", flush=True)
    _reset_auth_state()

    # 0-arg 3-part backward compatibility
    s3 = auth_mod._make_oauth_state()
    assert len(s3.split(".")) == 3
    assert auth_mod._verify_oauth_state(s3) is True
    assert auth_mod._extract_oauth_state_origin(s3) is None

    # 4-part base64url (no padding, no dots)
    origin = "https://ride-hub-git-feature-auth.vercel.app"
    s4 = auth_mod._make_oauth_state(origin)
    parts = s4.split(".")
    assert len(parts) == 4
    assert "=" not in parts[2]
    assert auth_mod._verify_oauth_state(s4) is True
    assert auth_mod._extract_oauth_state_origin(s4) == origin

    # Tampered signature rejected
    tampered = f"{parts[0]}.{parts[1]}.{parts[2]}.0000000000000000"
    assert auth_mod._verify_oauth_state(tampered) is False
    assert auth_mod._extract_oauth_state_origin(tampered) is None

    # Untrusted origin encoded in signed state still rejected on extraction
    evil_s4 = auth_mod._make_oauth_state("https://evil-ride-hub.vercel.app")
    assert auth_mod._verify_oauth_state(evil_s4) is True
    assert auth_mod._extract_oauth_state_origin(evil_s4) is None

    # Non-prod vs prod localhost trust
    with patch.dict(os.environ, {"ENVIRONMENT": "development", "VERCEL": "", "RENDER": "", "ALLOWED_ORIGINS": ""}):
        assert auth_mod._is_trusted_frontend_origin("http://localhost:3000") is True
        assert auth_mod._is_trusted_frontend_origin("http://127.0.0.1:3000") is True
        assert auth_mod._is_trusted_frontend_origin("http://localhost:3000/login") is False
        assert auth_mod._is_trusted_frontend_origin("http://localhost:3000@evil.com") is False
        assert auth_mod._is_trusted_frontend_origin("javascript:alert(1)") is False

    with patch.dict(os.environ, {"VERCEL": "1", "ALLOWED_ORIGINS": "https://ride-hub-rho.vercel.app"}):
        assert auth_mod._is_trusted_frontend_origin("http://localhost:3000") is False
        assert auth_mod._is_trusted_frontend_origin("https://ride-hub-rho.vercel.app") is True

    print("[PASS] 3-part & 4-part OAuth state and origin allowlist verified", flush=True)


async def test_effective_backend_url_and_google_409_race():
    print("\n--- [Auth] Allowlisted _effective_backend_url & Google callback 409 race ---", flush=True)
    _reset_auth_state()

    seen_token_redirect_uris: list[str] = []
    existing_user = {"id": "usr_google_race_1", "username": auth_mod._google_username_for_email("race.google@example.com")}
    get_count = 0

    def handler(method, url, params, headers, json_body, data):
        nonlocal get_count
        if "oauth2.googleapis.com/token" in url:
            seen_token_redirect_uris.append(data.get("redirect_uri", ""))
            return FakeResponse(200, {"access_token": "tok_race"})
        if "googleapis.com/oauth2/v2/userinfo" in url:
            return FakeResponse(200, {"email": "race.google@example.com", "verified_email": True})
        if "/rest/v1/users" in url and method == "GET":
            get_count += 1
            if get_count == 1:
                return FakeResponse(200, [])
            return FakeResponse(200, [existing_user])
        if "/rest/v1/users" in url and method == "POST":
            return FakeResponse(409, {"message": "duplicate key"})
        return FakeResponse(404)

    with patch.object(auth_mod, "GOOGLE_CLIENT_ID", "cid_test"), \
         patch.object(auth_mod, "GOOGLE_CLIENT_SECRET", "csec_test"), \
         patch.object(auth_mod, "BACKEND_URL", "https://backend-six-snowy-71.vercel.app"), \
         patch.object(auth_mod, "FRONTEND_URL", "https://ride-hub-rho.vercel.app"), \
         patch("httpx.AsyncClient", lambda *a, **kw: MockAsyncClient(handler)):

        # 1. Local dev on http://localhost:8000 uses http://localhost:8000/auth/google/callback
        with patch.dict(os.environ, {"ENVIRONMENT": "development", "VERCEL": "", "RENDER": ""}):
            async with make_client(base_url="http://localhost:8000") as local_client:
                r_auth = await local_client.get(
                    "/auth/google",
                    params={"next_origin": "http://localhost:3000"},
                    headers={"X-Forwarded-Host": "evil.attacker.com"},
                    follow_redirects=False,
                )
                assert r_auth.status_code in (302, 307)
                auth_qs = parse_qs(urlparse(r_auth.headers["location"]).query)
                assert auth_qs["redirect_uri"][0] == "http://localhost:8000/auth/google/callback"
                state = auth_qs["state"][0]

                r_cb = await local_client.get(
                    "/auth/google/callback",
                    params={"code": "g_code", "state": state},
                    follow_redirects=False,
                )
                assert r_cb.status_code in (302, 307)
                assert seen_token_redirect_uris[-1] == "http://localhost:8000/auth/google/callback"
                cb_loc = r_cb.headers["location"]
                assert cb_loc.startswith("http://localhost:3000/login?oauth_code=")

        # 2. When VERCEL=1, spoofed Host: localhost:8000 MUST NOT override BACKEND_URL
        with patch.dict(os.environ, {"VERCEL": "1", "RENDER": ""}):
            async with make_client(base_url="http://localhost:8000") as prod_client:
                r_prod = await prod_client.get("/auth/google", follow_redirects=False)
                prod_qs = parse_qs(urlparse(r_prod.headers["location"]).query)
                assert prod_qs["redirect_uri"][0] == "https://backend-six-snowy-71.vercel.app/auth/google/callback"

    print("[PASS] Allowlisted _effective_backend_url & Google 409 insert race recovery verified", flush=True)


async def test_per_request_cookie_flags_and_logout_match():
    print("\n--- [Auth] Per-request Secure/SameSite cookie flags & logout match ---", flush=True)
    _reset_auth_state()

    pw_hash = auth_mod._hash_password("Secret123!")

    def handler(method, url, params, headers, json_body, data):
        if "/rest/v1/users" in url and method == "GET":
            return FakeResponse(200, [{"id": "usr_cookie_1", "username": "cookie_user", "password_hash": pw_hash}])
        return FakeResponse(404)

    with patch.object(auth_mod, "BACKEND_URL", "https://backend-six-snowy-71.vercel.app"), \
         patch.object(auth_mod, "FRONTEND_URL", "https://ride-hub-rho.vercel.app"), \
         patch("httpx.AsyncClient", lambda *a, **kw: MockAsyncClient(handler)):

        # Local HTTP -> Secure omitted, SameSite=lax
        with patch.dict(os.environ, {"ENVIRONMENT": "development", "VERCEL": "", "RENDER": ""}):
            async with make_client(base_url="http://localhost:8000") as http_client:
                r_in = await http_client.post("/auth/login", json={"username": "cookie_user", "password": "Secret123!"})
                assert r_in.status_code == 200
                set_cookie_in = r_in.headers.get("set-cookie", "")
                assert "samesite=lax" in set_cookie_in.lower()
                assert "; secure" not in set_cookie_in.lower()

                r_out = await http_client.post("/auth/logout")
                assert r_out.status_code == 200
                set_cookie_out = r_out.headers.get("set-cookie", "")
                assert "samesite=lax" in set_cookie_out.lower()
                assert "; secure" not in set_cookie_out.lower()

        # Cross-origin HTTPS -> Secure + SameSite=none
        async with make_client(base_url="https://backend-six-snowy-71.vercel.app") as https_client:
            r_in_https = await https_client.post(
                "/auth/login",
                json={"username": "cookie_user", "password": "Secret123!"},
                headers={"Origin": "https://ride-hub-rho.vercel.app", "X-Forwarded-Proto": "https"},
            )
            assert r_in_https.status_code == 200
            sc_https_in = r_in_https.headers.get("set-cookie", "")
            assert "samesite=none" in sc_https_in.lower()
            assert "; secure" in sc_https_in.lower()

            r_out_https = await https_client.post(
                "/auth/logout",
                headers={"Origin": "https://ride-hub-rho.vercel.app", "X-Forwarded-Proto": "https"},
            )
            assert r_out_https.status_code == 200
            sc_https_out = r_out_https.headers.get("set-cookie", "")
            assert "samesite=none" in sc_https_out.lower()
            assert "; secure" in sc_https_out.lower()

    print("[PASS] Per-request cookie flags & matching logout deletion verified", flush=True)


async def test_auth_me_db_states_and_oauth_code_rsplit():
    print("\n--- [Auth] /auth/me DB outcomes, empty Bearer & _verify_oauth_code rsplit ---", flush=True)
    _reset_auth_state()

    # _verify_oauth_code rsplit(".", 3) supports user_id containing "."
    dotted_code = auth_mod._make_oauth_code("usr.with.dots")
    parsed_uid, _, _ = auth_mod._verify_oauth_code(dotted_code)
    assert parsed_uid == "usr.with.dots"

    uid = "usr_me_states"
    tok = auth_mod._make_token(uid)

    # Empty Bearer fallback in bookings._resolve_user
    assert bookings_mod._resolve_user(None, "Bearer ", cookie_token=tok) == uid

    async with make_client() as client:
        # 1. DB 200 with user row -> returns username & session_token
        with patch("httpx.AsyncClient", lambda *a, **kw: MockAsyncClient(
            lambda m, u, p, h, j, d: FakeResponse(200, [{"id": uid, "username": "db_alice"}])
        )):
            r_ok = await client.get("/auth/me", headers={"Authorization": "Bearer  "}, cookies={"session_token": tok})
            assert r_ok.status_code == 200
            assert r_ok.json() == {"id": uid, "username": "db_alice", "authenticated": True, "session_token": tok}

        # 2. DB 200 with [] (deleted user) -> returns 401
        with patch("httpx.AsyncClient", lambda *a, **kw: MockAsyncClient(
            lambda m, u, p, h, j, d: FakeResponse(200, [])
        )):
            r_deleted = await client.get("/auth/me", headers={"Authorization": f"Bearer {tok}"})
            assert r_deleted.status_code == 401

        # 3. DB 400 / 500 -> safe fallback without username
        with patch("httpx.AsyncClient", lambda *a, **kw: MockAsyncClient(
            lambda m, u, p, h, j, d: FakeResponse(400, {"message": "invalid input syntax for type uuid"})
        )):
            r_400 = await client.get("/auth/me", headers={"Authorization": f"Bearer {tok}"})
            assert r_400.status_code == 200
            assert r_400.json() == {"id": uid, "authenticated": True, "session_token": tok}

        # 4. DB network error -> safe fallback without username
        def err_handler(m, u, p, h, j, d):
            raise httpx.ConnectError("connection failed")

        with patch("httpx.AsyncClient", lambda *a, **kw: MockAsyncClient(err_handler)):
            r_err = await client.get("/auth/me", headers={"Authorization": f"Bearer {tok}"})
            assert r_err.status_code == 200
            assert r_err.json() == {"id": uid, "authenticated": True, "session_token": tok}

    print("[PASS] /auth/me DB states, empty Bearer fallback & rsplit OAuth code verified", flush=True)


async def run_all():
    print("================ RUNNING AUTH & OAUTH FLOW TESTS ================", flush=True)
    await test_supabase_malformed_json_guarded()
    await test_signup_409_race_and_login_trimming()
    await test_google_not_configured_redirects()
    await test_oauth_state_3part_4part_and_origin_validation()
    await test_effective_backend_url_and_google_409_race()
    await test_per_request_cookie_flags_and_logout_match()
    await test_auth_me_db_states_and_oauth_code_rsplit()
    print("\n================ ALL AUTH & OAUTH FLOW TESTS PASSED ================", flush=True)


if __name__ == "__main__":
    asyncio.run(run_all())
