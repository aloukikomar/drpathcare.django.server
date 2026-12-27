"""
The only place that calls Google Maps web services (PLAN_geo_location.md 3.4):
Geocoding API (search, reverse, place_id lookup, area bounds) and Places API
(New) Autocomplete + Place Details (Essentials: location, formattedAddress).

- Key: settings.GOOGLE_MAPS_SERVER_KEY (env var). Unset -> GeoUnavailable,
  and the API answers 503 geo_search_unavailable.
- Never used: Routes, Directions, Distance Matrix.
- Results are cached for a day (identical query -> same answer).
- Logs carry the endpoint and Google's status only: never the query text,
  coordinates or the key.
- Tests mock `_get` / `_post` (or requests) - no real calls.
"""
from __future__ import annotations

import hashlib
import json
import logging
from decimal import Decimal
from typing import Optional

import requests
from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger("users.geo")

GEOCODE_URL = "https://maps.googleapis.com/maps/api/geocode/json"
AUTOCOMPLETE_URL = "https://places.googleapis.com/v1/places:autocomplete"
PLACE_URL = "https://places.googleapis.com/v1/places/"
# Place Details Essentials ONLY. Never add displayName or any Pro / Enterprise
# field: the whole session would then bill at Enterprise + Atmosphere.
PLACE_FIELD_MASK = "location,formattedAddress,addressComponents,types"

TIMEOUT_S = 5
CACHE_S = 24 * 3600
MAX_RESULTS = 5
PLACE_TYPES = {"establishment", "premise", "subpremise", "street_address"}
# Geocoding result types too coarse to pin a home address on.
TOO_BROAD_TYPES = {"country", "administrative_area_level_1"}


class GeoUnavailable(Exception):
    """No server key, quota exceeded, Google error or network failure."""


def server_key() -> Optional[str]:
    return getattr(settings, "GOOGLE_MAPS_SERVER_KEY", None) or None


def is_enabled() -> bool:
    return bool(server_key())


def _require_key() -> str:
    key = server_key()
    if not key:
        raise GeoUnavailable("no_key")
    return key


def _cache_key(kind: str, payload) -> str:
    raw = json.dumps(payload, sort_keys=True, default=str)
    return f"geo:g:{kind}:" + hashlib.sha256(raw.encode()).hexdigest()


def _get(url, params=None, headers=None):
    return requests.get(url, params=params, headers=headers, timeout=TIMEOUT_S)


def _post(url, payload=None, headers=None):
    return requests.post(url, json=payload, headers=headers, timeout=TIMEOUT_S)


def _round6(v) -> float:
    return float(Decimal(str(v)).quantize(Decimal("0.000001")))


# ---------------------------------------------------------------------------
# Geocoding API
# ---------------------------------------------------------------------------
def _geocode_call(params: dict) -> list[dict]:
    key = _require_key()
    try:
        resp = _get(GEOCODE_URL, params={**params, "key": key})
        data = resp.json()
    except (requests.RequestException, ValueError):
        logger.warning("google geocode failed: network")
        raise GeoUnavailable("network")
    status = data.get("status")
    logger.info("google geocode http=%s status=%s", getattr(resp, "status_code", "-"), status)
    if status == "ZERO_RESULTS":
        return []
    if status != "OK":
        raise GeoUnavailable(status or "error")
    return data.get("results") or []


def _geocode_result(r: dict) -> Optional[dict]:
    loc = ((r.get("geometry") or {}).get("location")) or {}
    if "lat" not in loc or "lng" not in loc:
        return None
    return {
        "label": r.get("formatted_address") or "",
        "lat": _round6(loc["lat"]),
        "lng": _round6(loc["lng"]),
        "place_id": r.get("place_id"),
    }


def remember_place(place_id: Optional[str], lat: float, lng: float):
    """place_id -> point, so a save with method=search re-resolves for free."""
    if place_id:
        cache.set(_cache_key("pid", place_id), {"lat": lat, "lng": lng}, CACHE_S)


def remembered_place(place_id: Optional[str]) -> Optional[dict]:
    """The point this server served for `place_id` (search / place call), or None."""
    if not place_id:
        return None
    hit = cache.get(_cache_key("pid", place_id))
    if hit is None:
        return None
    return {"lat": hit["lat"], "lng": hit["lng"], "place_id": place_id}


def geocode_search(query: str, bounds: Optional[dict] = None) -> list[dict]:
    """Up to 5 candidates {label, lat, lng, place_id}; India only, biased to `bounds`."""
    params = {"address": query, "components": "country:IN", "region": "in"}
    if bounds:
        params["bounds"] = (
            f"{bounds['south']},{bounds['west']}|{bounds['north']},{bounds['east']}"
        )
    ck = _cache_key("search", params)
    hit = cache.get(ck)
    if hit is not None:
        return hit
    out = []
    for r in _geocode_call(params):
        # A whole country or state (e.g. "India" for a foreign query) is no
        # use as a home pin: drop it, so the UI shows "no results" instead.
        if TOO_BROAD_TYPES & set(r.get("types") or []):
            continue
        item = _geocode_result(r)
        if item:
            out.append(item)
            remember_place(item["place_id"], item["lat"], item["lng"])
        if len(out) >= MAX_RESULTS:
            break
    cache.set(ck, out, CACHE_S)
    return out


def geocode_place_id(place_id: str) -> Optional[dict]:
    """The point for a place_id (cache first, then Geocoding place_id lookup)."""
    hit = cache.get(_cache_key("pid", place_id))
    if hit is not None:
        return {"lat": hit["lat"], "lng": hit["lng"], "place_id": place_id}
    results = _geocode_call({"place_id": place_id})
    item = _geocode_result(results[0]) if results else None
    if item:
        remember_place(place_id, item["lat"], item["lng"])
    return item


def _postal_code(results: list) -> Optional[str]:
    for r in results or []:
        for c in r.get("address_components") or []:
            if "postal_code" in (c.get("types") or []):
                return (c.get("long_name") or "").strip() or None
    return None


def reverse_lookup(lat: float, lng: float) -> dict:
    """
    One reverse geocode: {label, postal_code, components} (components of the
    first result, Geocoding shape). Empty values when nothing is found.
    """
    params = {"latlng": f"{_round6(lat):.6f},{_round6(lng):.6f}"}
    ck = _cache_key("reverse2", params)
    hit = cache.get(ck)
    if hit is not None:
        return hit
    results = _geocode_call(params)
    out = {
        "label": (results[0].get("formatted_address") if results else None) or None,
        "postal_code": _postal_code(results),
        "components": (results[0].get("address_components") or []) if results else [],
    }
    cache.set(ck, out, CACHE_S)
    return out


def reverse_geocode(lat: float, lng: float) -> Optional[str]:
    """One formatted address near the point ("Near: ...")."""
    return reverse_lookup(lat, lng)["label"]


def reverse_postal_code(lat: float, lng: float) -> Optional[str]:
    """Pincode at a point (result_type=postal_code), for places Google gives none for."""
    params = {"latlng": f"{_round6(lat):.6f},{_round6(lng):.6f}", "result_type": "postal_code"}
    ck = _cache_key("rpin", params)
    hit = cache.get(ck)
    if hit is not None:
        return hit.get("pc")
    pc = _postal_code(_geocode_call(params))
    cache.set(ck, {"pc": pc}, CACHE_S)
    return pc


def area_bounds(text: str) -> Optional[dict]:
    """
    Viewport of an area ("110016 New Delhi, India") for biasing search and
    centring the map; cached for 30 days. None when unknown or unavailable.
    """
    ck = _cache_key("area", text)
    hit = cache.get(ck)
    if hit is not None:
        return hit or None
    try:
        results = _geocode_call({"address": text, "components": "country:IN", "region": "in"})
    except GeoUnavailable:
        return None
    out = {}
    if results:
        geom = results[0].get("geometry") or {}
        vp = geom.get("viewport") or {}
        loc = geom.get("location") or {}
        ne, sw = vp.get("northeast") or {}, vp.get("southwest") or {}
        if ne and sw and loc:
            out = {
                "north": ne["lat"], "east": ne["lng"], "south": sw["lat"], "west": sw["lng"],
                "lat": _round6(loc["lat"]), "lng": _round6(loc["lng"]),
            }
    cache.set(ck, out, 30 * 24 * 3600)
    return out or None


# ---------------------------------------------------------------------------
# Places API (New)
# ---------------------------------------------------------------------------
def _places_headers(key: str, field_mask: Optional[str] = None) -> dict:
    h = {"X-Goog-Api-Key": key, "Content-Type": "application/json"}
    if field_mask:
        h["X-Goog-FieldMask"] = field_mask
    return h


def _places_json(resp, endpoint: str) -> dict:
    code = getattr(resp, "status_code", 0)
    logger.info("google places %s http=%s", endpoint, code)
    if code != 200:
        raise GeoUnavailable(f"http_{code}")
    try:
        return resp.json() or {}
    except ValueError:
        raise GeoUnavailable("bad_json")


def autocomplete(query: str, session: Optional[str], bounds: Optional[dict] = None) -> list[dict]:
    """Suggestions [{label, main_text, secondary_text, place_id, kind}] (India only)."""
    key = _require_key()
    payload = {"input": query, "includedRegionCodes": ["in"], "languageCode": "en"}
    if session:
        payload["sessionToken"] = session
    if bounds:
        payload["locationBias"] = {"rectangle": {
            "low": {"latitude": bounds["south"], "longitude": bounds["west"]},
            "high": {"latitude": bounds["north"], "longitude": bounds["east"]},
        }}
    ck = _cache_key("ac", {k: v for k, v in payload.items() if k != "sessionToken"})
    hit = cache.get(ck)
    if hit is not None:
        return hit
    try:
        resp = _post(AUTOCOMPLETE_URL, payload=payload, headers=_places_headers(key))
    except requests.RequestException:
        logger.warning("google places autocomplete failed: network")
        raise GeoUnavailable("network")
    data = _places_json(resp, "autocomplete")
    out = []
    for s in data.get("suggestions") or []:
        p = s.get("placePrediction") or {}
        if not p.get("placeId"):
            continue
        fmt = p.get("structuredFormat") or {}
        out.append({
            "label": ((p.get("text") or {}).get("text")) or "",
            "main_text": ((fmt.get("mainText") or {}).get("text")) or "",
            "secondary_text": ((fmt.get("secondaryText") or {}).get("text")) or "",
            "place_id": p["placeId"],
            "kind": "place" if PLACE_TYPES & set(p.get("types") or []) else "area",
        })
        if len(out) >= MAX_RESULTS:
            break
    cache.set(ck, out, CACHE_S)
    return out


def place_details(place_id: str, session: Optional[str]) -> Optional[dict]:
    """Place Details (New), Essentials only: {label, lat, lng, place_id, types, components}."""
    ck = _cache_key("place2", place_id)
    hit = cache.get(ck)
    if hit is not None:
        return hit
    key = _require_key()
    params = {"sessionToken": session} if session else None
    try:
        resp = _get(PLACE_URL + place_id, params=params, headers=_places_headers(key, PLACE_FIELD_MASK))
    except requests.RequestException:
        logger.warning("google places details failed: network")
        raise GeoUnavailable("network")
    if getattr(resp, "status_code", 0) == 404:
        return None
    data = _places_json(resp, "details")
    loc = data.get("location") or {}
    if "latitude" not in loc or "longitude" not in loc:
        return None
    out = {
        "label": data.get("formattedAddress") or "",
        "lat": _round6(loc["latitude"]),
        "lng": _round6(loc["longitude"]),
        "place_id": place_id,
        "types": list(data.get("types") or []),
        "components": list(data.get("addressComponents") or []),
    }
    remember_place(place_id, out["lat"], out["lng"])
    cache.set(ck, out, CACHE_S)
    return out
