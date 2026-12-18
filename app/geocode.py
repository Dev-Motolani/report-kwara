"""Precise incident locations with Google Places API (New) Text Search.

The AI extracts the place the caller named ("Ipata market", "Offa garage"); Places turns it into coordinates.
Results outside Kwara State are rejected. Without a key, or on any error or timeout, it returns None and the
caller falls back to the built-in landmark list (app/kwara.py), so a report is never delayed or lost over it.

Key: GOOGLE_PLACE_API (a Google Cloud API key with "Places API (New)" enabled; restrict it to that API).
Billing: each lookup is one Text Search Pro request; repeated places are cached.
"""
import logging
import os
import re
import threading
import time

import httpx

from .kwara import LGAS

log = logging.getLogger("geocode")

URL = os.getenv("PLACES_API_BASE", "https://places.googleapis.com").rstrip("/") + "/v1/places:searchText"
FIELDS = "places.displayName,places.formattedAddress,places.location,places.addressComponents"
# Kwara State's extent (south-west, north-east), with a small margin
KWARA_LOW, KWARA_HIGH = (7.90, 2.65), (10.25, 6.30)
CACHE_TTL_S = 24 * 3600
_cache: dict[str, tuple[float, dict | None]] = {}
_lock = threading.Lock()
_warned: set[int] = set()


def _key() -> str:
    return (os.getenv("GOOGLE_PLACE_API") or os.getenv("GOOGLE_PLACES_API_KEY") or "").strip()


def enabled() -> bool:
    return bool(_key())


def _norm(s: str) -> str:
    return re.sub(r"[^a-z]", "", (s or "").lower())


def _lga_from(components: list[dict]) -> str | None:
    """Map Google's district name ("Ilorin West Local Government Area", "Oke-Ero") to one of the 16 LGAs."""
    for comp in components or []:
        if "administrative_area_level_2" in comp.get("types", []):
            text = _norm(comp.get("longText", ""))
            for lga in sorted(LGAS, key=len, reverse=True):  # "Ilorin West" before "Ilorin"-like prefixes
                if _norm(lga) in text:
                    return lga
    return None


def _in_kwara(lat: float, lng: float, components: list[dict]) -> bool:
    if not (KWARA_LOW[0] <= lat <= KWARA_HIGH[0] and KWARA_LOW[1] <= lng <= KWARA_HIGH[1]):
        return False
    states = [c.get("longText", "") for c in components or [] if "administrative_area_level_1" in c.get("types", [])]
    return not states or any("kwara" in s.lower() for s in states)  # the box overlaps Oyo, Niger, Kogi, Ekiti


def lookup(place: str, lga_hint: str | None = None, timeout_s: float = 2.5) -> dict | None:
    """Coordinates for a place a caller named. Returns {lat, lng, lga, name, address} or None."""
    key = _key()
    place = (place or "").strip()
    if not key or len(place) < 3:
        return None
    hint = lga_hint if lga_hint in LGAS else ""
    query = ", ".join(x for x in (place, hint, "Kwara State, Nigeria") if x)
    ck = query.lower()
    with _lock:
        hit = _cache.get(ck)
        if hit and time.time() - hit[0] < CACHE_TTL_S:
            return hit[1]
    body = {
        "textQuery": query, "regionCode": "NG", "languageCode": "en", "pageSize": 3,
        # A restriction only applies to category searches ("hospital"); named places need a bias
        "locationBias": {"rectangle": {"low": {"latitude": KWARA_LOW[0], "longitude": KWARA_LOW[1]},
                                       "high": {"latitude": KWARA_HIGH[0], "longitude": KWARA_HIGH[1]}}},
    }
    try:
        r = httpx.post(URL, json=body, timeout=timeout_s,
                       headers={"X-Goog-Api-Key": key, "X-Goog-FieldMask": FIELDS})
    except httpx.HTTPError as e:
        log.warning("Places lookup failed: %s", type(e).__name__)
        return None  # not cached: a timeout is worth retrying next time
    if r.status_code != 200:
        if r.status_code not in _warned:  # e.g. 403 = API not enabled or key restricted; say it once, clearly
            _warned.add(r.status_code)
            msg = ""
            try:
                msg = r.json().get("error", {}).get("message", "")
            except ValueError:
                pass
            log.error("Google Places returned HTTP %s: %s", r.status_code, msg[:200])
        return None
    result = None
    for p in r.json().get("places") or []:  # zero matches may come back as {} rather than an empty list
        loc = p.get("location") or {}
        lat, lng = loc.get("latitude"), loc.get("longitude")
        comps = p.get("addressComponents") or []
        if lat is None or lng is None or not _in_kwara(lat, lng, comps):
            continue
        result = {"lat": lat, "lng": lng, "lga": _lga_from(comps) or hint or None,
                  "name": (p.get("displayName") or {}).get("text", ""), "address": p.get("formattedAddress", "")}
        break
    with _lock:
        if len(_cache) > 1000:
            _cache.clear()
        _cache[ck] = (time.time(), result)
    return result
