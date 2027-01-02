"""
Lead pushes to the staff app (PLAN_mobile_leads_dashboard.md BE-2 / BE-3).

- notify_assigned(): "New lead assigned" to the new owner (create with an
  owner, assign/, from-enquiry). Not when the caller assigns it to
  themselves, not when the owner is unchanged. Behind LEAD_PUSH_ENABLED.
- send_due_reminders() / maybe_tick(): "Follow-up due" to the owner of an
  open lead at next_follow_up_at (minus LEAD_REMINDER_LEAD_MINUTES), once per
  follow-up time. Behind LEAD_REMINDERS_ENABLED.

Both go through the existing Expo sender
(notifications.utils.push_service.send_expo_push_notification), after
commit, and never break the request. Bodies carry the lead's first name, its
source and the follow-up time: never a mobile number.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.db import connection, transaction
from django.db.models import F, Q
from django.utils import timezone

from bookings.utils.dates import IST

from .constants import OPEN_STATUSES, SOURCE_CHOICES

log = logging.getLogger("leads.push")

SOURCE_LABELS = dict(SOURCE_CHOICES)
ASSIGN_DEDUPE_SECONDS = 120
TICK_LOCK_KEY = "lead_reminders:tick"
TICK_SECONDS = 60
RUN_LIMIT = 200  # reminders per tick (a backlog drains over the next ticks)


def _flag(name) -> bool:
    return bool(getattr(settings, name, False))


def first_name(lead) -> str:
    parts = (lead.name or "").split()
    return parts[0] if parts else "Lead"


def time_label(dt, now=None) -> str:
    """"5:30 PM" today, "Tomorrow 10:00 AM", else "3 Jan 10:00 AM" (IST)."""
    local = dt.astimezone(IST)
    today = (now or timezone.now()).astimezone(IST).date()
    clock = local.strftime("%I:%M %p").lstrip("0")
    if local.date() == today:
        return clock
    if local.date() == today + timedelta(days=1):
        return f"Tomorrow {clock}"
    return f"{local.day} {local.strftime('%b')} {clock}"


def _send(user_ids, title, body, extra):
    try:
        from notifications.utils.push_service import send_expo_push_notification
        send_expo_push_notification(user_ids=list(user_ids), title=title, body=body, extra_data=extra)
        return True
    except Exception:
        log.exception("lead push failed kind=%s lead=%s", extra.get("kind"), extra.get("lead_id"))
        return False


# ---------------------------------------------------------------------------
# BE-2: assignment
# ---------------------------------------------------------------------------
def assigned_payload(lead):
    body = f"{first_name(lead)} · {SOURCE_LABELS.get(lead.source, lead.source or 'Other')}"
    if lead.next_follow_up_at:
        body += f" · follow-up {time_label(lead.next_follow_up_at)}"
    return "New lead assigned", body, {"kind": "lead_assigned", "lead_id": lead.pk}


def notify_assigned(lead, by_user):
    """Queue the push to the new owner (after commit)."""
    if not _flag("LEAD_PUSH_ENABLED"):
        return
    owner_id = lead.assigned_to_id
    if not owner_id or (by_user is not None and owner_id == getattr(by_user, "pk", None)):
        return
    title, body, extra = assigned_payload(lead)
    stamp = lead.assigned_at.isoformat() if lead.assigned_at else ""
    key = f"lead_assigned_push:{lead.pk}:{owner_id}:{stamp}"

    def push():
        # One push per (lead, owner, assignment), even on a repeated commit hook.
        if not cache.add(key, 1, ASSIGN_DEDUPE_SECONDS):
            return
        _send([owner_id], title, body, extra)

    transaction.on_commit(push)


# ---------------------------------------------------------------------------
# BE-3: follow-up reminders
# ---------------------------------------------------------------------------
def _cfg(name, default):
    return getattr(settings, name, default)


def in_quiet_hours(now) -> bool:
    start, end = _cfg("LEAD_REMINDER_QUIET_START", 21), _cfg("LEAD_REMINDER_QUIET_END", 8)
    hour = now.astimezone(IST).hour
    if start == end:
        return False
    return hour >= start or hour < end if start > end else start <= hour < end


def due_queryset(now):
    from .models import Lead
    ahead = timedelta(minutes=_cfg("LEAD_REMINDER_LEAD_MINUTES", 10))
    catchup = timedelta(hours=_cfg("LEAD_REMINDER_CATCHUP_HOURS", 2))
    return (
        Lead.objects.filter(
            status__in=OPEN_STATUSES,
            next_follow_up_at__isnull=False,
            next_follow_up_at__lte=now + ahead,
            next_follow_up_at__gt=now - catchup,
        )
        .filter(Q(followup_reminded_for__isnull=True) | ~Q(followup_reminded_for=F("next_follow_up_at")))
        .order_by("next_follow_up_at", "id")
    )


def reminder_payload(lead, now=None):
    body = f"{first_name(lead)} · {time_label(lead.next_follow_up_at, now)}"
    return "Follow-up due", body, {"kind": "lead_followup_due", "lead_id": lead.pk}


def send_due_reminders(now=None, *, dry_run=False, force=False) -> dict:
    """
    Send every due reminder once. Each lead is claimed with a conditional
    UPDATE on its follow-up time, so a reminder goes out at most once per
    follow-up value even if two runs overlap. Returns counts.
    """
    from .models import Lead
    now = now or timezone.now()
    out = {"due": 0, "sent": 0, "skipped_quiet": False}
    if not (force or _flag("LEAD_REMINDERS_ENABLED")):
        return out
    if in_quiet_hours(now):
        out["skipped_quiet"] = True
        return out
    rows = list(due_queryset(now).values("id", "name", "next_follow_up_at", "assigned_to_id")[:RUN_LIMIT])
    out["due"] = len(rows)
    if dry_run:
        return out
    for row in rows:
        claimed = Lead.objects.filter(
            pk=row["id"], next_follow_up_at=row["next_follow_up_at"], status__in=OPEN_STATUSES,
        ).filter(
            Q(followup_reminded_for__isnull=True) | ~Q(followup_reminded_for=row["next_follow_up_at"])
        ).update(followup_reminded_for=row["next_follow_up_at"], followup_reminded_at=now)
        if not claimed or not row["assigned_to_id"]:
            continue
        lead = Lead(pk=row["id"], name=row["name"], next_follow_up_at=row["next_follow_up_at"])
        title, body, extra = reminder_payload(lead, now)
        if _send([row["assigned_to_id"]], title, body, extra):
            out["sent"] += 1
    if out["sent"]:
        log.info("lead follow-up reminders sent=%s due=%s", out["sent"], out["due"])
    return out


# In-process gate so most requests skip even the cache lookup.
_next_check = 0.0
_gate = threading.Lock()


def maybe_tick(now_monotonic=None) -> bool:
    """
    Called on authenticated API requests. At most once a minute across all
    workers (file-cache lock), the due reminders are sent in a background
    thread. Returns True when a run was started.
    """
    global _next_check
    if not _flag("LEAD_REMINDERS_ENABLED"):
        return False
    mono = time.monotonic() if now_monotonic is None else now_monotonic
    if mono < _next_check:
        return False
    with _gate:
        if mono < _next_check:
            return False
        _next_check = mono + TICK_SECONDS
    try:
        if not cache.add(TICK_LOCK_KEY, 1, TICK_SECONDS):
            return False
    except Exception:
        log.exception("lead reminder lock failed")
        return False
    threading.Thread(target=_run_tick, daemon=True).start()
    return True


def _run_tick():
    try:
        send_due_reminders()
    except Exception:
        log.exception("lead follow-up reminder tick failed")
    finally:
        connection.close()


def reset_tick_gate():
    """Tests: forget the in-process gate."""
    global _next_check
    _next_check = 0.0
