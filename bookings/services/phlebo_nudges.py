"""
Phlebo tracker pushes (PLAN_geo_phase2_phlebo_tracker.md 2.6).

- Assignment push (existing): today's visits get an extra sentence when tracking
  is enabled for the phlebo.
- Became-today push: a save that makes a booking a today `phlebo` booking.
- Morning and stale reminders: `manage.py send_phlebo_nudges` (cron every 5 min).

Everything except the assignment text sits behind PHLEBO_NUDGES_ENABLED
(default off). Pushes never carry coordinates. Tests mock Expo.
"""
import logging
from datetime import timedelta

from django.db import transaction

from bookings.services import phlebo_tracking as pt
from bookings.utils.dates import today_ist

log = logging.getLogger(__name__)

ASSIGN_EXTRA = " Open the app to start sharing your location for this visit."
MORNING_LEAD = timedelta(minutes=45)
STALE_GAP = timedelta(hours=1)
STALE_MAX_PER_DAY = 3


def _send(user_id, title, body, booking=None, kind=""):
    from notifications.utils.push_service import send_expo_push_notification
    send_expo_push_notification(
        user_ids=[user_id], title=title, body=body,
        extra_data={"booking_id": str(booking.id) if booking else None, "kind": kind},
    )


def _record(phlebo_id, kind, booking=None, day=None):
    from bookings.models import PhleboNudge
    return PhleboNudge.objects.create(phlebo_id=phlebo_id, kind=kind, booking=booking, date=day or today_ist())


def assignment_push_text(booking, phlebo):
    """(body, kind) for the existing "Booking assigned" push."""
    body = "Booking Ref: " + str(booking.ref_id) + " Assigned."
    try:
        if booking.scheduled_date == today_ist() and pt.tracking_enabled_for(phlebo):
            # Logged as a reminder only when a phone can actually receive it.
            if phlebo.id in pt.push_device_ids([phlebo.id]):
                _record(phlebo.id, "assignment_today", booking)
            return body + ASSIGN_EXTRA, "assignment_today"
    except Exception:  # never block an assignment on the tracker
        log.exception("phlebo assignment push text failed")
    return body, "assignment"


def _already_nudged(phlebo_id, booking, day) -> bool:
    from bookings.models import PhleboNudge
    return PhleboNudge.objects.filter(
        phlebo_id=phlebo_id, booking=booking, date=day, kind__in=("assignment_today", "became_today"),
    ).exists()


def booking_saved(booking):
    """post_save: the booking just became a today `phlebo` booking -> push (after commit)."""
    if not pt.nudges_enabled():
        return
    day = today_ist()
    if booking.status != "phlebo" or booking.scheduled_date != day or not booking.is_active:
        return
    old_status = getattr(booking, "_old_status", None)
    old_date = getattr(booking, "_old_scheduled_date", None)
    old_active = getattr(booking, "_old_is_active", True)
    if old_status == "phlebo" and old_date == day and old_active:
        return  # it already was one

    def send():
        try:
            if not pt.tracking_globally_enabled():
                return
            phlebos = list(booking.assigned_users.filter(role__name=pt.PHLEBO_ROLE))
            with_device = pt.push_device_ids([p.id for p in phlebos])
            for phlebo in phlebos:
                if phlebo.id not in with_device:
                    continue  # no phone to reach: don't log a reminder
                if not pt.tracking_enabled_for(phlebo, True) or _already_nudged(phlebo.id, booking, day):
                    continue
                _record(phlebo.id, "became_today", booking, day)
                slot = f", {booking.scheduled_time_slot}" if booking.scheduled_time_slot else ""
                _send(phlebo.id, "Visit today", f"{booking.ref_id} is now today{slot}. Open the app to start your visits.",
                      booking, "became_today")
        except Exception:
            log.exception("phlebo became-today push failed")

    transaction.on_commit(send)


def run_nudges(now=None, dry_run=False) -> dict:
    """Morning + stale reminders for every enabled phlebo. Returns counts."""
    from bookings.models import PhleboNudge

    out = {"morning": 0, "stale": 0, "skipped": 0, "no_device": 0}
    if not pt.nudges_enabled() or not pt.tracking_globally_enabled():
        out["skipped"] = -1
        return out
    now = now or pt.now_utc()
    day = today_ist(now)
    phlebos = list(pt.phlebo_queryset())
    ctxs = pt.build_contexts(phlebos, now, globally=True)
    with_device = pt.push_device_ids([p.id for p in phlebos])
    sent = {}
    for n in PhleboNudge.objects.filter(phlebo_id__in=[p.id for p in phlebos], date=day).order_by("sent_at"):
        sent.setdefault(n.phlebo_id, []).append(n)

    for p in phlebos:
        ctx = ctxs[p.id]
        should, _ = ctx.evaluate()
        if not should:
            continue
        st = pt.phlebo_state(ctx)
        if st["state"] in ("live", "stale"):
            continue
        if p.id not in with_device:
            out["no_device"] += 1
            continue
        mine = sent.get(p.id, [])
        first_at = ctx.first_slot_at
        morning_at = (first_at - MORNING_LEAD) if first_at else pt.at_ist(day, pt.time(6, 0))
        has_morning = any(n.kind == "morning" for n in mine)
        if not has_morning and now >= morning_at and not st["has_point_today"]:
            if not dry_run:
                _record(p.id, "morning", None, day)
                when = f" at {pt.clock(first_at)}" if first_at else " today"
                _send(p.id, "Visits today", f"Your first visit is{when}. Open the app to start your visits.", None, "morning")
            out["morning"] += 1
            continue
        stale = [n for n in mine if n.kind == "stale"]
        last_any = max((n.sent_at for n in mine), default=None)
        reason = st["reason"]
        due = (
            reason == "stopped_on_phone"
            or (reason in ("not_opened_today", "not_opened_since_assignment", "waiting")
                and first_at is not None and now >= first_at)
        )
        if not due or len(stale) >= STALE_MAX_PER_DAY:
            continue
        if last_any is not None and now - last_any < STALE_GAP:
            continue
        if not dry_run:
            _record(p.id, "stale", None, day)
            _send(p.id, "Location sharing stopped", "Location sharing stopped. Open the app to continue your visits.",
                  None, "stale")
        out["stale"] += 1
    return out
