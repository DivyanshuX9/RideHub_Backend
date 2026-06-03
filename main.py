import os
import sys
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from app.routes import rides, bookings, route, auth

# Fail fast if critical env vars are missing
_required = ["SUPABASE_URL", "SUPABASE_SERVICE_KEY", "SESSION_SECRET"]
_missing = [v for v in _required if not os.getenv(v)]
if _missing:
    print(f"ERROR: Missing required env vars: {', '.join(_missing)}", file=sys.stderr)
    sys.exit(1)

app = FastAPI(title="RideHub API", version="1.0.0")

_origins_env = os.getenv("ALLOWED_ORIGINS", "http://localhost:3000")
allowed_origins = [o.strip() for o in _origins_env.split(",")]

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization", "X-User-Id"],
)

app.include_router(route.router)
app.include_router(rides.router)
app.include_router(bookings.router)
app.include_router(auth.router)


@app.get("/health")
def health():
    return {"status": "ok"}
