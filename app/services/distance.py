"""
Road distance from the Livestream Manila office to an event venue.

Provider (set in the backend .env):
  ORS_API_KEY=...   -> OpenRouteService (free key: https://openrouteservice.org/dev/#/signup)
  no key            -> free public OpenStreetMap services (Nominatim + OSRM demo server).
                       Fine for testing and the defense, but rate-limited: get an ORS key
                       before real use.

Office location (set in .env, or edit the defaults below):
  OFFICE_LAT=14.6667
  OFFICE_LNG=121.0567
  OFFICE_LABEL=Livestream Manila office (Culiat, Quezon City)
"""
import os
import threading
import time
from typing import Optional

import httpx

# Default = Culiat, Quezon City (approximate). Replace with the exact office pin:
# right-click the office on Google Maps -> the first line is "lat, lng".
OFFICE_LAT = float(os.getenv("OFFICE_LAT", "14.6667"))
OFFICE_LNG = float(os.getenv("OFFICE_LNG", "121.0567"))
OFFICE_LABEL = os.getenv("OFFICE_LABEL", "Livestream Manila office (Culiat, Quezon City)")

# Transport fee added by compute_quote(). Same rule as the booking form's
# "Logistics & Venue Delivery Fee": PHP 1,000 covers the first 10 km,
# then PHP 60 per additional km.
BASE_FEE = float(os.getenv("TRANSPORT_BASE_FEE", "1000"))
FREE_KM = float(os.getenv("TRANSPORT_FREE_KM", "10"))
RATE_PER_KM = float(os.getenv("TRANSPORT_RATE_PER_KM", "60"))

TIMEOUT = 12
_cache: dict = {}
_cache_lock = threading.Lock()
_last_osm_call = 0.0


class DistanceError(Exception):
    pass


def transport_fee(distance_km: Optional[float]) -> float:
    if not distance_km or distance_km <= 0:
        return 0.0
    if distance_km <= FREE_KM:
        return BASE_FEE
    return round(BASE_FEE + (distance_km - FREE_KM) * RATE_PER_KM, 2)


def _ors_key() -> str:
    return os.getenv("ORS_API_KEY", "").strip()


def _geocode_ors(address: str) -> tuple:
    r = httpx.get(
        "https://api.openrouteservice.org/geocode/search",
        params={"api_key": _ors_key(), "text": address, "boundary.country": "PH", "size": 1,
                "focus.point.lat": OFFICE_LAT, "focus.point.lon": OFFICE_LNG},
        timeout=TIMEOUT,
    )
    r.raise_for_status()
    feats = r.json().get("features") or []
    if not feats:
        raise DistanceError("We couldn't find that address on the map. Add the city or barangay.")
    lng, lat = feats[0]["geometry"]["coordinates"]
    return lat, lng, feats[0]["properties"].get("label") or address


def _route_ors(lat: float, lng: float) -> float:
    r = httpx.post(
        "https://api.openrouteservice.org/v2/directions/driving-car",
        headers={"Authorization": _ors_key(), "Content-Type": "application/json"},
        json={"coordinates": [[OFFICE_LNG, OFFICE_LAT], [lng, lat]]},
        timeout=TIMEOUT,
    )
    r.raise_for_status()
    return r.json()["routes"][0]["summary"]["distance"] / 1000


def _osm_wait():
    # Nominatim's rules allow at most one request per second.
    global _last_osm_call
    gap = time.time() - _last_osm_call
    if gap < 1.1:
        time.sleep(1.1 - gap)
    _last_osm_call = time.time()


def _geocode_osm(address: str) -> tuple:
    _osm_wait()
    r = httpx.get(
        "https://nominatim.openstreetmap.org/search",
        params={"q": address, "format": "json", "limit": 1, "countrycodes": "ph"},
        headers={"User-Agent": "StreamSync capstone (Livestream Manila booking system)"},
        timeout=TIMEOUT,
    )
    r.raise_for_status()
    rows = r.json()
    if not rows:
        raise DistanceError("We couldn't find that address on the map. Add the city or barangay.")
    return float(rows[0]["lat"]), float(rows[0]["lon"]), rows[0].get("display_name") or address


def _route_osrm(lat: float, lng: float) -> float:
    r = httpx.get(
        f"https://router.project-osrm.org/route/v1/driving/{OFFICE_LNG},{OFFICE_LAT};{lng},{lat}",
        params={"overview": "false"},
        timeout=TIMEOUT,
    )
    r.raise_for_status()
    routes = r.json().get("routes") or []
    if not routes:
        raise DistanceError("No driving route found to that address.")
    return routes[0]["distance"] / 1000


def venue_distance(address: str) -> dict:
    """{distance_km, transport_fee, matched_address, provider} for a venue address."""
    address = (address or "").strip()
    if len(address) < 5:
        raise DistanceError("Enter the full venue address first.")

    key = address.lower()
    with _cache_lock:
        if key in _cache:
            return _cache[key]

    try:
        if _ors_key():
            lat, lng, label = _geocode_ors(address)
            km = _route_ors(lat, lng)
            provider = "OpenRouteService"
        else:
            lat, lng, label = _geocode_osm(address)
            km = _route_osrm(lat, lng)
            provider = "OpenStreetMap (OSRM)"
    except DistanceError:
        raise
    except httpx.HTTPError as e:
        print(f"[distance] lookup failed: {e!r}")
        raise DistanceError("The map service is not reachable right now. You can still submit; we'll compute it later.")

    km = round(km, 2)
    result = {
        "distance_km": km,
        "transport_fee": transport_fee(km),
        "matched_address": label,
        "venue_lat": lat,
        "venue_lng": lng,
        "office": {"label": OFFICE_LABEL, "lat": OFFICE_LAT, "lng": OFFICE_LNG},
        "base_fee": BASE_FEE,
        "free_km": FREE_KM,
        "rate_per_km": RATE_PER_KM,
        "provider": provider,
    }
    with _cache_lock:
        _cache[key] = result
    return result
