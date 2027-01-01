"""
Customer address geo pins (PLAN_geo_location.md, phase 1).

Every write goes through this module:
- save_address_geo()  set / replace a pin (+ AddressGeoEvent, + a booking
                      history row without coordinates when set from a booking)
- clear_address_geo() Admin-only removal (event "clear" keeps the old pin in
                      prev_latitude / prev_longitude)
- mark_address_geo_stale() address text / pincode changed after capture

Who may set or replace a pin (can_edit_*):
1. the customer on their own address (client route);
2. Admin: any address;
3. staff "in the booking's stack": stack(user) = the user + everyone below
   them in the parent tree (view_all ignored). Booking route: the booking is
   active and one of its assigned users is in the stack. Address route: any
   active booking on the address qualifies;
4. address route only: the staff member who created the address
   (Address.created_by), while it has no active booking yet.
Everyone else: 403 geo_not_allowed.

Coordinates never go to logs, notifications, exports or history notes.
"""
from __future__ import annotations

import math
from decimal import Decimal
from typing import Iterable, Optional
from urllib.parse import quote

from django.db import transaction
from django.utils import timezone

from users.models import Address, AddressGeoEvent
from users.models.address import GEO_SOURCE_CHOICES
from users.permissions import is_admin_user, is_staff_user

SOURCE_LABELS = dict(GEO_SOURCE_CHOICES)
# Trust shown in the UI, highest first (2.5).
SOURCE_TRUST = [
    "phlebo_device", "customer_device", "staff_device",
    "map_pin", "map_link", "coordinates", "address_search",
]
METHODS = ("device", "pin", "link", "coordinates", "search")
PHLEBO_ROLE = "Phlebo"

# India box (3.2): outside it needs allow_outside_india=true.
INDIA_LAT = (Decimal("6.5"), Decimal("37.5"))
INDIA_LNG = (Decimal("68"), Decimal("97.5"))
MAX_ACCURACY_M = 100000
REFUSE_ACCURACY_M = 5000
WARN_ACCURACY_M = 200

REASON_NOT_IN_STACK = "Only the booking's team or an Admin can set this location."
REASON_NOT_OWNER = "You can only set the location of your own address."
REASON_INACTIVE = "This booking is deactivated."
REASON_NO_ADDRESS = "This booking has no address."
REASON_LOGIN = "Log in to set a location."
REASON_VISIT_COMPLETE = "Visit is complete. Update the pin from the customer's addresses."
REASON_BOOKING_CANCELLED = "Booking is cancelled. Update the pin from the customer's addresses."
REASON_BOOKING_PAID = "Booking is paid. Update the pin from the customer's addresses."
# Booking context only: once the visit is paid / done (or cancelled) the pin
# is edited from Customers -> Addresses, not from the booking (2026-12-31).
BOOKING_GEO_LOCKED_STATUSES = frozenset({
    "payment_collected", "report_uploaded", "health_manager", "dietitian", "completed", "cancelled",
})


def booking_geo_locked(booking) -> bool:
    return getattr(booking, "status", None) in BOOKING_GEO_LOCKED_STATUSES


def geo_locked_reason(booking) -> str:
    """Why a locked booking's pin can't be set (text only, no code)."""
    status = getattr(booking, "status", None)
    if status == "cancelled":
        return REASON_BOOKING_CANCELLED
    if status == "payment_collected":
        return REASON_BOOKING_PAID
    return REASON_VISIT_COMPLETE

DIRECTIONS_BASE = "https://www.google.com/maps/dir/?api=1&destination="


class GeoError(Exception):
    """An API-level refusal: (http status, code, message, extra payload)."""

    def __init__(self, status: int, code: str, message: str, **extra):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.extra = extra

    def payload(self) -> dict:
        return {"code": self.code, "detail": self.message, **self.extra}


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def role_name(user) -> Optional[str]:
    role = getattr(user, "role", None) if user is not None else None
    return role.name if role else None


def person_name(user) -> str:
    from bookings.utils.staff_scope import display_name  # masked-mobile fallback
    return display_name(user)


def distance_m(lat1, lng1, lat2, lng2) -> int:
    """Haversine distance in whole metres."""
    r = 6371000.0
    p1, p2 = math.radians(float(lat1)), math.radians(float(lat2))
    dp = p2 - p1
    dl = math.radians(float(lng2) - float(lng1))
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return int(round(2 * r * math.asin(min(1.0, math.sqrt(a)))))


def in_india(lat: Decimal, lng: Decimal) -> bool:
    return INDIA_LAT[0] <= lat <= INDIA_LAT[1] and INDIA_LNG[0] <= lng <= INDIA_LNG[1]


def is_client_path(request) -> bool:
    return bool(request is not None and request.path.startswith("/api/client/"))


# ---------------------------------------------------------------------------
# Stack + permissions
# ---------------------------------------------------------------------------
_STACK_ATTR = "_geo_stack_ids"


def seed_stack(request, ids: Iterable[int]):
    """Reuse an own+team id list the view already computed (no extra query)."""
    if request is not None:
        setattr(request, _STACK_ATTR, set(ids))


def stack_ids(user, request=None) -> set:
    """The user + every staff member below them (any depth); view_all ignored."""
    if request is not None:
        cached = getattr(request, _STACK_ATTR, None)
        if cached is not None:
            return cached
    from bookings.utils.staff_scope import get_descendant_ids
    ids = {user.id} | get_descendant_ids([user.id])
    if request is not None:
        setattr(request, _STACK_ATTR, ids)
    return ids


def booking_permission(user, booking, request=None, assigned_ids: Optional[Iterable[int]] = None):
    """
    (allowed, reason) for setting the pin from `booking` (booking route).
    Uses `booking.assigned_users.all()` (prefetched on lists) unless
    `assigned_ids` is given.
    """
    if not (user and user.is_authenticated):
        return False, REASON_LOGIN
    if booking.address_id is None:
        return False, REASON_NO_ADDRESS
    if not booking.is_active:
        return False, REASON_INACTIVE
    if not is_staff_user(user):
        return False, REASON_NOT_IN_STACK
    if booking_geo_locked(booking):
        return False, geo_locked_reason(booking)
    if is_admin_user(user):
        return True, None
    if assigned_ids is None:
        assigned_ids = [u.id for u in booking.assigned_users.all()]
    if set(assigned_ids) & stack_ids(user, request):
        return True, None
    return False, REASON_NOT_IN_STACK


def _editable_address_ids(user, addresses, request=None) -> set:
    """
    Ids of `addresses` the staff member may pin (address route). One query:
    - an active booking on the address is assigned to someone in their stack; or
    - they created the address (Address.created_by) and it has no active
      booking yet. Once a booking exists, only the stack rule applies.
    """
    from django.db.models import Exists, OuterRef
    from bookings.models import Booking
    addresses = [a for a in addresses if a is not None]
    if not addresses:
        return set()
    Through = Booking.assigned_users.through
    stack = stack_ids(user, request)
    rows = (
        Booking.objects.filter(is_active=True, address_id__in=[a.id for a in addresses])
        .annotate(in_stack=Exists(Through.objects.filter(booking_id=OuterRef("pk"), user_id__in=stack)))
        .values_list("address_id", "in_stack")
    )
    has_booking, ok = set(), set()
    for address_id, in_stack in rows:
        has_booking.add(address_id)
        if in_stack:
            ok.add(address_id)
    for a in addresses:
        if a.created_by_id == user.id and a.id not in has_booking:
            ok.add(a.id)
    return ok


_ADDR_CACHE_ATTR = "_geo_addr_perm"


def prefetch_address_permissions(request, addresses):
    """Fill the per-request cache for a page of addresses with one query."""
    if request is None or is_client_path(request):
        return
    user = request.user
    if not is_staff_user(user) or is_admin_user(user):
        return
    cache = getattr(request, _ADDR_CACHE_ATTR, None)
    if cache is None:
        cache = {}
        setattr(request, _ADDR_CACHE_ATTR, cache)
    todo = [a for a in addresses if a is not None and a.id not in cache]
    if not todo:
        return
    ok = _editable_address_ids(user, todo, request)
    for a in todo:
        cache[a.id] = a.id in ok


def address_permission(user, address, request=None, client_route: Optional[bool] = None):
    """(allowed, reason) for the address routes."""
    if not (user and user.is_authenticated):
        return False, REASON_LOGIN
    if client_route is None:
        client_route = is_client_path(request)
    if client_route:
        if address.user_id == user.id:
            return True, None
        return False, REASON_NOT_OWNER
    if not is_staff_user(user):
        return False, REASON_NOT_IN_STACK
    if is_admin_user(user):
        return True, None
    cache = getattr(request, _ADDR_CACHE_ATTR, None) if request is not None else None
    if cache is not None and address.id in cache:
        allowed = cache[address.id]
    else:
        allowed = address.id in _editable_address_ids(user, [address], request)
        if request is not None:
            if cache is None:
                cache = {}
                setattr(request, _ADDR_CACHE_ATTR, cache)
            cache[address.id] = allowed
    return (True, None) if allowed else (False, REASON_NOT_IN_STACK)


def can_clear_geo(request) -> bool:
    """Admin on a staff route (never on /api/client/)."""
    if request is None or is_client_path(request):
        return False
    return is_admin_user(getattr(request, "user", None))


def can_edit_address_geo(user, address, booking=None, request=None, client_route=False) -> bool:
    """The single rule (3.2), as a bool."""
    if booking is not None:
        return booking_permission(user, booking, request)[0]
    return address_permission(user, address, request, client_route=client_route)[0]


# ---------------------------------------------------------------------------
# Source
# ---------------------------------------------------------------------------
def decide_source(method: str, user, client_route: bool, parsed_kind: Optional[str] = None) -> str:
    """The server decides geo_source from the route, the caller's role and the method."""
    if method == "device":
        if client_route and not is_staff_user(user):
            return "customer_device"
        if role_name(user) == PHLEBO_ROLE:
            return "phlebo_device"
        return "staff_device"
    if method == "pin":
        return "map_pin"
    if method in ("link", "coordinates"):
        return "map_link" if parsed_kind == "link" else "coordinates"
    if method == "search":
        return "address_search"
    raise ValueError(method)


# ---------------------------------------------------------------------------
# Read model
# ---------------------------------------------------------------------------
def geo_payload(address, request=None, include_captured_by=True) -> Optional[dict]:
    """`geo` object for API responses (null when no pin)."""
    if address is None or not address.has_geo:
        return None
    captured_by = None
    viewer = getattr(request, "user", None) if request is not None else None
    if (
        include_captured_by
        and address.geo_captured_by_id
        and is_staff_user(viewer)
        and not is_client_path(request)
    ):
        by = address.geo_captured_by
        if by is not None and by.role_id:  # customer captures: null
            captured_by = {"name": person_name(by), "role": role_name(by)}
    return {
        "lat": float(address.latitude),
        "lng": float(address.longitude),
        "accuracy_m": address.geo_accuracy_m,
        "source": address.geo_source or None,
        "source_label": SOURCE_LABELS.get(address.geo_source, ""),
        "captured_at": address.geo_captured_at.isoformat() if address.geo_captured_at else None,
        "captured_by": captured_by,
        "stale": bool(address.geo_stale),
    }


def directions(address) -> tuple[Optional[str], str]:
    """(directions_url, directions_kind): pin / address / none. No key, no Directions API."""
    if address is None:
        return None, "none"
    if address.has_geo:
        return f"{DIRECTIONS_BASE}{address.latitude:.6f},{address.longitude:.6f}", "pin"
    parts = [address.line1, address.line2]
    loc = address.location if address.location_id else None
    if loc is not None:
        parts += [loc.city, f"{loc.state or ''} {loc.pincode or ''}".strip()]
    text = ", ".join(p.strip() for p in parts if p and str(p).strip())
    if not text:
        return None, "none"
    return DIRECTIONS_BASE + quote(f"{text}, India", safe=""), "address"


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------
def validate_point(lat, lng, *, allow_outside_india=False) -> tuple[Decimal, Decimal]:
    from users.services.geo_parse import GeoParseError, check_point, to_decimal
    if lat is None or lat == "" or lng is None or lng == "":
        raise GeoError(400, "invalid_coordinates", "Latitude and longitude are required.")
    try:
        lat_d, lng_d = check_point(to_decimal(lat), to_decimal(lng))
    except GeoParseError as exc:
        raise GeoError(400, "invalid_coordinates", exc.message)
    if not lat_d.is_finite() or not lng_d.is_finite():
        raise GeoError(400, "invalid_coordinates", "Latitude and longitude must be numbers.")
    if not allow_outside_india and not in_india(lat_d, lng_d):
        raise GeoError(
            400, "outside_india",
            "This location is outside India. Check it, or confirm to save it anyway.",
        )
    return lat_d, lng_d


def validate_accuracy(value) -> tuple[Optional[int], list]:
    """Device fix accuracy: (accuracy_m, warnings). >5 km refused, >200 m warned."""
    if value is None or value == "":
        return None, []
    try:
        acc = float(value)
    except (TypeError, ValueError):
        raise GeoError(400, "invalid_accuracy", "Accuracy must be a number of metres.")
    if not math.isfinite(acc) or acc < 0 or acc > MAX_ACCURACY_M:
        raise GeoError(400, "invalid_accuracy", "Accuracy must be between 0 and 100000 metres.")
    acc_i = int(math.ceil(acc))
    if acc_i > REFUSE_ACCURACY_M:
        raise GeoError(
            400, "accuracy_too_low",
            f"Your location is only accurate to about {round(acc_i / 1000)} km. Move outdoors or "
            "turn on precise location and try again, or pick the spot on the map.",
            accuracy_m=acc_i,
        )
    warnings = []
    if acc_i > WARN_ACCURACY_M:
        warnings.append({
            "code": "low_accuracy",
            "detail": f"This location is only accurate to about {acc_i} m. Check the pin on the map.",
        })
    return acc_i, warnings


# ---------------------------------------------------------------------------
# Writes
# ---------------------------------------------------------------------------
METHOD_NOTE = {
    "customer_device": "customer's current location",
    "phlebo_device": "phlebo at the door",
    "staff_device": "staff device location",
    "map_pin": "picked on map",
    "map_link": "shared map link",
    "coordinates": "typed coordinates",
    "address_search": "found by address search",
}


def _by_text(user) -> str:
    rn = role_name(user)
    return f"{person_name(user)} ({rn})" if rn else person_name(user)


def _existing_info(address, request=None) -> dict:
    by = address.geo_captured_by if address.geo_captured_by_id else None
    captured_by = None
    if by is not None and by.role_id and is_staff_user(getattr(request, "user", None)) and not is_client_path(request):
        captured_by = {"name": person_name(by), "role": role_name(by)}
    return {
        "source": address.geo_source or None,
        "source_label": SOURCE_LABELS.get(address.geo_source, ""),
        "captured_by": captured_by,
        "captured_at": address.geo_captured_at.isoformat() if address.geo_captured_at else None,
        "accuracy_m": address.geo_accuracy_m,
    }


def save_address_geo(
    address: Address, *, user, lat: Decimal, lng: Decimal, source: str,
    accuracy_m: Optional[int] = None, booking=None, replace: bool = False, request=None,
    place_id: str = "",
) -> tuple[Address, AddressGeoEvent]:
    """
    Set or replace the pin in one transaction (row-locked). Raises GeoError
    409 geo_exists when a pin exists and `replace` isn't true.
    """
    from bookings.models import BookingActionTracker

    with transaction.atomic():
        locked = (
            Address.objects.select_for_update(of=("self",))
            .select_related("geo_captured_by__role")
            .get(pk=address.pk)
        )
        had_pin = locked.has_geo
        prev_lat, prev_lng = locked.latitude, locked.longitude
        dist = distance_m(prev_lat, prev_lng, lat, lng) if had_pin else None
        if had_pin and not replace:
            raise GeoError(
                409, "geo_exists", "A location is already saved for this address.",
                existing=_existing_info(locked, request), distance_m=dist,
            )
        locked.latitude = lat
        locked.longitude = lng
        locked.geo_accuracy_m = accuracy_m
        locked.geo_source = source
        locked.geo_captured_by = user
        locked.geo_captured_at = timezone.now()
        locked.geo_stale = False
        # Q5: kept only for a verified search pin; "" for every other source.
        locked.geo_place_id = (place_id or "")[:255] if source == "address_search" else ""
        locked.save(update_fields=[
            "latitude", "longitude", "geo_accuracy_m", "geo_source",
            "geo_captured_by", "geo_captured_at", "geo_stale", "geo_place_id",
        ])
        event = AddressGeoEvent.objects.create(
            address=locked, booking=booking,
            action="replace" if had_pin else "set",
            latitude=lat, longitude=lng, accuracy_m=accuracy_m, source=source,
            prev_latitude=prev_lat if had_pin else None,
            prev_longitude=prev_lng if had_pin else None,
            distance_from_prev_m=dist, by=user,
        )
        if booking is not None:
            verb = "replaced" if had_pin else "saved"
            BookingActionTracker.objects.create(
                booking=booking, user=user, action="location_update",
                notes=f"Customer location {verb} ({METHOD_NOTE.get(source, source)}) by {_by_text(user)}",
            )
    return locked, event


def clear_address_geo(address: Address, *, user, booking=None) -> tuple[Address, AddressGeoEvent]:
    """Admin-only removal. The event keeps the removed pin in prev_latitude / prev_longitude."""
    from bookings.models import BookingActionTracker

    with transaction.atomic():
        locked = Address.objects.select_for_update().get(pk=address.pk)
        if not locked.has_geo:
            raise GeoError(404, "geo_missing", "There is no saved location to remove.")
        event = AddressGeoEvent.objects.create(
            address=locked, booking=booking, action="clear",
            source=locked.geo_source or "",
            prev_latitude=locked.latitude, prev_longitude=locked.longitude, by=user,
        )
        locked.latitude = None
        locked.longitude = None
        locked.geo_accuracy_m = None
        locked.geo_source = ""
        locked.geo_captured_by = None
        locked.geo_captured_at = None
        locked.geo_stale = False
        locked.geo_place_id = ""
        locked.save(update_fields=[
            "latitude", "longitude", "geo_accuracy_m", "geo_source",
            "geo_captured_by", "geo_captured_at", "geo_stale", "geo_place_id",
        ])
        if booking is not None:
            BookingActionTracker.objects.create(
                booking=booking, user=user, action="location_update",
                notes=f"Customer location removed by {_by_text(user)}",
            )
    return locked, event


def mark_address_geo_stale(address: Address, *, user=None):
    """Address text / pincode changed after capture: keep the pin, flag it, log it."""
    if not address.has_geo or address.geo_stale:
        return
    Address.objects.filter(pk=address.pk).update(geo_stale=True)
    address.geo_stale = True
    AddressGeoEvent.objects.create(
        address=address, action="stale",
        latitude=address.latitude, longitude=address.longitude,
        accuracy_m=address.geo_accuracy_m, source=address.geo_source or "",
        by=user if (user is not None and getattr(user, "is_authenticated", False)) else None,
    )
