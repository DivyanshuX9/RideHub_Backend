from typing import Optional


CITY_TRANSIT_PROFILES = {
    "chennai": {
        "bbox": (12.75, 79.95, 13.30, 80.40),
        "keywords": (
            "chennai", "madras", "tambaram", "velachery", "adyar", "guindy",
            "t nagar", "anna nagar", "koyambedu", "tidel", "omr", "sholinganallur",
            "avadi", "chromepet", "egmore", "mylapore", "porur", "perambur",
            "st thomas mount", "meenambakkam",
        ),
        "metro": {
            "operator": "CMRL Metro",
            "speed_kmh": 38.0,
            "headway_min": 8,
            "slabs": [(2.0, 10.0), (5.0, 20.0), (12.0, 30.0), (21.0, 40.0), (9999.0, 50.0)],
        },
        "bus": {
            "operator": "MTC Bus",
            "speed_kmh": 22.0,
            "headway_min": 10,
            "slabs": [(4.0, 5.0), (10.0, 10.0), (18.0, 15.0), (26.0, 20.0), (9999.0, 30.0)],
        },
    },
    "delhi": {
        "bbox": (28.35, 76.80, 28.90, 77.55),
        "keywords": (
            "delhi", "new delhi", "gurugram", "gurgaon", "noida", "faridabad",
            "ghaziabad", "dwarka", "connaught", "rohini", "saket", "aerocity",
            "hauz khas", "chandni chowk", "indira gandhi", "cyber city",
        ),
        "metro": {
            "operator": "DMRC Metro",
            "speed_kmh": 40.0,
            "headway_min": 6,
            "slabs": [(2.0, 10.0), (5.0, 20.0), (12.0, 30.0), (21.0, 40.0), (32.0, 50.0), (9999.0, 60.0)],
        },
        "bus": {
            "operator": "DTC Bus",
            "speed_kmh": 22.0,
            "headway_min": 10,
            "slabs": [(4.0, 5.0), (10.0, 10.0), (20.0, 15.0), (9999.0, 25.0)],
        },
    },
    "bengaluru": {
        "bbox": (12.75, 77.35, 13.20, 77.85),
        "keywords": (
            "bengaluru", "bangalore", "koramangala", "indiranagar", "whitefield",
            "electronic city", "majestic", "mg road", "yelahanka", "marathahalli",
            "jayanagar", "hebbal", "kempegowda", "hsr layout", "btm",
        ),
        "metro": {
            "operator": "Namma Metro",
            "speed_kmh": 36.0,
            "headway_min": 8,
            "slabs": [(2.0, 10.0), (4.0, 15.0), (6.0, 20.0), (10.0, 30.0), (15.0, 40.0), (20.0, 50.0), (9999.0, 60.0)],
        },
        "bus": {
            "operator": "BMTC Bus",
            "speed_kmh": 20.0,
            "headway_min": 10,
            "slabs": [(2.0, 5.0), (6.0, 15.0), (12.0, 20.0), (20.0, 25.0), (9999.0, 35.0)],
        },
    },
    "mumbai": {
        "bbox": (18.85, 72.75, 19.35, 73.10),
        "keywords": (
            "mumbai", "bombay", "bandra", "andheri", "dadar", "churchgate",
            "colaba", "powai", "thane", "navi mumbai", "kurla", "borivali",
            "csmt", "bkc", "nariman point",
        ),
        "metro": {
            "operator": "Mumbai Metro / Local",
            "speed_kmh": 38.0,
            "headway_min": 7,
            "slabs": [(3.0, 10.0), (8.0, 20.0), (15.0, 30.0), (25.0, 40.0), (9999.0, 50.0)],
        },
        "bus": {
            "operator": "BEST Bus",
            "speed_kmh": 20.0,
            "headway_min": 9,
            "slabs": [(5.0, 5.0), (10.0, 10.0), (15.0, 15.0), (9999.0, 20.0)],
        },
    },
    "hyderabad": {
        "bbox": (17.20, 78.25, 17.60, 78.65),
        "keywords": (
            "hyderabad", "secunderabad", "hitec", "gachibowli", "madhapur",
            "banjara hills", "jubilee hills", "ameerpet", "charminar",
            "lb nagar", "miyapur", "shamshabad",
        ),
        "metro": {
            "operator": "HMRL Metro",
            "speed_kmh": 38.0,
            "headway_min": 7,
            "slabs": [(2.0, 10.0), (4.0, 15.0), (6.0, 25.0), (10.0, 35.0), (18.0, 45.0), (9999.0, 60.0)],
        },
        "bus": {
            "operator": "TGSRTC City Bus",
            "speed_kmh": 22.0,
            "headway_min": 10,
            "slabs": [(4.0, 10.0), (10.0, 15.0), (18.0, 25.0), (9999.0, 35.0)],
        },
    },
}

GENERIC_TRANSIT_PROFILE = {
    "metro": {
        "operator": "City Metro",
        "speed_kmh": 36.0,
        "headway_min": 8,
        "slabs": [(3.0, 10.0), (8.0, 20.0), (15.0, 30.0), (25.0, 40.0), (9999.0, 50.0)],
    },
    "bus": {
        "operator": "City Bus",
        "speed_kmh": 22.0,
        "headway_min": 12,
        "slabs": [(4.0, 10.0), (10.0, 15.0), (20.0, 25.0), (9999.0, 35.0)],
    },
}


def _in_bbox(lat: float, lon: float, bbox: tuple[float, float, float, float]) -> bool:
    min_lat, min_lon, max_lat, max_lon = bbox
    return min_lat <= lat <= max_lat and min_lon <= lon <= max_lon


def detect_city_profile(
    from_name: str = "",
    to_name: str = "",
    from_lat: Optional[float] = None,
    from_lon: Optional[float] = None,
    to_lat: Optional[float] = None,
    to_lon: Optional[float] = None,
) -> dict:
    combined = f"{from_name} {to_name}".lower()
    for profile in CITY_TRANSIT_PROFILES.values():
        if any(kw in combined for kw in profile["keywords"]):
            return profile

    if from_lat is not None and from_lon is not None and to_lat is not None and to_lon is not None:
        for profile in CITY_TRANSIT_PROFILES.values():
            if _in_bbox(from_lat, from_lon, profile["bbox"]) or _in_bbox(to_lat, to_lon, profile["bbox"]):
                return profile

    return GENERIC_TRANSIT_PROFILE


def _slab_fare(distance_km: float, slabs: list[tuple[float, float]]) -> float:
    for max_km, fare in slabs:
        if distance_km <= max_km:
            return float(fare)
    return float(slabs[-1][1])


def estimate_transit_option(
    kind: str,
    distance_km: float,
    from_name: str = "",
    to_name: str = "",
    from_lat: Optional[float] = None,
    from_lon: Optional[float] = None,
    to_lat: Optional[float] = None,
    to_lon: Optional[float] = None,
    is_night: bool = False,
) -> dict:
    profile = detect_city_profile(from_name, to_name, from_lat, from_lon, to_lat, to_lon)
    spec = profile["metro"] if kind.lower() == "metro" else profile["bus"]

    fare = _slab_fare(distance_km, spec["slabs"])
    headway = int(spec["headway_min"])
    travel_min = max(1, round((distance_km / spec["speed_kmh"]) * 60))
    eta_min = travel_min + headway
    operator = spec["operator"]

    if kind.lower() == "metro" and is_night:
        fare_note = f"{operator} slab fare · ~{headway} min headway · Limited late-night hours"
    else:
        fare_note = f"{operator} slab fare · ~{headway} min headway"

    return {
        "operator": operator,
        "fare": round(fare, 2),
        "eta_min": eta_min,
        "headway_min": headway,
        "fare_note": fare_note,
    }
