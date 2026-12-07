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
