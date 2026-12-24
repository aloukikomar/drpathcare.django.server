"""
Status journal: records FROM -> TO for booking status / payment_status changes
on BookingActionTracker rows.

How it works:
- A post_save receiver on Booking (bookings.signals) calls `note_change`. It
  compares the pre_save `_old_*` values (fresh from the DB) with the saved
  values, honouring `update_fields`, and keeps the change on the instance as
  `_pending_status_change`. Several saves in one transaction merge: first
  `from`, last `to`.
- Any BookingActionTracker row created for that same booking instance in the
  same transaction claims the pending change (`claim`, called from
  BookingActionTracker.save()), so the view's own row carries from/to.
- A change nobody claimed gets one automatic "System" row at commit (`flush`).
- Paths that bypass save() (`.update()`) call `record_status_change` directly.

Views that change status AND write their own tracker row must run inside
transaction.atomic; otherwise on_commit runs immediately and the automatic
row would be written before the view's row (a duplicate).
"""
from django.db import transaction

TRACKED = (
    ("status", "from_status", "to_status"),
    ("payment_status", "from_payment_status", "to_payment_status"),
)
FIELD_NAMES = tuple(f for _, a, b in TRACKED for f in (a, b))

PENDING_ATTR = "_pending_status_change"
AUTO_NOTES = "Updated automatically"


def _real_changes(pending):
    """Pending dict -> {row_field: value} for tracked fields that really changed."""
    out = {}
    for _, from_f, to_f in TRACKED:
        if to_f not in pending:
            continue
        frm = pending.get(from_f) or ""
        to = pending.get(to_f) or ""
        if frm != to:
            out[from_f] = frm
            out[to_f] = to
    return out


def note_change(booking, created, update_fields):
    """post_save receiver body: remember this save's status / payment change."""
    if created:
        setattr(booking, PENDING_ATTR, {
            "to_status": booking.status or "",
            "to_payment_status": booking.payment_status or "",
            "_creation": True,
        })
        # Never auto-flushed; the commit only clears it so a later change on
        # this same instance (in a new transaction) is tracked normally.
        transaction.on_commit(lambda: flush(booking))
        return

    pending = getattr(booking, PENDING_ATTR, None)
    was_empty = not pending
    pending = dict(pending or {})
    changed = False
    for field, from_f, to_f in TRACKED:
        if update_fields is not None and field not in update_fields:
            continue
        old_attr = f"_old_{field}"
        if not hasattr(booking, old_attr):
            continue
        old = getattr(booking, old_attr) or ""
        new = getattr(booking, field) or ""
        if old == new:
            continue
        if to_f not in pending:
            pending[from_f] = old
        pending[to_f] = new
        changed = True

    if not changed:
        return
    setattr(booking, PENDING_ATTR, pending)
    if was_empty:
        transaction.on_commit(lambda: flush(booking))


def claim(tracker_row):
    """Copy the booking's pending change onto a tracker row being created."""
    if not tracker_row._state.adding:
        return
    if any(getattr(tracker_row, f) for f in FIELD_NAMES):
        return
    # Only the booking instance the row was created with; never hit the DB.
    booking = tracker_row._state.fields_cache.get("booking")
    if booking is None:
        return
    pending = getattr(booking, PENDING_ATTR, None)
    if not pending:
        return
    for k, v in _real_changes(pending).items():
        setattr(tracker_row, k, v)
    setattr(booking, PENDING_ATTR, None)


def flush(booking):
    """on_commit: write one automatic row for an unclaimed change."""
    pending = getattr(booking, PENDING_ATTR, None)
    setattr(booking, PENDING_ATTR, None)
    if not pending or pending.get("_creation"):
        return
    fields = _real_changes(pending)
    if not fields:
        return
    from bookings.models import BookingActionTracker

    BookingActionTracker.objects.create(
        booking_id=booking.pk,
        user=None,
        action="status_change" if "to_status" in fields else "payment_update",
        notes=AUTO_NOTES,
        **fields,
    )


def record_status_change(booking_id, *, from_status="", to_status="",
                         from_payment_status="", to_payment_status="",
                         notes, user=None):
    """Explicit row for paths that bypass save() (`.update()`). No-op without a real change."""
    fields = _real_changes({
        "from_status": from_status, "to_status": to_status,
        "from_payment_status": from_payment_status, "to_payment_status": to_payment_status,
    })
    if not fields:
        return None
    from bookings.models import BookingActionTracker

    return BookingActionTracker.objects.create(
        booking_id=booking_id,
        user=user,
        action="status_change" if "to_status" in fields else "payment_update",
        notes=notes,
        **fields,
    )
