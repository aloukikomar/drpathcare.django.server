from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db.models import Count, OuterRef, Q, Subquery, Sum
from django.db.models.functions import TruncDate, TruncHour, TruncMonth, TruncWeek
from django.utils import timezone
from rest_framework.views import APIView
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from bookings.models import Booking
from payments.models import AgentIncentive
from notifications.models import Enquiry
from bookings.utils.staff_scope import build_staff_options, display_name, resolve_staff_scope


# --------------------------------------------------
# DATE FILTER (BOOKINGS: created_at OR scheduled_date)
# --------------------------------------------------
def filter_booking_operational(qs, request):
    date_from = request.query_params.get("date_from")
    date_to = request.query_params.get("date_to")

    if not (date_from and date_to):
        return qs

    df = datetime.strptime(date_from, "%Y-%m-%d").date()
    dt = datetime.strptime(date_to, "%Y-%m-%d").date()

    return qs.filter(
        Q(created_at__date__range=(df, dt)) |
        Q(scheduled_date__range=(df, dt))
    )


# --------------------------------------------------
# DATE FILTER (created_at ONLY)
# --------------------------------------------------
def filter_created_only(qs, request):
    date_from = request.query_params.get("date_from")
    date_to = request.query_params.get("date_to")

    if not (date_from and date_to):
        return qs

    df = datetime.strptime(date_from, "%Y-%m-%d").date()
    dt = datetime.strptime(date_to, "%Y-%m-%d").date()

    return qs.filter(created_at__date__range=(df, dt))


# Statuses counted as "completed" revenue (payment collected or later).
# Assigning a Health Manager / Dietitian sets status to the role name
# ("health_manager", "dietitian" — see BookingViewSet update_agent), so those
# are the values actually stored. The old list had "health_manager_assigned",
# which matches nothing; the model's own choice is misspelt
# "health_manger_assigned". Keep the model choices too in case they're set.
REVENUE_COMPLETED_STATUSES = [
    "payment_collected",
    "sample_collected",
    "report_uploaded",
    "health_manager",
    "health_manger_assigned",
    "dietitian",
    "dietitian_assigned",
    "completed",
]


class DashboardAPIView(APIView):
    """
    GET /api/crm/dashboard/?date_from=&date_to=&staff_id=&scope=self|team

    Same response shape for every role. Bookings assigned to several people in
    the selected set are counted once (booking ids are selected first).
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        # Date filters use IST days (TIME_ZONE is UTC, so `__date` would
        # otherwise put 00:00-05:30 IST bookings on the previous day).
        with timezone.override(ZoneInfo("Asia/Kolkata")):
            return self._get(request)

    def _get(self, request):
        staff_scope = resolve_staff_scope(request.user, request.query_params)
        user_ids = staff_scope.user_ids  # None = everything

        # --------------------------------------------------
        # BASE QUERYSETS
        # --------------------------------------------------
        bookings_qs = Booking.objects.all()
        enquiries_qs = Enquiry.objects.filter(is_active=True)
        incentives_qs = AgentIncentive.objects.all()

        if user_ids is not None:
            # id subquery => each booking at most once, however many of the
            # selected users it is assigned to.
            bookings_qs = bookings_qs.filter(
                id__in=Booking.objects.filter(
                    assigned_users__in=user_ids
                ).values("id")
            )
            enquiries_qs = enquiries_qs.filter(agent_id__in=user_ids)
            incentives_qs = incentives_qs.filter(agent_id__in=user_ids)

        # --------------------------------------------------
        # DATE FILTERS
        # --------------------------------------------------
        bookings_qs = filter_booking_operational(bookings_qs, request)
        enquiries_qs = filter_created_only(enquiries_qs, request)
        incentives_qs = filter_created_only(incentives_qs, request)

        # --------------------------------------------------
        # STATUS PIE (one query); totals + revenue derived from it
        # --------------------------------------------------
        rows = list(
            bookings_qs
            .order_by()
            .values("status")
            .annotate(count=Count("id"), amount=Sum("final_amount"))
            .order_by("status")
        )

        total_bookings = 0
        completed = Decimal("0.00")
        potential = Decimal("0.00")
        pie = []
        for row in rows:
            amount = row["amount"] or Decimal("0.00")
            total_bookings += row["count"]
            status = row["status"]
            if status != "cancelled":
                if status in REVENUE_COMPLETED_STATUSES:
                    completed += amount
                elif status != "open":
                    potential += amount
            pie.append({
                "status": status,
                "count": row["count"],
                "amount": float(amount),
            })

        total_incentive = (
            incentives_qs.aggregate(total=Sum("amount"))["total"]
            or Decimal("0.00")
        )

        return Response({
            "total_bookings": total_bookings,
            "booking_status_pie": pie,
            "revenue": {
                "completed": float(completed),
                "potential": float(potential),
            },
            "pending_enquiries": enquiries_qs.count(),
            "total_incentive": float(total_incentive),
            "filter": staff_scope.as_filter_dict(),
        })


class DashboardStaffOptionsAPIView(APIView):
    """GET /api/crm/dashboard/staff-options/"""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response(build_staff_options(request.user))


# --------------------------------------------------
# CHARTS: trend over time + per-agent breakdown
# --------------------------------------------------
IST = ZoneInfo("Asia/Kolkata")

# Roles that "own" a booking commercially. Every booking has at most one
# assignee with one of these roles; operational roles (phlebo, report
# uploader, root manager, health manager, ...) are assigned too but are not
# the booking's agent.
SALES_ROLES = ["Agent", "Team Lead", "Manager", "Admin", "Super Manager"]

# Display order for the stacked status segments (pipeline order); any other
# stored value is appended after these.
STATUS_ORDER = [
    "open", "rescheduled", "verified", "root_manager", "phlebo",
    "sample_collected", "payment_collected", "report_uploaded",
    "health_manager", "dietitian", "completed", "cancelled",
]


def _empty_bucket():
    return {"total": 0, "amount": 0.0, "statuses": {}}


def _merge(dst, src):
    dst["total"] += src["total"]
    dst["amount"] += src["amount"]
    for status, v in src["statuses"].items():
        st = dst["statuses"].setdefault(status, {"count": 0, "amount": 0.0})
        st["count"] += v["count"]
        st["amount"] += v["amount"]


TEAM_LEAD_ROLE = "Team Lead"


def _team_lead_of(uid, staff):
    """Nearest Team Lead at or above `uid` in the current hierarchy, or None."""
    seen = set()
    while uid is not None and uid not in seen:
        seen.add(uid)
        info = staff.get(uid)
        if info is None:
            return None
        if info["role"] == TEAM_LEAD_ROLE:
            return uid
        uid = info["parent_id"]
    return None


def _add(bucket, status, count, amount):
    amount = float(amount or 0)
    bucket["total"] += count
    bucket["amount"] += amount
    st = bucket["statuses"].setdefault(status, {"count": 0, "amount": 0.0})
    st["count"] += count
    st["amount"] += amount


class DashboardChartsAPIView(APIView):
    """
    GET /api/crm/dashboard/charts/?date_from=&date_to=&staff_id=&scope=

    Same filters as /crm/dashboard/ (dates are IST days).

    by_agent: the bookings counted in Total Bookings, split by the sales
      person assigned to each (one per booking) and by booking status
      (`statuses`: {status: {count, amount}}). Bars add up to the total;
      bookings with no sales assignee (e.g. created by a Health Manager) are
      returned as `unassigned`; the CRM labels them "Non-agent".
    by_team: the same, grouped by each agent's Team Lead (nearest Team Lead
      above them in the current hierarchy; a Team Lead's own bookings count
      for their team). Agents with no Team Lead above them -> "No team lead".
    trend: bookings *created* in the range, per hour (1 day), day (<= 62
      days), week (<= 1 year) or month. Bookings that only fall in the range
      because of their scheduled date are reported as `scheduled_only`.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        with timezone.override(IST):
            return self._get(request)

    def _get(self, request):
        staff_scope = resolve_staff_scope(request.user, request.query_params)
        user_ids = staff_scope.user_ids

        qs = Booking.objects.all()
        if user_ids is not None:
            qs = qs.filter(id__in=Booking.objects.filter(assigned_users__in=user_ids).values("id"))
        qs = filter_booking_operational(qs, request)

        today = timezone.localdate()
        try:
            df = datetime.strptime(request.query_params.get("date_from") or "", "%Y-%m-%d").date()
            dt = datetime.strptime(request.query_params.get("date_to") or "", "%Y-%m-%d").date()
        except ValueError:
            df = dt = None

        # ---------------- by agent ----------------
        # One sales person per booking: the first one assigned (a handful of
        # old bookings have two). Null = unassigned.
        Through = Booking.assigned_users.through
        first_sales = (
            Through.objects.filter(booking_id=OuterRef("pk"), user__role__name__in=SALES_ROLES)
            .order_by("id").values("user_id")[:1]
        )
        agents = {}
        unassigned = _empty_bucket()
        for row in (
            qs.annotate(agent_id=Subquery(first_sales))
            .order_by().values("agent_id", "status")
            .annotate(n=Count("id"), amt=Sum("final_amount"))
        ):
            if row["agent_id"] is None:
                bucket = unassigned
            else:
                bucket = agents.setdefault(row["agent_id"], _empty_bucket())
            _add(bucket, row["status"], row["n"], row["amt"])

        User = get_user_model()
        people = {
            u.id: u
            for u in User.objects.filter(id__in=agents.keys()).select_related("role")
            .only("id", "first_name", "last_name", "mobile", "is_active", "role__name")
        }
        selected = set(user_ids) if user_ids is not None else None
        rows = []
        for uid, b in agents.items():
            u = people.get(uid)
            rows.append({
                "id": uid,
                "name": display_name(u) if u else f"User {uid}",
                "role": u.role.name if u and u.role_id else None,
                "is_active": bool(u and u.is_active),
                # booking reached the selection through someone else on it
                # (e.g. a team phlebo) while the agent is outside the team
                "outside_selection": selected is not None and uid not in selected,
                **b,
            })
        rows.sort(key=lambda r: (-r["total"], r["name"].lower()))


        # ---------------- trend ----------------
        trend = {"granularity": "day", "points": [], "scheduled_only": 0}
        if df and dt and df <= dt:
            days = (dt - df).days + 1
            if days == 1:
                gran, trunc = "hour", TruncHour
            elif days <= 62:
                gran, trunc = "day", TruncDate
            elif days <= 366:
                gran, trunc = "week", TruncWeek
            else:
                gran, trunc = "month", TruncMonth

            created = qs.filter(created_at__date__range=(df, dt))
            per = {}
            for row in (
                created.annotate(b=trunc("created_at", tzinfo=IST) if trunc is not TruncDate else trunc("created_at"))
                .order_by().values("b", "status")
                .annotate(n=Count("id"), amt=Sum("final_amount"))
            ):
                b = row["b"]
                key = b.astimezone(IST).replace(tzinfo=None) if isinstance(b, datetime) else b
                if isinstance(key, datetime) and gran != "hour":
                    key = key.date()
                _add(per.setdefault(key, _empty_bucket()), row["status"], row["n"], row["amt"])

            # every bucket in the range, zero-filled
            keys = []
            if gran == "hour":
                start = datetime(df.year, df.month, df.day)
                last_hour = 23 if df != today else timezone.localtime().hour
                keys = [start + timedelta(hours=h) for h in range(last_hour + 1)]
            elif gran == "day":
                keys = [df + timedelta(days=i) for i in range(days)]
            elif gran == "week":
                k = df - timedelta(days=df.weekday())
                while k <= dt:
                    keys.append(k)
                    k += timedelta(days=7)
            else:
                k = df.replace(day=1)
                while k <= dt:
                    keys.append(k)
                    k = (k.replace(day=28) + timedelta(days=4)).replace(day=1)

            for k in keys:
                trend["points"].append({"bucket": k.isoformat(), **per.get(k, _empty_bucket())})
            trend["granularity"] = gran
            trend["scheduled_only"] = qs.count() - created.count()

        # ---------------- by team (Team Lead) ----------------
        staff = {
            u["id"]: {"parent_id": u["parent_id"], "role": u["role__name"]}
            for u in User.objects.filter(role__isnull=False).values("id", "parent_id", "role__name")
        }
        teams = {}
        for r in rows:
            tl = _team_lead_of(r["id"], staff)
            t = teams.setdefault(tl, {**_empty_bucket(), "agents": 0})
            _merge(t, r)
            t["agents"] += 1
        tl_people = {
            u.id: u for u in User.objects.filter(id__in=[k for k in teams if k is not None])
            .only("id", "first_name", "last_name", "mobile", "is_active")
        }
        by_team = []
        for tl, b in teams.items():
            u = tl_people.get(tl)
            by_team.append({
                "id": tl,
                "name": display_name(u) if u else "No team lead",
                "role": TEAM_LEAD_ROLE if u else None,
                "is_active": bool(u and u.is_active),
                **b,
            })
        # real teams by size first, "No team lead" last
        by_team.sort(key=lambda r: (r["id"] is None, -r["amount"], r["name"].lower()))

        seen = set(unassigned["statuses"])
        for r in rows:
            seen.update(r["statuses"])
        statuses = [x for x in STATUS_ORDER if x in seen] + sorted(seen - set(STATUS_ORDER))

        return Response({
            "statuses": statuses,
            "by_agent": rows,
            "by_team": by_team,
            "unassigned": unassigned if unassigned["total"] else None,
            "trend": trend,
            "filter": staff_scope.as_filter_dict(),
        })
