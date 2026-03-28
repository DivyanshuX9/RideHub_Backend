# RideHub Backend — Future Improvements

## Security (High Priority)

### 1. Real server-side sessions / JWT
Currently the app stores `{ id, username }` in `localStorage` and trusts it as identity.
Anyone can edit storage or craft the Google OAuth redirect URL to impersonate another user.

**Fix:**
- Issue signed JWTs (short TTL + refresh token) or opaque session IDs after verified login/OAuth
- Store session in `httpOnly`, `Secure`, `SameSite=Strict` cookies set only by the backend
- Never treat URL params or `localStorage` as authoritative identity

### 2. Bookings IDOR
`GET /bookings/{user_id}` and `POST /bookings/` have no auth check — any caller can read or
create bookings for any `user_id`. Requires JWT/session (above) to fix properly.

**Fix:**
- After JWT is in place, extract `user_id` from the verified token, not from the request body/path
- Reject requests where token `user_id` != requested `user_id`

### 3. Rate limiting on auth endpoints
`/auth/login` and `/auth/signup` have no rate limiting — vulnerable to brute force and signup spam.

**Fix:**
- Add `slowapi` or similar middleware
- Limit to ~5 login attempts per IP per minute

### 4. OAuth `state` persistence
`state` param is generated but not stored server-side (no session yet), so it can't be verified
on callback. Once sessions exist, store `state` in the session and verify on callback.

---

## Infrastructure

### 5. HTTPS for OSRM
`route.py` calls `http://router.project-osrm.org` (plain HTTP).
For production, either use the HTTPS endpoint or self-host OSRM.

**Fix:**
```python
OSRM_BASE = "https://router.project-osrm.org/route/v1/driving"
```
Or deploy a self-hosted OSRM instance for reliability and no rate limits.

### 6. Async consistency
`route.py` uses `httpx.AsyncClient` (correct for async FastAPI).
`auth.py`, `bookings.py`, `rides.py` use sync `httpx.Client` which blocks the event loop.

**Fix:** Migrate all route handlers to `async def` + `httpx.AsyncClient`.

### 7. Timeouts on all httpx calls
Some sync `httpx.Client` calls lack explicit timeouts — a slow Supabase response can hang a worker.

**Fix:** Add `timeout=10` to all `httpx.Client()` instantiations.

---

## Compliance & Privacy

### 8. Privacy policy required
The following personal/locational data flows through the system:
- Search strings and coordinates → Nominatim (browser), OSRM, Supabase `searches` table
- Email address → pulled from Google OAuth, stored as username in Supabase
- Trip history → stored in Supabase `bookings` table

**Required for EU/UK users (GDPR), California users (CCPA):**
- Privacy policy describing what data is collected, why, how long it's kept
- Lawful basis for processing (consent or legitimate interest)
- User rights: access, deletion, portability
- Contact for data requests

### 9. Nominatim usage policy
Heavy or commercial use of Nominatim requires:
- A proper identifying `User-Agent` header (not the browser default)
- Caching results to avoid hammering the OSM servers
- Self-hosting for high traffic or app store distribution

**Fix:** Proxy Nominatim calls through the backend with a custom `User-Agent` and response cache.

### 10. PII in URLs
Results page puts `from`/`to` locations and coordinates in query strings.
These appear in server logs, browser history, referrer headers, and shared links.

**Fix:** Use POST + server-side session or short-lived tokens for sensitive route params.

---

## Real Provider Integration

### 11. Live ride pricing APIs
Currently all prices are calculated from a static fare catalog (`rides.py`).

**When ready:**
- Uber: [Uber Price Estimates API](https://developer.uber.com/docs/riders/references/api/v1.2/estimates-price-get)
- Ola: Ola Developer API (requires partnership)
- Rapido: No public API currently available
- Metro/Bus: City-specific GTFS feeds (e.g. Delhi Metro GTFS)

### 12. Google Maps / Directions API
Currently using free OSRM public instance (HTTP, rate-limited, no SLA).

**When ready:**
- Replace with Google Maps Directions API for production reliability
- Set `GOOGLE_MAPS_API_KEY` in env and update `route.py`
