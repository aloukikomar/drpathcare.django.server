"""Lead management API (LEADS_SPEC.md §4)."""
import uuid
from datetime import datetime

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.db.models import Case, Count, F, IntegerField, OuterRef, Prefetch, Q, Subquery, Value, When
from django.db.models.functions import Lower
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import filters, mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from bookings.utils.dates import created_in
from bookings.utils.staff_scope import display_name, resolve_staff_scope
from drpathcare.pagination import StandardResultsSetPagination
from users.utils import guard_mobile_write, mask_for, mask_mobile, mutable_copy, should_mask_mobile_for

from .constants import (
    ASSIGNER_ROLES,
    DELETE_ROLES,
    FOLLOW_UP_VIEWS,
    SALES_ROLES,
    STATUS_VALUES,
    VIEW_KEYS,
)
from .models import Lead, LeadActivity, LeadItem
from .permissions import IsLeadUser
from .push import notify_assigned
from .serializers import (
    ActivityCreateSerializer,
    LeadActivitySerializer,
    LeadDetailSerializer,
    LeadListSerializer,
    LeadWriteSerializer,
    PrepareConversionSerializer,
    StatusChangeSerializer,
    can_edit_lead_mobile,
)
from .services import (
    LeadError,
    assign_ref_id,
    assignable_staff_for,
    canonical_mobile,
    check_no_open_duplicate,
    closed_error,
    duplicate_payload,
    existing_payload,
    find_open_duplicate,
    follow_up_bounds,
    follow_up_q,
    is_leads_admin,
    item_keys,
    lead_numbers,
    link_customer_for,
    log_activity,
    mobile_variants,
    normalize_mobile,
    previous_leads_for,
    resolve_items,
    role_name,
    set_items,
    staff_ref,
    visible_leads_for,
)

User = get_user_model()

ORDERING_FIELDS = [
    "created_at", "next_follow_up_at", "name", "status", "estimated_value",
    "last_activity_at", "preferred_date",
]
PATCH_FORBIDDEN = ["status", "assigned_to", "next_follow_up_at", "booking", "customer"]
EDITABLE_FIELDS = [
    "name", "mobile", "alt_mobile", "email", "gender", "age", "source", "pincode", "city",
    "state", "address_line", "preferred_date", "preferred_time_slot", "remarks",
]


def annotate_lead_qs(qs):
    """Everything the list/detail serializers read, in a fixed number of queries."""
    latest = LeadActivity.objects.filter(lead=OuterRef("pk")).order_by("-created_at", "-id")
    return (
        qs.select_related(
            "assigned_to__role", "created_by__role", "converted_by__role", "booking", "customer",
        )
        .prefetch_related(
            Prefetch(
                "items",
                queryset=LeadItem.objects.select_related("lab_test", "package").order_by("id"),
            )
        )
        .annotate(
            last_kind=Subquery(latest.values("kind")[:1]),
            last_outcome=Subquery(latest.values("call_outcome")[:1]),
            last_notes=Subquery(latest.values("notes")[:1]),
        )
    )


def _parse_date(value, field):
    try:
        return datetime.strptime(str(value).strip(), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        raise ValidationError({field: ["Enter a date in YYYY-MM-DD format."]})


FOLLOW_UP_REQUIRED = "Set a follow-up date and time."


def required_follow_up(raw):
    """A new lead's follow-up: required, then the usual rules (validate_follow_up)."""
    from rest_framework import serializers as drf_serializers

    from .services import validate_follow_up

    if raw in (None, ""):
        raise ValidationError({"next_follow_up_at": [FOLLOW_UP_REQUIRED]})
    try:
        value = drf_serializers.DateTimeField().to_internal_value(raw)
    except drf_serializers.ValidationError as exc:
        raise ValidationError({"next_follow_up_at": list(exc.detail)})
    return validate_follow_up(value)


def conversion_prefill(request, lead, customer, patient) -> dict:
    """customer_detail, patient_detail, addresses, default_address_id, booking_prefill."""
    from lab.serializers import LabTestSerializer, PackageSerializer
    from users.models import Address
    from users.serializers import AddressSerializer, PatientSerializer, UserSerializer

    ctx = {"request": request}
    addresses = list(
        Address.objects.filter(user=customer)
        .select_related("user__role", "location", "geo_captured_by__role")
        .order_by("-is_default", "id")
    )
    patient_detail = PatientSerializer(patient, context=ctx).data
    items = []
    for i in lead.items.select_related("lab_test__category", "package__category", "package__image") \
            .prefetch_related("package__tests__category"):
        product = i.lab_test if i.product_type == "lab_test" else i.package
        if product is None:
            continue  # product removed since: the agent adds a replacement
        detail = (LabTestSerializer if i.product_type == "lab_test" else PackageSerializer)(product, context=ctx).data
        items.append({
            "product_type": i.product_type,
            "product_id": product.id,
            "patient": patient.id,
            "patient_detail": patient_detail,
            "base_price": detail.get("price"),
            "offer_price": detail.get("offer_price") if detail.get("offer_price") is not None else detail.get("price"),
            "lab_test_detail": detail if i.product_type == "lab_test" else None,
            "package_detail": detail if i.product_type == "lab_package" else None,
        })
    # Only a slot booking create accepts (a TimeSlot label, as
    # bookings.utils.time_slots.validate_time_slot checks); free text such as
    # "7-9 AM" goes to preferred_time_slot_note for the app to show as a hint.
    from bookings.models import TimeSlot
    raw_slot = (lead.preferred_time_slot or "").strip()
    slot_ok = bool(raw_slot) and TimeSlot.objects.filter(label=raw_slot).exists()
    return {
        "customer_detail": UserSerializer(customer, context=ctx).data,
        "patient_detail": patient_detail,
        "addresses": AddressSerializer(addresses, many=True, context=ctx).data,
        "default_address_id": addresses[0].id if addresses else None,
        "booking_prefill": {
            "items": items,
            "scheduled_date": lead.preferred_date.isoformat() if lead.preferred_date else None,
            "scheduled_time_slot": raw_slot if slot_ok else "",
            "preferred_time_slot_note": raw_slot if raw_slot and not slot_ok else None,
        },
    }


class LeadViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    permission_classes = [IsAuthenticated, IsLeadUser]
    pagination_class = StandardResultsSetPagination
    filter_backends = [filters.SearchFilter]
    search_fields = ["ref_id", "name", "mobile", "alt_mobile"]
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]

    # ------------------------------------------------------------------
    # plumbing
    # ------------------------------------------------------------------
    def handle_exception(self, exc):
        if isinstance(exc, LeadError):
            return Response(exc.payload, status=exc.status)
        return super().handle_exception(exc)

    def get_serializer_class(self):
        return LeadListSerializer if self.action == "list" else LeadDetailSerializer

    @property
    def bounds(self):
        """One `now` per request so list filters and follow_up_state agree."""
        if not hasattr(self, "_bounds"):
            self._bounds = follow_up_bounds()
        return self._bounds

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        ctx["bounds"] = self.bounds
        return ctx

    def get_queryset(self):
        if self.action == "list":
            qs = self.filtered_leads(self.request.query_params, with_view=True)
        else:
            qs = visible_leads_for(self.request.user)
        return annotate_lead_qs(qs)

    def detail_data(self, lead_id):
        lead = annotate_lead_qs(Lead.objects.filter(pk=lead_id)).get()
        return LeadDetailSerializer(lead, context=self.get_serializer_context()).data

    def get_lead(self):
        """Visible lead for {pk}, locked for update (404 outside visibility)."""
        qs = visible_leads_for(self.request.user)
        lead = get_object_or_404(qs, pk=self.kwargs["pk"])
        return Lead.objects.select_for_update().get(pk=lead.pk)

    # ------------------------------------------------------------------
    # list filters (§4.1)
    # ------------------------------------------------------------------
    def filtered_leads(self, params, *, with_view=False, include_location=True):
        user = self.request.user
        qs = visible_leads_for(user)

        if with_view:
            view = (params.get("view") or "open").strip()
            if view not in VIEW_KEYS:
                raise ValidationError({"view": ["Invalid view."]})
            qs = qs.filter(follow_up_q(view, self.bounds))

            raw_status = (params.get("status") or "").strip()
            if raw_status:
                statuses = [s.strip() for s in raw_status.split(",") if s.strip()]
                if any(s not in STATUS_VALUES for s in statuses):
                    raise ValidationError({"status": ["Invalid status."]})
                qs = qs.filter(status__in=statuses)

        source = (params.get("source") or "").strip()
        if source:
            qs = qs.filter(source=source)

        if include_location:
            state = (params.get("state") or "").strip()
            city = (params.get("city") or "").strip()
            if state:
                qs = qs.filter(state__iexact=state)
            if city:
                qs = qs.filter(city__iexact=city)

        created_from = params.get("created_from")
        created_to = params.get("created_to")
        if created_from or created_to:
            if not (created_from and created_to):
                raise ValidationError({"created_from": ["created_from and created_to are required together."]})
            df = _parse_date(created_from, "created_from")
            dt = _parse_date(created_to, "created_to")
            qs = qs.filter(created_in(df, dt))

        scope = resolve_staff_scope(user, params, default_to_viewer_team=False)
        if scope.user_ids is not None:
            qs = qs.filter(assigned_to_id__in=scope.user_ids)

        return filters.SearchFilter().filter_queryset(self.request, qs, self)

    def _ordering(self, params):
        view = (params.get("view") or "open").strip()
        order = []
        for raw in (params.get("ordering") or "").split(","):
            raw = raw.strip()
            desc = raw.startswith("-")
            name = raw.lstrip("-")
            if name not in ORDERING_FIELDS:
                continue
            if name == "next_follow_up_at":
                expr = F(name).desc(nulls_last=True) if desc else F(name).asc(nulls_last=True)
            else:
                expr = F(name).desc() if desc else F(name).asc()
            order.append(expr)
        if not order and view in FOLLOW_UP_VIEWS:
            order = [F("next_follow_up_at").asc(nulls_last=True)]
        return order + [F("created_at").desc(), F("id").desc()]

    def filter_queryset(self, queryset):
        # Filtering already happened in filtered_leads (it includes search).
        if self.action == "list":
            return queryset.order_by(*self._ordering(self.request.query_params))
        return queryset

    # ------------------------------------------------------------------
    # summary / locations (§4.2, §4.3)
    # ------------------------------------------------------------------
    @action(detail=False, methods=["get"])
    def summary(self, request):
        qs = self.filtered_leads(request.query_params)
        b = self.bounds
        agg = qs.order_by().aggregate(**{
            key: Count("id", filter=follow_up_q(key, b)) if key != "all" else Count("id")
            for key in VIEW_KEYS
        })
        return Response({k: agg[k] for k in VIEW_KEYS})

    @action(detail=False, methods=["get"])
    def locations(self, request):
        # Same params as the list (incl. view/status), except state/city themselves.
        qs = self.filtered_leads(request.query_params, with_view=True, include_location=False)
        rows = qs.values("state", "city").annotate(n=Count("id")).order_by()
        states, cities = {}, {}
        for r in rows:
            st = (r["state"] or "").strip().upper()
            city = (r["city"] or "").strip().upper()
            if st:
                states[st] = states.get(st, 0) + r["n"]
            if city:
                cities[(city, st)] = cities.get((city, st), 0) + r["n"]
        return Response({
            "states": [{"state": s, "count": n} for s, n in sorted(states.items())],
            "cities": [{"city": c, "state": s, "count": n} for (c, s), n in sorted(cities.items())],
        })

    # ------------------------------------------------------------------
    # helpers for create/edit
    # ------------------------------------------------------------------
    def _resolve_assignee(self, raw_id):
        user = self.request.user
        if raw_id not in (None, ""):
            try:
                raw_id = int(raw_id)
            except (TypeError, ValueError):
                raise ValidationError({"assigned_to": ["A valid integer is required."]})
        if role_name(user) == "Agent":
            if raw_id not in (None, "") and raw_id != user.id:
                raise ValidationError({"assigned_to": ["Agents can only create leads for themselves."]})
            return user
        if raw_id in (None, ""):
            return user
        assignee = assignable_staff_for(user).select_related("role").filter(id=raw_id).first()
        if assignee is None:
            raise ValidationError({"assigned_to": ["You can't assign leads to this user."]})
        return assignee

    @staticmethod
    def _apply_location(lead, data):
        """pincode -> Location (overrides city/state); else payload city/state."""
        from users.models import Location

        if "pincode" in data:
            lead.pincode = data["pincode"]
            loc = Location.objects.filter(pincode=lead.pincode).first() if lead.pincode else None
            lead.location = loc
            if loc:
                lead.city, lead.state = loc.city, loc.state
                return
        if "city" in data:
            lead.city = data["city"]
        if "state" in data:
            lead.state = data["state"]

    def _save_guarding_duplicates(self, fn, numbers, exclude_id=None):
        """Run fn() atomically; the partial unique constraint race -> 409."""
        try:
            with transaction.atomic():
                return fn()
        except IntegrityError:
            existing = find_open_duplicate(numbers, exclude_id)
            if existing:
                raise LeadError(duplicate_payload(existing, self.request.user), status=409)
            raise

    # ------------------------------------------------------------------
    # create / retrieve / patch / delete (§4.4–4.7)
    # ------------------------------------------------------------------
    def create(self, request):
        ser = LeadWriteSerializer(data=request.data)
        # Every new lead needs a follow-up (user rule 2027-01-02), reported
        # together with any other field errors.
        valid = ser.is_valid()
        errors = dict(ser.errors) if not valid else {}
        if request.data.get("next_follow_up_at") in (None, ""):  # missing, null or ""
            errors["next_follow_up_at"] = [FOLLOW_UP_REQUIRED]
        if errors:
            raise ValidationError(errors)
        data = ser.validated_data
        assignee = self._resolve_assignee(data.get("assigned_to"))
        resolved = resolve_items(data.get("items"))
        mobile = data["mobile"]
        alt_mobile = data.get("alt_mobile") or ""
        numbers = lead_numbers(mobile, alt_mobile)

        def _create():
            check_no_open_duplicate(numbers, request.user)
            now = timezone.now()
            lead = Lead(
                name=data["name"],
                mobile=mobile,
                alt_mobile=alt_mobile,
                email=data.get("email"),
                gender=data.get("gender") or "",
                age=data.get("age"),
                source=data.get("source") or "other",
                assigned_to=assignee,
                assigned_at=now,
                created_by=request.user,
                address_line=data.get("address_line") or "",
                preferred_date=data.get("preferred_date"),
                preferred_time_slot=data.get("preferred_time_slot") or "",
                next_follow_up_at=data.get("next_follow_up_at"),
                remarks=data.get("remarks") or "",
                customer=link_customer_for(mobile, alt_mobile),
            )
            self._apply_location(lead, {k: data[k] for k in ("pincode", "city", "state") if k in data})
            lead.save()
            assign_ref_id(lead)
            set_items(lead, resolved)
            log_activity(
                lead, request.user, "created", notes="Lead created",
                follow_up_at=lead.next_follow_up_at, meta={"source": lead.source},
            )
            notify_assigned(lead, request.user)
            return lead

        lead = self._save_guarding_duplicates(_create, numbers)
        return Response(self.detail_data(lead.pk), status=status.HTTP_201_CREATED)

    def partial_update(self, request, pk=None):
        bad = {f: ["Use the dedicated action to change this."] for f in PATCH_FORBIDDEN if f in request.data}
        if bad:
            raise ValidationError(bad)
        payload = request.data
        if "mobile" in payload or "alt_mobile" in payload:
            # Mobile edit rule (PLAN_mobile_masking.md BE-4), before validation:
            # a masked / unchanged echo is dropped for everyone; any other
            # value needs an Admin or the lead's creator.
            current = get_object_or_404(visible_leads_for(request.user), pk=pk)
            allowed = can_edit_lead_mobile(request, current)
            payload = mutable_copy(payload)
            for f in ("mobile", "alt_mobile"):
                guard_mobile_write(
                    payload, f, getattr(current, f), allowed,
                    "Only an Admin or the lead's creator can change this number.",
                )
        ser = LeadWriteSerializer(data=payload, partial=True)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data
        resolved = resolve_items(data.get("items")) if "items" in data else None

        with transaction.atomic():
            lead = self.get_lead()
            if not lead.is_open:
                raise closed_error(lead)
            new_mobile = data["mobile"] if "mobile" in data else lead.mobile
            new_alt = (data.get("alt_mobile") or "") if "alt_mobile" in data else lead.alt_mobile
            numbers_changed = lead_numbers(new_mobile, new_alt) != lead_numbers(lead.mobile, lead.alt_mobile)
            if numbers_changed:
                check_no_open_duplicate(lead_numbers(new_mobile, new_alt), request.user, exclude_id=lead.pk)

            def _update():
                tracked = EDITABLE_FIELDS + ["location_id"]
                before = {f: getattr(lead, f) for f in tracked}
                for f in EDITABLE_FIELDS:
                    if f in ("pincode", "city", "state") or f not in data:
                        continue
                    value = data[f]
                    if f in ("alt_mobile", "gender", "address_line", "preferred_time_slot", "remarks"):
                        value = value or ""
                    if f == "source":
                        value = value or "other"
                    setattr(lead, f, value)
                self._apply_location(lead, {k: data[k] for k in ("pincode", "city", "state") if k in data})
                if numbers_changed:
                    lead.customer = link_customer_for(lead.mobile, lead.alt_mobile)

                changed = [f for f in tracked if getattr(lead, f) != before[f]]
                changed = ["location" if f == "location_id" else f for f in changed]
                if resolved is not None:
                    old_keys = item_keys(lead)
                    new_keys = [(t, p.id) for t, p in resolved]
                    set_items(lead, resolved)
                    if old_keys != new_keys:
                        changed.append("items")
                lead.save()
                if changed:
                    log_activity(lead, request.user, "edit", meta={"changed": changed})

            self._save_guarding_duplicates(_update, lead_numbers(new_mobile, new_alt), exclude_id=lead.pk)
        return Response(self.detail_data(lead.pk))

    def destroy(self, request, pk=None):
        if role_name(request.user) not in DELETE_ROLES:
            raise PermissionDenied("Only Admin can delete leads.")
        lead = get_object_or_404(visible_leads_for(request.user), pk=pk)
        lead.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    # ------------------------------------------------------------------
    # activities (§4.8, §4.9)
    # ------------------------------------------------------------------
    @action(detail=True, methods=["get", "post"])
    def activities(self, request, pk=None):
        if request.method == "GET":
            lead = get_object_or_404(visible_leads_for(request.user), pk=pk)
            qs = lead.activities.select_related("user__role").order_by("-created_at", "-id")
            page = self.paginate_queryset(qs)
            return self.get_paginated_response(LeadActivitySerializer(page, many=True).data)

        ser = ActivityCreateSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data
        fu_sent = "next_follow_up_at" in data

        with transaction.atomic():
            lead = self.get_lead()
            if not lead.is_open and (data["kind"] != "note" or data.get("status") or fu_sent):
                raise closed_error(lead)

            from_status = lead.status
            to_status = data.get("status") or ""
            if not to_status and data["kind"] == "call" and data.get("call_outcome") == "connected" \
                    and lead.status == "new":
                to_status = "contacted"
            fields = {"call_outcome": data.get("call_outcome") or "", "notes": data.get("notes") or ""}
            update = []
            if to_status and to_status != from_status:
                lead.status = to_status
                fields.update(from_status=from_status, to_status=to_status)
                update.append("status")
            if fu_sent:
                lead.next_follow_up_at = data["next_follow_up_at"]
                update.append("next_follow_up_at")
                if data["next_follow_up_at"] is None:
                    fields["meta"] = {"cleared_follow_up": True}
                else:
                    fields["follow_up_at"] = data["next_follow_up_at"]
            if update:
                lead.save(update_fields=update + ["updated_at"])
            act = log_activity(lead, request.user, data["kind"], **fields)

        act = LeadActivity.objects.select_related("user__role").get(pk=act.pk)
        return Response(
            {"activity": LeadActivitySerializer(act).data, "lead": self.detail_data(lead.pk)},
            status=status.HTTP_201_CREATED,
        )

    # ------------------------------------------------------------------
    # status (§4.10)
    # ------------------------------------------------------------------
    @action(detail=True, methods=["post"], url_path="status")
    def change_status(self, request, pk=None):
        ser = StatusChangeSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data
        new = data["status"]

        def _apply():
            lead = self.get_lead()
            if lead.status == "converted":
                raise closed_error(lead)
            if new == lead.status:
                raise ValidationError({"status": ["Lead is already in this status."]})
            old = lead.status
            lead.status = new
            notes = data.get("notes") or ""
            if new == "lost":
                lead.lost_reason = data["lost_reason"]
                lead.lost_note = data.get("lost_note") or ""
                lead.lost_at = timezone.now()
                lead.next_follow_up_at = None
                lead.save()
                log_activity(
                    lead, request.user, "lost", from_status=old, to_status=new,
                    notes=lead.lost_note or notes, meta={"lost_reason": lead.lost_reason},
                )
            elif old == "lost":
                check_no_open_duplicate(lead_numbers(lead.mobile, lead.alt_mobile), request.user,
                                        exclude_id=lead.pk)
                lead.lost_reason, lead.lost_note, lead.lost_at = "", "", None
                lead.save()
                log_activity(lead, request.user, "reopened", from_status=old, to_status=new, notes=notes)
            else:
                lead.save(update_fields=["status", "updated_at"])
                log_activity(lead, request.user, "status_change", from_status=old, to_status=new, notes=notes)
            return lead

        get_object_or_404(visible_leads_for(request.user), pk=pk)
        mobile, alt = Lead.objects.values_list("mobile", "alt_mobile").get(pk=pk)
        lead = self._save_guarding_duplicates(_apply, lead_numbers(mobile, alt), exclude_id=pk)
        return Response(self.detail_data(lead.pk))

    # ------------------------------------------------------------------
    # assign (§4.11)
    # ------------------------------------------------------------------
    @action(detail=True, methods=["post"])
    def assign(self, request, pk=None):
        if role_name(request.user) not in ASSIGNER_ROLES:
            raise PermissionDenied("You are not allowed to reassign leads.")
        raw = request.data.get("assigned_to")
        try:
            assignee_id = int(raw)
        except (TypeError, ValueError):
            raise ValidationError({"assigned_to": ["This field is required."]})
        notes = str(request.data.get("notes") or "").strip()

        with transaction.atomic():
            lead = self.get_lead()
            # Admins may also reassign closed leads (e.g. fix the incentive on a
            # converted lead); the status is unchanged (BE-D4).
            if not lead.is_open and not is_leads_admin(request.user):
                raise closed_error(lead)
            assignee = assignable_staff_for(request.user).select_related("role").filter(id=assignee_id).first()
            if assignee is None:
                raise ValidationError({"assigned_to": ["You can't assign leads to this user."]})
            if assignee.id != lead.assigned_to_id:
                prev = User.objects.select_related("role").filter(pk=lead.assigned_to_id).first()
                lead.assigned_to = assignee
                lead.assigned_at = timezone.now()
                lead.save(update_fields=["assigned_to", "assigned_at", "updated_at"])
                log_activity(
                    lead, request.user, "assignment", notes=notes,
                    meta={
                        "from_user": {"id": prev.id, "name": display_name(prev)} if prev else None,
                        "to_user": {"id": assignee.id, "name": display_name(assignee)},
                    },
                )
                notify_assigned(lead, request.user)
        return Response(self.detail_data(lead.pk))

    # ------------------------------------------------------------------
    # conversion (§4.12, §4.13)
    # ------------------------------------------------------------------
    @action(detail=True, methods=["post"], url_path="prepare-conversion")
    def prepare_conversion(self, request, pk=None):
        from users.models import Patient

        ser = PrepareConversionSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data

        with transaction.atomic():
            lead = self.get_lead()
            if not lead.is_open:
                raise closed_error(lead)

            created = False
            customer = lead.customer
            if customer is not None and customer.role_id is not None:
                customer = None  # never a staff account
            if customer is None:
                customer = link_customer_for(lead.mobile, lead.alt_mobile)
            if customer is None:
                if User.objects.filter(mobile__in=mobile_variants(lead.mobile), role__isnull=False).exists():
                    raise ValidationError({"mobile": ["This mobile belongs to a staff account."]})
                email = data.get("email") or None
                if email and User.objects.filter(email__iexact=email).exists():
                    raise ValidationError({"email": ["A user with this email already exists."]})
                parts = lead.name.split(None, 1)
                customer = User.objects.create(
                    mobile=lead.mobile,
                    email=email,
                    first_name=(data.get("first_name") or "").strip() or (parts[0] if parts else ""),
                    last_name=(data.get("last_name") or "").strip() or (parts[1] if len(parts) > 1 else ""),
                    gender=(data.get("gender") or "").strip() or lead.gender or "Male",
                    age=data.get("age") if data.get("age") is not None else lead.age,
                )
                created = True
            if lead.customer_id != customer.id:
                lead.customer = customer
                lead.save(update_fields=["customer", "updated_at"])

            patient = customer.patients.order_by("id").first()
            if patient is None:
                patient = Patient.objects.create(
                    user=customer,
                    first_name=customer.first_name or "",
                    last_name=customer.last_name or "",
                    gender=customer.gender or "Male",
                    date_of_birth=customer.date_of_birth or "2000-01-01",
                    age=customer.age or 18,
                )

        return Response({
            "customer": {
                "id": customer.id, "first_name": customer.first_name, "last_name": customer.last_name,
                "mobile": mask_for(request, customer.mobile, owner=lead.created_by_id),
                "email": customer.email, "gender": customer.gender,
                "age": customer.age,
            },
            "patient": {
                "id": patient.id, "first_name": patient.first_name, "last_name": patient.last_name,
                "gender": patient.gender, "age": patient.age,
            },
            "created_customer": created,
            "lead": self.detail_data(lead.pk),
            # Additive (PLAN_mobile_leads_dashboard.md BE-1): full objects for
            # the app's booking-create prefill, in the shapes its booking spine
            # already uses (crm/users/{id}/, crm/addresses/, crm/patients/).
            **conversion_prefill(request, lead, customer, patient),
        })

    @action(detail=True, methods=["post"])
    def convert(self, request, pk=None):
        from bookings.models import Booking

        booking_id = request.data.get("booking_id")
        booking_ref = str(request.data.get("booking_ref") or "").strip()
        if bool(booking_id) == bool(booking_ref):
            raise ValidationError({"booking": ["Send exactly one of booking_id or booking_ref."]})

        bqs = Booking.objects.select_related("user")
        ids = request.user.get_assigned_users
        if ids is not None:
            bqs = bqs.filter(id__in=Booking.objects.filter(assigned_users__in=ids).values("id"))
        if booking_id:
            try:
                booking = bqs.filter(id=uuid.UUID(str(booking_id))).first()
            except ValueError:  # malformed uuid
                booking = None
        else:
            booking = bqs.filter(ref_id__iexact=booking_ref).first()
        if booking is None:
            raise ValidationError({"booking": ["Booking not found."]})

        get_object_or_404(visible_leads_for(request.user), pk=pk)

        def _apply():
            lead = self.get_lead()
            if lead.status == "converted" and lead.booking_id == booking.id:
                return lead, False
            if not lead.is_open:
                raise closed_error(lead)
            if booking.status == "cancelled":
                raise ValidationError({"booking": ["Cancelled bookings can't be linked."]})
            if booking.user_id != lead.customer_id:
                # Same person under another account: a customer whose number is the
                # lead's mobile or alt (BE-E2).
                bu = booking.user
                same_mobile = (
                    bu is not None and bu.role_id is None
                    and canonical_mobile(bu.mobile) in lead_numbers(lead.mobile, lead.alt_mobile)
                )
                if not same_mobile:
                    raise LeadError({"code": "booking_mismatch",
                                     "detail": "This booking belongs to a different customer."})
                lead.customer = booking.user
            other = Lead.objects.filter(booking=booking).exclude(pk=lead.pk).first()
            if other:
                raise LeadError({"code": "booking_already_linked",
                                 "detail": f"Booking is already linked to lead {other.ref_id}."}, status=409)
            old = lead.status
            lead.status = "converted"
            lead.booking = booking
            lead.converted_at = timezone.now()
            lead.converted_by = request.user
            lead.next_follow_up_at = None
            lead.save()
            log_activity(
                lead, request.user, "converted", from_status=old, to_status="converted",
                notes=f"Converted to booking {booking.ref_id}",
                meta={"booking_id": str(booking.id), "booking_ref": booking.ref_id},
            )
            return lead, True

        try:
            with transaction.atomic():
                lead, _ = _apply()
        except IntegrityError:
            other = Lead.objects.filter(booking=booking).exclude(pk=pk).first()
            if other:
                raise LeadError({"code": "booking_already_linked",
                                 "detail": f"Booking is already linked to lead {other.ref_id}."}, status=409)
            raise
        return Response(self.detail_data(lead.pk))

    # ------------------------------------------------------------------
    # check-mobile / assignable-staff / from-enquiry (§4.14–4.16)
    # ------------------------------------------------------------------
    @action(detail=False, methods=["get"], url_path="check-mobile")
    def check_mobile(self, request):
        raw = request.query_params.get("mobile") or ""
        alt = canonical_mobile(request.query_params.get("alt"))
        try:
            mobile = normalize_mobile(raw)
        except ValidationError:
            return Response({"mobile": raw, "valid": False, "open_lead": None, "customer": None,
                             "previous_leads": [], "previous_leads_count": 0})
        exclude = request.query_params.get("exclude")
        try:
            exclude = int(exclude) if exclude else None
        except ValueError:
            raise ValidationError({"exclude": ["Must be an integer."]})

        numbers = lead_numbers(mobile, alt)
        existing = find_open_duplicate(numbers, exclude)
        customer = link_customer_for(mobile, alt)
        previous, previous_count = previous_leads_for(numbers, request.user, exclude_id=exclude)
        return Response({
            "mobile": mobile,
            "valid": True,
            "open_lead": existing_payload(existing, request.user) if existing else None,
            "customer": {
                "id": customer.id, "name": display_name(customer),
                "bookings_count": customer.bookings.count(),
            } if customer else None,
            "previous_leads": previous,
            "previous_leads_count": previous_count,
        })

    @action(detail=False, methods=["get"], url_path="assignable-staff")
    def assignable_staff(self, request):
        qs = assignable_staff_for(request.user).select_related("role")
        search = (request.query_params.get("search") or "").strip()
        if search:
            qs = qs.filter(
                Q(first_name__icontains=search) | Q(last_name__icontains=search)
                | Q(mobile__icontains=search) | Q(user_code__icontains=search)
            )
        qs = qs.annotate(
            _me=Case(When(id=request.user.id, then=Value(0)), default=Value(1), output_field=IntegerField())
        ).order_by("_me", Lower("first_name"), Lower("last_name"), "id")[:50]
        return Response({"results": [
            {
                "id": u.id, "name": display_name(u), "role": role_name(u),
                "mobile": mask_mobile(u.mobile) if should_mask_mobile_for(request, u) else u.mobile,
            }
            for u in qs
        ]})

    @action(detail=False, methods=["post"], url_path="from-enquiry")
    def from_enquiry(self, request):
        from notifications.models import Enquiry

        try:
            enquiry_id = int(request.data.get("enquiry_id"))
        except (TypeError, ValueError):
            raise ValidationError({"enquiry_id": ["This field is required."]})
        eqs = Enquiry.objects.select_related("agent__role", "user")
        if role_name(request.user) != "Admin":
            eqs = eqs.filter(agent=request.user)
        enquiry = get_object_or_404(eqs, pk=enquiry_id)

        existing = Lead.objects.select_related("assigned_to__role").filter(enquiry=enquiry).first()
        if existing:
            if visible_leads_for(request.user).filter(pk=existing.pk).exists():
                return Response(self.detail_data(existing.pk), status=status.HTTP_200_OK)
            raise LeadError({
                "code": "enquiry_already_converted",
                "detail": "A lead already exists for this enquiry.",
                "existing": existing_payload(existing, request.user),
            }, status=409)

        mobile = normalize_mobile(enquiry.mobile)
        numbers = [mobile]
        # An open lead for this number: 409 with "Open existing lead", before
        # asking for a follow-up (re-checked under the lock in _create).
        check_no_open_duplicate(numbers, request.user)
        follow_up_at = required_follow_up(request.data.get("next_follow_up_at"))

        raw_assignee = request.data.get("assigned_to")
        if raw_assignee not in (None, ""):
            assignee = self._resolve_assignee(raw_assignee)
        else:
            agent = enquiry.agent
            if agent and agent.is_active and role_name(agent) in SALES_ROLES \
                    and assignable_staff_for(request.user).filter(id=agent.id).exists():
                assignee = agent
            else:
                assignee = request.user

        customer = enquiry.user if (enquiry.user_id and enquiry.user.role_id is None) else link_customer_for(mobile)

        def _create():
            check_no_open_duplicate(numbers, request.user)
            now = timezone.now()
            lead = Lead.objects.create(
                name=(enquiry.name or "").strip()[:120] or mobile,
                mobile=mobile,
                source="enquiry",
                remarks=enquiry.enquiry or "",
                customer=customer,
                enquiry=enquiry,
                assigned_to=assignee,
                assigned_at=now,
                created_by=request.user,
                next_follow_up_at=follow_up_at,
            )
            assign_ref_id(lead)
            log_activity(
                lead, request.user, "created", notes=f"Created from enquiry #{enquiry.id}",
                follow_up_at=lead.next_follow_up_at, meta={"enquiry_id": enquiry.id},
            )
            enquiry.is_active = False
            enquiry.save(update_fields=["is_active"])
            notify_assigned(lead, request.user)
            return lead

        lead = self._save_guarding_duplicates(_create, numbers)
        return Response(self.detail_data(lead.pk), status=status.HTTP_201_CREATED)
