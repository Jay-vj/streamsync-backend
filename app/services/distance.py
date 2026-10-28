"""
Road distance from the Livestream Manila office to an event venue, using only
free OpenStreetMap services (no API key, no sign-up):

  Photon (photon.komoot.io)      search-as-you-type suggestions + pin addresses
  Nominatim (openstreetmap.org)  backup search / address lookup
  OSRM (router.project-osrm.org) road route and distance

These public servers are free for light use like StreamSync's (a few lookups per
booking). They ask for a clear User-Agent, which is sent below.

Office: distances are measured from OFFICE_ADDRESS below. For an exact pin set in .env:
  OFFICE_LAT=14.6672244
  OFFICE_LNG=121.05606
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
# Last resort if the map service can't be reached: Culiat, QC.
_APPROX_CULIAT = (14.6672244, 121.05606)

# Transport fee added by compute_quote(). Same rule as the booking form's
# "Logistics & Venue Delivery Fee": PHP 1,000 covers the first 10 km,
# then PHP 60 per additional km.
BASE_FEE = float(os.getenv("TRANSPORT_BASE_FEE", "1000"))
FREE_KM = float(os.getenv("TRANSPORT_FREE_KM", "10"))
RATE_PER_KM = float(os.getenv("TRANSPORT_RATE_PER_KM", "60"))

PHOTON_URL = os.getenv("PHOTON_URL", "https://photon.komoot.io").rstrip("/")
NOMINATIM_URL = os.getenv("NOMINATIM_URL", "https://nominatim.openstreetmap.org").rstrip("/")
OSRM_URL = os.getenv("OSRM_URL", "https://router.project-osrm.org").rstrip("/")
HEADERS = {"User-Agent": "StreamSync/1.0 (Livestream Manila booking system; deiriogeneth@gmail.com)"}

# The Philippines, for keeping suggestions local: min lon, min lat, max lon, max lat
PH_BBOX = "116.0,4.5,127.0,21.5"

TIMEOUT = 12
PROVIDER = "OpenStreetMap"

_cache: dict = {}
_search_cache: dict = {}
_cache_lock = threading.Lock()
_office: dict = {}
_office_lock = threading.Lock()
_last_nominatim_call = 0.0


class DistanceError(Exception):
    pass


def transport_fee(distance_km: Optional[float]) -> float:
    if not distance_km or distance_km <= 0:
        return 0.0
    if distance_km <= FREE_KM:
        return BASE_FEE
    return round(BASE_FEE + (distance_km - FREE_KM) * RATE_PER_KM, 2)


def _explain(e: Exception) -> str:
    """Readable reason for the server log, including the map server's own message."""
    resp = getattr(e, "response", None)
    if resp is not None:
        try:
            return f"HTTP {resp.status_code}: {resp.text[:300]}"
        except Exception:  # noqa: BLE001
            return f"HTTP {resp.status_code}"
    return repr(e)


def _get(url: str, params: dict):
    r = httpx.get(url, params=params, headers=HEADERS, timeout=TIMEOUT)
    r.raise_for_status()
    return r


def _nominatim_wait():
    # Nominatim's rules allow at most one request per second.
    global _last_nominatim_call
    gap = time.time() - _last_nominatim_call
    if gap < 1.1:
        time.sleep(1.1 - gap)
    _last_nominatim_call = time.time()


# ---------------------------------------------------------------- place names

def _photon_label(p: dict) -> tuple:
    """(name, detail, full label) from a Photon feature's properties."""
    street = " ".join(x for x in (p.get("housenumber"), p.get("street")) if x)
    name = p.get("name") or street or p.get("district") or p.get("city") or "Unnamed place"
    area = [p.get("district"), p.get("city") or p.get("county"), p.get("state")]
    if street and street != name:
        area.insert(0, street)
    seen, detail = set(), []
    for part in area:
        if part and part not in seen and part != name:
            seen.add(part)
            detail.append(part)
    detail_text = ", ".join(detail)
    return name, detail_text, f"{name}, {detail_text}" if detail_text else name


def _search_photon(query: str, limit: int) -> list:
    o = office_location()
    r = _get(f"{PHOTON_URL}/api/", {
        "q": query, "limit": limit + 4, "lang": "en",
        "lat": o["lat"], "lon": o["lng"],  # rank places near the office first
        "bbox": PH_BBOX,
    })
    out = []
    for f in r.json().get("features") or []:
        p = f.get("properties") or {}
        if (p.get("countrycode") or "PH").upper() != "PH":
            continue
        name, detail, label = _photon_label(p)
        lng, lat = f["geometry"]["coordinates"]
        out.append({"label": label, "name": name, "detail": detail, "lat": lat, "lng": lng})
        if len(out) >= limit:
            break
    return out


def _search_nominatim(query: str, limit: int) -> list:
    _nominatim_wait()
    r = _get(f"{NOMINATIM_URL}/search", {
        "q": query, "format": "json", "limit": limit, "countrycodes": "ph",
        "viewbox": "120.6,15.2,121.6,14.0",  # prefer Metro Manila and nearby provinces
    })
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


def search_places(query: str, limit: int = 6) -> list:
    """Suggestions while typing (like Grab / Move It): [{label, name, detail, lat, lng}]."""
    query = (query or "").strip()
    if len(query) < 3:
        return []
    key = f"{query.lower()}|{limit}"
    if key in _search_cache:
        return _search_cache[key]
    results = None
    try:
        results = _search_photon(query, limit)
    except (httpx.HTTPError, KeyError, ValueError, IndexError, TypeError) as e:
        print(f"[distance] Photon search failed, trying Nominatim: {_explain(e)}")
    if not results:
        try:
            results = _search_nominatim(query, limit)
        except (httpx.HTTPError, KeyError, ValueError) as e:
            print(f"[distance] place search failed: {_explain(e)}")
            if results is None:
                raise DistanceError("Location search is not reachable right now. Use Pin on map instead.")
            results = []
    if len(_search_cache) > 500:
        _search_cache.clear()
    _search_cache[key] = results
    return results


def _geocode(address: str) -> tuple:
    """(lat, lng, label) for a typed address."""
    rows = search_places(address, limit=1)
    if not rows:
        raise DistanceError("We couldn't find that address on the map. Pick a suggestion or use Pin on map.")
    return rows[0]["lat"], rows[0]["lng"], rows[0]["label"]


def reverse_geocode(lat: float, lng: float) -> str:
    """A readable address for a dropped pin (falls back to the coordinates)."""
    try:
        r = _get(f"{PHOTON_URL}/reverse", {"lat": lat, "lon": lng, "lang": "en", "limit": 1})
        feats = r.json().get("features") or []
        if feats:
            return _photon_label(feats[0].get("properties") or {})[2]
    except (httpx.HTTPError, KeyError, ValueError, IndexError) as e:
        print(f"[distance] Photon reverse failed, trying Nominatim: {_explain(e)}")
    try:
        _nominatim_wait()
        data = _get(f"{NOMINATIM_URL}/reverse", {"lat": lat, "lon": lng, "format": "json", "zoom": 18}).json()
        if data.get("display_name"):
            return data["display_name"]
    except (httpx.HTTPError, KeyError, ValueError) as e:
        print(f"[distance] reverse geocode failed: {_explain(e)}")
    return f"{lat:.5f}, {lng:.5f}"


# ---------------------------------------------------------------- office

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
                _nominatim_wait()
                rows = _get(f"{NOMINATIM_URL}/search",
                            {"q": query, "format": "json", "limit": 1, "countrycodes": "ph"}).json()
                if rows:
                    _office.update(lat=float(rows[0]["lat"]), lng=float(rows[0]["lon"]),
                                   label=OFFICE_LABEL, source=f"map lookup: {query}")
                    print(f"[distance] office located via '{query}': {_office['lat']:.5f}, {_office['lng']:.5f}")
                    return _office
            except (httpx.HTTPError, KeyError, ValueError) as e:
                print(f"[distance] office lookup '{query}' failed: {_explain(e)}")
        # Not remembered, so the next request tries the map again.
        return {"lat": _APPROX_CULIAT[0], "lng": _APPROX_CULIAT[1], "label": OFFICE_LABEL,
                "source": "approximate (map service unreachable)"}


# ---------------------------------------------------------------- road route

def _route(lat: float, lng: float) -> tuple:
    """(km, [[lat, lng], ...]) road route from the office to the point (OSRM)."""
    o = office_location()
    data = _get(
        f"{OSRM_URL}/route/v1/driving/{o['lng']},{o['lat']};{lng},{lat}",
        {"overview": "simplified", "geometries": "geojson"},
    ).json()
    routes = data.get("routes") or []
    if data.get("code") not in (None, "Ok") or not routes:
        raise DistanceError("No driving route found to that pin.")
    km = routes[0]["distance"] / 1000
    return km, [[c[1], c[0]] for c in routes[0]["geometry"]["coordinates"]]


def _result(km: float, lat: float, lng: float, address: str, path: Optional[list] = None) -> dict:
    km = round(km, 2)
    return {
        "distance_km": km,
        "transport_fee": transport_fee(km),
        "address": address,
        "matched_address": address,
        "venue_lat": lat,
        "venue_lng": lng,
        "route": path or [],
        "office": office_location(),
        "base_fee": BASE_FEE,
        "free_km": FREE_KM,
        "rate_per_km": RATE_PER_KM,
        "provider": PROVIDER,
    }


def venue_distance(address: str) -> dict:
    """Distance for a typed venue address (used when the client doesn't pick a suggestion)."""
    address = (address or "").strip()
    if len(address) < 5:
        raise DistanceError("Enter the full venue address first.")
    key = address.lower()
    with _cache_lock:
        if key in _cache:
            return _cache[key]
    try:
        lat, lng, label = _geocode(address)
        km, path = _route(lat, lng)
    except DistanceError:
        raise
    except (httpx.HTTPError, KeyError, ValueError, IndexError) as e:
        print(f"[distance] lookup failed: {_explain(e)}")
        raise DistanceError("The map service is not reachable right now. You can type the distance yourself.")
    result = _result(km, lat, lng, label, path)
    if not result["office"]["source"].startswith("approximate"):
        with _cache_lock:
            _cache[key] = result
    return result


def pin_distance(lat: float, lng: float) -> dict:
    """Everything the map picker needs for a pin: road km, fee, address and the route line."""
    if not (4.0 <= lat <= 21.5 and 116.0 <= lng <= 127.0):
        raise DistanceError("Please pin a location inside the Philippines.")
    try:
        km, path = _route(lat, lng)
    except DistanceError:
        raise
    except (httpx.HTTPError, KeyError, ValueError, IndexError) as e:
        print(f"[distance] route failed: {_explain(e)}")
        raise DistanceError("Couldn't find a road route to that pin. Move the pin onto or near a road, "
                            "or type the distance yourself.")
    return _result(km, lat, lng, reverse_geocode(lat, lng), path)
