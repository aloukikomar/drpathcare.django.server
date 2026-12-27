"""
Google place -> address form prefill (PLAN_geo_address_autocomplete.md 1.4, 4).

build_prefill(main_text, components, location) -> {line1, line2, ...}
match_location(pincode) -> Location | None (pincode master only; never creates rows)

Rules for line1 / line2: parts in order, skip empty, drop duplicates
case-insensitively, drop any part already contained in an earlier part (line1
parts count as earlier for line2). locality is left out of line2 when the
matched Location's city already contains it. Each line is cut to 255
characters at a comma boundary. City and state never come from Google.
"""
from __future__ import annotations

import logging
from typing import Iterable, Optional

from users.models import Location

logger = logging.getLogger("users.geo")

MAX_LINE = 255
MAX_MAIN_TEXT = 120
PLACE_TYPES = {"establishment", "premise", "subpremise", "street_address"}
LINE2_TYPES = ("neighborhood", "sublocality_level_3", "sublocality_level_2", "sublocality_level_1")


def place_kind(types: Iterable[str]) -> str:
    """"place" for a building / business / street address, else "area"."""
    return "place" if PLACE_TYPES & set(types or []) else "area"


def component(components: list, kind: str) -> str:
    """longText (Places New) / long_name (Geocoding) of the first component of `kind`."""
    for c in components or []:
        if kind in (c.get("types") or []):
            return (c.get("longText") or c.get("long_name") or "").strip()
    return ""


def _contained(part: str, earlier: list) -> bool:
    p = part.lower()
    return any(p == e.lower() or p in e.lower() for e in earlier)


def _join(parts: list) -> str:
    """", ".join, cut to MAX_LINE at a comma boundary."""
    out = ""
    for part in parts:
        candidate = f"{out}, {part}" if out else part
        if len(candidate) > MAX_LINE:
            if not out:
                return part[:MAX_LINE].rstrip()
            break
        out = candidate
    return out


def _collect(candidates: list, earlier: list) -> list:
    parts = []
    for raw in candidates:
        part = (raw or "").strip().strip(",").strip()
        if not part or _contained(part, earlier + parts):
            continue
        parts.append(part)
    return parts


def match_location(pincode: Optional[str]) -> Optional[Location]:
    pincode = (pincode or "").strip().replace(" ", "")
    if not pincode.isdigit():
        return None
    return Location.objects.filter(pincode=pincode).first()


def location_dict(loc: Optional[Location]) -> Optional[dict]:
    if loc is None:
        return None
    return {"id": loc.id, "pincode": loc.pincode, "city": loc.city, "state": loc.state}


def build_lines(main_text: str, components: list, location: Optional[Location]) -> tuple[str, str]:
    main_text = (main_text or "").strip()[:MAX_MAIN_TEXT]
    street = " ".join(p for p in (component(components, "street_number"), component(components, "route")) if p)
    line1_parts = _collect([main_text, component(components, "premise"), street], [])

    line2_candidates = [component(components, t) for t in LINE2_TYPES]
    locality = component(components, "locality")
    city = (location.city if location is not None else "") or ""
    if locality and not (city and locality.lower() in city.lower()):
        line2_candidates.append(locality)
    line2_parts = _collect(line2_candidates, line1_parts)
    return _join(line1_parts), _join(line2_parts)


def build_prefill(main_text: str, components: list, *, reverse_pincode=None, with_line1: bool = True) -> dict:
    """
    The prefill object. `reverse_pincode` is a callable returning a pincode
    (or None), used only when Google gave no postal_code. with_line1=False
    (reverse geocodes): line1 is always "" - a reverse result's premise /
    street number belongs to whatever building is nearest, not the user.
    """
    pincode = component(components, "postal_code")
    match = "none"
    loc = None
    if pincode:
        loc = match_location(pincode)
        match = "exact" if loc is not None else "none"
    elif reverse_pincode is not None:
        rp = reverse_pincode()
        loc = match_location(rp) if rp else None
        match = "reverse" if loc is not None else "none"
    if loc is not None:
        state = component(components, "administrative_area_level_1")
        if state and state.lower() not in (loc.state or "").lower() and (loc.state or "").lower() not in state.lower():
            logger.info("geo prefill state mismatch count=1")
    line1, line2 = build_lines(main_text if with_line1 else "", components, loc)
    if not with_line1:
        line1 = ""
    return {
        "line1": line1,
        "line2": line2,
        "pincode": loc.pincode if loc is not None else "",
        "location": location_dict(loc),
        "location_match": match,
        "needs_pincode": loc is None,
    }
