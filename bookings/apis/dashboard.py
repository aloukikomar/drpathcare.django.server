from datetime import datetime
from decimal import Decimal

from django.db.models import Count, Sum, Q
from rest_framework.views import APIView
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from bookings.models import Booking
from payments.models import AgentIncentive
from notifications.models import Enquiry
from bookings.utils.staff_scope import build_staff_options, resolve_staff_scope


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
