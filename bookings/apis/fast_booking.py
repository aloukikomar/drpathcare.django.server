from rest_framework import viewsets, permissions, filters
from drpathcare.pagination import StandardResultsSetPagination
from bookings.models import Booking
from bookings.models.booking_tracker import BookingActionTracker
from bookings.serializers import BookingFastListSerializer
from django.conf import settings
from datetime import datetime
from django.db.models import Count, Exists, IntegerField, OuterRef, Prefetch, Q, Subquery
from django.db.models.functions import Coalesce
from django.utils.timezone import make_aware
from rest_framework.decorators import action
from rest_framework.response import Response
from bookings.utils.export import generate_booking_excel_and_email
from bookings.utils.staff_scope import resolve_staff_scope

def _assigned_to(user_ids):
    """Bookings assigned to any of `user_ids`, as an id subquery (no JOIN, so no DISTINCT needed)."""
    return Booking.objects.filter(assigned_users__in=user_ids).values("id")


def _related_count(related_name):
    """Per-row COUNT of a reverse FK as a correlated subquery — evaluated only for
    the rows on the page, instead of JOIN + GROUP BY over every booking."""
    field = Booking._meta.get_field(related_name)
    model, fk = field.related_model, field.field.name
    sub = (
        model.objects.filter(**{fk: OuterRef("pk")})
        .order_by()
        .values(fk)
        .annotate(c=Count("pk"))
        .values("c")[:1]
    )
    return Coalesce(Subquery(sub, output_field=IntegerField()), 0)


class BookingFastListViewSet(viewsets.ReadOnlyModelViewSet):
    """
    Ultra-fast CRM listing endpoint.
    No nested data, minimal DB columns, optimized queries.
    """
    serializer_class = BookingFastListSerializer
    permission_classes = [permissions.IsAuthenticated]
    pagination_class = StandardResultsSetPagination
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]

    search_fields = [
        "ref_id",
        "user__first_name",
        "user__last_name",
        "user__mobile",
    ]
    ordering_fields = ["created_at","scheduled_date","initial_amount", "final_amount", "status","payment_status","address__location__city","user__first_name"]

    

    def get_queryset(self):
        user = self.request.user

        # ----------------------------------
        # CRM-only access
        # ----------------------------------
        if not user.role:
            return Booking.objects.none()

        qs = Booking.objects.all()

        # ----------------------------------
        # Query params
        # ----------------------------------
        status_param = self.request.query_params.get("status")
        payment_status_param = self.request.query_params.get("payment_status")
        user_param = self.request.query_params.get("user")
        incentive = self.request.query_params.get("incentive")

        date_from = self.request.query_params.get("date_from")
        date_to = self.request.query_params.get("date_to")

        assigned_ids = user.get_assigned_users

        # ----------------------------------
        # Standard filters
        # ----------------------------------
        if status_param:
            qs = qs.filter(status=status_param)
        
        if payment_status_param:
            qs = qs.filter(payment_status=payment_status_param)

        if user_param:
            qs = qs.filter(user_id=user_param)

        # ----------------------------------
        # Assigned users filter (ANY match)
        # ----------------------------------
        # print(assigned_ids)
        if assigned_ids:
            qs = qs.filter(id__in=_assigned_to(assigned_ids))

        # ----------------------------------
        # Staff filter (optional): staff_id + scope (self | team)
        # Same rules as the CRM dashboard: 400 on bad params, 403 when
        # staff_id is outside the requester's visible tree. Without
        # staff_id/scope the list behaves exactly as before.
        # ----------------------------------
        params = self.request.query_params
        if params.get("staff_id") or params.get("scope"):
            staff_scope = resolve_staff_scope(user, params, default_to_viewer_team=False)
            if staff_scope.user_ids is not None:
                qs = qs.filter(id__in=_assigned_to(staff_scope.user_ids))

        # ----------------------------------
        # Incentive filter
        # ----------------------------------
        if incentive is not None:
            incentive = incentive.lower()

            if incentive == "true":
                qs = qs.filter(~Exists(Booking.incentives.field.model.objects.filter(booking=OuterRef("pk"))))

            elif incentive == "false":
                qs = qs.filter(Exists(Booking.incentives.field.model.objects.filter(booking=OuterRef("pk"))))

        
        # ----------------------------------
        # ✅ DATE RANGE FILTER
        # Applies to created_at OR scheduled_date
        # ----------------------------------
        if date_from and date_to:
            df = datetime.strptime(date_from, "%Y-%m-%d").date()
            dt = datetime.strptime(date_to, "%Y-%m-%d").date()

            qs = qs.filter(
                Q(created_at__date__range=(df, dt)) |
                Q(scheduled_date__range=(df, dt))
            )
        # ----------------------------------
        # ⚡ SPEED OPTIMIZATION
        # ----------------------------------
        # NOTE: this previously only select_related("user"), while the
        # serializer also touches obj.address, obj.address.location,
        # obj.actions, obj.assigned_users (+ each one's .role), and
        # obj.items.count() per row - i.e. 5-8+ extra queries per booking
        # on a paginated list. select_related/prefetch_related below cover
        # all of those, and total_tests moves to an annotation alongside
        # the existing payment_count/document_count.
        return (
            qs
            # No .distinct(): every filter above is an id subquery / EXISTS, so
            # rows can't repeat, and ORDER BY created_at LIMIT n can use the index.
            .select_related("user", "address", "address__location")
            .prefetch_related(
                "assigned_users__role",
                Prefetch(
                    "actions",
                    queryset=BookingActionTracker.objects.select_related("user__role").order_by("created_at"),
                    to_attr="prefetched_actions",
                ),
            )
            .annotate(
                payment_count=_related_count("payments"),
                document_count=_related_count("documents"),
                total_tests=_related_count("items"),
            )
            .order_by("-created_at")
        )

    @action(detail=False, methods=['get'])
    def export(self, request):
        # get_queryset() already carries everything the serializer needs
        # (see the select_related/prefetch_related above).
        queryset = self.get_queryset()

        user_email = request.user.email
        generate_booking_excel_and_email(
            queryset, # Safety cap
            user_email, 
            self.get_serializer_class()
        )
        
        return Response({"message": "Check your email in a few minutes!"})