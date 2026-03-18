from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from app.routes import rides, bookings, route

app = FastAPI(title="RideHub API", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000"],
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(route.router)
app.include_router(rides.router)
app.include_router(bookings.router)


@app.get("/health")
def health():
    return {"status": "ok"}
