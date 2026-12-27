"""
Paste parsing for geo pins (PLAN_geo_location.md 3.3). No Google API cost.

parse_location_text(text) -> ParseResult
  kind "coordinates": typed decimal or DMS coordinates
  kind "link":        a Google Maps link carrying a point
  kind "address":     anything else worth searching (a place-name link, a plus
                      code, plain address text); `query` is what to search
  raises GeoParseError (a plain message for the user) otherwise.

Short links (maps.app.goo.gl, goo.gl/maps) are followed by
resolve_short_link(): SSRF-safe (allow-listed https Google hosts only, at most
5 redirects, DNS checked for private / loopback / link-local addresses before
every hop, 3 s timeout, no cookies, body never read). Results are cached for a
day. Logs carry the outcome and host only, never the link or coordinates.
"""
from __future__ import annotations

import hashlib
import ipaddress
import logging
import re
import socket
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Optional
from urllib.parse import parse_qs, unquote, unquote_plus, urljoin, urlsplit

import requests
from django.core.cache import cache

logger = logging.getLogger("users.geo")

# Hosts whose links we read (never fetched, only parsed).
MAPS_HOSTS = {
    "google.com", "www.google.com", "maps.google.com",
    "google.co.in", "www.google.co.in", "maps.google.co.in",
}
SHORT_HOSTS = {"maps.app.goo.gl", "goo.gl"}
CONSENT_HOST = "consent.google.com"
# Hosts a short-link redirect chain may pass through.
HOP_HOSTS = MAPS_HOSTS | SHORT_HOSTS | {CONSENT_HOST}

MAX_REDIRECTS = 5
HOP_TIMEOUT_S = 3
SHORT_LINK_CACHE_S = 24 * 3600
USER_AGENT = "Mozilla/5.0 (compatible; LinkPreview/1.0)"

MSG_EMPTY = "Paste a Google Maps link, coordinates or an address."
MSG_NOT_GOOGLE = "Only Google Maps links can be used. Open the place in Google Maps, tap Share and paste that link."
MSG_SHORT_FAILED = "We couldn't open this link. In Google Maps, tap Share again and paste the new link."
MSG_RANGE = "These coordinates are not valid. Latitude must be between -90 and 90, longitude between -180 and 180."
MSG_ZERO = "These coordinates (0, 0) are not a real address."
MSG_NO_POINT = "This link has no location in it. Open the place in Google Maps, tap Share and paste that link."


class GeoParseError(Exception):
    def __init__(self, message: str, code: str = "parse_failed"):
        super().__init__(message)
        self.message = message
        self.code = code


@dataclass
class ParseResult:
    kind: str  # coordinates | link | address
    lat: Optional[Decimal] = None
    lng: Optional[Decimal] = None
    query: Optional[str] = None

    def as_dict(self) -> dict:
        if self.kind == "address":
            return {"kind": "address", "query": self.query}
        return {"kind": self.kind, "lat": float(self.lat), "lng": float(self.lng)}


# ---------------------------------------------------------------------------
# Coordinates
# ---------------------------------------------------------------------------
_NUM = r"[+-]?\d{1,3}(?:\.\d+)?"
_DECIMAL_RE = re.compile(rf"^\s*\(?\s*({_NUM})\s*(?:,|\s)\s*({_NUM})\s*\)?\s*$")
_DMS_PART = (
    r"(\d{1,3})\s*[°º:\s]\s*"
    r"(?:(\d{1,2}(?:\.\d+)?)\s*['′’:\s]\s*)?"
    r"(?:(\d{1,2}(?:\.\d+)?)\s*(?:\"|″|”|''|′′)?\s*)?"
    r"([NSEW])"
)
_DMS_RE = re.compile(rf"^\s*{_DMS_PART}\s*,?\s*{_DMS_PART}\s*$", re.IGNORECASE)
_PLUS_CODE_RE = re.compile(r"^\s*[23456789CFGHJMPQRVWX]{2,8}\+[23456789CFGHJMPQRVWX]{0,3}\b", re.IGNORECASE)
_URL_RE = re.compile(r"(https?://[^\s<>\"']+)", re.IGNORECASE)
_PIN_RE = re.compile(r"!3d(-?\d{1,3}(?:\.\d+)?)!4d(-?\d{1,3}(?:\.\d+)?)")
_AT_RE = re.compile(r"/@(-?\d{1,3}(?:\.\d+)?),(-?\d{1,3}(?:\.\d+)?)")
QUERY_PARAMS = ("q", "query", "destination", "ll", "center", "daddr", "sll")


def to_decimal(value) -> Decimal:
    try:
        return Decimal(str(value).strip())
    except (InvalidOperation, ValueError, TypeError):
        raise GeoParseError(MSG_RANGE, "invalid_coordinates")


def check_point(lat: Decimal, lng: Decimal) -> tuple[Decimal, Decimal]:
    """Range check + (0, 0); returns the values rounded to 6 decimals."""
    if not lat.is_finite() or not lng.is_finite():
        raise GeoParseError(MSG_RANGE, "invalid_coordinates")
    if not (Decimal(-90) <= lat <= Decimal(90)) or not (Decimal(-180) <= lng <= Decimal(180)):
        raise GeoParseError(MSG_RANGE, "invalid_coordinates")
    if lat == 0 and lng == 0:
        raise GeoParseError(MSG_ZERO, "invalid_coordinates")
    q = Decimal("0.000001")
    return lat.quantize(q), lng.quantize(q)


def _parse_decimal_pair(text: str) -> Optional[tuple[Decimal, Decimal]]:
    m = _DECIMAL_RE.match(text)
    if not m:
        return None
    return check_point(to_decimal(m.group(1)), to_decimal(m.group(2)))


def _dms_value(deg, minutes, seconds, hemi) -> Decimal:
    v = Decimal(deg) + Decimal(minutes or 0) / 60 + Decimal(seconds or 0) / 3600
    if Decimal(minutes or 0) >= 60 or Decimal(seconds or 0) >= 60:
        raise GeoParseError(MSG_RANGE, "invalid_coordinates")
    return -v if hemi.upper() in ("S", "W") else v


def _parse_dms(text: str) -> Optional[tuple[Decimal, Decimal]]:
    m = _DMS_RE.match(text)
    if not m:
        return None
    a = (m.group(1), m.group(2), m.group(3), m.group(4))
    b = (m.group(5), m.group(6), m.group(7), m.group(8))
    if a[3].upper() in ("E", "W") and b[3].upper() in ("N", "S"):
        a, b = b, a
    if a[3].upper() not in ("N", "S") or b[3].upper() not in ("E", "W"):
        return None
    return check_point(_dms_value(*a), _dms_value(*b))


def parse_coordinates(text: str) -> Optional[tuple[Decimal, Decimal]]:
    """Decimal "lat,lng" / "lat lng" or DMS; None when the text isn't coordinates."""
    text = (text or "").strip()
    return _parse_decimal_pair(text) or _parse_dms(text)


# ---------------------------------------------------------------------------
# Links
# ---------------------------------------------------------------------------
def _host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


def is_short_link(url: str) -> bool:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if host == "maps.app.goo.gl":
        return True
    return host == "goo.gl" and (parts.path or "").startswith("/maps")


def parse_maps_url(url: str) -> ParseResult:
    """A full Google Maps link (not a short link) -> point or address search."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower().rstrip(".")
    if host not in MAPS_HOSTS:
        raise GeoParseError(MSG_NOT_GOOGLE, "not_google_link")
    path = unquote(parts.path or "")
    full = path + "?" + unquote(parts.query or "")

    # 1. The place pin (!3d..!4d..) beats the map centre (@lat,lng).
    m = _PIN_RE.search(full)
    if m:
        lat, lng = check_point(to_decimal(m.group(1)), to_decimal(m.group(2)))
        return ParseResult("link", lat, lng)

    # 2. Query parameters: the first one holding "lat,lng".
    params = parse_qs(parts.query or "", keep_blank_values=False)
    text_query = None
    for key in QUERY_PARAMS:
        for raw in params.get(key, []):
            value = raw.strip()
            if value.lower().startswith("loc:"):
                value = value[4:].strip()
            point = parse_coordinates(value)
            if point:
                return ParseResult("link", *point)
            if text_query is None and key in ("q", "query", "destination", "daddr") and value:
                text_query = value

    # 3. Coordinates in the path: /maps/place/28.6,77.2 or /maps/search/28.6,+77.2
    for segment in path.split("/"):
        seg = unquote_plus(segment).strip()
        if seg and not seg.startswith("@") and any(ch.isdigit() for ch in seg):
            point = parse_coordinates(seg)
            if point:
                return ParseResult("link", *point)

    # 4. Map view centre.
    m = _AT_RE.search(path)
    if m:
        lat, lng = check_point(to_decimal(m.group(1)), to_decimal(m.group(2)))
        return ParseResult("link", lat, lng)

    # 5. Only a place name: search for it.
    if text_query:
        return ParseResult("address", query=text_query[:200])
    segs = [s for s in path.split("/") if s]
    if len(segs) >= 3 and segs[0] == "maps" and segs[1] in ("place", "search"):
        name = unquote_plus(segs[2]).strip()
        if name and not name.startswith("@"):
            return ParseResult("address", query=name[:200])
    raise GeoParseError(MSG_NO_POINT, "no_point_in_link")


# ---------------------------------------------------------------------------
# Short-link resolver (SSRF-safe)
# ---------------------------------------------------------------------------
class ShortLinkError(Exception):
    pass


def _host_is_public(host: str) -> bool:
    """Every address the host resolves to must be a public one."""
    try:
        infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError, OSError):
        return False
    if not infos:
        return False
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0].split("%")[0])
        except ValueError:
            return False
        if (
            ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
            or ip.is_reserved or ip.is_unspecified or not ip.is_global
        ):
            return False
    return True


def _check_hop(url: str) -> str:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower().rstrip(".")
    if parts.scheme != "https" or host not in HOP_HOSTS:
        raise ShortLinkError("host_not_allowed")
    if parts.username or parts.password or (parts.port not in (None, 443)):
        raise ShortLinkError("host_not_allowed")
    if not _host_is_public(host):
        raise ShortLinkError("private_address")
    return host


def _consent_continue(url: str) -> Optional[str]:
    params = parse_qs(urlsplit(url).query or "")
    values = params.get("continue") or []
    return values[0] if values else None


def _parseable(url: str) -> bool:
    return _host(url) in MAPS_HOSTS


def resolve_short_link(url: str) -> str:
    """
    Follow a short link to the full Google Maps URL it points at.
    Every hop must be https on an allow-listed host whose DNS answers are all
    public addresses; at most MAX_REDIRECTS redirects; the body is never read.
    A hop landing on a full Maps link (or consent.google.com?continue=<Maps
    link>) ends the chain without fetching it. Raises ShortLinkError(reason).
    """
    if urlsplit(url).scheme != "https" or not is_short_link(url):
        raise ShortLinkError("not_short_link")
    session = requests.Session()
    session.trust_env = False  # no proxies / netrc credentials from the environment
    current = url
    redirects = 0
    last_host = _host(url)
    try:
        while True:
            last_host = _check_hop(current)
            try:
                resp = session.get(
                    current,
                    allow_redirects=False,
                    timeout=HOP_TIMEOUT_S,
                    stream=True,
                    headers={"User-Agent": USER_AGENT},
                )
            except requests.Timeout:
                raise ShortLinkError("timeout")
            except requests.RequestException:
                raise ShortLinkError("network_error")
            try:
                status = resp.status_code
                location = resp.headers.get("Location")
            finally:
                resp.close()  # the body is never read
            session.cookies.clear()

            if status not in (301, 302, 303, 307, 308) or not location:
                raise ShortLinkError(f"http_{status}")
            redirects += 1
            if redirects > MAX_REDIRECTS:
                raise ShortLinkError("too_many_redirects")
            nxt = urljoin(current, location)
            nxt_parts = urlsplit(nxt)
            last_host = _host(nxt)
            if nxt_parts.scheme != "https" or last_host not in HOP_HOSTS:
                raise ShortLinkError("host_not_allowed")
            if last_host == CONSENT_HOST:
                cont = _consent_continue(nxt)
                if cont and urlsplit(cont).scheme == "https" and _parseable(cont):
                    nxt = cont
                    last_host = _host(cont)
                else:
                    raise ShortLinkError("consent_page")
            if _parseable(nxt):
                logger.info("geo short link resolved host=%s hops=%s", last_host, redirects)
                return nxt
            current = nxt  # another short-link hop
    except ShortLinkError as exc:
        logger.info("geo short link refused reason=%s host=%s", exc, last_host)
        raise
    finally:
        session.close()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def _short_link_result(url: str) -> ParseResult:
    key = "geo:short:" + hashlib.sha256(url.encode()).hexdigest()
    cached = cache.get(key)
    if cached is not None:
        if cached.get("error"):
            raise GeoParseError(MSG_SHORT_FAILED, "short_link_failed")
        return ParseResult(
            cached["kind"],
            Decimal(cached["lat"]) if cached.get("lat") else None,
            Decimal(cached["lng"]) if cached.get("lng") else None,
            cached.get("query"),
        )
    try:
        full = resolve_short_link(url)
        result = parse_maps_url(full)
    except (ShortLinkError, GeoParseError):
        # Failures are cached briefly only (a fresh link may work moments later).
        cache.set(key, {"error": True}, 300)
        raise GeoParseError(MSG_SHORT_FAILED, "short_link_failed")
    cache.set(key, {
        "kind": result.kind,
        "lat": str(result.lat) if result.lat is not None else None,
        "lng": str(result.lng) if result.lng is not None else None,
        "query": result.query,
    }, SHORT_LINK_CACHE_S)
    return result


def parse_location_text(text: str) -> ParseResult:
    text = (text or "").strip()
    if not text:
        raise GeoParseError(MSG_EMPTY, "empty")
    if len(text) > 2000:
        raise GeoParseError("This text is too long.", "too_long")

    point = parse_coordinates(text)
    if point:
        return ParseResult("coordinates", *point)

    m = _URL_RE.search(text)
    if m:
        url = m.group(1).rstrip(").,;")
        host = _host(url)
        if host in SHORT_HOSTS:
            if not is_short_link(url):
                raise GeoParseError(MSG_NOT_GOOGLE, "not_google_link")
            if urlsplit(url).scheme != "https":
                raise GeoParseError(MSG_SHORT_FAILED, "short_link_failed")
            return _short_link_result(url)
        return parse_maps_url(url)

    if _PLUS_CODE_RE.match(text):
        return ParseResult("address", query=text[:200])
    if sum(ch.isalpha() for ch in text) >= 3:
        return ParseResult("address", query=text[:200])
    raise GeoParseError(
        "We couldn't read this. Paste a Google Maps link, coordinates like 28.6139, 77.2090, or an address.",
        "parse_failed",
    )
