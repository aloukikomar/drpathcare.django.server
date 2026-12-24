from users.permissions import IsStaffUser
import copy
from datetime import datetime, timedelta
from decimal import Decimal

from django.db.models import Count, F, OuterRef, Subquery, Sum
from django.db.models.functions import Coalesce
from django.db.models.functions import TruncDate, TruncHour, TruncMonth, TruncWeek
from django.utils import timezone
from rest_framework.views import APIView
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.exceptions import ValidationError

from bookings.models import Booking
from bookings.models.booking_tracker import BookingActionTracker
from payments.models import AgentIncentive
from notifications.models import Enquiry
from bookings.utils.dates import IST, created_in, created_or_scheduled_in
from bookings.utils.branch_attribution import (
    branch_depths, deepest_assignees, load_staff_tree, self_label, top_report_map,
)
from bookings.utils.staff_scope import (
    SCOPE_TEAM, build_staff_options, resolve_staff_scope, staff_bookings_q,
)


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

    return qs.filter(created_or_scheduled_in(df, dt))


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

    return qs.filter(created_in(df, dt))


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


def _date_range(request):
    """(df, dt) from date_from/date_to, or (None, None) when either is missing."""
    date_from = request.query_params.get("date_from")
    date_to = request.query_params.get("date_to")
    if not (date_from and date_to):
        return None, None
    return (
        datetime.strptime(date_from, "%Y-%m-%d").date(),
        datetime.strptime(date_to, "%Y-%m-%d").date(),
    )


def _booking_metrics(qs):
    """
    {total_bookings, booking_status_pie, revenue: {completed, potential}} for
    a booking queryset (one GROUP BY status query).
    completed = REVENUE_COMPLETED_STATUSES; potential = any other status
    except open and cancelled.
    """
    rows = list(
        qs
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
    return {
        "total_bookings": total_bookings,
        "booking_status_pie": pie,
        "revenue": {
            "completed": float(completed),
            "potential": float(potential),
        },
    }


class DashboardAPIView(APIView):
    """
    GET /api/crm/dashboard/?date_from=&date_to=&staff_id=&scope=self|team

    Same response shape for every role. Bookings assigned to several people in
    the selected set are counted once (booking ids are selected first).

    Top-level total_bookings / booking_status_pie / revenue count a booking
    if it was created OR is scheduled in the range (legacy, unchanged).
    by_date.created / by_date.scheduled give the same metrics by booking
    date only and by visit date only. Without dates all three are all-time.
    """
    permission_classes = [IsStaffUser]

    def get(self, request):
        staff_scope = resolve_staff_scope(request.user, request.query_params)
        user_ids = staff_scope.user_ids  # None = everything

        # --------------------------------------------------
        # BASE QUERYSETS
        # --------------------------------------------------
        # Team: assigned to anyone in the team; Self: assigned to the person
        # and nobody below them (id subqueries => each booking at most once).
        # Admin-deactivated (soft-deleted) bookings never count.
        bookings_qs = Booking.objects.filter(staff_bookings_q(staff_scope)).filter(is_active=True)
        enquiries_qs = Enquiry.objects.filter(is_active=True)
        incentives_qs = AgentIncentive.objects.exclude(booking__is_active=False)

        if user_ids is not None:
            enquiries_qs = enquiries_qs.filter(agent_id__in=user_ids)
            incentives_qs = incentives_qs.filter(agent_id__in=user_ids)

        # --------------------------------------------------
        # DATE FILTERS
        # --------------------------------------------------
        scoped_bookings = bookings_qs
        bookings_qs = filter_booking_operational(scoped_bookings, request)
        enquiries_qs = filter_created_only(enquiries_qs, request)
        incentives_qs = filter_created_only(incentives_qs, request)

        # Legacy (mixed: created OR scheduled in range). Kept unchanged for
        # the mobile app and claude_connector, which read these keys.
        legacy = _booking_metrics(bookings_qs)

        # Split: by booking (created) date and by visit (scheduled) date.
        df, dt = _date_range(request)
        if df and dt:
            by_created = _booking_metrics(scoped_bookings.filter(created_in(df, dt)))
            by_scheduled = _booking_metrics(scoped_bookings.filter(scheduled_date__range=(df, dt)))
        else:
            # No range: all three are the same all-time numbers.
            by_created, by_scheduled = copy.deepcopy(legacy), copy.deepcopy(legacy)

        total_incentive = (
            incentives_qs.aggregate(total=Sum("amount"))["total"]
            or Decimal("0.00")
        )

        return Response({
            # --- legacy keys (mobile app / claude_connector): do not change ---
            "total_bookings": legacy["total_bookings"],
            "booking_status_pie": legacy["booking_status_pie"],
            "revenue": legacy["revenue"],
            "pending_enquiries": enquiries_qs.count(),
            "total_incentive": float(total_incentive),
            "filter": staff_scope.as_filter_dict(),
            # --- additive ---
            "by_date": {
                "created": by_created,
                "scheduled": by_scheduled,
            },
        })


class DashboardStaffOptionsAPIView(APIView):
    """GET /api/crm/dashboard/staff-options/"""
    permission_classes = [IsStaffUser]

    def get(self, request):
        # ?for=leads: Leads visibility is own team for everyone but Admin
        # (leads.services.lead_team_ids), so offer only that team.
        for_leads = (request.query_params.get("for") or "").strip().lower() == "leads"
        role = getattr(request.user, "role", None)
        team_only = for_leads and not (role and role.name == "Admin")
        return Response(build_staff_options(request.user, team_only=team_only))


# --------------------------------------------------
# CHARTS: trend over time + per-agent breakdown
# --------------------------------------------------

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
      bookings with no sales assignee are credited to the staff member who
      created them (e.g. a Health Manager), else to the first staff member
      assigned; only bookings with no staff at all are `unassigned`.
    by_team: the same, grouped by each agent's Team Lead (nearest Team Lead
      above them in the current hierarchy; a Team Lead's own bookings count
      for their team). Agents with no Team Lead above them -> "No team lead";
      other roles (Health Manager, ...) -> one column per role.
    trend: bookings *created* in the range, per hour (1 day), day (<= 62
      days), week (<= 1 year) or month. Bookings that only fall in the range
      because of their scheduled date are reported as `scheduled_only`.

    date_basis (optional): created | scheduled. Without it everything above
    is unchanged ("mixed"). With it, by_agent / by_team / trend count only
    bookings created in the range, or only bookings whose visit date is in
    the range (trend then buckets on scheduled_date; a 1-day range gives one
    daily bucket), and scheduled_only is 0. Response echoes `date_basis`.

    by_report / by_member (additive): when staff_id is given, scope resolves
    to team and the person has staff under them. Each booking is credited to
    the deepest assignee from the person's branch; by_report groups those by
    the person's direct report (plus an `is_self` row for bookings not passed
    down), by_member lists them as they are (only when `member_view`, i.e.
    some direct report has staff under them). Otherwise both are null.
    """
    permission_classes = [IsStaffUser]

    def get(self, request):
        with timezone.override(IST):
            return self._get(request)

    def _get(self, request):
        staff_scope = resolve_staff_scope(request.user, request.query_params)
        user_ids = staff_scope.user_ids

        basis = (request.query_params.get("date_basis") or "").strip() or "mixed"
        if basis not in ("created", "scheduled", "mixed") or request.query_params.get("date_basis") == "mixed":
            raise ValidationError({"date_basis": "Use created or scheduled."})

        qs = Booking.objects.filter(staff_bookings_q(staff_scope)).filter(is_active=True)

        today = timezone.localdate()
        try:
            df = datetime.strptime(request.query_params.get("date_from") or "", "%Y-%m-%d").date()
            dt = datetime.strptime(request.query_params.get("date_to") or "", "%Y-%m-%d").date()
        except ValueError:
            df = dt = None

        if basis == "mixed":
            # Legacy: created OR scheduled in range (unchanged).
            qs = filter_booking_operational(qs, request)
        elif df and dt:
            if basis == "created":
                qs = qs.filter(created_in(df, dt))
            else:
                qs = qs.filter(scheduled_date__range=(df, dt))

        # ---------------- by agent ----------------
        # One person per booking: the first sales person assigned (a handful
        # of old bookings have two); if none, the staff member who created it
        # (e.g. a Health Manager); else the first staff member assigned.
        # Null = no staff at all. COALESCE only runs the later subqueries for
        # bookings without a sales person.
        Through = Booking.assigned_users.through
        first_sales = (
            Through.objects.filter(booking_id=OuterRef("pk"), user__role__name__in=SALES_ROLES)
            .order_by("id").values("user_id")[:1]
        )
        creator = (
            BookingActionTracker.objects.filter(
                booking_id=OuterRef("pk"), action="create", user__role__isnull=False
            ).order_by("created_at").values("user_id")[:1]
        )
        first_staff = (
            Through.objects.filter(booking_id=OuterRef("pk"), user__role__isnull=False)
            .order_by("id").values("user_id")[:1]
        )
        agents = {}
        unassigned = _empty_bucket()
        for row in (
            qs.annotate(agent_id=Coalesce(Subquery(first_sales), Subquery(creator), Subquery(first_staff)))
            .order_by().values("agent_id", "status")
            .annotate(n=Count("id"), amt=Sum("final_amount"))
        ):
            if row["agent_id"] is None:
                bucket = unassigned
            else:
                bucket = agents.setdefault(row["agent_id"], _empty_bucket())
            _add(bucket, row["status"], row["n"], row["amt"])

        # All staff in one query: names for the columns + the parent chain
        # for teams (a few hundred rows at most).
        staff = load_staff_tree()
        selected = set(user_ids) if user_ids is not None else None
        rows = []
        for uid, b in agents.items():
            u = staff.get(uid)
            rows.append({
                "id": uid,
                "name": u["name"] if u else f"User {uid}",
                "role": u["role"] if u else None,
                "is_active": bool(u and u["is_active"]),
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
            if days == 1 and basis != "scheduled":
                gran, trunc = "hour", TruncHour
            elif days == 1:
                # scheduled_date has no time of day: one daily bucket
                gran, trunc = "day", TruncDate
            elif days <= 62:
                gran, trunc = "day", TruncDate
            elif days <= 366:
                gran, trunc = "week", TruncWeek
            else:
                gran, trunc = "month", TruncMonth

            if basis == "scheduled":
                # bucket on the visit date (a DateField: no time zone)
                trend_qs = qs
                bucket = F("scheduled_date") if trunc is TruncDate else trunc("scheduled_date")
            else:
                trend_qs = qs.filter(created_in(df, dt)) if basis == "mixed" else qs
                bucket = trunc("created_at", tzinfo=IST) if trunc is not TruncDate else trunc("created_at")
            per = {}
            for row in (
                trend_qs.annotate(b=bucket)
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
            if basis == "mixed":
                in_range = sum(r["total"] for r in rows) + unassigned["total"]
                trend["scheduled_only"] = in_range - sum(p["total"] for p in per.values())

        # ---------------- by team (Team Lead) ----------------
        # sales people -> their Team Lead (id) or "No team lead" (None);
        # everyone else -> one column per role ("role:<name>")
        teams = {}
        for r in rows:
            if r["role"] in SALES_ROLES:
                key = _team_lead_of(r["id"], staff)
            else:
                key = f"role:{r['role'] or 'Staff'}"
            t = teams.setdefault(key, {**_empty_bucket(), "agents": 0})
            _merge(t, r)
            t["agents"] += 1
        by_team = []
        for key, b in teams.items():
            if isinstance(key, str):
                role = key[5:]
                by_team.append({"id": None, "name": role, "role": role, "is_active": True, **b})
                continue
            u = staff.get(key) if key is not None else None
            by_team.append({
                "id": key,
                "name": u["name"] if u else "No team lead",
                "role": TEAM_LEAD_ROLE if u else None,
                "is_active": bool(u and u["is_active"]),
                **b,
            })
        # real teams by size first, "No team lead" last
        by_team.sort(key=lambda r: (r["id"] is None, -r["amount"], r["name"].lower()))

        seen = set(unassigned["statuses"])
        for r in rows:
            seen.update(r["statuses"])
        statuses = [x for x in STATUS_ORDER if x in seen] + sorted(seen - set(STATUS_ORDER))

        by_report, by_member = self._by_report(request, staff_scope, qs, staff)

        return Response({
            "statuses": statuses,
            "by_agent": rows,
            "by_team": by_team,
            "unassigned": unassigned if unassigned["total"] else None,
            "trend": trend,
            "filter": staff_scope.as_filter_dict(),
            "date_basis": basis,
            # --- additive: only when a person with staff under them is picked
            # with scope=team; else null ---
            "by_report": by_report,
            "by_member": by_member,
        })

    @staticmethod
    def _by_report(request, staff_scope, qs, staff):
        """
        (by_report, by_member) for the selected person X, or (None, None).
        Each booking is credited to the deepest assignee from X's branch
        (see bookings.utils.branch_attribution); by_report rolls that person
        up to X's direct report, by_member doesn't. Two queries.
        """
        x = staff_scope.staff_id
        if (
            not (request.query_params.get("staff_id") or "").strip()
            or staff_scope.scope != SCOPE_TEAM
            or not staff_scope.descendant_ids
        ):
            return None, None

        depths = branch_depths(staff, x)
        report_of = top_report_map(staff, x)
        report_of[x] = x
        member_view = any(report_of[u] != u for u in report_of if u != x)

        booking_rows = list(qs.order_by().values_list("id", "status", "final_amount"))
        credited = deepest_assignees(qs, x, staff, depths)

        def group(key_of):
            # {(person, status): [count, Decimal amount]}
            acc = {}
            for booking_id, status, amount in booking_rows:
                uid = credited.get(booking_id)
                if uid is None:
                    continue  # nobody from the branch (not in a team queryset)
                a = acc.setdefault((key_of(uid), status), [0, Decimal("0.00")])
                a[0] += 1
                a[1] += amount or Decimal("0.00")
            buckets = {}
            for (uid, status), (n, amt) in acc.items():
                _add(buckets.setdefault(uid, _empty_bucket()), status, n, amt)
            return buckets

        def info(uid):
            u = staff.get(uid) or {}
            return {
                "id": uid,
                "name": self_label(staff, x) if uid == x else (u.get("name") or f"User {uid}"),
                "role": u.get("role"),
                "is_self": uid == x,
                "is_active": bool(u.get("is_active")),
            }

        def sort(rows):
            rows.sort(key=lambda r: (-r["total"], r["name"].lower()))
            return rows

        team_size = {}
        for uid, report in report_of.items():
            if uid not in (x, report):
                team_size[report] = team_size.get(report, 0) + 1

        report_rows = []
        for uid, b in group(lambda u: report_of[u]).items():
            row = info(uid)
            if uid != x:
                row["team_size"] = team_size.get(uid, 0)
            report_rows.append({**row, **b})

        x_info = staff.get(x) or {}
        by_report = {
            "root": {"id": x, "name": x_info.get("name") or f"User {x}", "role": x_info.get("role")},
            "member_view": member_view,
            "rows": sort(report_rows),
        }
        by_member = None
        if member_view:
            by_member = sort([{**info(uid), **b} for uid, b in group(lambda u: u).items()])
        return by_report, by_member
