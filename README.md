# RideHub - Backend

This is the backend API for RideHub, a ride aggregation platform. It handles ride search, real road routing, booking persistence, and location-based distance calculation.

---

## Tech Stack

- **Python 3.11**
- **FastAPI** - High-performance async web framework
- **Uvicorn** - ASGI server
- **PostgreSQL** - Relational database (hosted on Supabase)
- **psycopg2** - PostgreSQL adapter for Python
- **Supabase** - Managed PostgreSQL database and backend-as-a-service
- **OSRM (Open Source Routing Machine)** - Real road routing, distance, and ETA via public API
- **httpx** - Async HTTP client for calling OSRM
- **polyline** - Decoding Google-encoded polylines from OSRM responses
- **Pydantic v2** - Data validation and serialization
- **python-dotenv** - Environment variable management

---

## Features

- **POST /route/** - Returns real road distance (km), duration (min), road-following polyline coordinates, and interstate detection using OSRM
- **POST /rides/search** - Returns fare estimates for all services (Uber, Ola, Rapido, Metro, Bus) calculated from real coordinates
- **POST /bookings/** - Creates and persists a booking to Supabase
- **GET /bookings/{user_id}** - Fetches all bookings for a user from Supabase
- **GET /health** - Health check endpoint

---

## Getting Started

1. Clone the repo:

   ```bash
   git clone https://github.com/your-username/ridehub-backend.git
   cd ridehub-backend
   ```

2. Create and activate a virtual environment:

   ```bash
   python -m venv venv
   venv\Scripts\activate      # Windows
   source venv/bin/activate   # macOS/Linux
   ```

3. Install dependencies:

   ```bash
   pip install -r requirements.txt
   ```

4. Copy the environment file and fill in your Supabase connection string:

   ```bash
   cp .env.example .env
   ```

5. Start the development server:

   ```bash
   uvicorn main:app --reload
   ```

   API will be available at http://localhost:8000

   Interactive docs at http://localhost:8000/docs

---

## Environment Variables

See `.env.example` for all required variables.

```env
DATABASE_URL=postgresql://user:password@host:5432/dbname
```

---

## Project Structure

```
ridehub-backend/
├── main.py               # FastAPI app entry point, CORS, router registration
├── requirements.txt      # Python dependencies
├── .env                  # Local environment variables (not committed)
├── .env.example          # Template for required environment variables
└── app/
    ├── database.py       # Supabase PostgreSQL connection via psycopg2
    ├── models/
    │   └── schemas.py    # Pydantic models for all request/response types
    └── routes/
        ├── route.py      # OSRM road routing endpoint
        ├── rides.py      # Ride search and fare calculation
        └── bookings.py   # Booking creation and retrieval
```

---

## API Reference

### POST /route/

Request:
```json
{
  "from_lat": 12.8406,
  "from_lon": 80.1534,
  "to_lat": 12.9941,
  "to_lon": 80.1709,
  "from_name": "VIT Chennai",
  "to_name": "Chennai Airport"
}
```

Response:
```json
{
  "distance_km": 18.4,
  "duration_min": 32,
  "polyline": [[12.84, 80.15], ...],
  "is_interstate": false
}
```

### POST /rides/search

Request:
```json
{
  "from_location": "VIT Chennai",
  "to_location": "Chennai Airport",
  "from_lat": 12.8406,
  "from_lon": 80.1534,
  "to_lat": 12.9941,
  "to_lon": 80.1709
}
```

---

## Contribution Guidelines

Contributions are welcome. To get started:

1. Fork the repo and create a feature branch.
2. Follow PEP 8 style and keep route logic inside the routes/ directory.
3. Submit a pull request with a clear description of your changes.

---

## License

This project is licensed under the [MIT License](LICENSE).

---

## Author

Divyanshu Sharma
divyanshu88999@gmail.com
