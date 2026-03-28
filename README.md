# RideHub — Backend

FastAPI backend for RideHub. Handles authentication, real road routing via OSRM, fare calculation, and booking persistence via Supabase.

---

## Flow Diagram

```
Frontend Request
       │
       ▼
┌─────────────────────────────────────────────────────┐
│                  FastAPI (main.py)                  │
│  CORS middleware → allows configured frontend origins│
└──────────────────────┬──────────────────────────────┘
                       │
         ┌─────────────┼──────────────┬──────────────┐
         ▼             ▼              ▼              ▼
   /auth/*        /route/        /rides/search   /bookings/
      │               │               │               │
      ▼               ▼               ▼               ▼
┌──────────┐   ┌────────────┐  ┌───────────┐  ┌────────────┐
│  auth.py │   │  route.py  │  │  rides.py │  │bookings.py │
└────┬─────┘   └─────┬──────┘  └─────┬─────┘  └─────┬──────┘
     │               │               │               │
     ▼               ▼               ▼               ▼
Supabase REST   OSRM Public     Fare engine     Supabase REST
(users table)   API call        (distance-      (bookings table)
                                based pricing)
     │               │               │               │
     ▼               ▼               ▼               ▼
passlib bcrypt  distance_km     Uber / Ola /    INSERT / SELECT
hash/verify     duration_min    Rapido / Metro  via httpx
                polyline        Bus estimates
                is_interstate


Auth Flow Detail:
─────────────────
POST /auth/signup
  → check username exists (Supabase GET users?username=eq.X)
  → hash password with bcrypt
  → INSERT into users table
  → return { id, username }

POST /auth/login
  → GET users?username=eq.X
  → bcrypt.verify(password, hash)
  → return { id, username }

GET /auth/google
  → redirect to Google OAuth consent screen

GET /auth/google/callback
  → exchange code for access_token
  → GET userinfo from Google
  → upsert user in Supabase
  → loginWithGoogle() updates React context
  → redirect to frontend /login?google_id=&google_username=
  → frontend redirects to /profile


Route Flow Detail:
──────────────────
POST /route/
  { from_lat, from_lon, to_lat, to_lon, from_name, to_name }
       │
       ▼
  OSRM public API
  router.project-osrm.org/route/v1/driving/{lon1},{lat1};{lon2},{lat2}
       │
       ▼
  decode polyline → list of [lat, lon] coords
  extract distance_km, duration_min
  detect is_interstate (distance > 100km)
       │
       ▼
  { distance_km, duration_min, polyline, is_interstate }


Fare Calculation:
─────────────────
POST /rides/search
  uses distance_km from OSRM (or haversine fallback)
       │
       ├── Uber X      base + per_km × distance
       ├── Uber XL     higher multiplier
       ├── Ola Mini    lower base fare
       ├── Ola Prime   mid-range
       ├── Rapido Bike cheapest per km
       ├── Metro       flat + per_station estimate
       └── Bus         flat rate
```

---

## Tech Stack

| Layer | Technology |
|---|---|
| Framework | FastAPI 0.111 |
| Language | Python 3.11 |
| Server | Uvicorn (ASGI) |
| Database | PostgreSQL via Supabase |
| DB Client | psycopg2-binary + httpx (Supabase REST) |
| Auth | passlib[bcrypt] — no JWT, session in frontend localStorage |
| Routing | OSRM public API |
| Validation | Pydantic v2 |
| Config | python-dotenv |
| Deployment | Render (free tier) |

---

## API Reference

### `GET /health`
Returns `{ "status": "ok" }`. Used by frontend to wake the Render free-tier instance.

---

### `POST /auth/signup`
```json
{ "username": "alice", "password": "secret123" }
```
Returns `{ "id": "uuid", "username": "alice" }` or `409` if username taken.

---

### `POST /auth/login`
```json
{ "username": "alice", "password": "secret123" }
```
Returns `{ "id": "uuid", "username": "alice" }` or `401` if invalid.

---

### `GET /auth/google`
Redirects to Google OAuth consent screen. Requires `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` to be set.

---

### `POST /route/`
```json
{
  "from_lat": 28.6139, "from_lon": 77.2090,
  "to_lat": 28.5562, "to_lon": 77.1000,
  "from_name": "Connaught Place",
  "to_name": "IGI Airport"
}
```
```json
{
  "distance_km": 14.2,
  "duration_min": 28,
  "polyline": [[28.61, 77.20], [28.60, 77.19], ...],
  "is_interstate": false
}
```

---

### `POST /rides/search`
```json
{
  "from_location": "Connaught Place",
  "to_location": "IGI Airport",
  "from_lat": 28.6139, "from_lon": 77.2090,
  "to_lat": 28.5562, "to_lon": 77.1000
}
```
Returns array of ride options with `service`, `type`, `price`, `duration_min`, `distance_km`.

---

### `POST /bookings/`
```json
{
  "user_id": "uuid",
  "from_location": "Connaught Place",
  "to_location": "IGI Airport",
  "service": "Uber",
  "ride_type": "UberX",
  "price": 487.0
}
```

---

### `GET /bookings/{user_id}`
Returns array of all bookings for the given user.

---

## Project Structure

```
backend/
├── main.py                 # App entry point, CORS, router registration
├── requirements.txt        # Python dependencies
├── .env                    # Local secrets (not committed)
├── .env.example            # Template for all required env vars
├── render.yaml             # Render deployment config
└── app/
    ├── __init__.py
    ├── database.py         # Supabase REST helpers (supabase_headers, rest())
    ├── models/
    │   └── schemas.py      # Pydantic request/response models
    └── routes/
        ├── __init__.py
        ├── auth.py         # Signup, login, Google OAuth
        ├── route.py        # OSRM road routing
        ├── rides.py        # Fare calculation and ride search
        └── bookings.py     # Booking CRUD
```

---

## Getting Started

```bash
# 1. Clone
git clone https://github.com/DivyanshuX9/RideHub.git
cd RideHub/backend

# 2. Create virtual environment
python -m venv venv
venv\Scripts\activate        # Windows
source venv/bin/activate     # macOS/Linux

# 3. Install dependencies
pip install -r requirements.txt

# 4. Configure
cp .env.example .env
# Fill in DATABASE_URL, SUPABASE_URL, SUPABASE_SERVICE_KEY
# For local dev set BACKEND_URL=http://localhost:8000 and FRONTEND_URL=http://localhost:3000

# 5. Run
uvicorn main:app --reload
# → http://localhost:8000
# → http://localhost:8000/docs  (Swagger UI)
```

---

## Environment Variables

| Variable | Description |
|---|---|
| `DATABASE_URL` | PostgreSQL connection string from Supabase |
| `SUPABASE_URL` | Supabase project URL |
| `SUPABASE_SERVICE_KEY` | Supabase service_role key (full DB access) |
| `ALLOWED_ORIGINS` | Comma-separated allowed CORS origins |
| `GOOGLE_CLIENT_ID` | Google OAuth client ID (optional) |
| `GOOGLE_CLIENT_SECRET` | Google OAuth client secret (optional) |
| `BACKEND_URL` | Public URL of this backend (for OAuth redirect URI) |
| `FRONTEND_URL` | Public URL of the frontend (for post-OAuth redirect) |

See `.env.example` for the full template.

---

## Deployment (Render)

The `render.yaml` in this directory configures the Render free-tier web service.

> **Note:** Render free-tier instances spin down after 15 minutes of inactivity. The frontend automatically pings `/health` before auth calls to wake the instance.

---

## Contribution Guidelines

1. Fork the repo and create a feature branch off `master`
2. Follow PEP 8 — keep route logic inside `app/routes/`
3. Add Pydantic models for any new request/response shapes in `app/models/schemas.py`
4. Submit a pull request with a clear description

---

## License

MIT License — see [LICENSE](LICENSE)

---

## Author

Divyanshu Sharma — divyanshu88999@gmail.com
