"""
Phlebo live tracker APIs (PLAN_geo_phase2_phlebo_tracker.md sections 5, 6, 8).

App (role Phlebo only, JWT):
  GET  /api/crm/phlebo/tracking-status/
  POST /api/crm/phlebo/tracking-state/
  POST /api/crm/phlebo/consent/
  POST /api/crm/phlebo/locations/

CRM (staff):
  GET  /api/crm/phlebo-tracker/access/
  GET  /api/crm/phlebo-tracker/[?phlebo=<id>]
  GET  /api/crm/bookings/<uuid>/map/
  GET  /api/crm/phlebo/<id>/trail/?date=YYYY-MM-DD | ?booking=<uuid> (Admin)
  POST / DELETE /api/crm/phlebo/<id>/stop-today/  (Admin)

Coordinates travel only in JSON bodies / responses, never in URLs or logs.
"""
import hashlib
import json
from datetime import time, timedelta

from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status as http
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle
from rest_framework.views import APIView

from bookings.services import phlebo_tracking as pt
from bookings.utils.dates import IST, parse_request_date, today_ist
from users.permissions import IsAdminRole, IsStaffUser, is_admin_user
from users.utils import mask_mobile, should_mask_mobile_for

TRACKER_POLL_S = 10
MAP_POLL_S = 15


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def err(status_code, code, detail, **extra):
    return Response({"code": code, "detail": detail, **extra}, status=status_code)


class IsPhlebo(IsStaffUser):
    message = "Only phlebos can use this endpoint."

    def has_permission(self, request, view):
        return super().has_permission(request, view) and pt.is_phlebo(request.user)


class _SecondsRateThrottle(UserRateThrottle):
    """UserRateThrottle that also reads "3/10s" style rates."""

    def parse_rate(self, rate):
        if rate is None:
            return None, None
        num, period = rate.split("/")
        units = {"s": 1, "m": 60, "h": 3600, "d": 86400}
        digits = "".join(ch for ch in period if ch.isdigit())
        unit = (period.lstrip("0123456789") or "s")[0]
        return int(num), int(digits or 1) * units.get(unit, 1)


class UploadBurstThrottle(_SecondsRateThrottle):
    scope = "phlebo_upload_burst"


class UploadThrottle(_SecondsRateThrottle):
    scope = "phlebo_upload"


def _int(value):
    try:
        return int(value) if value is not None and str(value).strip() != "" else None
    except (TypeError, ValueError):
        return None


def _device(data):
    dev = data.get("device") if hasattr(data, "get") else None
    if not isinstance(dev, dict):
        return None
    # battery / charging / power_saver are no longer kept (user decision: no
    # battery data); an old app may still send them and they're ignored.
    keep = ("gps", "permission", "notifications", "app_version", "model")
    out = {}
    for k in keep:
        v = dev.get(k)
        if isinstance(v, (bool, int, float)) or v is None:
            out[k] = v
        elif isinstance(v, str):
            out[k] = v[:40]
    return out


def etag_response(request, payload):
    body = json.dumps(payload, sort_keys=True, default=str).encode()
    tag = '"' + hashlib.sha1(body).hexdigest()[:20] + '"'
    if request.headers.get("If-None-Match") == tag:
        resp = Response(status=http.HTTP_304_NOT_MODIFIED)
    else:
        resp = Response(payload)
    resp["ETag"] = tag
    resp["Cache-Control"] = "private, no-cache"
    return resp


def phlebo_brief(request, user):
    if user is None:
        return None
    mobile = user.mobile
    if should_mask_mobile_for(request, user):
        mobile = mask_mobile(mobile)
    return {"id": user.id, "name": _name(user), "mobile": mobile}


def _name(user):
    from bookings.utils.staff_scope import display_name
    return display_name(user)


def _position(lt):
    if lt is None or lt.latitude is None:
        return {"lat": None, "lng": None, "accuracy": None, "heading": None}
    return {
        "lat": float(lt.latitude),
        "lng": float(lt.longitude),
        "accuracy": lt.accuracy_m,
        "heading": lt.heading,
    }


# ---------------------------------------------------------------------------
# App endpoints
# ---------------------------------------------------------------------------
class _AppView(APIView):
    permission_classes = [IsPhlebo]

    def ctx(self, request):
        ctx = pt.context_for(request.user)
        pt.sync_sessions(ctx)
        return ctx


class TrackingStatusView(_AppView):
    def get(self, request):
        return Response(pt.status_payload(self.ctx(request)))


class TrackingStateView(_AppView):
    def post(self, request):
        data = request.data if hasattr(request.data, "get") else {}
        state = (data.get("state") or "").strip()
        if state not in pt.APP_STATES:
            return err(400, "invalid_state", "Unknown state.", allowed=list(pt.APP_STATES))
        trigger = (data.get("trigger") or "").strip()
        if trigger and trigger not in pt.TRIGGERS:
            return err(400, "invalid_trigger", "Unknown trigger.", allowed=list(pt.TRIGGERS))
        ctx = pt.context_for(request.user)
        device = _device(data)
        app_version = _int(data.get("app_version"))
        if app_version is None and device:
            app_version = _int(device.get("app_version"))
        pt.record_state(ctx, {
            "state": state,
            "error_code": str(data.get("error_code") or ""),
            "trigger": trigger,
            "app_version": app_version,
            "device": device,
            "device_model": (device or {}).get("model") or str(data.get("device_model") or ""),
        })
        return Response(pt.status_payload(ctx))


class ConsentView(_AppView):
    def post(self, request):
        from bookings.models import PhleboConsent
        version = str((request.data.get("text_version") if hasattr(request.data, "get") else "") or "").strip()
        if version != pt.consent_version():
            return err(400, "consent_version_mismatch", "The notice has changed. Please read it again.",
                       consent_version_required=pt.consent_version())
        PhleboConsent.objects.get_or_create(phlebo=request.user, text_version=version)
        return Response(pt.status_payload(self.ctx(request)))


class LocationUploadView(_AppView):
    throttle_classes = [UploadBurstThrottle, UploadThrottle]

    def post(self, request):
        data = request.data if hasattr(request.data, "get") else {}
        device = _device(data)
        app_version = _int((device or {}).get("app_version")) or _int(data.get("app_version"))
        if not pt.has_consent(request.user):
            return err(403, "consent_required", "Accept the location notice before sharing.",
                       consent_version_required=pt.consent_version(), stop=True)
        ctx = pt.context_for(request.user)
        try:
            out = pt.ingest_points(ctx, data.get("points"), device=device, app_version=app_version)
        except pt.UploadError as e:
            return err(400, e.code, e.message)
        should_before = out.pop("_should_before")
        return Response(out, status=http.HTTP_200_OK if should_before else http.HTTP_409_CONFLICT)


# ---------------------------------------------------------------------------
# CRM: tracker page
# ---------------------------------------------------------------------------
def access_payload(user):
    enabled = pt.tracking_globally_enabled()
    can_view = enabled and pt.visible_phlebos(user).exists()
    return {
        "tracking_enabled": enabled,
        "can_view": can_view,
        "can_stop": bool(can_view and is_admin_user(user)),
        "can_view_visit_trail": bool(can_view and is_admin_user(user)),
        "poll_seconds": TRACKER_POLL_S,
        "map_poll_seconds": MAP_POLL_S,
    }


class TrackerAccessView(APIView):
    permission_classes = [IsStaffUser]

    def get(self, request):
        return Response(access_payload(request.user))


def stop_closed(s) -> bool:
    """Closed by status: past the phlebo stage (sample_collected or later)."""
    return s.status not in pt.PRE_PHLEBO_STATUSES and s.status != "phlebo"


def stop_pin(s):
    addr = s.booking.address
    has = addr is not None and addr.latitude is not None
    return {
        "booking_id": str(s.booking.id),
        "ref": s.booking.ref_id,
        "slot": s.booking.scheduled_time_slot or "",
        "status": s.status,
        "lat": float(addr.latitude) if has else None,
        "lng": float(addr.longitude) if has else None,
        "closed": stop_closed(s),
    }


def tracker_row(request, ctx, last_nudges, focus=False, devices=frozenset()):
    st = pt.phlebo_state(ctx)
    lt = ctx.latest
    state = st["state"]
    show_pos = state in ("live", "stale") or (state == "not_sharing" and st["has_point_today"])
    pos = _position(lt) if show_pos else _position(None)
    # Free-flow counter (user decision): today's bookings at or past the phlebo
    # stage; closed = past it by status. No order, no visit/arrival logic.
    counted = [s for s in ctx.stops if s.status not in pt.PRE_PHLEBO_STATUSES]
    row = {
        "id": ctx.phlebo.id,
        "name": _name(ctx.phlebo),
        "state": state,
        "last_seen": st["last_seen"] if show_pos else None,
        "reason": st["reason"],
        "reason_text": st["reason_text"],
        **pos,
        "warnings": pt.warnings_for(ctx) if state != "no_visits" else [],
        "stops_done": sum(1 for s in counted if stop_closed(s)),
        "stops_total": len(counted),
        "last_nudge_at": pt.iso(last_nudges.get(ctx.phlebo.id)),
        "has_push_device": ctx.phlebo.id in devices,
        "mobile": phlebo_brief(request, ctx.phlebo)["mobile"],
        "admin_stopped": ctx.override is not None,
    }
    if focus:
        row["stops"] = [stop_pin(s) for s in counted]
    return row


class TrackerView(APIView):
    """GET /api/crm/phlebo-tracker/[?phlebo=<id>] (ETag / 304)."""

    permission_classes = [IsStaffUser]

    def get(self, request):
        from bookings.models import PhleboNudge

        access = access_payload(request.user)
        base = {**access, "server_time": pt.iso(timezone.now()), "phlebos": []}
        if not access["can_view"]:
            return Response(base)
        qs = pt.visible_phlebos(request.user)
        focus_id = request.query_params.get("phlebo")
        if focus_id:
            if not str(focus_id).isdigit():
                return err(400, "invalid_phlebo", "Invalid phlebo.")
            qs = qs.filter(id=int(focus_id))
            if not qs.exists():
                return err(404, "not_found", "Phlebo not found.")
        phlebos = list(qs.order_by("first_name", "id"))
        ctxs = pt.build_contexts(phlebos, globally=True)
        day = today_ist()
        last_nudges = {}
        for n in PhleboNudge.objects.filter(phlebo_id__in=[p.id for p in phlebos], date=day).order_by("sent_at"):
            last_nudges[n.phlebo_id] = n.sent_at
        devices = pt.push_device_ids([p.id for p in phlebos])
        rows = [tracker_row(request, ctxs[p.id], last_nudges, focus=bool(focus_id), devices=devices)
                for p in phlebos]
        order = {"not_sharing": 0, "stale": 1, "live": 2, "no_visits": 3}
        rows.sort(key=lambda r: (order.get(r["state"], 9), r["name"].lower()))
        base["phlebos"] = rows
        base.pop("server_time")  # keep the ETag stable between polls
        pt.log_view(request.user, "tracker", phlebo_id=int(focus_id) if focus_id else None)
        return etag_response(request, base)


# ---------------------------------------------------------------------------
# CRM: booking Map drawer
# ---------------------------------------------------------------------------
def _short_day(d):
    return f"{d.day} {d.strftime('%b')}"


class BookingMapView(APIView):
    """GET /api/crm/bookings/<uuid>/map/"""

    permission_classes = [IsStaffUser]

    def get(self, request, pk):
        from users.apis.geo import visible_bookings

        booking = visible_bookings(request.user).filter(pk=pk).first()
        if booking is None:
            return err(404, "not_found", "Booking not found.")
        return etag_response(request, self.build(request, booking))

    @staticmethod
    def address_block(request, booking):
        from users.services.geo import booking_geo_locked, booking_permission, can_clear_geo
        addr = booking.address if booking.address_id else None
        if addr is None:
            return None
        loc = addr.location if addr.location_id else None
        allowed, reason = booking_permission(request.user, booking, request)
        return {
            "id": addr.id,
            "line1": addr.line1 or "",
            "line2": addr.line2 or "",
            "landmark": addr.landmark or "",
            "customer_link_updated_at": (
                addr.customer_link_updated_at.astimezone(IST).isoformat()
                if addr.customer_link_updated_at else None
            ),
            "pincode": loc.pincode if loc else None,
            "city": loc.city if loc else None,
            "state": loc.state if loc else None,
            "geo_can_edit": allowed,
            "geo_edit_reason": None if allowed else reason,
            "geo_can_clear": can_clear_geo(request) and not booking_geo_locked(booking),
        }

    def build(self, request, booking):
        """The drawer body (also returned by POST crm/bookings/<id>/address/)."""
        from bookings.services.booking_address import change_block_reason
        from users.services.geo import directions, geo_payload

        addr = booking.address
        url, kind = directions(addr)
        loc = addr.location if addr is not None and addr.location_id else None
        payload = {
            "booking_id": str(booking.id),
            "ref": booking.ref_id,
            "status": booking.status,
            "customer_id": booking.user_id,
            "address": self.address_block(request, booking),
            "can_change_address": change_block_reason(booking, request.user) is None,
            "change_address_reason": change_block_reason(booking, request.user),
            "scheduled_date": booking.scheduled_date.isoformat() if booking.scheduled_date else None,
            "slot": booking.scheduled_time_slot or "",
            "address_id": addr.id if addr is not None else None,
            "pin": geo_payload(addr, request),
            "area_text": (", ".join(p for p in [loc.pincode, loc.city, loc.state, "India"] if p) if loc else None),
            "directions_url": url,
            "directions_kind": kind,
            "tracking_enabled": pt.tracking_globally_enabled(),
            "phlebo": None,
            "live": None,
            "reason": None,
            "reason_text": None,
            "status_line": None,
            "poll_seconds": MAP_POLL_S,
        }
        phlebo = booking.assigned_users.filter(role__name=pt.PHLEBO_ROLE).select_related("role").first()
        if phlebo is not None:
            payload["phlebo"] = phlebo_brief(request, phlebo)
        self.fill_live(request, booking, phlebo, payload)
        payload["poll"] = self.keep_polling(booking, payload)
        return payload

    @staticmethod
    def keep_polling(booking, p) -> bool:
        """False when nothing on the drawer can change any more (FE stops polling)."""
        if p["live"] is not None:
            return True
        if not p["tracking_enabled"]:
            return False
        if booking.status == "cancelled" or not booking.is_active:
            return False
        if booking.scheduled_date is None or booking.scheduled_date < today_ist():
            return False
        if p["reason"] == "visit_done":
            return False
        return booking.scheduled_date == today_ist()

    def fill_live(self, request, booking, phlebo, p):
        from bookings.models import BookingActionTracker

        def journal_time(to_status):
            row = (BookingActionTracker.objects.filter(booking=booking, to_status=to_status)
                   .order_by("-created_at").values_list("created_at", flat=True).first())
            return row

        from bookings.models import PhleboVisit

        visit = None
        if phlebo is not None and booking.scheduled_date:
            visit = PhleboVisit.objects.filter(booking=booking, phlebo=phlebo, date=booking.scheduled_date).first()
        arrived = visit.arrived_at if visit else None
        left = (visit.left_at or visit.done_at) if visit else None

        def line(*parts):
            parts = [x for x in parts if x]
            text = " · ".join(parts)
            return text[:1].upper() + text[1:] if text else None

        status = booking.status
        today = today_ist()
        if status == "cancelled":
            p["reason"], p["reason_text"] = "cancelled", "Booking cancelled"
            return
        if status == "rescheduled":
            p["reason"], p["reason_text"] = "rescheduled", "Booking rescheduled"
            return
        if status in pt.DONE_STATUSES:
            sample, payment = journal_time("sample_collected"), journal_time("payment_collected")
            p["status_line"] = line(
                f"arrived {pt.hm(arrived)}" if arrived else None,
                f"sample {pt.hm(sample)}" if sample else None,
                f"payment {pt.hm(payment)}" if payment else None,
                f"left {pt.hm(left)}" if left else None,
            ) or "Visit complete"
            p["reason"] = "visit_done"
            p["reason_text"] = p["status_line"]
            # Prepaid visit still in progress today: fall through to live.
            if not (status == "payment_collected" and sample is None and phlebo is not None and booking.scheduled_date == today):
                return
        if phlebo is None:
            p["reason"], p["reason_text"] = "no_phlebo", "Phlebo not assigned yet"
            return
        if booking.scheduled_date != today or not booking.is_active:
            p["reason"] = "not_today"
            p["reason_text"] = (f"Phlebo assigned, visit on {_short_day(booking.scheduled_date)}"
                                if booking.scheduled_date else "Phlebo assigned, no visit date")
            return
        if status in pt.PRE_PHLEBO_STATUSES:
            p["reason"], p["reason_text"] = "no_phlebo", "Phlebo not assigned yet"
            return
        if not p["tracking_enabled"]:
            p["reason"] = "disabled"
            return

        ctx = pt.context_for(phlebo)
        stop = next((s for s in ctx.stops if s.booking.id == booking.id), None)
        name = _name(phlebo)
        if stop is not None and stop.kind == "sample_collected":
            if stop.live:
                p["status_line"] = f"Sample collected {pt.hm(stop.sample_at)} · collecting payment"
            else:
                p["status_line"] = f"Sample collected {pt.hm(stop.sample_at)} · payment pending · phlebo has left"
                p["reason"], p["reason_text"] = "left", p["status_line"]
                return
        if stop is not None and stop.kind == "prepaid" and not stop.live:
            p["reason"] = "visit_done"
            p["status_line"] = p["reason_text"] = line(
                "paid", f"arrived {pt.hm(arrived)}" if arrived else None, f"left {pt.hm(left)}" if left else None,
            ) if arrived or left else "Paid · visit over"
            return
        if stop is not None and stop.live and stop.ended:
            # Still `phlebo` (sample not marked) but the phlebo arrived and left.
            p["status_line"] = line(f"arrived {pt.hm(arrived)}" if arrived else None,
                                    f"left {pt.hm(left)}" if left else None)
            p["reason"], p["reason_text"] = "left", p["status_line"]
            return
        if stop is None or not stop.live:
            if status not in pt.DONE_STATUSES:
                p["reason"], p["reason_text"] = "not_live", "Phlebo not on the way to this visit"
            return
        if stop.kind == "prepaid":
            p["reason"], p["reason_text"] = None, None
            p["status_line"] = line("paid", f"arrived {pt.hm(arrived)}") if arrived else "Paid · phlebo on the way"
        elif stop.kind == "phlebo" and arrived:
            p["status_line"] = line(f"arrived {pt.hm(arrived)}")

        st = pt.phlebo_state(ctx)
        if st["state"] not in ("live", "stale"):
            p["reason"] = st["reason"]
            text = st["reason_text"] or ""
            if st["reason"] in ("not_opened_today", "not_opened_since_assignment"):
                text = f"{name} h" + text[1:] if text.startswith("H") else text
            p["reason_text"] = text
            return
        lt = ctx.latest
        addr = booking.address
        dist = None
        if addr is not None and addr.latitude is not None:
            dist = pt.distance_m(addr.latitude, addr.longitude, lt.latitude, lt.longitude)
        p["live"] = {
            "phlebo_name": name,
            **_position(lt),
            "last_seen": pt.iso(lt.ts),
            "age_s": int((ctx.now - lt.ts).total_seconds()),
            "state": st["state"],
            "distance_m": dist,
            "eta_text": pt.eta_text(dist),
        }
        pt.log_view(request.user, "booking_live", phlebo_id=phlebo.id, booking=booking)


class BookingAddressView(APIView):
    """POST /api/crm/bookings/<uuid>/address/ {address_id, remarks?} -> the map body."""

    permission_classes = [IsStaffUser]

    def post(self, request, pk):
        from django.db import transaction
        from bookings.services.booking_address import AddressChangeError, change_booking_address
        from users.apis.geo import visible_bookings

        data = request.data if hasattr(request.data, "get") else {}
        with transaction.atomic():
            booking = visible_bookings(request.user).select_for_update(of=("self",)).filter(pk=pk, is_active=True).first()
            if booking is None:
                return err(404, "not_found", "Booking not found.")
            try:
                change_booking_address(booking, data.get("address_id"), request.user,
                                       str(data.get("remarks") or "")[:500])
            except AddressChangeError as e:
                return Response(e.payload(), status=e.status)
        booking = visible_bookings(request.user).get(pk=booking.pk)
        return Response(BookingMapView().build(request, booking))


# ---------------------------------------------------------------------------
# CRM: trails (S4) and Admin "Stop tracking for today" (S12)
# ---------------------------------------------------------------------------
def thin(points, limit):
    if len(points) <= limit:
        return points, False
    step = len(points) / limit
    out = [points[int(i * step)] for i in range(limit - 1)] + [points[-1]]
    return out, True


def point_json(pnt):
    return {
        "ts": pt.iso(pnt.ts),
        "lat": float(pnt.latitude),
        "lng": float(pnt.longitude),
        "accuracy": pnt.accuracy_m,
        "flags": pnt.flags or [],
    }


class TrailView(APIView):
    """GET /api/crm/phlebo/<id>/trail/?date=YYYY-MM-DD  |  ?booking=<uuid> (Admin)"""

    permission_classes = [IsStaffUser]

    def get(self, request, phlebo_id):
        from bookings.models import PhleboLocationPoint
        from bookings.utils.dates import IST

        if not pt.tracking_globally_enabled():
            return err(403, "tracking_disabled", "Phlebo tracking is switched off.")
        phlebo = pt.visible_phlebos(request.user).filter(id=phlebo_id).first()
        if phlebo is None:
            return err(404, "not_found", "Phlebo not found.")
        today = today_ist()
        booking_id = request.query_params.get("booking")
        markers = {}
        if booking_id:
            if not is_admin_user(request.user):
                return err(403, "admin_only", "The per-visit trail is for Admin only.")
            res = self.visit_window(phlebo, booking_id)
            if isinstance(res, Response):
                return res
            day, start, end, markers = res
        else:
            raw = request.query_params.get("date")
            day = parse_request_date(raw, "date") if raw else today
            start = pt.at_ist(day, time.min)
            end = start + timedelta(days=1)
        if day > today or day < today - timedelta(days=pt.POINT_RETENTION_DAYS):
            return err(400, "date_out_of_range", f"Trails are kept for {pt.POINT_RETENTION_DAYS} days.")
        pts = list(PhleboLocationPoint.objects.filter(phlebo=phlebo, ts__gte=start, ts__lt=end).order_by("ts"))
        pts, truncated = thin(pts, pt.TRAIL_MAX_POINTS)
        pt.log_view(request.user, "trail", phlebo_id=phlebo.id)
        return Response({
            "phlebo_id": phlebo.id,
            "date": day.isoformat(),
            "booking_id": booking_id or None,
            "points": [point_json(x) for x in pts],
            "truncated": truncated,
            "markers": markers,
        })

    def visit_window(self, phlebo, booking_id):
        from bookings.models import BookingActionTracker, PhleboVisit
        from users.apis.geo import visible_bookings

        try:
            booking = visible_bookings(self.request.user).filter(pk=booking_id).first()
        except Exception:
            booking = None
        if booking is None or booking.scheduled_date is None:
            return err(404, "not_found", "Booking not found.")
        day = booking.scheduled_date
        day_start = pt.at_ist(day, time.min)
        day_end = day_start + timedelta(days=1)
        rows = list(BookingActionTracker.objects.filter(
            booking=booking, created_at__gte=day_start, created_at__lt=day_end,
            to_status__in=("phlebo", "sample_collected", "payment_collected"),
        ).order_by("created_at").values_list("to_status", "created_at"))
        times = {}
        for to_status, at in rows:
            times[to_status] = at
        visit = PhleboVisit.objects.filter(booking=booking, phlebo=phlebo, date=day).first()
        start = max(times.get("phlebo") or day_start, pt.at_ist(day, pt.DAY_START))
        ends = [t for t in (visit.left_at if visit else None, visit.done_at if visit else None,
                            times.get("payment_collected"), times.get("sample_collected")) if t]
        end = min(min(ends) + timedelta(minutes=15), day_end) if ends else pt.at_ist(day, pt.HARD_STOP_LATEST)
        addr = booking.address
        markers = {
            "assigned_at": pt.iso(times.get("phlebo")),
            "arrived_at": pt.iso(visit.arrived_at) if visit else None,
            "left_at": pt.iso(visit.left_at) if visit else None,
            "sample_at": pt.iso(times.get("sample_collected")),
            "payment_at": pt.iso(times.get("payment_collected")),
            "pin": {"lat": float(addr.latitude), "lng": float(addr.longitude)} if addr is not None and addr.latitude is not None else None,
        }
        return day, start, end, markers


class StopTodayView(APIView):
    """POST / DELETE /api/crm/phlebo/<id>/stop-today/ (Admin)."""

    permission_classes = [IsAdminRole]

    def _phlebo(self, phlebo_id):
        return get_object_or_404(pt.phlebo_queryset(), id=phlebo_id)

    def post(self, request, phlebo_id):
        from bookings.models import PhleboTrackingOverride
        phlebo = self._phlebo(phlebo_id)
        day = today_ist()
        o = PhleboTrackingOverride.objects.filter(phlebo=phlebo, date=day, cleared_at__isnull=True).first()
        if o is None:
            o = PhleboTrackingOverride.objects.create(phlebo=phlebo, date=day, stopped_by=request.user)
        pt.close_sessions(phlebo.id, "admin")
        return Response({"phlebo_id": phlebo.id, "admin_stopped": True, "date": day.isoformat(),
                         "stopped_at": pt.iso(o.at)})

    def delete(self, request, phlebo_id):
        from bookings.models import PhleboTrackingOverride
        phlebo = self._phlebo(phlebo_id)
        day = today_ist()
        PhleboTrackingOverride.objects.filter(phlebo=phlebo, date=day, cleared_at__isnull=True).update(
            cleared_at=timezone.now(), cleared_by=request.user,
        )
        return Response({"phlebo_id": phlebo.id, "admin_stopped": False, "date": day.isoformat()})
