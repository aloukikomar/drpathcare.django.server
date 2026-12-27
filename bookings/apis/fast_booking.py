from users.permissions import IsAdminRole, IsStaffUser, is_admin_user
from datetime import timedelta
from bookings.utils.dates import BOOKING_DATE_FIELDS, booking_date_in, today_ist
from rest_framework.exceptions import ValidationError
from rest_framework import viewsets, permissions, filters
from drpathcare.pagination import StandardResultsSetPagination
from bookings.models import Booking
from bookings.models.booking_tracker import BookingActionTracker
from bookings.serializers import BookingFastListSerializer
from django.conf import settings
from datetime import datetime
from django.db.models import Count, Exists, IntegerField, OuterRef, Prefetch, Subquery
from django.db.models.functions import Coalesce
from django.utils.timezone import make_aware
from rest_framework.decorators import action
from rest_framework.response import Response
from bookings.utils.export import generate_booking_excel_and_email
from bookings.utils.staff_scope import resolve_staff_scope, staff_bookings_q

# Bookings not yet collected (follow-up calls only make sense for these).
# Values as stored: role-derived statuses come from agent assignment.
PRE_COLLECTION_STATUSES = ["open", "rescheduled", "verified", "root_manager", "phlebo"]

FOLLOW_UP_VALUES = ("today", "tomorrow", "overdue")


def follow_up_filter(qs, value, today=None):
    """follow_up=today|tomorrow|overdue (overdue = last 7 days), not-yet-collected only."""
    today = today or today_ist()
    if value == "today":
        qs = qs.filter(follow_up_date=today)
    elif value == "tomorrow":
        qs = qs.filter(follow_up_date=today + timedelta(days=1))
    elif value == "overdue":
        qs = qs.filter(follow_up_date__range=(today - timedelta(days=7), today - timedelta(days=1)))
    else:
        raise ValidationError({"follow_up": "Use today, tomorrow or overdue."})
    return qs.filter(status__in=PRE_COLLECTION_STATUSES)


def _assigned_to(user_ids):
    """Bookings assigned to any of `user_ids`, as an id subquery (no JOIN, so no DISTINCT needed)."""
    return Booking.objects.filter(assigned_users__in=user_ids).values("id")


def _related_count(related_name, **extra_filter):
    """Per-row COUNT of a reverse FK as a correlated subquery — evaluated only for
    the rows on the page, instead of JOIN + GROUP BY over every booking.
    `extra_filter` narrows the counted rows (e.g. is_active=True)."""
    field = Booking._meta.get_field(related_name)
    model, fk = field.related_model, field.field.name
    sub = (
        model.objects.filter(**{fk: OuterRef("pk")}, **extra_filter)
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
    permission_classes = [IsStaffUser]
    pagination_class = StandardResultsSetPagination
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]

    search_fields = [
        "ref_id",
        "user__first_name",
        "user__last_name",
        "user__mobile",
    ]
    ordering_fields = ["created_at","scheduled_date","follow_up_date","initial_amount", "final_amount", "status","payment_status","address__location__city","user__first_name"]

    

    def filtered_bookings(self, params, *, include_location: bool = True, date_field: str | None = None):
        """
        Bookings visible to the requester with the list's filters applied
        (status, payment, user, staff/team, incentive, date range, and - unless
        include_location=False - state/city). Shared by the list, the export
        and the state/city dropdown counts so they always agree.
        Caller checks that the requester has a CRM role.
        """
        user = self.request.user
        # Admin soft delete: active bookings only, unless an Admin asks for
        # active=inactive (then ONLY inactive ones). Non-Admins: param ignored.
        # One choke point for list, date-counts, locations, export, follow-up.
        if (params.get("active") or "").strip().lower() == "inactive" and is_admin_user(user):
            qs = Booking.objects.filter(is_active=False)
        else:
            qs = Booking.objects.filter(is_active=True)

        # ----------------------------------
        # Query params
        # ----------------------------------
        status_param = params.get("status")
        payment_status_param = params.get("payment_status")
        user_param = params.get("user")
        incentive = params.get("incentive")

        date_from = params.get("date_from")
        date_to = params.get("date_to")
        follow_up = (params.get("follow_up") or "").strip().lower()
        if date_field is None:
            date_field = (params.get("date_field") or "all").strip().lower()
        if date_field not in BOOKING_DATE_FIELDS:
            raise ValidationError({"date_field": "Use all, follow_up, created or scheduled."})

        assigned_ids = user.get_assigned_users
        if assigned_ids is not None and user.role_id:
            # Same own + team set as the geo "stack" (PLAN_geo_location.md
            # 3.2): reuse it for geo_can_edit instead of walking the tree again.
            from users.services.geo import seed_stack
            seed_stack(self.request, assigned_ids)

        # ----------------------------------
        # Standard filters
        # ----------------------------------
        if status_param:
            qs = qs.filter(status=status_param)
        
        # Address-level filters (case-insensitive exact match on the booking's address)
        state_param = (params.get("state") or "").strip() if include_location else ""
        city_param = (params.get("city") or "").strip() if include_location else ""
        if state_param:
            qs = qs.filter(address__location__state__iexact=state_param)
        if city_param:
            qs = qs.filter(address__location__city__iexact=city_param)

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
        if params.get("staff_id") or params.get("scope"):
            # Team: assigned to anyone in the team; Self: assigned to the
            # person and to nobody below them.
            staff_scope = resolve_staff_scope(user, params, default_to_viewer_team=False)
            qs = qs.filter(staff_bookings_q(staff_scope))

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
        # Follow-up filter (today | tomorrow | overdue). While it's set the
        # date range is ignored (the follow-up date is the range).
        # ----------------------------------
        if follow_up:
            return follow_up_filter(qs, follow_up)

        # ----------------------------------
        # ✅ DATE RANGE FILTER - date_field picks which date it applies to:
        # all (default: made, visit or follow-up date), created, scheduled, follow_up
        # ----------------------------------
        if date_from and date_to:
            df = datetime.strptime(date_from, "%Y-%m-%d").date()
            dt = datetime.strptime(date_to, "%Y-%m-%d").date()

            qs = qs.filter(booking_date_in(df, dt, date_field))
        return qs

    def get_queryset(self):
        user = self.request.user

        # ----------------------------------
        # CRM-only access
        # ----------------------------------
        if not user.role:
            return Booking.objects.none()

        qs = self.filtered_bookings(self.request.query_params)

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
            .select_related("user", "address", "address__location", "deactivated_by")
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
                document_count=_related_count("documents", is_active=True),
                total_tests=_related_count("items"),
            )
            .order_by("-created_at")
        )

    @action(detail=False, methods=["get"], url_path="date-counts")
    def date_counts(self, request):
        """
        Count per date tab for the current list filters (same params as the
        list; date_field itself is ignored): {"all", "follow_up", "created", "scheduled"}.
        """
        if not request.user.role:
            return Response({k: 0 for k in BOOKING_DATE_FIELDS})
        out = {}
        for key in BOOKING_DATE_FIELDS:
            qs = self.filtered_bookings(request.query_params, date_field=key)
            out[key] = filters.SearchFilter().filter_queryset(request, qs, self).count()
        return Response(out)

    @action(detail=False, methods=["get"], url_path="locations")
    def locations(self, request):
        """
        States and cities in the bookings matching the current list filters (same
        params as the list), for the filter dropdowns:
        {"states": [{"state", "count"}], "cities": [{"city", "state", "count"}]}.
        Options with no matching bookings are not returned.
        """
        user = request.user
        if not user.role:
            return Response({"states": [], "cities": []})
        # Same filters as the list (dates, staff/team, status, payment, search…),
        # except state/city themselves, so each option's count is exactly what
        # the list shows when that option is picked.
        qs = self.filtered_bookings(request.query_params, include_location=False)
        qs = filters.SearchFilter().filter_queryset(request, qs, self)
        rows = (
            qs.exclude(address__location__isnull=True)
            .values("address__location__state", "address__location__city")
            .annotate(n=Count("id"))
            .order_by()
        )
        states: dict[str, int] = {}
        cities: dict[tuple[str, str], int] = {}
        for r in rows:
            state = (r["address__location__state"] or "").strip()
            city = (r["address__location__city"] or "").strip()
            if state:
                states[state.upper()] = states.get(state.upper(), 0) + r["n"]
            if city:
                key = (city.upper(), state.upper())
                cities[key] = cities.get(key, 0) + r["n"]
        return Response({
            "states": [{"state": s_, "count": n} for s_, n in sorted(states.items())],
            "cities": [{"city": c, "state": st, "count": n} for (c, st), n in sorted(cities.items())],
        })

    @action(detail=False, methods=['get'], permission_classes=[IsAdminRole])
    def export(self, request):
        # Admin only (the sheet carries full mobile numbers): the request is
        # passed so the serializer shows the Admin full numbers.
        # get_queryset() already carries everything the serializer needs
        # (see the select_related/prefetch_related above).
        queryset = self.get_queryset()

        user_email = request.user.email
        generate_booking_excel_and_email(
            queryset, # Safety cap
            user_email, 
            self.get_serializer_class(),
            context=self.get_serializer_context(),
        )
        
        return Response({"message": "Check your email in a few minutes!"})