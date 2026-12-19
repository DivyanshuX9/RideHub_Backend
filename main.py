from contextlib import asynccontextmanager
import logging
import math
import os
import sys
from typing import Any
from dotenv import load_dotenv

load_dotenv()

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from strawberry.fastapi import GraphQLRouter
from app import chennai_gtfs, chennai_metro
from app.http_client import close_http_client
from app.routes import rides, bookings, route, auth, geocode, transit, profile
from app.graphql_schema import schema, get_graphql_context

logger = logging.getLogger(__name__)

# Fail fast if critical env vars are missing
_required = ["SUPABASE_URL", "SUPABASE_SERVICE_KEY"]
_is_production = (
    os.getenv("ENVIRONMENT", "").strip().lower() == "production"
    or os.getenv("VERCEL", "").strip() == "1"
    or os.getenv("RENDER", "").strip() == "1"
)
if _is_production:
    _required.append("SESSION_SECRET")

_missing = [v for v in _required if not (os.getenv(v) or "").strip()]
if _missing:
    print(f"ERROR: Missing required env vars: {', '.join(_missing)}", file=sys.stderr)
    sys.exit(1)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    try:
        chennai_gtfs._get_index()
    except Exception as exc:
        logger.warning("Failed to preload Chennai MTC GTFS index: %s", exc)
    try:
        chennai_metro._get_index()
    except Exception as exc:
        logger.warning("Failed to preload Chennai CMRL Metro index: %s", exc)
    try:
        yield
    finally:
        await close_http_client()


app = FastAPI(title="RideHub API", version="1.0.0", lifespan=lifespan)


def _sanitize_validation_value(val: Any) -> Any:
    if isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
        return str(val)
    if isinstance(val, dict):
        return {k: _sanitize_validation_value(v) for k, v in val.items()}
    if isinstance(val, (list, tuple)):
        return [_sanitize_validation_value(v) for v in val]
    if isinstance(val, BaseException):
        return str(val)
    if isinstance(val, bytes):
        return val.decode("utf-8", errors="replace")
    return val


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(_request: Request, exc: RequestValidationError):
    sanitized = _sanitize_validation_value(exc.errors())
    return JSONResponse(
        status_code=422,
        content={"detail": jsonable_encoder(sanitized)},
    )

_default_origins = "http://localhost:3000,https://ride-hub-rho.vercel.app"
_origins_env = os.getenv("ALLOWED_ORIGINS", _default_origins)


def _normalize_origin(origin: str) -> str:
    return origin.strip().rstrip("/")


allowed_origins = [
    origin
    for origin in (_normalize_origin(o) for o in _origins_env.split(","))
    if origin
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_origin_regex=r"^https://ride-hub(-[a-z0-9-]+)?\.vercel\.app$",
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-User-Id"],
)
app.add_middleware(GZipMiddleware, minimum_size=500)

app.include_router(route.router)
app.include_router(rides.router)
app.include_router(bookings.router)
app.include_router(auth.router)
app.include_router(geocode.router)
app.include_router(transit.router)
app.include_router(profile.router)

graphql_app = GraphQLRouter(schema, context_getter=get_graphql_context)
app.include_router(graphql_app, prefix="/graphql")


@app.get("/health")
def health():
    return {"status": "ok"}
