"""
Phlebo live tracker: the rules (PLAN_geo_phase2_phlebo_tracker.md).

Single source of truth for "should this phlebo be sharing right now?"
(section 2.1), the per-booking live window (2.2 / 2.4), the not-sharing
reasons (2.5), point ingestion (3.3), the geofence (S3) and retention (4).

Coordinates never go to logs, notes, pushes or exports from here.
"""
from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from decimal import Decimal
from typing import Iterable, Optional

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from bookings.utils.dates import IST, today_ist

log = logging.getLogger(__name__)

PHLEBO_ROLE = "Phlebo"

# ---------------------------------------------------------------------------
# Numbers from the plan (kept together so they are easy to adjust)
# ---------------------------------------------------------------------------
DAY_START = time(4, 0)            # no tracking before 04:00 IST
HARD_STOP_LATEST = time(21, 0)    # never after 21:00 IST
SLOT_GRACE = timedelta(hours=4)   # last slot end + 4 h
SAMPLE_CAP = timedelta(minutes=60)
PREPAID_CAP = timedelta(minutes=60)  # after arrival
LIVE_AGE = timedelta(minutes=3)   # > the app's 60 s heartbeat, so a still phlebo never flickers
STALE_AGE = timedelta(minutes=10)
ARRIVE_M = 100
LEAVE_M = 300
MAX_POINTS = 100
MAX_POINT_AGE = timedelta(hours=12)
MAX_FUTURE = timedelta(minutes=2)
MAX_ACCURACY_M = 1000
LOW_ACCURACY_M = 100
JUMP_KMH = 150
SESSION_STALE = timedelta(hours=12)
POINT_RETENTION_DAYS = 30
RECORD_RETENTION_DAYS = 365
PURGE_BATCH = 5000
TRAIL_MAX_POINTS = 2000
ROAD_FACTOR = 1.3
ETA_KMH = 18
VIEW_LOG_DEDUP = timedelta(minutes=10)

APP_STATES = (
    "started", "stopped", "consent_declined", "permission_denied",
    "gps_off", "notifications_denied", "start_failed",
)
TRIGGERS = ("app_open", "foreground", "notification_tap", "resume", "booking_action", "upload")
# States after which the service is not running on the phone.
NOT_RUNNING_STATES = ("stopped", "consent_declined", "permission_denied", "start_failed")

DONE_STATUSES = ("payment_collected", "report_uploaded", "health_manager", "dietitian", "completed")
PRE_PHLEBO_STATUSES = ("open", "verified", "root_manager")

REASON_TEXT = {
    "disabled": "Location sharing is switched off.",
    "admin_stopped": "Tracking stopped by Admin for today",
    "no_stage_bookings": "No visits in progress",
    "before_start": "Sharing starts at 4 AM",
}


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def now_utc():
    return timezone.now()


def ist(dt: Optional[datetime]) -> Optional[datetime]:
    return dt.astimezone(IST) if dt else None


def hm(dt: Optional[datetime]) -> str:
    """"07:40" in IST."""
    return ist(dt).strftime("%H:%M") if dt else ""


def clock(dt: Optional[datetime]) -> str:
    """"1 PM" / "1:30 PM" in IST."""
    if not dt:
        return ""
    d = ist(dt)
    h = d.hour % 12 or 12
    suffix = "AM" if d.hour < 12 else "PM"
    return f"{h} {suffix}" if d.minute == 0 else f"{h}:{d.minute:02d} {suffix}"


def iso(dt: Optional[datetime]) -> Optional[str]:
    """ISO 8601 in IST (+05:30)."""
    return dt.astimezone(IST).isoformat() if dt else None


def at_ist(day, t: time) -> datetime:
    return datetime.combine(day, t, tzinfo=IST)


def distance_m(lat1, lng1, lat2, lng2) -> int:
    from users.services.geo import distance_m as _d
    return _d(lat1, lng1, lat2, lng2)


def is_phlebo(user) -> bool:
    role = getattr(user, "role", None) if user is not None else None
    return bool(role and role.name == PHLEBO_ROLE)


# ---------------------------------------------------------------------------
# Feature flags (section 9)
# ---------------------------------------------------------------------------
def kill_switch_on() -> bool:
    from bookings.models import PhleboTrackingSwitch
    return PhleboTrackingSwitch.objects.filter(force_off=True).exists()


def tracking_globally_enabled() -> bool:
    return bool(getattr(settings, "PHLEBO_TRACKING_ENABLED", False)) and not kill_switch_on()


def tracking_enabled_for(user, globally: Optional[bool] = None) -> bool:
    if globally is None:
        globally = tracking_globally_enabled()
    # One master switch for every phlebo (no pilot list; user decision).
    return bool(globally and user is not None)


def nudges_enabled() -> bool:
    return bool(getattr(settings, "PHLEBO_NUDGES_ENABLED", False))


def consent_version() -> str:
    return getattr(settings, "PHLEBO_CONSENT_VERSION", "v1")


def min_app_version() -> int:
    return int(getattr(settings, "PHLEBO_MIN_APP_VERSION", 26))


# ---------------------------------------------------------------------------
# Slots ("7:00 AM - 8:00 AM", "6-8 AM", "10-12 AM", "18:00-20:00")
# ---------------------------------------------------------------------------
_AP = r"([AaPp])\.?\s*[Mm]\.?"
SLOT_RE = re.compile(
    r"^\s*(\d{1,2})(?:[:.](\d{2}))?\s*(?:" + _AP + r")?\s*(?:-|–|—|to)\s*"
    r"(\d{1,2})(?:[:.](\d{2}))?\s*(?:" + _AP + r")?\s*$"
)


def _to24(h: int, ap: Optional[str]) -> int:
    if ap is None:
        return h
    if ap == "p":
        return h if h == 12 else h + 12
    return 0 if h == 12 else h


def parse_slot(text, known: Optional[dict] = None) -> tuple[Optional[time], Optional[time]]:
    """(start, end) of a slot label, or (None, None) when it can't be read."""
    if not text:
        return None, None
    label = str(text).strip()
    if known and label in known:
        return known[label]
    m = SLOT_RE.match(label)
    if not m:
        return None, None
    h1, m1, ap1, h2, m2, ap2 = m.groups()
    h1, h2 = int(h1), int(h2)
    m1, m2 = int(m1 or 0), int(m2 or 0)
    ap1 = ap1.lower() if ap1 else None
    ap2 = ap2.lower() if ap2 else None
    if h1 > 23 or h2 > 23 or m1 > 59 or m2 > 59:
        return None, None
    if ap2 == "a" and h2 == 12:
        end_h = 12  # "10-12 AM": visits never end at midnight, it means noon
    else:
        end_h = _to24(h2, ap2)
    if ap1:
        start_h = _to24(h1, ap1)
    else:
        start_h = _to24(h1, ap2)
        if (start_h, m1) > (end_h, m2) and ap2 == "p":
            start_h = h1  # "11-1 PM" starts at 11 AM
    try:
        start, end = time(start_h, m1), time(end_h, m2)
    except ValueError:
        return None, None
    if start >= end:
        return None, None
    return start, end


def known_slots() -> dict:
    from bookings.models import TimeSlot
    return {s.label.strip(): (s.start_time, s.end_time) for s in TimeSlot.objects.all() if s.label}


# ---------------------------------------------------------------------------
# Day context: everything the rules need for one phlebo today
# ---------------------------------------------------------------------------
@dataclass
class Stop:
    booking: object
    slot_start: Optional[time]
    slot_end: Optional[time]
    status: str
    kind: str = ""                 # phlebo | sample_collected | prepaid ("" = not live)
    live: bool = False
    capped: str = ""               # why a sample/prepaid booking left the window
    sample_at: Optional[datetime] = None
    payment_at: Optional[datetime] = None
    phlebo_at: Optional[datetime] = None  # when it reached `phlebo` (journal)
    visit: object = None

    @property
    def ended(self) -> bool:
        """Visit over for the tracker: out of the live window, or (still `phlebo`)
        the phlebo arrived and then left / moved on to another stop."""
        if not self.live:
            return True
        v = self.visit
        if v is None or not v.arrived_at:
            return False
        return bool(v.done_at or (v.left_at and v.left_at > v.arrived_at))

    @property
    def order_key(self):
        return (self.slot_start or time(23, 59), self.booking.ref_id or "")


@dataclass
class DayContext:
    phlebo: object
    now: datetime
    day: object
    enabled: bool
    override: object = None
    stops: list = field(default_factory=list)       # today's bookings (not cancelled / rescheduled)
    latest: object = None
    open_session: object = None
    sessions_today: list = field(default_factory=list)
    hard_stop: Optional[datetime] = None
    assignment_at: Optional[datetime] = None
    last_reassigned_at: Optional[datetime] = None   # a booking moved to another phlebo today
    last_closed_at: Optional[datetime] = None       # a booking cancelled / rescheduled today

    @property
    def stage(self) -> list:
        return [s for s in self.stops if s.live]

    @property
    def window_start(self) -> datetime:
        return at_ist(self.day, DAY_START)

    @property
    def first_slot_at(self) -> Optional[datetime]:
        starts = [s.slot_start for s in self.stage if s.slot_start]
        return at_ist(self.day, min(starts)) if starts else None

    def evaluate(self) -> tuple[bool, str]:
        """(should_track, reason)."""
        if not self.enabled:
            return False, "disabled"
        if self.override is not None:
            return False, "admin_stopped"
        if not self.stage:
            return False, "no_stage_bookings"
        if self.now < self.window_start:
            return False, "before_start"
        if self.hard_stop and self.now >= self.hard_stop:
            return False, "hard_stop"
        return True, ""

    @property
    def should_track(self) -> bool:
        return self.evaluate()[0]

    def reason_text(self, reason: str) -> str:
        if reason == "hard_stop":
            return f"Sharing stopped at {clock(self.hard_stop)} (safety limit)"
        return REASON_TEXT.get(reason, "")

    def stop_reason(self) -> Optional[str]:
        """Why the app must not share (distinct texts on the phone), or None.

        tracking_off | admin_stopped | before_start | safety_limit |
        reassigned | all_done | no_visits_today
        """
        should, reason = self.evaluate()
        if should:
            return None
        if reason == "disabled":
            return "tracking_off"
        if reason == "hard_stop":
            return "safety_limit"
        if reason != "no_stage_bookings":
            return reason
        done_times = [s.booking.updated_at for s in self.stops
                      if s.status not in PRE_PHLEBO_STATUSES and not s.live and s.booking.updated_at]
        if self.last_closed_at:
            done_times.append(self.last_closed_at)
        last_done = max(done_times) if done_times else None
        if self.last_reassigned_at and (last_done is None or self.last_reassigned_at >= last_done):
            return "reassigned"
        if last_done is not None:
            return "all_done"
        return "no_visits_today"

    def stop_text(self, code: Optional[str]) -> Optional[str]:
        return {
            None: None,
            "tracking_off": "Location sharing has been turned off.",
            "admin_stopped": "Location sharing has been turned off by Admin for today.",
            "before_start": "Location sharing starts at 4 AM.",
            "safety_limit": f"Location sharing turned off at {clock(self.hard_stop)} (safety limit).",
            "reassigned": "Your visit was moved to another phlebo. Location sharing is off.",
            "all_done": "All visits done. Location sharing is off.",
            "no_visits_today": "No visits in progress today.",
        }.get(code)


def compute_hard_stop(day, stops: Iterable[Stop]) -> datetime:
    latest = at_ist(day, HARD_STOP_LATEST)
    ends = []
    for s in stops:
        ends.append(at_ist(day, s.slot_end) + SLOT_GRACE if s.slot_end else latest)
    return min(latest, max(ends)) if ends else latest


def build_contexts(phlebos, now=None, *, globally: Optional[bool] = None) -> dict:
    """{phlebo_id: DayContext} for many phlebos with a fixed number of queries."""
    from bookings.models import (
        Booking, BookingActionTracker, PhleboLatest, PhleboTrackingOverride,
        PhleboTrackingSession, PhleboVisit,
    )

    now = now or now_utc()
    day = today_ist(now)
    phlebos = list(phlebos)
    ids = [p.id for p in phlebos]
    if globally is None:
        globally = tracking_globally_enabled()
    ctxs = {
        p.id: DayContext(phlebo=p, now=now, day=day, enabled=tracking_enabled_for(p, globally))
        for p in phlebos
    }
    if not ids:
        return ctxs

    Through = Booking.assigned_users.through
    pairs = list(
        Through.objects.filter(
            user_id__in=ids,
            booking__scheduled_date=day,
            booking__is_active=True,
        )
        .exclude(booking__status__in=("cancelled", "rescheduled"))
        .values_list("user_id", "booking_id")
    )
    booking_ids = {b for _, b in pairs}
    for user_id, closed_at in (
        Through.objects.filter(user_id__in=ids, booking__scheduled_date=day, booking__is_active=True,
                               booking__status__in=("cancelled", "rescheduled"))
        .values_list("user_id", "booking__updated_at")
    ):
        c = ctxs[user_id]
        if closed_at and (c.last_closed_at is None or closed_at > c.last_closed_at):
            c.last_closed_at = closed_at
    for user_id, at in PhleboVisit.objects.filter(
        phlebo_id__in=ids, date=day, reassigned_at__isnull=False,
    ).values_list("phlebo_id", "reassigned_at"):
        c = ctxs[user_id]
        if c.last_reassigned_at is None or at > c.last_reassigned_at:
            c.last_reassigned_at = at
    bookings = {
        b.id: b
        for b in Booking.objects.filter(id__in=booking_ids).select_related("address__location")
    }
    journal = {}
    for row in (
        BookingActionTracker.objects.filter(booking_id__in=booking_ids, to_status__in=("phlebo", "sample_collected", "payment_collected"))
        .order_by("created_at")
        .values("booking_id", "to_status", "created_at", "user_id")
    ):
        journal.setdefault(row["booking_id"], []).append(row)
    visits = {
        (v.booking_id, v.phlebo_id): v
        for v in PhleboVisit.objects.filter(phlebo_id__in=ids, date=day, booking_id__in=booking_ids)
    }
    for o in PhleboTrackingOverride.objects.filter(phlebo_id__in=ids, date=day, cleared_at__isnull=True):
        ctxs[o.phlebo_id].override = o
    for lt in PhleboLatest.objects.filter(phlebo_id__in=ids):
        ctxs[lt.phlebo_id].latest = lt
    since = min(at_ist(day, time.min), now - SESSION_STALE)
    for s in PhleboTrackingSession.objects.filter(phlebo_id__in=ids).filter(
        models_q_open_or_since(since)
    ).order_by("started_at"):
        ctx = ctxs[s.phlebo_id]
        if s.ended_at is None:
            ctx.open_session = s
        if s.started_at >= at_ist(day, time.min) or s.ended_at is None or s.ended_at >= at_ist(day, time.min):
            ctx.sessions_today.append(s)

    slots = known_slots() if booking_ids else {}
    for user_id, booking_id in pairs:
        b = bookings.get(booking_id)
        if b is None:
            continue
        start, end = parse_slot(b.scheduled_time_slot, slots)
        rows = journal.get(b.id, [])
        stop = Stop(booking=b, slot_start=start, slot_end=end, status=b.status, visit=visits.get((b.id, user_id)))
        for r in rows:
            if r["to_status"] == "sample_collected":
                stop.sample_at = r["created_at"]
            elif r["to_status"] == "payment_collected":
                stop.payment_at = r["created_at"]
                stop._payment_by = r["user_id"]
            elif r["to_status"] == "phlebo":
                stop.phlebo_at = r["created_at"]
        ctxs[user_id].stops.append(stop)

    for ctx in ctxs.values():
        _classify(ctx)
        ctx.stops.sort(key=lambda s: s.order_key)
        # Assignment today: when the latest stage booking reached `phlebo` today.
        start_today = at_ist(day, time.min)
        times = [s.phlebo_at for s in ctx.stage if s.phlebo_at and s.phlebo_at >= start_today]
        ctx.assignment_at = max(times) if times else None
    return ctxs


def models_q_open_or_since(since):
    from django.db.models import Q
    return Q(ended_at__isnull=True) | Q(started_at__gte=since) | Q(ended_at__gte=since)


def _classify(ctx: DayContext):
    """Decide which of today's bookings are in the live window (2.1 / 2.4)."""
    now = ctx.now
    candidates = []
    for s in ctx.stops:
        if s.status == "phlebo":
            s.kind = "phlebo"
        elif s.status == "sample_collected":
            s.kind = "sample_collected"
        elif s.status == "payment_collected" and s.sample_at is None:
            # 2.4(1) prepaid: paid before the visit. When the phlebo marked the
            # payment himself, the visit is over (no "Visit done" needed).
            if getattr(s, "_payment_by", None) == ctx.phlebo.id:
                continue
            s.kind = "prepaid"
        else:
            continue
        candidates.append(s)

    for s in candidates:
        v = s.visit
        if s.kind == "phlebo":
            s.live = True
        elif s.kind == "sample_collected":
            sample_at = s.sample_at or s.booking.updated_at
            s.sample_at = sample_at
            if sample_at and now >= sample_at + SAMPLE_CAP:
                s.capped = "time"
            elif v is not None and v.left_at and sample_at and v.left_at >= sample_at:
                s.capped = "left"
            else:
                s.live = True
        elif s.kind == "prepaid":
            if v is not None and v.done_at:
                s.capped = "moved_on"  # arrived at another stop
            elif v is not None and v.arrived_at and v.left_at and v.left_at > v.arrived_at:
                s.capped = "left"
            elif v is not None and v.arrived_at and now >= v.arrived_at + PREPAID_CAP:
                s.capped = "time"
            else:
                s.live = True
    # Hard stop from the bookings still in the live window only (a finished or
    # capped visit doesn't keep it late).
    ctx.hard_stop = compute_hard_stop(ctx.day, [s for s in candidates if s.live])


def context_for(phlebo, now=None) -> DayContext:
    return build_contexts([phlebo], now)[phlebo.id]


# ---------------------------------------------------------------------------
# State and the 2.5 "not sharing" reasons
# ---------------------------------------------------------------------------
STATE_REASON_TEXT = {
    "consent_declined": "Hasn't accepted the location notice",
    "permission_denied": "Location permission denied",
    "start_failed": "Couldn't start sharing (device error)",
}


def phlebo_state(ctx: DayContext) -> dict:
    """{state, reason, reason_text, last_seen, has_point_today}.

    state: live (point < 3 min) | stale (3-10 min) | not_sharing | no_visits.
    """
    lt = ctx.latest
    now = ctx.now
    day_start = at_ist(ctx.day, time.min)
    point_today = bool(lt and lt.ts and lt.ts >= day_start)
    out = {"state": "no_visits", "reason": None, "reason_text": None,
           "last_seen": iso(lt.ts) if point_today else None, "has_point_today": point_today}

    if not ctx.enabled:
        return out
    if not ctx.stage:
        return out

    report_today = bool(lt and lt.state_at and lt.state_at >= day_start)
    report_after_point = report_today and (not point_today or lt.state_at > lt.ts)
    should, reason = ctx.evaluate()
    if not should:
        out["state"] = "not_sharing"
        if reason == "hard_stop" and not ctx.sessions_today and not point_today:
            # Never shared today: "stopped (safety limit)" would be misleading.
            code, text = _not_sharing_reason(ctx, report_today, report_after_point, point_today)
            out["reason"], out["reason_text"] = code, text
            return out
        out["reason"], out["reason_text"] = reason, ctx.reason_text(reason)
        return out

    if point_today and not (report_after_point and lt.state in NOT_RUNNING_STATES + ("gps_off",)):
        age = now - lt.ts
        if age <= LIVE_AGE:
            out["state"] = "live"
            return out
        if age <= STALE_AGE:
            out["state"] = "stale"
            return out

    out["state"] = "not_sharing"
    code, text = _not_sharing_reason(ctx, report_today, report_after_point, point_today)
    out["reason"], out["reason_text"] = code, text
    return out


def _not_sharing_reason(ctx, report_today, report_after_point, point_today):
    lt = ctx.latest
    version = lt.app_version if lt else None
    if version is not None and version < min_app_version() and not point_today:
        # Only when nothing arrived today; a sharing phlebo gets a warning instead.
        return "app_outdated", "App outdated, update to share location"
    if not report_today:
        if ctx.assignment_at and ctx.assignment_at >= ctx.window_start:
            return "not_opened_since_assignment", f"Hasn't opened the app since the {hm(ctx.assignment_at)} assignment"
        first = next((s for s in ctx.stage), None)
        slot = f" (first visit {first.booking.scheduled_time_slot})" if first and first.booking.scheduled_time_slot else ""
        return "not_opened_today", f"Hasn't opened the app today{slot}"
    if ctx.assignment_at and lt.state_at < ctx.assignment_at and not point_today:
        return "not_opened_since_assignment", f"Hasn't opened the app since the {hm(ctx.assignment_at)} assignment"
    if report_after_point or not point_today:
        if lt.state in STATE_REASON_TEXT:
            return lt.state, STATE_REASON_TEXT[lt.state]
        if lt.state == "gps_off":
            return "gps_off", f"Location off since {hm(lt.state_at)}"
    gps = (lt.status or {}).get("gps") if lt else None
    if gps is False:
        return "gps_off", f"Location off since {hm(lt.received_at or lt.state_at)}"
    if point_today:
        return "stopped_on_phone", f"Not sharing since {hm(lt.ts)} (app closed or phone restarted)"
    if lt and lt.state == "stopped" and report_today:
        return "stopped_on_phone", f"Not sharing since {hm(lt.state_at)} (app closed or phone restarted)"
    return "waiting", "Waiting for the first location"


def warnings_for(ctx: DayContext) -> list:
    lt = ctx.latest
    if lt is None:
        return []
    out = []
    st = lt.status or {}
    if st.get("gps") is False:
        out.append("gps_off")
    perm = st.get("permission")
    if perm not in (None, "", "granted", True):
        out.append("permission_denied")
    if st.get("notifications") is False:
        out.append("notifications_off")
    flags = lt.flags or []
    if "mocked" in flags:
        out.append("mock_location")
    if "low_accuracy" in flags:
        out.append("low_accuracy")
    if lt.app_version is not None and lt.app_version < min_app_version():
        out.append("app_outdated")
    return out


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------
def close_sessions(phlebo_id, reason: str, at=None):
    from bookings.models import PhleboTrackingSession
    at = at or now_utc()
    return PhleboTrackingSession.objects.filter(phlebo_id=phlebo_id, ended_at__isnull=True).update(
        ended_at=at, end_reason=reason[:20]
    )


def open_session(ctx: DayContext, trigger: str, started_at=None, app_version=None, device_model=""):
    from bookings.models import PhleboTrackingSession
    s = ctx.open_session
    now = ctx.now
    if s is not None:
        last = s.last_point_at or s.started_at
        if now - last <= SESSION_STALE:
            return s
        s.ended_at, s.end_reason = last, "stale_12h"
        s.save(update_fields=["ended_at", "end_reason"])
    s = PhleboTrackingSession.objects.create(
        phlebo=ctx.phlebo,
        started_at=started_at or now,
        start_trigger=(trigger or "")[:20],
        app_version=app_version,
        device_model=(device_model or "")[:100],
    )
    ctx.open_session = s
    ctx.sessions_today.append(s)
    return s


def sync_sessions(ctx: DayContext):
    """Close the open session when the phlebo should no longer track."""
    should, reason = ctx.evaluate()
    if not should and ctx.open_session is not None:
        end = {"disabled": "kill_switch", "admin_stopped": "admin", "before_start": "no_stage_bookings"}.get(reason, reason)
        close_sessions(ctx.phlebo.id, end, ctx.now)
        ctx.open_session = None


# ---------------------------------------------------------------------------
# App payloads
# ---------------------------------------------------------------------------
def push_device_ids(user_ids) -> set:
    """Users among `user_ids` with at least one active push device."""
    from notifications.models import PushDevice
    return set(PushDevice.objects.filter(user_id__in=list(user_ids), is_active=True)
               .values_list("user_id", flat=True))


def has_consent(phlebo) -> bool:
    from bookings.models import PhleboConsent
    return PhleboConsent.objects.filter(phlebo=phlebo, text_version=consent_version()).exists()


def stop_payload(s: Stop) -> dict:
    v = s.visit
    return {
        "id": str(s.booking.id),
        "ref": s.booking.ref_id,
        "slot": s.booking.scheduled_time_slot or "",
        "status": s.status,
        "prepaid_live": s.kind == "prepaid",
        "arrived_at": iso(v.arrived_at) if v else None,
        # Closed by status (past the phlebo stage); no order / visit logic.
        "closed": s.status not in PRE_PHLEBO_STATUSES and s.status != "phlebo",
    }


def status_payload(ctx: DayContext) -> dict:
    """GET phlebo/tracking-status/ (also returned by the other app endpoints)."""
    should, reason = ctx.evaluate()
    return {
        "tracking_enabled": ctx.enabled,
        "should_track": should,
        "stop": not should,
        "reason": reason or None,
        "reason_text": ctx.reason_text(reason) or None,
        "stop_reason": ctx.stop_reason(),
        "stop_text": ctx.stop_text(ctx.stop_reason()),
        "stage_bookings": [stop_payload(s) for s in ctx.stage] if ctx.enabled else [],
        "stage_bookings_left": len(ctx.stage) if ctx.enabled else 0,
        "first_slot_at": iso(ctx.first_slot_at) if ctx.enabled else None,
        "hard_stop_at": iso(ctx.hard_stop) if ctx.enabled and ctx.stage else None,
        "consent_version_required": consent_version(),
        "consent_accepted": has_consent(ctx.phlebo),
        "session_id": ctx.open_session.id if ctx.open_session else None,
        "min_app_version": min_app_version(),
        "server_time": iso(ctx.now),
    }


def action_hint(phlebo) -> Optional[dict]:
    """Small block added to booking-action responses so the app stops at once."""
    if not is_phlebo(phlebo):
        return None
    ctx = context_for(phlebo)
    sync_sessions(ctx)
    should, reason = ctx.evaluate()
    return {
        "tracking_enabled": ctx.enabled,
        "should_track": should,
        "stop": not should,
        "reason": reason or None,
        "stop_reason": ctx.stop_reason(),
        "stop_text": ctx.stop_text(ctx.stop_reason()),
        "stage_bookings_left": len(ctx.stage) if ctx.enabled else 0,
        "hard_stop_at": iso(ctx.hard_stop) if ctx.enabled and ctx.stage else None,
    }


def record_state(ctx: DayContext, data: dict) -> DayContext:
    """POST phlebo/tracking-state/."""
    from bookings.models import PhleboLatest

    state = data["state"]
    lt = ctx.latest or PhleboLatest(phlebo=ctx.phlebo)
    lt.state = state
    lt.state_error = (data.get("error_code") or "")[:100]
    lt.state_trigger = (data.get("trigger") or "")[:20]
    lt.state_at = ctx.now
    if data.get("app_version") is not None:
        lt.app_version = data["app_version"]
    if data.get("device"):
        lt.status = data["device"]
    lt.save()
    ctx.latest = lt

    should, _ = ctx.evaluate()
    if state == "started" and should:
        open_session(ctx, data.get("trigger") or "app_open", app_version=data.get("app_version"),
                     device_model=data.get("device_model") or "")
    elif state in NOT_RUNNING_STATES and ctx.open_session is not None:
        close_sessions(ctx.phlebo.id, "stopped_on_phone" if should else _end_reason(ctx), ctx.now)
        ctx.open_session = None
    sync_sessions(ctx)
    return ctx


def _end_reason(ctx):
    _, reason = ctx.evaluate()
    return {"disabled": "kill_switch", "admin_stopped": "admin", "before_start": "no_stage_bookings"}.get(reason, reason or "stopped_on_phone")


# ---------------------------------------------------------------------------
# Point ingestion (3.3)
# ---------------------------------------------------------------------------
class UploadError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


def _num(v):
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _parse_point(raw, now):
    """(point dict, None) or (None, reject_code)."""
    from users.services.geo import in_india

    if not isinstance(raw, dict):
        return None, "invalid"
    ts = raw.get("ts")
    dt = parse_datetime(ts) if isinstance(ts, str) else None
    if dt is None or timezone.is_naive(dt):
        return None, "invalid"
    lat, lng = _num(raw.get("lat")), _num(raw.get("lng"))
    if lat is None or lng is None or not (-90 <= lat <= 90) or not (-180 <= lng <= 180):
        return None, "invalid"
    if dt < now - MAX_POINT_AGE:
        return None, "too_old"
    if dt > now + MAX_FUTURE:
        return None, "future"
    acc = _num(raw.get("accuracy"))
    if acc is not None and (acc < 0 or acc > MAX_ACCURACY_M):
        return None, "inaccurate"
    dlat, dlng = Decimal(f"{lat:.6f}"), Decimal(f"{lng:.6f}")
    if not in_india(dlat, dlng):
        return None, "outside_india"
    return {
        "ts": dt,
        "lat": dlat,
        "lng": dlng,
        "accuracy": int(round(acc)) if acc is not None else None,
        "speed": _num(raw.get("speed")),
        "heading": _num(raw.get("heading")),
        "mocked": raw.get("mocked") is True,
    }, None


def _in_window(ts, day_ctx: DayContext) -> bool:
    """Inside 04:00 .. hard stop (today) or 04:00 .. 21:00 (an earlier day's backlog)."""
    d = ist(ts).date()
    if ts < at_ist(d, DAY_START):
        return False
    if d == day_ctx.day:
        return ts <= (day_ctx.hard_stop or at_ist(d, HARD_STOP_LATEST))
    return ts <= at_ist(d, HARD_STOP_LATEST)


def _session_for(ts, sessions, now):
    for s in sessions:
        end = s.ended_at or (now + MAX_FUTURE)
        if s.started_at <= ts <= end:
            return s
    return None


def ingest_points(ctx: DayContext, raw_points, device=None, app_version=None) -> dict:
    """Store an upload. Returns counts + the stop block (never coordinates)."""
    from bookings.models import PhleboLatest, PhleboLocationPoint, PhleboTrackingSession

    if not isinstance(raw_points, list):
        raise UploadError("invalid_points", "points must be a list.")
    if len(raw_points) > MAX_POINTS:
        raise UploadError("too_many_points", f"At most {MAX_POINTS} points per request.")

    now = ctx.now
    should_before, _ = ctx.evaluate()
    rejected = {}
    parsed = []
    for raw in raw_points:
        p, err = _parse_point(raw, now)
        if err:
            rejected[err] = rejected.get(err, 0) + 1
        else:
            parsed.append(p)
    parsed.sort(key=lambda p: p["ts"])

    # Sessions the points may belong to (today's, plus anything open).
    sessions = list(
        PhleboTrackingSession.objects.filter(phlebo=ctx.phlebo)
        .filter(models_q_open_or_since(now - MAX_POINT_AGE - SESSION_STALE))
        .order_by("started_at")
    )
    if should_before:
        in_window = [p for p in parsed if _in_window(p["ts"], ctx) and ist(p["ts"]).date() == ctx.day]
        if ctx.open_session is None:
            first = min((p["ts"] for p in in_window if _session_for(p["ts"], sessions, now) is None), default=None)
            s = open_session(ctx, "upload", started_at=min(first, now) if first else now,
                             app_version=app_version, device_model=(device or {}).get("model") or "")
            sessions.append(s)
        else:
            s = next((x for x in sessions if x.id == ctx.open_session.id), ctx.open_session)
            first = min((p["ts"] for p in in_window if p["ts"] < s.started_at and _session_for(p["ts"], sessions, now) is None), default=None)
            if first is not None and first >= now - MAX_POINT_AGE:
                # Points recorded just before the "started" report reached us.
                s.started_at = first
                s.save(update_fields=["started_at"])

    keep = []
    for p in parsed:
        if not _in_window(p["ts"], ctx):
            rejected["outside_window"] = rejected.get("outside_window", 0) + 1
            continue
        s = _session_for(p["ts"], sessions, now)
        if s is None:
            rejected["no_session"] = rejected.get("no_session", 0) + 1
            continue
        p["session"] = s
        keep.append(p)

    # Idempotent per (phlebo, ts): a re-sent backlog batch stores nothing twice.
    skipped = 0
    if keep:
        existing = set(PhleboLocationPoint.objects.filter(
            phlebo=ctx.phlebo, ts__gte=keep[0]["ts"], ts__lte=keep[-1]["ts"],
        ).values_list("ts", flat=True))
        unique = []
        for p in keep:
            if p["ts"] in existing:
                skipped += 1
                continue
            existing.add(p["ts"])
            unique.append(p)
        keep = unique

    lt = ctx.latest or PhleboLatest(phlebo=ctx.phlebo)
    prev = (lt.ts, lt.latitude, lt.longitude) if lt.ts and lt.latitude is not None else None
    rows = []
    for p in keep:
        flags = []
        if p["mocked"]:
            flags.append("mocked")
        if p["accuracy"] is not None and p["accuracy"] > LOW_ACCURACY_M:
            flags.append("low_accuracy")
        p["moved_m"] = None  # movement since the previous fix (dwell rule)
        if prev and p["ts"] > prev[0]:
            secs = (p["ts"] - prev[0]).total_seconds()
            d = distance_m(prev[1], prev[2], p["lat"], p["lng"])
            p["moved_m"] = d
            if secs > 0 and d / secs * 3.6 > JUMP_KMH and d > 500:
                flags.append("jump")
        p["flags"] = flags
        if prev is None or p["ts"] > prev[0]:
            prev = (p["ts"], p["lat"], p["lng"])
        rows.append(PhleboLocationPoint(
            phlebo=ctx.phlebo, session=p["session"], ts=p["ts"], latitude=p["lat"], longitude=p["lng"],
            accuracy_m=p["accuracy"], speed=p["speed"], heading=p["heading"], flags=flags,
        ))

    with transaction.atomic():
        if rows:
            # ignore_conflicts: the (phlebo, ts) unique constraint covers a
            # concurrent duplicate upload.
            PhleboLocationPoint.objects.bulk_create(rows, batch_size=200, ignore_conflicts=True)
        newest = keep[-1] if keep else None
        fresh = [p for p in keep if lt.ts is None or p["ts"] > lt.ts]
        if newest is not None and (lt.ts is None or newest["ts"] > lt.ts):
            lt.latitude, lt.longitude = newest["lat"], newest["lng"]
            lt.accuracy_m, lt.speed, lt.heading = newest["accuracy"], newest["speed"], newest["heading"]
            lt.ts, lt.flags, lt.session = newest["ts"], newest["flags"], newest["session"]
        lt.received_at = now
        if device:
            lt.status = device
        if app_version is not None:
            lt.app_version = app_version
        lt.save()
        ctx.latest = lt
        by_session = {}
        for p in keep:
            s = p["session"]
            if s.last_point_at is None or p["ts"] > s.last_point_at:
                if by_session.get(s.id) is None or p["ts"] > by_session[s.id]:
                    by_session[s.id] = p["ts"]
        for sid, ts in by_session.items():
            PhleboTrackingSession.objects.filter(id=sid).update(last_point_at=ts)
        if should_before and fresh:
            process_geofence(ctx, fresh)

    # The batch may have ended the last live visit (left after the sample).
    ctx = context_for(ctx.phlebo, now)
    sync_sessions(ctx)
    lazy_purge()
    should, reason = ctx.evaluate()
    return {
        "accepted": len(rows),
        "skipped": skipped,   # already stored (re-sent backlog)
        "rejected": sum(rejected.values()),
        "rejected_by_reason": rejected,
        "stop": not should,
        "reason": reason or None,
        "stop_reason": ctx.stop_reason(),
        "stop_text": ctx.stop_text(ctx.stop_reason()),
        "stage_bookings_left": len(ctx.stage) if ctx.enabled else 0,
        "hard_stop_at": iso(ctx.hard_stop) if ctx.enabled and ctx.stage else None,
        "tracking_enabled": ctx.enabled,
        "_should_before": should_before,
    }


# ---------------------------------------------------------------------------
# Automatic arrival / leaving (no buttons; user decision 2027-01-01)
#   arrival, the first of:
#     a) 2 fixes within max(100 m, min(accuracy, 250 m)) of the pin;
#     b) standing still (speed < 1 m/s or < 30 m moved) >= 3 min within 250 m;
#     c) the phlebo's own sample / payment / document action on the booking
#        (record_action_arrival; the only source when there's no pin).
#   leaving: 2 fixes > 300 m after arrival (accuracy <= 100 m only).
#   prepaid end: leaving, arriving at another stop, 60 min after arrival, hard stop.
# ---------------------------------------------------------------------------
DWELL_RADIUS_M = 250
DWELL_MIN = timedelta(minutes=3)
DWELL_STILL_SPEED = 1.0    # m/s
DWELL_STILL_MOVE_M = 30
ARRIVE_MAX_M = 250


def arrive_radius(accuracy) -> int:
    return max(ARRIVE_M, min(int(accuracy or 0), ARRIVE_MAX_M))


def _is_still(p) -> bool:
    if p.get("speed") is not None and p["speed"] < DWELL_STILL_SPEED:
        return True
    moved = p.get("moved_m")
    return moved is None or moved < DWELL_STILL_MOVE_M


def _visit(ctx, stop):
    from bookings.models import PhleboVisit
    if stop.visit is None:
        stop.visit, _ = PhleboVisit.objects.get_or_create(booking=stop.booking, phlebo=ctx.phlebo, date=ctx.day)
    return stop.visit


def _arrive(ctx, stop, at, source, note):
    """Record arrival once, then end any prepaid visit the phlebo has moved on from."""
    from bookings.models import BookingActionTracker
    v = _visit(ctx, stop)
    if v.arrived_at:
        return False
    v.arrived_at, v.arrived_source = at, source
    v.save(update_fields=["arrived_at", "arrived_source"])
    BookingActionTracker.objects.create(
        booking=stop.booking, user=ctx.phlebo, action="phlebo_arrived",
        notes=f"Phlebo arrived at {hm(at)} ({note}).",
    )
    _end_prepaid_before(ctx, stop, at)
    return True


def _end_prepaid_before(ctx, arrived_stop, at):
    """Arriving at a stop ends prepaid visits already arrived at, or earlier in the day's order."""
    from bookings.models import BookingActionTracker
    for s in ctx.stage:
        if s is arrived_stop or s.kind not in ("prepaid", "phlebo"):
            continue
        v = s.visit
        if v is not None and (v.done_at or (v.left_at and v.arrived_at and v.left_at > v.arrived_at)):
            continue
        visited = v is not None and v.arrived_at and v.arrived_at <= at
        # Prepaid: visited, or earlier in the day's order. Phlebo stage: only
        # when actually visited (an unvisited one is still pending).
        if not (visited or (s.kind == "prepaid" and s.order_key < arrived_stop.order_key)):
            continue
        v = _visit(ctx, s)
        v.done_at = at
        v.save(update_fields=["done_at"])
        if s.kind == "prepaid":
            s.live, s.capped = False, "next_stop"
        if v.arrived_at:
            BookingActionTracker.objects.create(
                booking=s.booking, user=ctx.phlebo, action="phlebo_left",
                notes=f"Phlebo moved on to the next visit at {hm(at)}.",
            )


def process_geofence(ctx: DayContext, points):
    """Arrival (near / dwell) and leaving from a batch of fresh fixes, oldest first."""
    from bookings.models import BookingActionTracker

    usable = [p for p in points if "mocked" not in p["flags"] and "jump" not in p["flags"]
              and (p["accuracy"] is None or p["accuracy"] <= ARRIVE_MAX_M)]
    pinned = [s for s in ctx.stage if s.booking.address is not None and s.booking.address.latitude is not None]
    if not usable or not pinned:
        return
    for p in usable:
        precise = p["accuracy"] is None or p["accuracy"] <= LOW_ACCURACY_M
        dists = {id(s): distance_m(s.booking.address.latitude, s.booking.address.longitude, p["lat"], p["lng"])
                 for s in pinned if s.live}
        live_pinned = [s for s in pinned if s.live]
        if not live_pinned:
            return
        # Arrival only counts for the nearest pin of a visit not yet ended
        # (neighbours in one society; a finished visit next door).
        open_pinned = [s for s in live_pinned if not s.ended]
        nearest = min(open_pinned, key=lambda s: dists[id(s)]) if open_pinned else None
        for s in live_pinned:
            d = dists[id(s)]
            v = s.visit
            dirty = False
            if s is nearest and d <= DWELL_RADIUS_M:
                v = _visit(ctx, s)
                if d <= arrive_radius(p["accuracy"]):
                    v.near_count = min(v.near_count + 1, 1000)
                    dirty = True
                    if v.near_count >= 2:
                        _arrive(ctx, s, p["ts"], "geofence", "location")
                if _is_still(p):
                    if v.dwell_since is None:
                        v.dwell_since = p["ts"]
                    elif p["ts"] - v.dwell_since >= DWELL_MIN and not v.arrived_at:
                        _arrive(ctx, s, v.dwell_since, "dwell", "stopped near the address")
                else:
                    v.dwell_since = p["ts"]
                v.far_count, v.far_since = 0, None
                dirty = True
            elif d > LEAVE_M and precise:
                if v is None and s.kind != "sample_collected":
                    continue
                v = _visit(ctx, s)
                v.far_count = min(v.far_count + 1, 1000)
                if v.far_count == 1:
                    v.far_since = p["ts"]
                v.near_count, v.dwell_since = 0, None
                dirty = True
                if v.far_count >= 2 and not v.left_at:
                    if v.arrived_at and v.far_since and v.far_since > v.arrived_at:
                        v.left_at = p["ts"]
                        BookingActionTracker.objects.create(
                            booking=s.booking, user=ctx.phlebo, action="phlebo_left",
                            notes=f"Phlebo left the address at {hm(p['ts'])} (location).",
                        )
                    elif s.kind == "sample_collected" and s.sample_at and v.far_since and v.far_since >= s.sample_at:
                        v.left_at = p["ts"]
            elif v is not None and precise:
                v.near_count, v.far_count, v.far_since = 0, 0, None
                if s is not nearest or d > DWELL_RADIUS_M:
                    v.dwell_since = None
                dirty = True
            if dirty and v is not None:
                v.save(update_fields=["near_count", "far_count", "far_since", "dwell_since", "left_at"])


ACTION_ARRIVAL_TYPES = ("update_payment", "upload_document")


def record_action_arrival(phlebo, booking, action_type, new_status=None):
    """A phlebo's own action on a booking means they're at the door (arrival rule c)."""
    if not is_phlebo(phlebo):
        return
    if not (action_type in ACTION_ARRIVAL_TYPES
            or (action_type == "update_status" and new_status == "sample_collected")):
        return
    ctx = context_for(phlebo)
    stop = next((s for s in ctx.stops if s.booking.id == booking.id), None)
    if stop is None:
        return
    if not stop.live and stop.status not in ("sample_collected", "payment_collected"):
        return
    _arrive(ctx, stop, ctx.now, "action", "booking updated by the phlebo")


def note_reassigned(booking, old_phlebo_ids):
    """apply_update_agent: a today booking moved away from these phlebos."""
    from bookings.models import PhleboVisit
    day = today_ist()
    if booking.scheduled_date != day:
        return
    for pid in old_phlebo_ids:
        PhleboVisit.objects.update_or_create(
            booking=booking, phlebo_id=pid, date=day, defaults={"reassigned_at": now_utc()},
        )


# ---------------------------------------------------------------------------
# Viewers (6.1)
# ---------------------------------------------------------------------------
def phlebo_queryset():
    from django.contrib.auth import get_user_model
    return get_user_model().objects.filter(role__name=PHLEBO_ROLE, is_active=True).select_related("role")


def visible_phlebos(user):
    """Phlebos `user` may see on the tracker (Admin / view_all / phlebo_tracker: all)."""
    from users.permissions import has_crm_permission, is_staff_user
    if not is_staff_user(user) or is_phlebo(user):
        return phlebo_queryset().none()
    qs = phlebo_queryset()
    ids = user.get_assigned_users
    if ids is None or has_crm_permission(user, "phlebo_tracker"):
        return qs
    return qs.filter(id__in=ids)


def can_view_tracker(user) -> bool:
    return tracking_globally_enabled() and visible_phlebos(user).exists()


def log_view(viewer, kind, phlebo_id=None, booking=None, now=None):
    """PhleboViewLog, at most one row per viewer / subject / kind per 10 min."""
    from bookings.models import PhleboViewLog
    key = f"phlebo_view:{viewer.id}:{kind}:{phlebo_id or ''}:{booking.id if booking else ''}"
    if not cache.add(key, 1, int(VIEW_LOG_DEDUP.total_seconds())):
        return
    PhleboViewLog.objects.create(viewer=viewer, phlebo_id=phlebo_id, booking=booking, kind=kind)


# ---------------------------------------------------------------------------
# ETA band (S2)
# ---------------------------------------------------------------------------
def eta_text(distance: Optional[int]) -> Optional[str]:
    """"≈ 4.2 km · about 15–20 min (approx.)": straight line, road time x1.3 at 18 km/h."""
    if distance is None:
        return None
    if distance <= ARRIVE_M:
        return "At the address"
    km = f"≈ {distance / 1000:.1f} km" if distance >= 1000 else f"≈ {int(round(distance, -1))} m"
    minutes = distance * ROAD_FACTOR / 1000 / ETA_KMH * 60
    if minutes < 5:
        return f"{km} · under 5 min (approx.)"
    elif minutes <= 60:
        lo = int(minutes // 5 * 5)
        band = f"{lo}–{lo + 5} min"
    else:
        band = f"{minutes / 60:.1f} h".replace(".0 h", " h")
    return f"{km} · about {band} (approx.)"


# ---------------------------------------------------------------------------
# Retention (4)
# ---------------------------------------------------------------------------
def _batched_delete(qs, batch=PURGE_BATCH, max_batches=None) -> int:
    total = 0
    n = 0
    model = qs.model
    while True:
        ids = list(qs.values_list("pk", flat=True)[:batch])
        if not ids:
            break
        deleted, _ = model.objects.filter(pk__in=ids).delete()
        total += deleted
        n += 1
        if max_batches and n >= max_batches:
            break
    return total


def _purge_querysets(now):
    from bookings.models import (
        PhleboLocationPoint, PhleboNudge, PhleboTrackingOverride, PhleboTrackingSession,
        PhleboViewLog, PhleboVisit,
    )
    point_cut = now - timedelta(days=POINT_RETENTION_DAYS)
    rec_cut = now - timedelta(days=RECORD_RETENTION_DAYS)
    rec_day = today_ist(rec_cut)
    return {
        "points": PhleboLocationPoint.objects.filter(ts__lt=point_cut),
        "sessions": PhleboTrackingSession.objects.filter(started_at__lt=rec_cut),
        "nudges": PhleboNudge.objects.filter(sent_at__lt=rec_cut),
        "view_logs": PhleboViewLog.objects.filter(at__lt=rec_cut),
        "visits": PhleboVisit.objects.filter(date__lt=rec_day),
        "overrides": PhleboTrackingOverride.objects.filter(date__lt=rec_day),
    }


def _stale_open_sessions(now):
    from bookings.models import PhleboTrackingSession
    stale = now - SESSION_STALE
    return [s for s in PhleboTrackingSession.objects.filter(ended_at__isnull=True, started_at__lt=stale)
            if (s.last_point_at or s.started_at) < stale]


def purge_counts(now=None) -> dict:
    """What purge_old would do (dry run): counts only."""
    now = now or now_utc()
    out = {k: qs.count() for k, qs in _purge_querysets(now).items()}
    out["sessions_to_close"] = len(_stale_open_sessions(now))
    return out


def purge_old(now=None, max_batches=None) -> dict:
    now = now or now_utc()
    out = {k: _batched_delete(qs, max_batches=max_batches) for k, qs in _purge_querysets(now).items()}
    # Sessions nobody closed (phone died): close after 12 h without data.
    for sess in _stale_open_sessions(now):
        sess.ended_at, sess.end_reason = sess.last_point_at or sess.started_at, "stale_12h"
        sess.save(update_fields=["ended_at", "end_reason"])
    return out


def lazy_purge(now=None):
    """Fallback without a cron: at most once a day, on an upload."""
    now = now or now_utc()
    if not cache.add(f"phlebo_purge:{today_ist(now).isoformat()}", 1, 26 * 3600):
        return
    try:
        purge_old(now, max_batches=10)
    except Exception:  # never fail an upload because of housekeeping
        log.exception("phlebo lazy purge failed")
