import os
import sys
from dotenv import load_dotenv

load_dotenv()

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from strawberry.fastapi import GraphQLRouter
from app.routes import rides, bookings, route, auth
from app.graphql_schema import schema, get_graphql_context

# Fail fast if critical env vars are missing
_required = ["SUPABASE_URL", "SUPABASE_SERVICE_KEY"]
_missing = [v for v in _required if not os.getenv(v)]
if _missing:
    print(f"ERROR: Missing required env vars: {', '.join(_missing)}", file=sys.stderr)
    sys.exit(1)

app = FastAPI(title="RideHub API", version="1.0.0")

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
    allow_origin_regex=r"https://.*ride-hub.*\.vercel\.app",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(route.router)
app.include_router(rides.router)
app.include_router(bookings.router)
app.include_router(auth.router)

graphql_app = GraphQLRouter(schema, context_getter=get_graphql_context)
app.include_router(graphql_app, prefix="/graphql")


@app.get("/health")
def health():
    return {"status": "ok"}
