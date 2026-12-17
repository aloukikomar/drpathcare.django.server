"""Date-range helpers for CRM filters (dates are IST calendar days)."""
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.db.models import Q

IST = ZoneInfo("Asia/Kolkata")


def ist_day_bounds(df: date, dt: date):
    """[start, end) as aware datetimes covering IST days df..dt inclusive."""
    start = datetime.combine(df, time.min, tzinfo=IST)
    end = datetime.combine(dt + timedelta(days=1), time.min, tzinfo=IST)
    return start, end


def created_in(df: date, dt: date, field: str = "created_at") -> Q:
    """created_at within IST days df..dt.

    A plain range (not `__date`) so Postgres can use the created_at index;
    `created_at__date` casts every row and forces a sequential scan.
    """
    start, end = ist_day_bounds(df, dt)
    return Q(**{f"{field}__gte": start, f"{field}__lt": end})


def created_or_scheduled_in(df: date, dt: date) -> Q:
    """Booking date rule: created (IST) or scheduled within df..dt."""
    return created_in(df, dt) | Q(scheduled_date__range=(df, dt))


# Bookings-list date tabs: which booking date the date range applies to.
#   all       = made, visit or follow-up date in range (default)
#   created   = made in range        scheduled = visit in range
#   follow_up = follow-up call date in range
BOOKING_DATE_FIELDS = ("all", "follow_up", "created", "scheduled")


def booking_date_in(df: date, dt: date, date_field: str = "all") -> Q:
    if date_field == "created":
        return created_in(df, dt)
    if date_field == "scheduled":
        return Q(scheduled_date__range=(df, dt))
    if date_field == "follow_up":
        return Q(follow_up_date__range=(df, dt))
    return created_or_scheduled_in(df, dt) | Q(follow_up_date__range=(df, dt))


def today_ist(now=None) -> date:
    """Today's calendar date in IST."""
    from django.utils import timezone

    return (now or timezone.now()).astimezone(IST).date()


def default_follow_up(scheduled_date, set_on):
    """
    Default follow-up call date for a booking: the day before the visit,
    never before `set_on` (the day it's computed, IST) and never after the
    visit day. None when there's no visit date.
    """
    if not scheduled_date:
        return None
    return min(max(scheduled_date - timedelta(days=1), set_on), scheduled_date)


def backfill_follow_up_dates(booking_model, batch_size=1000):
    """
    Fill follow_up_date on bookings that have a scheduled_date but no
    follow-up yet, as if it had been set on the day each booking was created
    (IST). Used by migration 0021; works with the historical model.
    Returns the number of bookings updated.
    """
    qs = (
        booking_model.objects
        .filter(follow_up_date__isnull=True, scheduled_date__isnull=False)
        .only("id", "scheduled_date", "created_at", "follow_up_date")
        .order_by()
    )
    batch, total = [], 0
    for b in qs.iterator(chunk_size=batch_size):
        set_on = b.created_at.astimezone(IST).date() if b.created_at else b.scheduled_date
        b.follow_up_date = default_follow_up(b.scheduled_date, set_on)
        batch.append(b)
        if len(batch) >= batch_size:
            booking_model.objects.bulk_update(batch, ["follow_up_date"], batch_size=batch_size)
            total += len(batch)
            batch = []
    if batch:
        booking_model.objects.bulk_update(batch, ["follow_up_date"], batch_size=batch_size)
        total += len(batch)
    return total


def parse_request_date(value, field: str, message: str = "Valid date required.") -> date:
    """'YYYY-MM-DD' (or a date) from request data -> date, else 400 {field: message}."""
    from rest_framework.exceptions import ValidationError

    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    from django.utils.dateparse import parse_date

    try:
        parsed = parse_date(str(value).strip()) if value not in (None, "") else None
    except (TypeError, ValueError):
        parsed = None
    if parsed is None:
        raise ValidationError({field: message})
    return parsed
