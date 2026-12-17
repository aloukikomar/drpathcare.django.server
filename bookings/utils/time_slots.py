"""Time slot helpers (labels live in bookings.TimeSlot)."""
from datetime import time

from rest_framework.exceptions import ValidationError


def format_slot_time(t: time) -> str:
    """09:30 -> "9:30 AM", 12:00 -> "12:00 PM" (the legacy label format)."""
    hour = t.hour % 12 or 12
    suffix = "AM" if t.hour < 12 else "PM"
    return f"{hour}:{t.minute:02d} {suffix}"


def slot_label(start: time, end: time) -> str:
    return f"{format_slot_time(start)} - {format_slot_time(end)}"


def validate_time_slot(value, current=None):
    """
    Lenient server-side check for Booking.scheduled_time_slot.

    - unchanged value (== current) is accepted as-is, so old/custom slots on
      existing bookings never block an unrelated edit;
    - otherwise it must match a TimeSlot label, active OR inactive (old app
      builds still send the 1-hour labels);
    - else 400 {"scheduled_time_slot": "Unknown time slot."}.

    Returns the stripped value.
    """
    from bookings.models import TimeSlot

    if value is None:
        return value
    stripped = str(value).strip()
    if current is not None and stripped == str(current).strip():
        return current  # unchanged: keep exactly what is stored
    if stripped and TimeSlot.objects.filter(label=stripped).exists():
        return stripped
    raise ValidationError({"scheduled_time_slot": "Unknown time slot."})


# The 8 labels every booking used before slots moved to the DB. Must stay
# byte-for-byte identical to the stored data.
LEGACY_HOURLY_LABELS = [
    "5:00 AM - 6:00 AM",
    "6:00 AM - 7:00 AM",
    "7:00 AM - 8:00 AM",
    "8:00 AM - 9:00 AM",
    "9:00 AM - 10:00 AM",
    "10:00 AM - 11:00 AM",
    "11:00 AM - 12:00 PM",
    "12:00 PM - 1:00 PM",
]

# Seeded sets: (minutes per slot, active?). All cover 05:00-13:00.
SEED_SETS = [(30, True), (60, False), (15, False)]
SEED_DAY_START = time(5, 0)
SEED_DAY_END = time(13, 0)


def build_seed_slots():
    """
    [{label, start_time, end_time, duration_minutes, is_active, sort_order}]
    for the three seeded sets (16 x 30-min active, 8 x 1-hour inactive,
    32 x 15-min inactive), sort_order by start time then duration.
    """
    from datetime import date, datetime, timedelta

    rows = []
    for minutes, active in SEED_SETS:
        cur = datetime.combine(date.min, SEED_DAY_START)
        stop = datetime.combine(date.min, SEED_DAY_END)
        while cur < stop:
            nxt = cur + timedelta(minutes=minutes)
            rows.append({
                "label": slot_label(cur.time(), nxt.time()),
                "start_time": cur.time(),
                "end_time": nxt.time(),
                "duration_minutes": minutes,
                "is_active": active,
            })
            cur = nxt

    labels = [r["label"] for r in rows]
    assert len(labels) == len(set(labels)), "time slot label collision in seed"
    hourly = [r["label"] for r in rows if r["duration_minutes"] == 60]
    assert hourly == LEGACY_HOURLY_LABELS, hourly

    rows.sort(key=lambda r: (r["start_time"], r["duration_minutes"]))
    for i, r in enumerate(rows, start=1):
        r["sort_order"] = i * 10
    return rows
