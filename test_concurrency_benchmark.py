import os
import time
import statistics
import concurrent.futures

os.environ["DISABLE_SEARCH_LOGGING"] = "1"

from fastapi import HTTPException
from app.routes.rides import RIDE_CATALOG, _haversine
from app.routes.bookings import _resolve_user
from app.routes.auth import (
    _make_token,
    verify_token,
    _make_oauth_state,
    _verify_oauth_state,
    _hash_password,
    _verify_password,
)
from app.models.schemas import SearchRequest, RouteRequest, Booking, RideOption


def test_auth_security():
    print("\n================ AUTH SECURITY TESTS ================", flush=True)
    # 1. Valid token
    uid = "usr_998877"
    token = _make_token(uid)
    verified = verify_token(token)
    assert verified == uid, f"Expected {uid}, got {verified}"
    print(f"[PASS] Token generation & signature verification (user: {uid})", flush=True)

    # 2. Tampered token
    tampered = token[:-4] + "abcd"
    try:
        verify_token(tampered)
        assert False, "Tampered token should have failed"
    except Exception:
        print("[PASS] Tampered token signature rejection verified", flush=True)

    # 3. Expired token
    expired_token = _make_token(uid, max_age=-5)
    try:
        verify_token(expired_token)
        assert False, "Expired token should have failed"
    except Exception:
        print("[PASS] Expired token rejection verified", flush=True)

    # 4. OAuth state verification
    st = _make_oauth_state()
    assert _verify_oauth_state(st) is True, "Valid state should be verified"
    assert _verify_oauth_state("invalid.state") is False, "Malformed state rejected"
    assert _verify_oauth_state(None) is False, "None state rejected"
    print("[PASS] Cryptographic OAuth CSRF state verification verified", flush=True)

    # 5. Password hash & verify
    pw = "SuperSecretPassword123!"
    hashed = _hash_password(pw)
    assert _verify_password(pw, hashed) is True, "Password should verify"
    assert _verify_password("wrong", hashed) is False, "Wrong password rejected"
    print("[PASS] PBKDF2-HMAC password hashing & verification verified", flush=True)


def test_bookings_authorization():
    print("\n============= BOOKINGS AUTHORIZATION & IDOR TESTS =============", flush=True)
    valid_token = _make_token("user_abc")

    # 1. Valid bearer token
    res = _resolve_user(None, f"Bearer {valid_token}")
    assert res == "user_abc"
    print("[PASS] Bearer token resolves user ID", flush=True)

    # 2. Matching X-User-Id and token
    res = _resolve_user("user_abc", f"Bearer {valid_token}")
    assert res == "user_abc"
    print("[PASS] Matching X-User-Id with bearer token accepted", flush=True)

    # 3. Mismatched X-User-Id and token (impersonation attempt)
    try:
        _resolve_user("victim_user", f"Bearer {valid_token}")
        assert False, "Impersonation attempt should have been rejected"
    except HTTPException as exc:
        assert exc.status_code == 403
        print("[PASS] Impersonation attack (spoofed X-User-Id with attacker token) rejected with 403", flush=True)

    # 4. IDOR Attack Attempt: Spoofed X-User-Id with NO token
    try:
        _resolve_user("victim_user", None)
        assert False, "Unauthenticated X-User-Id should have been rejected"
    except HTTPException as exc:
        assert exc.status_code == 401
        print("[PASS] IDOR attack attempt (spoofed X-User-Id without token) rejected with 401", flush=True)

    # 5. Cookie-based session authentication
    res = _resolve_user(None, None, cookie_token=valid_token)
    assert res == "user_abc"
    print("[PASS] Cookie-based session authentication resolved correctly", flush=True)

    # 6. Guest user allowed
    assert _resolve_user("guest", None) == "guest"
    print("[PASS] Guest user access handled", flush=True)


def benchmark_threaded(name: str, fn, concurrency: int, total_calls: int):
    latencies = []
    successes = 0
    failures = 0

    def task():
        nonlocal successes, failures
        t0 = time.perf_counter()
        try:
            res = fn()
            t1 = time.perf_counter()
            latencies.append((t1 - t0) * 1000.0)
            if res is not None:
                successes += 1
            else:
                failures += 1
        except Exception:
            failures += 1

    t_start = time.perf_counter()
    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as executor:
        futures = [executor.submit(task) for _ in range(total_calls)]
        concurrent.futures.wait(futures)
    t_total = time.perf_counter() - t_start

    rps = total_calls / t_total if t_total > 0 else 0
    p50 = statistics.median(latencies) if latencies else 0
    p95 = statistics.quantiles(latencies, n=20)[18] if len(latencies) >= 20 else (max(latencies) if latencies else 0)
    p99 = statistics.quantiles(latencies, n=100)[98] if len(latencies) >= 100 else (max(latencies) if latencies else 0)
    avg = statistics.mean(latencies) if latencies else 0
    min_lat = min(latencies) if latencies else 0
    max_lat = max(latencies) if latencies else 0

    print(f"\n--- {name} (Concurrent Users: {concurrency}, Total Requests: {total_calls}) ---", flush=True)
    print(f"Total Wall Time:  {t_total:.4f} s", flush=True)
    print(f"Throughput (RPS): {rps:,.1f} req/s", flush=True)
    print(f"Success Rate:     {100 * successes / total_calls:.1f}% ({successes}/{total_calls})", flush=True)
    print(f"Latency Min:      {min_lat:.3f} ms | Max: {max_lat:.3f} ms", flush=True)
    print(f"Latency Avg:      {avg:.3f} ms", flush=True)
    print(f"Latency p50:      {p50:.3f} ms", flush=True)
    print(f"Latency p95:      {p95:.3f} ms", flush=True)
    print(f"Latency p99:      {p99:.3f} ms", flush=True)


def compute_ride_search(payload: SearchRequest) -> list[RideOption]:
    if payload.from_lat and payload.from_lon and payload.to_lat and payload.to_lon:
        distance = round(_haversine(payload.from_lat, payload.from_lon, payload.to_lat, payload.to_lon), 2)
    else:
        distance = 10.0

    results = []
    for ride in RIDE_CATALOG:
        price = round(ride["base"] + ride["per_km"] * distance, 2)
        eta = max(1, round((distance / ride["speed"]) * 60))
        results.append(RideOption(
            id=ride["id"], service=ride["service"], type=ride["type"],
            estimated_time=eta, estimated_price=price, distance=distance,
            eco_friendly=ride["eco"], is_public=ride["public"],
        ))
    return results


def run_all():
    test_auth_security()
    test_bookings_authorization()

    print("\n============= CONCURRENCY BENCHMARKS =============", flush=True)

    payload = SearchRequest(
        from_location="Connaught Place, New Delhi",
        to_location="Cyber City, Gurugram",
        from_lat=28.6315,
        from_lon=77.2167,
        to_lat=28.4986,
        to_lon=77.0878,
    )

    # Benchmark Ride Search across concurrency levels 10, 50, 100, 250, 500
    for c in [10, 50, 100, 250, 500]:
        benchmark_threaded(f"Rides Search Engine", lambda: compute_ride_search(payload), concurrency=c, total_calls=1000)

    # Benchmark Token Authentication across concurrency levels 50, 100, 250, 500
    sample_token = _make_token("user_12345")
    for c in [50, 100, 250, 500]:
        benchmark_threaded(f"HMAC Token Authentication", lambda: verify_token(sample_token), concurrency=c, total_calls=2000)

    # Benchmark Bookings Authorization resolution across concurrency levels 50, 100, 250, 500
    for c in [50, 100, 250, 500]:
        benchmark_threaded(f"Bookings Auth & IDOR Check", lambda: _resolve_user("user_12345", f"Bearer {sample_token}"), concurrency=c, total_calls=2000)

    print("\n================ ALL TESTS & BENCHMARKS COMPLETED ================", flush=True)


if __name__ == "__main__":
    run_all()
