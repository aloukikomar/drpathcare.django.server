# bookings/apis_crm.py
from rest_framework import viewsets, permissions, filters
from drpathcare.pagination import StandardResultsSetPagination
from bookings.models import BookingActionTracker
from bookings.serializers import BookingActionTrackerListSerializer
from bookings.utils.staff_scope import (
    parse_int,
    check_staff_visible,
    is_view_all,
    resolve_staff_scope,
)


class BookingActionTrackerCRMViewSet(viewsets.ReadOnlyModelViewSet):
    """
    Fast CRM listing for booking action logs.
    Supports:
    - Filtering by booking
    - Search by notes and booking ref_id
    - Ordering by created_at (default)
    - staff_id + scope (self|team): actions by that person / their team
      (403 if outside the viewer's visible set, 400 on bad params)
    - legacy user=<id>: actions by exactly that user (403 if not visible)
    """
    queryset = BookingActionTracker.objects.select_related("booking", "user", "user__role")
    serializer_class = BookingActionTrackerListSerializer
    permission_classes = [permissions.IsAuthenticated]
    pagination_class = StandardResultsSetPagination
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]

    search_fields = [
        "notes",
        "booking__ref_id",
        "user__first_name",
        "user__last_name",
        "user__mobile",
    ]
    ordering_fields = ["created_at", "action"]

    def get_queryset(self):
        qs = super().get_queryset()

        if not self.request.user.role:
            return BookingActionTracker.objects.none()

        params = self.request.query_params
        booking_id = params.get("booking")
        user_id = params.get("user")
        staff_id = params.get("staff_id")

        if booking_id:
            qs = qs.filter(booking_id=booking_id)

        if staff_id not in (None, ""):
            staff_scope = resolve_staff_scope(self.request.user, params)
            qs = qs.filter(user_id__in=staff_scope.user_ids)
        elif user_id not in (None, ""):
            uid = parse_int(user_id, "user")
            # view_all viewers keep the old unrestricted behaviour (any user,
            # incl. customers); others may only ask for users in their tree.
            if not is_view_all(self.request.user):
                check_staff_visible(self.request.user, uid)
            qs = qs.filter(user_id=uid)

        return qs.order_by("-created_at")
