"""
Geo pin endpoints (PLAN_geo_location.md 3.2 - 3.6; contract in the plan's
"BE contract notes (geo)").

Writes (all through users.services.geo):
  POST /api/client/addresses/{id}/geo/           customer, own address
  POST /api/crm/addresses/{id}/geo/              staff in the stack / Admin
  POST /api/crm/bookings/{id}/geo/               staff in the booking's stack / Admin
  DELETE /api/crm/addresses/{id}/geo/            clear, Admin only (client route: 405)
Helpers (no write):
  POST /api/{crm|client}/geo/parse/              links / coordinates (no Google cost)
  POST /api/{crm|client}/geo/search/             Geocoding (server key)
  POST /api/{crm|client}/geo/autocomplete/       Places Autocomplete (New)
  POST /api/{crm|client}/geo/place/              Place Details (New), Essentials
  POST /api/{crm|client}/geo/reverse/            "Near: ..."
  POST /api/{crm|client}/geo/center/             where to centre the map
  (lookups take a JSON body, never query-string params: S8)
  GET  /api/geo/config/                          browser key + map id
"""
from __future__ import annotations

import logging
import re

from django.conf import settings
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.settings import api_settings
from rest_framework.throttling import SimpleRateThrottle
from rest_framework.views import APIView

from users.models import Address
from users.permissions import IsStaffUser, is_staff_user
from users.services import geo as geo_service
from users.services import geo_prefill, google_maps
from users.services.geo import GeoError
from users.services.geo_parse import GeoParseError, parse_location_text

logger = logging.getLogger("users.geo")

MSG_UNAVAILABLE = (
    "Address search isn't available right now; paste a link or coordinates, "
    "or use current location."
)
MSG_NOT_ALLOWED_CLEAR = "Only an Admin can remove a saved location."
PLACE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,512}$")
SESSION_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
PLACE_MATCH_M = 25  # a search pin sent back further than this from the place = dragged
INDIA_CENTER = {"lat": 22.5, "lng": 79.0, "zoom": 5}


# ---------------------------------------------------------------------------
# Throttles (per user; rates in settings DEFAULT_THROTTLE_RATES)
# ---------------------------------------------------------------------------
class _PerUser(SimpleRateThrottle):
    def get_cache_key(self, request, view):
        if not (request.user and request.user.is_authenticated):
            return None
        return self.cache_format % {"scope": self.scope, "ident": request.user.pk}


class GeoWriteThrottle(_PerUser):
    scope = "geo_write"


class GeoParseThrottle(_PerUser):
    scope = "geo_parse"


class _ClientAware(_PerUser):
    """
    One bucket per user shared by search, autocomplete, place, reverse and
    center (PLAN_geo_address_autocomplete.md 2.4). Staff rates on
    /api/crm/..., customer rates on /api/client/...
    """

    staff_scope = ""
    client_scope = ""

    def allow_request(self, request, view):
        self.scope = self.client_scope if geo_service.is_client_path(request) else self.staff_scope
        self.rate = self.get_rate()
        self.num_requests, self.duration = self.parse_rate(self.rate)
        return super().allow_request(request, view)

    def __init__(self):  # rate is chosen per request in allow_request
        pass


class GeoSearchMinuteThrottle(_ClientAware):
    staff_scope = "geo_search"
    client_scope = "geo_search_client"


class GeoSearchDayThrottle(_ClientAware):
    staff_scope = "geo_search_day"
    client_scope = "geo_search_client_day"


DEFAULT_THROTTLES = list(api_settings.DEFAULT_THROTTLE_CLASSES)
WRITE_THROTTLES = DEFAULT_THROTTLES + [GeoWriteThrottle]
PARSE_THROTTLES = DEFAULT_THROTTLES + [GeoParseThrottle]
SEARCH_THROTTLES = DEFAULT_THROTTLES + [GeoSearchMinuteThrottle, GeoSearchDayThrottle]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def param(request, name) -> str:
    """
    A lookup input from the JSON body (S8: never in the URL, so customer text,
    coordinates and place IDs stay out of access logs). Missing / non-scalar -> "".
    """
    data = request.data if isinstance(request.data, dict) or hasattr(request.data, "getlist") else {}
    value = data.get(name)
    if value is None or isinstance(value, (dict, list, bool)):
        return ""
    return str(value)


def _bool(value) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def error(status_code, code, detail, **extra):
    return Response({"code": code, "detail": detail, **extra}, status=status_code)


def unavailable():
    return error(status.HTTP_503_SERVICE_UNAVAILABLE, "geo_search_unavailable", MSG_UNAVAILABLE)


def not_allowed(reason):
    return error(status.HTTP_403_FORBIDDEN, "geo_not_allowed", reason or geo_service.REASON_NOT_IN_STACK)


def _resolve_point(request, method, data, client_route):
    """(lat, lng, source, accuracy_m, warnings, place_id) from the request body; raises GeoError."""
    user = request.user
    allow_out = _bool(data.get("allow_outside_india"))
    accuracy, warnings = None, []

    if method in ("device", "pin"):
        lat, lng = geo_service.validate_point(data.get("lat"), data.get("lng"), allow_outside_india=allow_out)
        if method == "device":
            accuracy, warnings = geo_service.validate_accuracy(data.get("accuracy_m"))
        source = geo_service.decide_source(method, user, client_route)
        return lat, lng, source, accuracy, warnings, ""

    if method in ("link", "coordinates"):
        text = data.get("link") or data.get("text") or ""
        try:
            parsed = parse_location_text(str(text))
        except GeoParseError as exc:
            raise GeoError(400, exc.code, exc.message)
        if parsed.kind == "address":
            raise GeoError(
                400, "not_a_point",
                "This is an address, not a location. Search for it and pick the right result.",
            )
        lat, lng = geo_service.validate_point(parsed.lat, parsed.lng, allow_outside_india=allow_out)
        source = geo_service.decide_source(method, user, client_route, parsed_kind=parsed.kind)
        return lat, lng, source, None, [], ""

    if method == "search":
        place_id = str(data.get("place_id") or "").strip()
        if not PLACE_ID_RE.match(place_id):
            raise GeoError(400, "place_id_required", "Pick a search result first.")
        # The point comes from the server: the place the server served (its
        # remembered place_id -> point), else a Geocoding place_id lookup.
        served = google_maps.remembered_place(place_id)
        try:
            found = served or google_maps.geocode_place_id(place_id)
        except google_maps.GeoUnavailable:
            raise GeoError(503, "geo_search_unavailable", MSG_UNAVAILABLE)
        if not found:
            raise GeoError(400, "place_not_found", "We couldn't find that place. Search again.")
        client_lat, client_lng = data.get("lat"), data.get("lng")
        if client_lat not in (None, "") and client_lng not in (None, ""):
            c_lat, c_lng = geo_service.validate_point(client_lat, client_lng, allow_outside_india=allow_out)
            if geo_service.distance_m(c_lat, c_lng, found["lat"], found["lng"]) > PLACE_MATCH_M:
                # The user moved the result: it's their pin now, the place_id is dropped.
                return c_lat, c_lng, geo_service.decide_source("pin", user, client_route), None, [], ""
        lat, lng = geo_service.validate_point(found["lat"], found["lng"], allow_outside_india=allow_out)
        # Q5: the place ID is kept only for a place this server served.
        keep_id = place_id if served else ""
        return lat, lng, geo_service.decide_source(method, user, client_route), None, [], keep_id

    raise GeoError(400, "invalid_method", "method must be one of: device, pin, link, coordinates, search.")


def handle_geo_write(request, address, *, booking=None, client_route=False):
    """Shared body of the three write routes. Permission is checked first."""
    if booking is not None:
        allowed, reason = geo_service.booking_permission(request.user, booking, request)
    else:
        allowed, reason = geo_service.address_permission(request.user, address, request, client_route=client_route)
    if not allowed:
        return not_allowed(reason)

    data = request.data if hasattr(request.data, "get") else {}
    method = str(data.get("method") or "").strip().lower()
    try:
        if method not in geo_service.METHODS:
            raise GeoError(400, "invalid_method", "method must be one of: device, pin, link, coordinates, search.")
        lat, lng, source, accuracy, warnings, place_id = _resolve_point(request, method, data, client_route)
        saved, event = geo_service.save_address_geo(
            address, user=request.user, lat=lat, lng=lng, source=source,
            accuracy_m=accuracy, booking=booking, replace=_bool(data.get("replace")), request=request,
            place_id=place_id,
        )
    except GeoError as exc:
        return Response(exc.payload(), status=exc.status)

    logger.info("geo saved address=%s action=%s source=%s", saved.pk, event.action, source)
    url, kind = geo_service.directions(saved)
    return Response({
        "address_id": saved.pk,
        "booking_id": str(booking.pk) if booking is not None else None,
        "action": event.action,
        "geo": geo_service.geo_payload(saved, request),
        "warnings": warnings,
        # D1: the pincode at the pin (null without a key / on failure), for
        # the pin-vs-address-pincode mismatch warning.
        "postal_code": _postal_code_at(saved.latitude, saved.longitude),
        "directions_url": url,
        "directions_kind": kind,
    })


def _postal_code_at(lat, lng):
    if lat is None or not google_maps.is_enabled():
        return None
    try:
        return google_maps.reverse_lookup(float(lat), float(lng))["postal_code"]
    except google_maps.GeoUnavailable:
        return None


def handle_geo_clear(request, address, *, booking=None):
    try:
        saved, event = geo_service.clear_address_geo(address, user=request.user, booking=booking)
    except GeoError as exc:
        return Response(exc.payload(), status=exc.status)
    logger.info("geo cleared address=%s", saved.pk)
    url, kind = geo_service.directions(saved)
    return Response({
        "address_id": saved.pk,
        "booking_id": str(booking.pk) if booking is not None else None,
        "action": "clear",
        "geo": None,
        "warnings": [],
        "postal_code": None,
        "directions_url": url,
        "directions_kind": kind,
    })


def visible_bookings(user):
    """Bookings the staff member can see (own + team; view_all = all). Same as the list."""
    from bookings.models import Booking
    qs = Booking.objects.select_related("address__location", "address__geo_captured_by__role")
    ids = user.get_assigned_users
    if ids is None:
        return qs
    Through = Booking.assigned_users.through
    return qs.filter(id__in=Through.objects.filter(user_id__in=ids).values("booking_id"))


# ---------------------------------------------------------------------------
# Booking routes
# ---------------------------------------------------------------------------
class BookingGeoView(APIView):
    """POST /api/crm/bookings/{id}/geo/"""

    permission_classes = [IsStaffUser]
    throttle_classes = WRITE_THROTTLES

    def post(self, request, pk):
        booking = get_object_or_404(visible_bookings(request.user), pk=pk)
        if not booking.is_active:
            return error(400, "booking_inactive", geo_service.REASON_INACTIVE)
        if booking.address_id is None:
            return error(400, "no_address", geo_service.REASON_NO_ADDRESS)
        return handle_geo_write(request, booking.address, booking=booking)


# ---------------------------------------------------------------------------
# Helper endpoints (mounted twice: crm/geo/... staff only, client/geo/... any login)
# ---------------------------------------------------------------------------
class _GeoHelperView(APIView):
    client = False  # set by as_view(client=True)

    def get_permissions(self):
        return [IsAuthenticated()] if self.client else [IsStaffUser()]

    def handle_exception(self, exc):
        if isinstance(exc, google_maps.GeoUnavailable):
            return unavailable()
        if isinstance(exc, GeoError):
            return Response(exc.payload(), status=exc.status)
        return super().handle_exception(exc)

    def near_address(self, request):
        """The `near` address the caller may see, or None."""
        raw = (param(request, "near") or "").strip()
        if not raw.isdigit():
            return None
        qs = Address.objects.select_related("location")
        if self.client or not is_staff_user(request.user):
            qs = qs.filter(user=request.user)
        return qs.filter(pk=int(raw)).first()

    @staticmethod
    def area_text(address):
        loc = address.location if address is not None and address.location_id else None
        if loc is None:
            return None
        return ", ".join(p for p in [loc.pincode, loc.city, loc.state, "India"] if p)

    def bounds_for(self, request):
        text = self.area_text(self.near_address(request))
        if not text or not google_maps.is_enabled():
            return None
        return google_maps.area_bounds(text)

    @staticmethod
    def session(request):
        s = (param(request, "session") or "").strip()
        if s and not SESSION_RE.match(s):
            raise GeoError(400, "invalid_session", "Invalid session token.")
        return s or None


class GeoParseView(_GeoHelperView):
    """POST {text} -> {kind: link|coordinates, lat, lng} | {kind: address, query}"""

    throttle_classes = PARSE_THROTTLES

    def post(self, request):
        text = request.data.get("text") if hasattr(request.data, "get") else None
        try:
            result = parse_location_text(str(text or ""))
        except GeoParseError as exc:
            return error(400, exc.code, exc.message)
        out = result.as_dict()
        if result.kind != "address":
            out["outside_india"] = not geo_service.in_india(result.lat, result.lng)
        return Response(out)


class GeoSearchView(_GeoHelperView):
    """POST {q, near?} -> {results: [{label, lat, lng, place_id}]} (max 5)"""

    throttle_classes = SEARCH_THROTTLES
    geo_endpoint = "search"

    def post(self, request):
        q = (param(request, "q") or "").strip()
        if len(q) < 3:
            return error(400, "query_too_short", "Type at least 3 characters.")
        if not google_maps.is_enabled():
            return unavailable()
        return Response({"results": google_maps.geocode_search(q[:200], self.bounds_for(request))})


class GeoAutocompleteView(_GeoHelperView):
    """POST {q, session?, near?} -> {results: [{label, main_text, secondary_text, place_id, kind}]} (max 5; <3 chars -> [])"""

    throttle_classes = SEARCH_THROTTLES
    geo_endpoint = "autocomplete"

    def post(self, request):
        q = (param(request, "q") or "").strip()
        session = self.session(request)
        if not google_maps.is_enabled():
            return unavailable()
        if len(q) < 3:
            return Response({"results": []})
        return Response({"results": google_maps.autocomplete(q[:200], session, self.bounds_for(request))})


class GeoPlaceView(_GeoHelperView):
    """POST {place_id, session?, main_text?} -> {label, lat, lng, place_id, kind, approximate, prefill}"""

    throttle_classes = SEARCH_THROTTLES
    geo_endpoint = "place"

    def post(self, request):
        place_id = (param(request, "place_id") or "").strip()
        if not PLACE_ID_RE.match(place_id):
            return error(400, "place_id_required", "Pick a suggestion first.")
        session = self.session(request)
        main_text = (param(request, "main_text") or "").strip()[:geo_prefill.MAX_MAIN_TEXT]
        if not google_maps.is_enabled():
            return unavailable()
        found = google_maps.place_details(place_id, session)
        if not found:
            return error(404, "place_not_found", "We couldn't find that place. Search again.")
        label = found["label"]
        if main_text and main_text.lower() not in label.lower():
            label = f"{main_text}, {label}" if label else main_text

        def reverse_pincode():
            try:
                return google_maps.reverse_postal_code(found["lat"], found["lng"])
            except google_maps.GeoUnavailable:
                return None

        kind = geo_prefill.place_kind(found.get("types"))
        return Response({
            "label": label,
            "lat": found["lat"],
            "lng": found["lng"],
            "place_id": found["place_id"],
            "kind": kind,
            "approximate": kind == "area",
            "prefill": geo_prefill.build_prefill(main_text, found.get("components") or [], reverse_pincode=reverse_pincode),
        })


class GeoReverseView(_GeoHelperView):
    """
    POST {lat, lng, near?} -> {label, postal_code[, prefill]}
    prefill (line1 always "") only without `near`: the link / coordinates /
    current-location path.
    """

    throttle_classes = SEARCH_THROTTLES
    geo_endpoint = "reverse"

    def post(self, request):
        lat, lng = geo_service.validate_point(
            param(request, "lat"), param(request, "lng"), allow_outside_india=True,
        )
        if not google_maps.is_enabled():
            return unavailable()
        found = google_maps.reverse_lookup(float(lat), float(lng))
        out = {"label": found["label"], "postal_code": found["postal_code"]}
        if not (param(request, "near") or "").strip():
            comps = list(found["components"] or [])
            if found["postal_code"] and not geo_prefill.component(comps, "postal_code"):
                comps.append({"long_name": found["postal_code"], "types": ["postal_code"]})
            out["prefill"] = geo_prefill.build_prefill("", comps, with_line1=False)
        return Response(out)


class GeoCenterView(_GeoHelperView):
    """POST {near?} -> {lat, lng, zoom, kind: pin|area|country}. Never 503."""

    throttle_classes = SEARCH_THROTTLES
    geo_endpoint = "center"

    def post(self, request):
        address = self.near_address(request)
        if address is not None and address.has_geo:
            return Response({"lat": float(address.latitude), "lng": float(address.longitude), "zoom": 17, "kind": "pin"})
        text = self.area_text(address)
        if text and google_maps.is_enabled():
            b = google_maps.area_bounds(text)
            if b:
                return Response({"lat": b["lat"], "lng": b["lng"], "zoom": 14, "kind": "area"})
        return Response({**INDIA_CENTER, "kind": "country"})


class GeoConfigView(APIView):
    """GET /api/geo/config/ (any login): what the map pickers need. Never the server key."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response({
            "browser_key": getattr(settings, "GOOGLE_MAPS_BROWSER_KEY", None) or None,
            "map_id": getattr(settings, "GOOGLE_MAPS_MAP_ID", None) or None,
        })
