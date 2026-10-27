"""
Road distance from the Livestream Manila office to an event venue.

Provider (set in the backend .env):
  ORS_API_KEY=...   -> OpenRouteService / HeiGIT (free key: https://account.heigit.org)
  no key            -> free public OpenStreetMap services (Nominatim + OSRM demo server).
                       Fine for testing and the defense, but rate-limited: get an ORS key
                       before real use.

Office: distances are measured from OFFICE_ADDRESS below. The backend looks the
address up on the map once and remembers it. For an exact pin, also set in .env:
  OFFICE_LAT=...   OFFICE_LNG=...
(open Google Maps, right-click the office building, click the "lat, lng" line to copy it)
"""
import os
import threading
import time
from typing import Optional

import httpx

OFFICE_ADDRESS = os.getenv(
    "OFFICE_ADDRESS",
    "444 Sta. Felicia St., San Antonio Homes, Culiat, Quezon City 1128, Philippines",
)
OFFICE_LABEL = os.getenv("OFFICE_LABEL", "Livestream Manila office, 444 Sta. Felicia St., Culiat, Quezon City")

# If the full street address isn't on the map, these are tried in order (most to least exact).
OFFICE_FALLBACK_QUERIES = (
    "Sta. Felicia Street, Culiat, Quezon City",
    "San Antonio Homes, Culiat, Quezon City",
    "Culiat, Quezon City",
)
# Last resort if the map service can't be reached: approximate centre of Culiat, QC.
_APPROX_CULIAT = (14.6667, 121.0567)

_office: dict = {}
_office_lock = threading.Lock()

# Transport fee added by compute_quote(). Same rule as the booking form's
# "Logistics & Venue Delivery Fee": PHP 1,000 covers the first 10 km,
# then PHP 60 per additional km.
BASE_FEE = float(os.getenv("TRANSPORT_BASE_FEE", "1000"))
FREE_KM = float(os.getenv("TRANSPORT_FREE_KM", "10"))
RATE_PER_KM = float(os.getenv("TRANSPORT_RATE_PER_KM", "60"))

# OpenRouteService moved to api.heigit.org (the old api.openrouteservice.org shuts down
# in November 2026). No trailing slash on these.
ORS_ROUTING_BASE = os.getenv("ORS_ROUTING_BASE", "https://api.heigit.org/openrouteservice").rstrip("/")
ORS_GEOCODE_BASE = os.getenv("ORS_GEOCODE_BASE", "https://api.heigit.org/pelias/v1").rstrip("/")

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
        f"{ORS_GEOCODE_BASE}/search",
        headers={"Authorization": _ors_key()},
        params={"api_key": _ors_key(), "text": address, "boundary.country": "PH", "size": 1,
                "focus.point.lat": _APPROX_CULIAT[0], "focus.point.lon": _APPROX_CULIAT[1]},
        timeout=TIMEOUT,
    )
    r.raise_for_status()
    feats = r.json().get("features") or []
    if not feats:
        raise DistanceError("We couldn't find that address on the map. Add the city or barangay.")
    lng, lat = feats[0]["geometry"]["coordinates"]
    return lat, lng, feats[0]["properties"].get("label") or address


def _route_ors(lat: float, lng: float) -> float:
    o = office_location()
    r = httpx.post(
        f"{ORS_ROUTING_BASE}/v2/directions/driving-car",
        headers={"Authorization": _ors_key(), "Content-Type": "application/json"},
        json={"coordinates": [[o["lng"], o["lat"]], [lng, lat]], "radiuses": [-1, -1]},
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
    o = office_location()
    r = httpx.get(
        f"https://router.project-osrm.org/route/v1/driving/{o['lng']},{o['lat']};{lng},{lat}",
        params={"overview": "false"},
        timeout=TIMEOUT,
    )
    r.raise_for_status()
    routes = r.json().get("routes") or []
    if not routes:
        raise DistanceError("No driving route found to that address.")
    return routes[0]["distance"] / 1000


def _geocode(address: str) -> tuple:
    return _geocode_ors(address) if _ors_key() else _geocode_osm(address)


def office_location() -> dict:
    """The office pin: OFFICE_LAT/OFFICE_LNG from .env if set, otherwise
    OFFICE_ADDRESS looked up on the map (once, then remembered)."""
    with _office_lock:
        if _office:
            return _office
        lat, lng = os.getenv("OFFICE_LAT"), os.getenv("OFFICE_LNG")
        if lat and lng:
            _office.update(lat=float(lat), lng=float(lng), label=OFFICE_LABEL, source="exact pin from .env")
            return _office
        for query in (OFFICE_ADDRESS, *OFFICE_FALLBACK_QUERIES):
            try:
                g_lat, g_lng, _label = _geocode(query)
                _office.update(lat=g_lat, lng=g_lng, label=OFFICE_LABEL, source=f"map lookup: {query}")
                print(f"[distance] office located via '{query}': {g_lat:.5f}, {g_lng:.5f}")
                return _office
            except (DistanceError, httpx.HTTPError, KeyError, ValueError) as e:
                print(f"[distance] office lookup '{query}' failed: {e!r}")
        # Don't remember the rough fallback, so the next request tries the map again.
        return {"lat": _APPROX_CULIAT[0], "lng": _APPROX_CULIAT[1], "label": OFFICE_LABEL,
                "source": "approximate (map service unreachable)"}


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
        lat, lng, label = _geocode(address)
        if _ors_key():
            km = _route_ors(lat, lng)
            provider = "OpenRouteService"
        else:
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
        "office": office_location(),
        "base_fee": BASE_FEE,
        "free_km": FREE_KM,
        "rate_per_km": RATE_PER_KM,
        "provider": provider,
    }
    if not result["office"]["source"].startswith("approximate"):
        with _cache_lock:
            _cache[key] = result
    return result


# ---------------------------------------------------------------- map pin picker
# Used by the booking form's "Pin on map" (like a ride-hailing app): search
# suggestions, the address of a dropped pin, and the road route from the office.

def _explain(e: Exception) -> str:
    """Readable reason for the server log, including OpenRouteService's own message."""
    resp = getattr(e, "response", None)
    if resp is not None:
        try:
            body = resp.text[:300]
        except Exception:  # noqa: BLE001
            body = ""
        return f"HTTP {resp.status_code}: {body}"
    return repr(e)


def _route_ors_path(lat: float, lng: float) -> tuple:
    o = office_location()
    r = httpx.post(
        f"{ORS_ROUTING_BASE}/v2/directions/driving-car/geojson",
        headers={"Authorization": _ors_key(), "Content-Type": "application/json"},
        # radiuses -1 = snap each point to the nearest road, however far (pins inside
        # subdivisions or fields are often more than 350 m from a mapped road).
        json={"coordinates": [[o["lng"], o["lat"]], [lng, lat]], "radiuses": [-1, -1]},
        timeout=TIMEOUT,
    )
    r.raise_for_status()
    feat = (r.json().get("features") or [None])[0]
    if not feat:
        raise DistanceError("No driving route found to that pin.")
    km = feat["properties"]["summary"]["distance"] / 1000
    return km, [[c[1], c[0]] for c in feat["geometry"]["coordinates"]]


def _route_osrm_path(lat: float, lng: float) -> tuple:
    o = office_location()
    r = httpx.get(
        f"https://router.project-osrm.org/route/v1/driving/{o['lng']},{o['lat']};{lng},{lat}",
        params={"overview": "simplified", "geometries": "geojson"},
        timeout=TIMEOUT,
    )
    r.raise_for_status()
    routes = r.json().get("routes") or []
    if not routes:
        raise DistanceError("No driving route found to that pin.")
    km = routes[0]["distance"] / 1000
    return km, [[c[1], c[0]] for c in routes[0]["geometry"]["coordinates"]]


def _route_with_path(lat: float, lng: float) -> tuple:
    """(km, [[lat, lng], ...], provider). OpenRouteService first; the free OSRM server if it fails."""
    if _ors_key():
        try:
            km, path = _route_ors_path(lat, lng)
            return km, path, "OpenRouteService"
        except (httpx.HTTPError, KeyError, ValueError, IndexError, DistanceError) as e:
            print(f"[distance] OpenRouteService route failed, trying OSRM: {_explain(e)}")
    km, path = _route_osrm_path(lat, lng)
    return km, path, "OpenStreetMap (OSRM)"


def _reverse_nominatim(lat: float, lng: float) -> Optional[str]:
    _osm_wait()
    r = httpx.get(
        "https://nominatim.openstreetmap.org/reverse",
        params={"lat": lat, "lon": lng, "format": "json", "zoom": 18},
        headers={"User-Agent": "StreamSync capstone (Livestream Manila booking system)"},
        timeout=TIMEOUT,
    )
    r.raise_for_status()
    return r.json().get("display_name")


def reverse_geocode(lat: float, lng: float) -> str:
    """A readable address for a dropped pin (falls back to the coordinates)."""
    if _ors_key():
        try:
            r = httpx.get(
                f"{ORS_GEOCODE_BASE}/reverse",
                headers={"Authorization": _ors_key()},
                params={"api_key": _ors_key(), "point.lat": lat, "point.lon": lng, "size": 1},
                timeout=TIMEOUT,
            )
            r.raise_for_status()
            feats = r.json().get("features") or []
            if feats and feats[0]["properties"].get("label"):
                return feats[0]["properties"]["label"]
        except (httpx.HTTPError, KeyError, ValueError, IndexError) as e:
            print(f"[distance] OpenRouteService reverse failed, trying Nominatim: {_explain(e)}")
    try:
        name = _reverse_nominatim(lat, lng)
        if name:
            return name
    except (httpx.HTTPError, KeyError, ValueError) as e:
        print(f"[distance] reverse geocode failed: {_explain(e)}")
    return f"{lat:.5f}, {lng:.5f}"


def _search_ors(query: str, limit: int) -> list:
    o = office_location()
    r = httpx.get(
        f"{ORS_GEOCODE_BASE}/autocomplete",
        headers={"Authorization": _ors_key()},
        params={"api_key": _ors_key(), "text": query, "boundary.country": "PH", "size": limit,
                "focus.point.lat": o["lat"], "focus.point.lon": o["lng"]},
        timeout=TIMEOUT,
    )
    r.raise_for_status()
    out = []
    for f in r.json().get("features") or []:
        p = f.get("properties") or {}
        out.append({
            "label": p.get("label"),
            "name": p.get("name") or p.get("label"),
            # second line, e.g. "Pasay, Metro Manila"
            "detail": ", ".join(x for x in (p.get("locality") or p.get("county"), p.get("region")) if x),
            "lat": f["geometry"]["coordinates"][1],
            "lng": f["geometry"]["coordinates"][0],
        })
    return out


def _search_nominatim(query: str, limit: int) -> list:
    _osm_wait()
    r = httpx.get(
        "https://nominatim.openstreetmap.org/search",
        params={"q": query, "format": "json", "limit": limit, "countrycodes": "ph",
                "viewbox": "120.6,15.2,121.6,14.0"},  # prefer Metro Manila and nearby provinces
        headers={"User-Agent": "StreamSync capstone (Livestream Manila booking system)"},
        timeout=TIMEOUT,
    )
    r.raise_for_status()
    out = []
    for x in r.json():
        label = x.get("display_name") or ""
        parts = [p.strip() for p in label.split(",")]
        out.append({
            "label": label,
            "name": parts[0] if parts else label,
            "detail": ", ".join(parts[1:4]),
            "lat": float(x["lat"]),
            "lng": float(x["lon"]),
        })
    return out


_search_cache: dict = {}


def search_places(query: str, limit: int = 6) -> list:
    """Suggestions while typing (like Grab / Move It): [{label, name, detail, lat, lng}]."""
    query = (query or "").strip()
    if len(query) < 3:
        return []
    key = query.lower()
    if key in _search_cache:
        return _search_cache[key]
    results = None
    if _ors_key():
        try:
            results = _search_ors(query, limit)
        except (httpx.HTTPError, KeyError, ValueError, IndexError) as e:
            print(f"[distance] OpenRouteService search failed, trying Nominatim: {_explain(e)}")
    if results is None:
        try:
            results = _search_nominatim(query, limit)
        except (httpx.HTTPError, KeyError, ValueError) as e:
            print(f"[distance] place search failed: {_explain(e)}")
            raise DistanceError("Location search is not reachable right now. Drag the map to your venue instead.")
    if len(_search_cache) > 500:
        _search_cache.clear()
    _search_cache[key] = results
    return results


def pin_distance(lat: float, lng: float) -> dict:
    """Everything the map picker needs for a pin: road km, fee, address and the route line."""
    if not (4.0 <= lat <= 21.5 and 116.0 <= lng <= 127.0):
        raise DistanceError("Please pin a location inside the Philippines.")
    try:
        km, path, provider = _route_with_path(lat, lng)
    except DistanceError:
        raise
    except (httpx.HTTPError, KeyError, ValueError, IndexError) as e:
        print(f"[distance] route failed: {_explain(e)}")
        raise DistanceError("Couldn't find a road route to that pin. Move the pin onto or near a road, "
                            "or type the distance yourself.")
    km = round(km, 2)
    return {
        "distance_km": km,
        "transport_fee": transport_fee(km),
        "address": reverse_geocode(lat, lng),
        "venue_lat": lat,
        "venue_lng": lng,
        "route": path,
        "office": office_location(),
        "base_fee": BASE_FEE,
        "free_km": FREE_KM,
        "rate_per_km": RATE_PER_KM,
        "provider": provider,
    }
