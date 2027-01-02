"""
"Ask geolocation" customer links (PLAN_ask_geolocation.md, Part A; the
"Decisions 2027-01-02" section overrides older text).

The customer gets a no-login link to check one saved address (text, landmark,
pincode and pin). This module owns everything except HTTP:

- create_link()        staff or auto; revokes the previous link for the address
- link_state()         valid / invalid / replaced / expired / locked
- resolve_token()      token -> (link, state)
- submit()             the customer's save (one transaction, link row locked)
- permission checks    A1-10 (booking stack rule; lead / enquiry / customer owners)
- status / updates     read models for the staff endpoints
- deliver()            delivery registry (email only; WhatsApp / SMS = B-5)
- auto_send_for_booking()  A1-9, behind LOCATION_LINK_AUTOSEND

Tokens: derived, never stored. token = HMAC-SHA256(key, link id + a random
per-link nonce); the row keeps the nonce and SHA-256(token) for lookup, so
the staff endpoints can recompute the current link (Q-8). The key is
LOCATION_LINK_KEY, else derived from SECRET_KEY; a new key makes old URLs
unrecoverable for staff (url null) while the customer's link still works. Tokens, coordinates and address text never go to logs,
notifications or booking history.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import re
import secrets
from datetime import timedelta
from typing import Optional

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from users.models import Address, AddressGeoEvent, AddressLinkSubmission, AddressLocationLink, Location
from users.permissions import is_admin_user, is_staff_user
from users.services import geo as geo_service

log = logging.getLogger("users.location_links")

# A1-2(a): the link works while the booking is at one of these (allow-list;
# anything else, or an unknown status, fails closed).
PRE_VISIT_STATUSES = ("open", "verified", "root_manager", "feild_agent_assigned", "phlebo", "rescheduled")
BOOKING_LINK_DAYS = 30
ADDRESS_LINK_DAYS = 7
EMAILS_PER_ADDRESS_PER_DAY = 5
NOTICE_COMBINE_MINUTES = 10
UPDATES_MAX = 20
CONTEXTS = ("booking", "customer", "lead", "enquiry")
PINCODE_RE = re.compile(r"^\d{6}$")
PIN_METHODS = geo_service.METHODS  # device, pin, link, coordinates, search

VALID_TEXT_BOOKING = "Works until the visit (max 30 days)."
VALID_TEXT_ADDRESS = "Works for 7 days."

REASON_NO_ADDRESS = "Add an address first."
REASON_NOT_ALLOWED = "Only the customer's agent, their team lead or manager, or an Admin can send this link."
REASON_BOOKING_INACTIVE = "This booking is deactivated."
REASON_BOOKING_CANCELLED = "This booking is cancelled."
REASON_BOOKING_DONE = "The visit is done, so the customer can't update the address from a link."

# 410 bodies (one shape for every failure, no PII).
GONE = {
    "invalid": "This link isn't valid.",
    "replaced": "This link was replaced by a newer one. Please use the latest link we sent.",
    "expired": "This link has expired.",
    "locked": "Your visit is done, so this link no longer works. Contact us if something is wrong.",
}

PIN_METHOD_NOTE = {
    "device": "Use my location",
    "pin": "picked on map",
    "search": "address search",
    "link": "map link",
    "coordinates": "coordinates",
}


class LinkError(Exception):
    """A refusal on a staff or public route: (http status, code, detail, extra)."""

    def __init__(self, status: int, code: str, detail: str, **extra):
        super().__init__(detail)
        self.status, self.code, self.detail, self.extra = status, code, detail, extra

    def payload(self) -> dict:
        return {"code": self.code, "detail": self.detail, **self.extra}


def gone(code: str) -> LinkError:
    return LinkError(410, code, GONE[code])


# ---------------------------------------------------------------------------
# Token: derived from the key + per-link nonce; SHA-256 hash for lookup
# ---------------------------------------------------------------------------
def token_hash(token: str) -> str:
    return hashlib.sha256(str(token).encode()).hexdigest()


def _master_key() -> bytes:
    key = getattr(settings, "LOCATION_LINK_KEY", "") or ""
    if key:
        return hashlib.sha256(key.encode()).digest()
    return hmac.new(str(settings.SECRET_KEY).encode(), b"location-link-token-v1", hashlib.sha256).digest()


def _subkey(label: bytes) -> bytes:
    return hmac.new(_master_key(), label, hashlib.sha256).digest()


def derive_token(link_id, nonce: str) -> str:
    """The link's token: HMAC-SHA256(key, "loclink:v1:<id>:<nonce>"), urlsafe base64 (43 chars)."""
    digest = hmac.new(_master_key(), f"loclink:v1:{link_id}:{nonce}".encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def link_url(token: str) -> str:
    return f"{settings.PUBLIC_SITE_URL}/location/{token}"


def current_url(link) -> Optional[str]:
    """Recompute the URL; None when the key changed (or no nonce)."""
    if not link.secret_nonce:
        return None
    token = derive_token(link.pk, link.secret_nonce)
    if not hmac.compare_digest(token_hash(token), link.token_hash):
        return None
    return link_url(token)


def hash_ip(ip: str) -> str:
    if not ip:
        return ""
    return hmac.new(_subkey(b"ip"), ip.encode(), hashlib.sha256).hexdigest()[:32]


def mask_email(email: str) -> str:
    email = (email or "").strip()
    if "@" not in email:
        return ""
    local, domain = email.rsplit("@", 1)
    return f"{local[:1]}***@{domain}"


# ---------------------------------------------------------------------------
# Validity
# ---------------------------------------------------------------------------
def booking_is_pre_visit(booking) -> bool:
    return bool(booking is not None and booking.is_active and booking.status in PRE_VISIT_STATUSES)


def booking_lock_reason(booking) -> Optional[str]:
    if booking is None:
        return None
    if not booking.is_active:
        return REASON_BOOKING_INACTIVE
    if booking.status == "cancelled":
        return REASON_BOOKING_CANCELLED
    if booking.status not in PRE_VISIT_STATUSES:
        return REASON_BOOKING_DONE
    return None


def link_state(link, now=None) -> str:
    """valid | replaced | locked | expired (A1-2)."""
    now = now or timezone.now()
    if link.revoked_at is not None:
        return "replaced"
    if link.booking_id is not None or link.context == "booking":
        booking = link.booking if link.booking_id else None
        if not booking_is_pre_visit(booking):
            return "locked"
        if booking.address_id != link.address_id:
            return "replaced"  # staff moved the booking to another address
    if now >= link.expires_at:
        return "expired"
    return "valid"


def display_status(link, now=None) -> str:
    """revoked > locked > expired > submitted > opened > sent (A2)."""
    state = link_state(link, now)
    if state == "replaced":
        return "revoked"
    if state in ("locked", "expired"):
        return state
    if link.submit_count:
        return "submitted"
    if link.open_count:
        return "opened"
    return "sent"


def resolve_token(token, *, lock=False):
    """The valid link for `token`, else raises a 410 LinkError."""
    token = str(token or "").strip()
    if not token or len(token) > 100:
        raise gone("invalid")
    qs = AddressLocationLink.objects.select_related("address__location", "address__user", "booking")
    if lock:
        qs = qs.select_for_update(of=("self",))
    link = qs.filter(token_hash=token_hash(token)).first()
    if link is None:
        raise gone("invalid")
    state = link_state(link)
    if state != "valid":
        raise gone(state)
    return link


# ---------------------------------------------------------------------------
# Permission (A1-10) and targets (A1-1)
# ---------------------------------------------------------------------------
def _in_stack(user, owner_ids, request=None) -> bool:
    ids = {i for i in owner_ids if i}
    return bool(ids & geo_service.stack_ids(user, request))


def _booking_allowed(user, booking, request=None) -> bool:
    if is_admin_user(user):
        return True
    return _in_stack(user, booking.assigned_users.values_list("id", flat=True), request)


def _customer_owner_ids(customer_id) -> set:
    from leads.models import Lead
    from notifications.models import Enquiry
    ids = set(Lead.objects.filter(customer_id=customer_id).values_list("assigned_to_id", flat=True))
    ids |= set(Enquiry.objects.filter(user_id=customer_id).values_list("agent_id", flat=True))
    return ids


class Target:
    """What a context points at: the customer, their addresses and the rule."""

    def __init__(self, context, obj, customer, booking=None):
        self.context, self.obj, self.customer, self.booking = context, obj, customer, booking

    @property
    def context_id(self) -> str:
        return str(self.obj.pk)

    def addresses(self):
        if self.context == "booking":
            return [self.booking.address] if self.booking.address_id else []
        if self.customer is None:
            return []
        return list(Address.objects.filter(user=self.customer).select_related("location")
                    .order_by("-is_default", "id"))


def get_target(context, context_id, user) -> Target:
    """Raises LinkError 400 / 404. Visibility of bookings = the bookings list."""
    from django.core.exceptions import ValidationError

    context = str(context or "").strip().lower()
    raw = str(context_id or "").strip()
    if context not in CONTEXTS or not raw:
        raise LinkError(400, "invalid_context", "context must be booking, customer, lead or enquiry, with context_id.")
    target = None
    try:
        if context == "booking":
            from users.apis.geo import visible_bookings
            booking = visible_bookings(user).select_related("user").filter(pk=raw).first()
            if booking is not None:
                target = Target("booking", booking, booking.user, booking=booking)
        elif context == "customer":
            from users.models import User
            customer = User.objects.filter(pk=int(raw), role__isnull=True).first()
            if customer is not None:
                target = Target("customer", customer, customer)
        elif context == "lead":
            from leads.models import Lead
            lead = Lead.objects.select_related("customer").filter(pk=int(raw)).first()
            if lead is not None:
                target = Target("lead", lead, lead.customer)
        else:
            from notifications.models import Enquiry
            enquiry = Enquiry.objects.select_related("user").filter(pk=int(raw)).first()
            if enquiry is not None:
                target = Target("enquiry", enquiry, enquiry.user)
    except (ValueError, TypeError, ValidationError):
        target = None  # a malformed id reads as not found
    if target is None:
        raise LinkError(404, "not_found", "Not found.")
    return target


def can_manage(user, target: Target, request=None, address=None) -> bool:
    """A1-10: may create / see links for this target (and address)."""
    if not is_staff_user(user):
        return False
    if is_admin_user(user):
        return True
    if target.context == "booking":
        return _booking_allowed(user, target.booking, request)
    if target.context == "lead":
        return _in_stack(user, [target.obj.assigned_to_id], request)
    if target.context == "enquiry":
        return _in_stack(user, [target.obj.agent_id], request)
    # customer: owner of any lead / enquiry for the customer, or the address rule
    if target.customer is not None and _in_stack(user, _customer_owner_ids(target.customer.pk), request):
        return True
    addresses = [address] if address is not None else target.addresses()
    return any(geo_service.address_permission(user, a, request, client_route=False)[0] for a in addresses)


def block_reason(user, target: Target, request=None) -> Optional[str]:
    """None when the button is enabled, else why not."""
    if not can_manage(user, target, request):
        return REASON_NOT_ALLOWED
    if not target.addresses():
        return REASON_NO_ADDRESS
    if target.context == "booking":
        return booking_lock_reason(target.booking)
    return None


def address_label(address) -> str:
    loc = address.location if address.location_id else None
    parts = [address.line1, address.line2]
    if loc is not None:
        parts += [loc.city, loc.pincode]
    return ", ".join(p.strip() for p in parts if p and str(p).strip())


def address_brief(address) -> dict:
    return {"id": address.id, "label": address_label(address), "is_default": bool(address.is_default),
            "has_pin": address.has_geo}


def attached_booking(address):
    """The one open, pre-visit booking on the address (A1-1), else None."""
    from bookings.models import Booking
    rows = list(Booking.objects.filter(address=address, is_active=True, status__in=PRE_VISIT_STATUSES)[:2])
    return rows[0] if len(rows) == 1 else None


def pick_address(target: Target, address_id=None):
    addresses = target.addresses()
    if not addresses:
        raise LinkError(400, "no_address", REASON_NO_ADDRESS)
    if target.context == "booking":
        return addresses[0]
    if address_id not in (None, ""):
        try:
            pk = int(str(address_id).strip())
        except (TypeError, ValueError):
            pk = None
        found = next((a for a in addresses if a.id == pk), None)
        if found is None:
            raise LinkError(400, "address_not_customer", "This address doesn't belong to the customer.",
                            addresses=[address_brief(a) for a in addresses])
        return found
    if len(addresses) == 1:
        return addresses[0]
    raise LinkError(400, "address_required", "Choose the address to send.",
                    addresses=[address_brief(a) for a in addresses])


# ---------------------------------------------------------------------------
# Create + delivery
# ---------------------------------------------------------------------------
def _ist_day_start(now):
    from bookings.utils.dates import IST
    local = now.astimezone(IST)
    return local.replace(hour=0, minute=0, second=0, microsecond=0)


def emails_today(address, now=None) -> int:
    now = now or timezone.now()
    return AddressLocationLink.objects.filter(
        address=address, email_sent_at__gte=_ist_day_start(now), email_status__in=("sent", "failed"),
    ).count()


def visit_info(booking) -> Optional[dict]:
    if booking is None or booking.scheduled_date is None:
        return None
    d = booking.scheduled_date
    return {
        "date": d.isoformat(),
        "date_label": f"{d.strftime('%a')} {d.day} {d.strftime('%b')}",
        "slot": booking.scheduled_time_slot or "",
    }


def _send_email(link, url) -> str:
    from notifications.utils.email_utils import send_templated_email
    customer = link.address.user
    email = (getattr(customer, "email", "") or "").strip()
    if not email:
        return "no_email"
    if emails_today(link.address) >= EMAILS_PER_ADDRESS_PER_DAY:
        return "limit"
    link.email_to_masked = mask_email(email)
    try:
        note = send_templated_email(
            recipient=customer,
            subject="DrPathCare: please confirm your address and location",
            template_name="emails/location_link.html",
            context={
                "subject": "Please confirm your address and location",
                "first_name": (customer.first_name or "").strip() or "there",
                "visit": visit_info(link.booking),
                "url": url,
                "year": timezone.now().year,
            },
            related_object=link.booking,
            log_message=f"Location link sent (link #{link.pk})",
        )
        return "sent" if getattr(note, "status", "") == "sent" else "failed"
    except Exception:
        log.exception("location link email failed link=%s", link.pk)
        return "failed"


# Delivery hook (A4): channel -> sender(link, url) -> status. WhatsApp / SMS
# stay unregistered until their templates are approved (B-5).
DELIVERY = {"email": _send_email}


def deliver(link, url, channels=("email",)) -> dict:
    out = {}
    for channel in channels:
        sender = DELIVERY.get(channel)
        if sender is None:
            continue
        out[channel] = sender(link, url)
    if "email" in out:
        link.email_status = out["email"]
        link.email_sent_at = timezone.now() if out["email"] in ("sent", "failed") else None
        link.save(update_fields=["email_status", "email_sent_at", "email_to_masked"])
    return out


def create_link(*, address, context, context_id, booking=None, user=None, origin="manual",
                channels=("email",)):
    """
    New link for `address` (the previous one stops working). Returns
    (link, url). The email goes out after the row is saved.
    """
    now = timezone.now()
    if booking is None and context != "booking":
        booking = attached_booking(address)
    days = BOOKING_LINK_DAYS if booking is not None else ADDRESS_LINK_DAYS
    nonce = secrets.token_urlsafe(32)
    with transaction.atomic():
        # Serialize creates per address (one live link at a time).
        Address.objects.select_for_update().filter(pk=address.pk).first()
        AddressLocationLink.objects.filter(address=address, revoked_at__isnull=True).update(revoked_at=now)
        # The token needs the row id: insert with a random placeholder hash,
        # then store the real one (same transaction).
        link = AddressLocationLink.objects.create(
            token_hash=f"pending-{secrets.token_hex(24)}", secret_nonce=nonce,
            address=address, booking=booking, context=context, context_id=str(context_id),
            origin=origin, created_by=user if origin == "manual" else None,
            expires_at=now + timedelta(days=days),
        )
        token = derive_token(link.pk, nonce)
        link.token_hash = token_hash(token)
        link.save(update_fields=["token_hash"])
    link.address = address
    url = link_url(token)
    deliver(link, url, channels)
    log.info("location link created link=%s address=%s booking=%s origin=%s email=%s",
             link.pk, address.pk, booking.pk if booking else None, origin, link.email_status or "-")
    return link, url


def valid_text(link) -> str:
    return VALID_TEXT_BOOKING if link.booking_id else VALID_TEXT_ADDRESS


def link_status(link, *, include_url=False) -> dict:
    status = display_status(link)
    by = link.created_by if link.created_by_id else None
    out = {
        "link_id": link.pk,
        "address_id": link.address_id,
        "booking_id": str(link.booking_id) if link.booking_id else None,
        "context": link.context,
        "context_id": link.context_id,
        "origin": link.origin,
        "status": status,
        "valid_text": valid_text(link),
        "created_at": _iso(link.created_at),
        "expires_at": _iso(link.expires_at),
        "created_by_name": geo_service.person_name(by) if by is not None else None,
        "email": {
            "status": link.email_status or None,
            "sent_at": _iso(link.email_sent_at),
            "to_masked": link.email_to_masked or None,
        },
        "first_opened_at": _iso(link.first_opened_at),
        "last_opened_at": _iso(link.last_opened_at),
        "open_count": link.open_count,
        "last_submitted_at": _iso(link.last_submitted_at),
        "submit_count": link.submit_count,
    }
    if include_url:
        out["url"] = current_url(link) if status in ("sent", "opened", "submitted") else None
    return out


def _iso(dt):
    if dt is None:
        return None
    from bookings.utils.dates import IST
    return dt.astimezone(IST).isoformat()


def status_for(user, target: Target, request=None) -> dict:
    """GET status/: the button state + the latest link per target address."""
    reason = block_reason(user, target, request)
    allowed = reason != REASON_NOT_ALLOWED
    addresses = target.addresses() if allowed else []
    links = []
    if allowed and addresses:
        latest = {}
        for link in (AddressLocationLink.objects.filter(address__in=addresses)
                     .select_related("booking", "created_by").order_by("address_id", "-created_at", "-id")):
            latest.setdefault(link.address_id, link)
        links = [link_status(latest[a.id], include_url=True) for a in addresses if a.id in latest]
    return {
        "can_create": reason is None,
        "reason": reason,
        "addresses": [address_brief(a) for a in addresses],
        "links": links,
    }


# ---------------------------------------------------------------------------
# Public read model (A3: minimum PII)
# ---------------------------------------------------------------------------
def public_view(link) -> dict:
    address = link.address
    loc = address.location if address.location_id else None
    return {
        "first_name": (address.user.first_name or "").strip(),
        "visit": visit_info(link.booking),
        "address": {
            "flat_building": address.line1 or "",
            "area": address.line2 or "",
            "landmark": address.landmark or "",
            "pincode": loc.pincode if loc else "",
            "city": loc.city if loc else "",
            "state": loc.state if loc else "",
        },
        "pin": {"lat": float(address.latitude), "lng": float(address.longitude)} if address.has_geo else None,
        "browser_key": getattr(settings, "GOOGLE_MAPS_BROWSER_KEY", None) or None,
        "map_id": getattr(settings, "GOOGLE_MAPS_MAP_ID", None) or None,
    }


def record_open(link):
    now = timezone.now()
    first = link.first_opened_at is None
    AddressLocationLink.objects.filter(pk=link.pk, first_opened_at__isnull=True).update(first_opened_at=now)
    from django.db.models import F
    AddressLocationLink.objects.filter(pk=link.pk).update(last_opened_at=now, open_count=F("open_count") + 1)
    if first:
        log.info("location link first open link=%s address=%s", link.pk, link.address_id)


# ---------------------------------------------------------------------------
# Submit (A1-3 .. A1-8)
# ---------------------------------------------------------------------------
def _text(data, name, max_len, fields, required=False):
    value = data.get(name)
    if value is None:
        value = ""
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        fields[name] = "Enter text."
        return ""
    value = " ".join(str(value).split())
    if required and not value:
        fields[name] = "This field is required."
    elif len(value) > max_len:
        fields[name] = f"Use at most {max_len} characters."
    return value


def validate_fields(data) -> dict:
    fields = {}
    line1 = _text(data, "line1", 255, fields, required=True)
    line2 = _text(data, "line2", 255, fields)
    landmark = _text(data, "landmark", 150, fields)
    pincode = _text(data, "pincode", 10, fields, required=True)
    location = None
    if "pincode" not in fields:
        if not PINCODE_RE.match(pincode):
            fields["pincode"] = "Enter a 6-digit pincode."
        else:
            location = Location.objects.filter(pincode=pincode).first()
            if location is None:
                fields["pincode"] = "We don't recognise this pincode."
    if fields:
        raise LinkError(400, "invalid", "Check the highlighted fields.", fields=fields)
    return {"line1": line1, "line2": line2, "landmark": landmark, "location": location}


def _snapshot(address) -> dict:
    loc = address.location if address.location_id else None
    return {
        "line1": address.line1 or "",
        "line2": address.line2 or "",
        "landmark": address.landmark or "",
        "location_id": address.location_id,
        "pincode": loc.pincode if loc else None,
        "lat": str(address.latitude) if address.latitude is not None else None,
        "lng": str(address.longitude) if address.longitude is not None else None,
        "geo_source": address.geo_source or "",
    }


def lookup_pincode(pincode) -> dict:
    pincode = str(pincode or "").strip()
    if not PINCODE_RE.match(pincode):
        raise LinkError(400, "invalid", "Enter a 6-digit pincode.", fields={"pincode": "Enter a 6-digit pincode."})
    loc = Location.objects.filter(pincode=pincode).first()
    if loc is None:
        raise LinkError(404, "unknown_pincode", "We don't recognise this pincode.")
    return {"id": loc.id, "pincode": loc.pincode, "city": loc.city, "state": loc.state}


def submit(token, data, *, request=None, ip="") -> dict:
    """
    The customer's save. One transaction; the link row is locked, so two
    taps are applied one after the other. Returns {ok, changed}.
    """
    from bookings.models import Booking, BookingActionTracker
    from bookings.services.booking_address import notify_phlebo_address_changed

    data = data if hasattr(data, "get") else {}
    pin = data.get("pin") if isinstance(data.get("pin"), dict) else {}
    choice = str(pin.get("choice") or "keep").strip().lower()
    if choice not in ("keep", "new"):
        raise LinkError(400, "invalid", "Choose keep or new for the location.", fields={"pin": "Choose keep or new."})

    with transaction.atomic():
        link = resolve_token(token, lock=True)
        clean = validate_fields(data)
        address = Address.objects.select_for_update(of=("self",)).select_related("location", "user").get(
            pk=link.address_id)
        customer = address.user
        old = _snapshot(address)
        now = timezone.now()

        point = None
        method = ""
        if choice == "new":
            method = str(pin.get("method") or "").strip().lower()
            if method not in PIN_METHODS:
                raise LinkError(400, "invalid_method",
                                "method must be one of: device, pin, link, coordinates, search.")
            from users.apis.geo import _resolve_point
            shim = _CustomerShim(customer, request)
            try:
                point = _resolve_point(shim, method, pin, True)
            except geo_service.GeoError as exc:
                raise LinkError(exc.status, exc.code, exc.message, **exc.extra)

        changed = []
        if clean["line1"] != (address.line1 or ""):
            changed.append("line1")
        if clean["line2"] != (address.line2 or ""):
            changed.append("line2")
        if clean["landmark"] != (address.landmark or ""):
            changed.append("landmark")
        if clean["location"].id != address.location_id:
            changed.append("pincode")
        address.line1 = clean["line1"]
        address.line2 = clean["line2"]
        address.landmark = clean["landmark"]
        address.location = clean["location"]
        address.customer_link_updated_at = now
        update = ["line1", "line2", "landmark", "location", "customer_link_updated_at"]
        if choice == "keep" and address.has_geo:
            # The customer has just confirmed the text and the pin together (A1-5).
            address.geo_stale = False
            update.append("geo_stale")
        address.save(update_fields=update)

        if choice == "keep" and address.has_geo:
            AddressGeoEvent.objects.create(
                address=address, booking=link.booking, action="confirm",
                latitude=address.latitude, longitude=address.longitude,
                accuracy_m=address.geo_accuracy_m, source=address.geo_source or "", by=customer,
            )
        if point is not None:
            lat, lng, source, accuracy, _warnings, place_id = point
            moved = not address.has_geo or geo_service.distance_m(
                address.latitude, address.longitude, lat, lng) > 0
            saved, event = geo_service.save_address_geo(
                address, user=customer, lat=lat, lng=lng, source=source, accuracy_m=accuracy,
                booking=None, replace=True, place_id=place_id,
            )
            if link.booking_id:
                AddressGeoEvent.objects.filter(pk=event.pk).update(booking=link.booking)
            address = saved
            if moved:
                changed.append("pin")

        new = _snapshot(address)
        submission = AddressLinkSubmission.objects.create(
            link=link, submitted_at=now, old=old, new=new, pin_choice=choice,
            pin_method=method, changed=changed, ip_hash=hash_ip(ip),
        )
        link.last_submitted_at = now
        link.submit_count += 1
        link.save(update_fields=["last_submitted_at", "submit_count"])

        # Booking history (A1-6): no street text, no coordinates.
        if link.booking_id:
            BookingActionTracker.objects.create(
                booking=link.booking, user=customer, action="address_change",
                notes=history_note(changed, old, new, method),
            )

        # Phlebo "Address updated" (A1-7): every active pre-visit booking on the address.
        if changed:
            for booking in Booking.objects.filter(address=address, is_active=True, status__in=PRE_VISIT_STATUSES):
                notify_phlebo_address_changed(booking, reset_visit="pin" in changed)

        notice = _agent_notice(link, submission, customer, now)

    log.info("location link submit link=%s address=%s booking=%s changed=%s pin=%s ip=%s notice=%s",
             link.pk, address.pk, link.booking_id, ",".join(changed) or "-", choice,
             submission.ip_hash[:12] or "-", "yes" if notice else "combined")
    return {"ok": True, "changed": changed}


class _CustomerShim:
    """What users.apis.geo._resolve_point reads from a request: the user (the customer)."""

    def __init__(self, customer, request):
        self.user = customer
        self.path = "/api/client/"


def history_note(changed, old, new, method) -> str:
    if not changed:
        return "Confirmed by customer via link (no changes)"
    parts = []
    if any(f in changed for f in ("line1", "line2")):
        parts.append("address text")
    if "landmark" in changed:
        parts.append("landmark")
    if "pincode" in changed:
        parts.append(f"pincode {old.get('pincode') or '-'} → {new.get('pincode') or '-'}")
    if "pin" in changed:
        parts.append(f"pin ({PIN_METHOD_NOTE.get(method, method)})")
    return "Updated by customer via link: " + ", ".join(parts)


# ---------------------------------------------------------------------------
# Agent notice (A1-8)
# ---------------------------------------------------------------------------
def recipient_ids(link) -> list:
    ids = []
    if link.created_by_id:
        ids.append(link.created_by_id)
    if link.booking_id:
        for uid in link.booking.assigned_users.filter(role__name="Agent").values_list("id", flat=True):
            if uid not in ids:
                ids.append(uid)
    return ids


def _notice_text(first_name, ref) -> str:
    who = first_name or "The customer"
    return f"{who} updated the address for {ref}." if ref else f"{who} updated the address."


def _agent_notice(link, submission, customer, now) -> bool:
    """One notice per submit; repeats within 10 minutes are combined (no new notice)."""
    recent = AddressLinkSubmission.objects.filter(
        link=link, notified_at__gte=now - timedelta(minutes=NOTICE_COMBINE_MINUTES),
    ).exclude(pk=submission.pk).exists()
    if recent:
        return False
    AddressLinkSubmission.objects.filter(pk=submission.pk).update(notified_at=now)
    ids = recipient_ids(link)
    if not ids:
        return True
    ref = link.booking.ref_id if link.booking_id else None
    body = _notice_text((customer.first_name or "").strip(), ref)
    extra = {
        "kind": "location_link_update",
        "booking_id": str(link.booking_id) if link.booking_id else None,
        "link_id": link.pk,
        "context": link.context,
        "context_id": link.context_id,
    }

    def push():
        try:
            from notifications.utils.push_service import send_expo_push_notification
            send_expo_push_notification(user_ids=ids, title="Customer updated address", body=body, extra_data=extra)
        except Exception:
            log.exception("location link notice push failed link=%s", link.pk)

    transaction.on_commit(push)
    return True


def updates_for(user, since=None) -> list:
    """GET updates/: notices for `user` as a recipient, newest first (max 20)."""
    qs = AddressLinkSubmission.objects.filter(notified_at__isnull=False).select_related(
        "link__booking", "link__address__user")
    cond = Q(link__created_by=user)
    if geo_service.role_name(user) == "Agent":
        cond |= Q(link__booking__assigned_users=user)
    qs = qs.filter(cond).distinct()
    if since is not None:
        qs = qs.filter(notified_at__gt=since)
    out, seen = [], set()
    for s in qs.order_by("-notified_at", "-id")[: UPDATES_MAX * 2]:
        if s.pk in seen:
            continue
        seen.add(s.pk)
        link = s.link
        out.append({
            "submission_id": s.pk,
            "link_id": link.pk,
            "booking_id": str(link.booking_id) if link.booking_id else None,
            "ref": link.booking.ref_id if link.booking_id else None,
            "context": link.context,
            "context_id": link.context_id,
            "address_id": link.address_id,
            "first_name": (link.address.user.first_name or "").strip(),
            "submitted_at": _iso(s.submitted_at),
            "notified_at": _iso(s.notified_at),
            "changed": list(s.changed or []),
        })
        if len(out) >= UPDATES_MAX:
            break
    return out


# ---------------------------------------------------------------------------
# Auto-send on booking create (A1-9)
# ---------------------------------------------------------------------------
def is_test_customer(user) -> bool:
    """Q-6 default: a customer named "test" (any word of the name)."""
    words = f"{user.first_name or ''} {user.last_name or ''}".lower().split()
    return "test" in words


def auto_send_for_booking(booking_id) -> Optional[AddressLocationLink]:
    """Email a link once per booking when its address has no pin. Never raises."""
    if not getattr(settings, "LOCATION_LINK_AUTOSEND", False):
        return None
    try:
        from bookings.models import Booking
        booking = Booking.objects.select_related("address__user", "user").filter(pk=booking_id).first()
        if booking is None or not booking_is_pre_visit(booking) or booking.address_id is None:
            return None
        address = booking.address
        customer = booking.user
        if address.has_geo or not (customer.email or "").strip() or is_test_customer(customer):
            return None
        if address.user_id != customer.pk:
            return None
        if AddressLocationLink.objects.filter(booking=booking, origin="auto").exists():
            return None
        if emails_today(address) >= EMAILS_PER_ADDRESS_PER_DAY:
            return None
        link, _url = create_link(address=address, context="booking", context_id=booking.pk,
                                 booking=booking, origin="auto")
        return link
    except Exception:
        log.exception("location link auto-send failed booking=%s", booking_id)
        return None
