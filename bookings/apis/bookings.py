import logging

from rest_framework import viewsets, status, filters
from rest_framework.permissions import IsAuthenticated
from rest_framework.decorators import action
from rest_framework.response import Response
from django.db import transaction
from drpathcare.pagination import StandardResultsSetPagination
from bookings.models import Booking, BookingItem, BookingActionTracker
from bookings.serializers import BookingSerializer, BookingItemSerializer, BookingActionTrackerSerializer
from decimal import Decimal
from rest_framework.exceptions import ValidationError
from bookings.services.ownership import check_customer_ownership, item_patient_ids
from bookings.utils.calculations import get_booking_calculations
from payments.utils import create_payment_link
from payments.models import BookingPayment
from bookings.utils.s3_utils import upload_to_s3 
from users.models import User
from django.db.models import Count, Q

from bookings.services.booking_actions import (
    apply_update_agent,
    apply_update_status,
    enforce_workflow,
    log_booking_action,
)
from bookings.services.bulk_actions import (
    BulkActionRequestSerializer,
    BulkOptionsRequestSerializer,
    build_bulk_options,
    run_bulk_action,
)
from rest_framework.exceptions import PermissionDenied
from bookings.utils.dates import parse_request_date, today_ist
from bookings.utils.time_slots import validate_time_slot
from users.permissions import IsAdminRole, IsStaffUser, is_admin_user, is_staff_user
from django.utils import timezone

logger = logging.getLogger(__name__)

DEACTIVATED_MESSAGE = "Booking is deactivated; restore it first."


def ensure_booking_active(booking):
    """400 for any write on an Admin-deactivated (soft-deleted) booking."""
    if booking is not None and not booking.is_active:
        raise ValidationError({"detail": DEACTIVATED_MESSAGE})


def _short_date(d):
    return f"{d.day} {d.strftime('%b')}" if d else "—"


def apply_update_follow_up(booking, raw_value, remarks):
    """
    Hand-set follow-up date (PATCH action update_follow_up). Must be between
    today (IST) and the visit date; not allowed once the visit has passed.
    Saves only follow_up_date and returns the tracker note.
    """
    today = today_ist()
    new_date = parse_request_date(raw_value, "follow_up_date")
    visit = booking.scheduled_date
    if visit is not None and visit < today:
        raise ValidationError({"follow_up_date": "Visit date has passed — reschedule the booking instead."})
    if new_date < today:
        raise ValidationError({"follow_up_date": "Can't be in the past."})
    if visit is not None and new_date > visit:
        raise ValidationError({"follow_up_date": f"Must be on or before the visit date ({_short_date(visit)})."})

    old = booking.follow_up_date
    booking.follow_up_date = new_date
    booking.save(update_fields=["follow_up_date"])
    return f"Follow-up date {_short_date(old)} → {_short_date(new_date)}. {remarks}".strip()


class BookingViewSet(viewsets.ModelViewSet):
    # address__location / geo_captured_by: the nested address and its geo pin.
    queryset = Booking.objects.all().select_related(
        "user", "address__location", "address__geo_captured_by__role", "coupon", "deactivated_by",
    ).prefetch_related("items")
    serializer_class = BookingSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = StandardResultsSetPagination
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ["user__first_name", "user__last_name", "user__mobile", "remarks","user__email"]

    def get_permissions(self):
        # The website checkout creates bookings here with a customer token
        # (POST /api/bookings/). Reading is staff only: the response carries
        # the staff team (names, mobiles, roles) and the action log, and the
        # website reads its bookings from /api/client/bookings/ instead.
        # Every edit / bulk action is staff only; hard DELETE is Admin only.
        if self.action == "create":
            return [IsAuthenticated()]
        if self.action in ("destroy", "deactivate", "restore"):
            return [IsAdminRole()]
        return [IsStaffUser()]
    ordering_fields = ["created_at", "final_amount", "status", "payment_status","user__email"]

    def get_queryset(self):
        qs = super().get_queryset()
        status_param = self.request.query_params.get("status")
        user_param = self.request.query_params.get("user")

        if not self.request.user.role:
            qs = qs.filter(user=self.request.user)
        else:
            if user_param:
                qs = qs.filter(user_id=user_param)
        # Deactivated (soft-deleted) bookings: only an Admin can load one
        # (retrieve, restore, hard delete); everyone else gets 404, and the
        # list is always active-only. Writes on them are refused with 400 in
        # perform_update.
        if self.action == "list" or not is_admin_user(self.request.user):
            qs = qs.active()
        if status_param:
            qs = qs.filter(status=status_param)
        return qs.annotate(
                payment_count=Count("payments", distinct=True),
                document_count=Count("documents", filter=Q(documents__is_active=True), distinct=True),
            ).order_by("-created_at")

    @transaction.atomic
    def perform_create(self, serializer):
        data = self.request.data
        items_data = data.get("items", [])
        if not items_data:
            raise ValidationError("At least one booking item is required.")

        coupon_id = data.get("coupon")

        customer_checkout = not is_staff_user(self.request.user)
        if customer_checkout:
            # A customer can't give themselves an admin discount.
            data = {k: data.get(k) for k in data.keys()}
            data["admin_discount"] = 0
            # ...and may only use their own address and patients.
            address = serializer.validated_data.get("address")
            if address is not None and address.user_id != self.request.user.id:
                raise ValidationError({"address": "Unknown address."})
            try:
                patient_ids = {
                    int(it["patient"]) for it in items_data
                    if isinstance(it, dict) and it.get("patient") not in (None, "")
                }
            except (TypeError, ValueError):
                raise ValidationError({"items": "Unknown patient."})
            if patient_ids:
                from users.models import Patient
                own = set(
                    Patient.objects.filter(id__in=patient_ids, user=self.request.user)
                    .values_list("id", flat=True)
                )
                if patient_ids != own:
                    raise ValidationError({"items": "Unknown patient."})

        # Everyone (staff included): the address and every patient must be
        # the booking customer's.
        customer = self.request.user if customer_checkout else serializer.validated_data.get("user")
        check_customer_ownership(
            getattr(customer, "pk", None),
            address=serializer.validated_data.get("address"),
            patient_ids=item_patient_ids(items_data),
        )

        # ✅ 1. Validate calculations
        ok, result = get_booking_calculations(data, items_data, coupon_id)
        if not ok:
            raise ValidationError({"calculation_error": result})

        # ✅ 2. Create booking (a customer always books for themself)
        # A customer always books for themself, and a new website booking
        # always starts open / unpaid whatever the request says.
        if customer_checkout:
            booking = serializer.save(
                user=self.request.user,
                status="open",
                customer_status="registered",
                payment_status="pending",
                payment_method=None,
            )
        else:
            booking = serializer.save()

        # 2️⃣ Assign users AFTER creation
        if self.request.user.role is None:
            system_user = User.objects.get(id=40)
            booking.assigned_users.add(system_user)
        else:
            booking.assigned_users.add(self.request.user)


        # ✅ 3. Create booking items from validated result
        for item in result["items"]:
            BookingItem.objects.create(
                booking=booking,
                patient_id=item.get("patient"),
                lab_test_id=item["product_id"] if item["product_type"] == "lab_test" else None,
                profile_id=item["product_id"] if item["product_type"] == "lab_profile" else None,
                package_id=item["product_id"] if item["product_type"] == "lab_package" else None,
                base_price=item["base_price"],
                offer_price=item["offer_price"],
            )

        # ✅ 4. Save validated totals
        booking.base_total = result["base_total"]
        booking.offer_total = result["offer_total"]
        booking.coupon_discount = result["coupon_discount"]
        booking.admin_discount = result["admin_discount"]
        booking.discount_amount = result["total_discount"]
        booking.final_amount = result["final_amount"]
        booking.initial_amount = result["final_amount"]
        booking.total_savings = result["base_total"] - result["final_amount"]
        booking.save()

        # ✅ 5. Log creation
        BookingActionTracker.objects.create(
            booking=booking,
            user=self.request.user,
            action="create",
            notes="Booking created with validated totals and coupon",
        )

        return booking  # ← Booking is still returned here



    def update(self, request, *args, **kwargs):
        response = super().update(request, *args, **kwargs)
        # Phlebo live tracker: after the phlebo's own sample / payment / status
        # action, tell the app whether to keep sharing (stops at once when the
        # last visit of the day is done). perform_update has committed here.
        from bookings.services.phlebo_tracking import action_hint, is_phlebo, record_action_arrival
        if is_phlebo(request.user) and isinstance(response.data, dict):
            try:
                # Sample / payment / document by the phlebo: they're at the door.
                if 200 <= response.status_code < 300:
                    record_action_arrival(request.user, self.get_object(), request.data.get("action_type"),
                                          request.data.get("status"))
            except Exception:
                logger.exception("phlebo action arrival failed")
            try:
                hint = action_hint(request.user)
            except Exception:
                logger.exception("phlebo tracking hint failed")
                hint = None
            if hint is not None:
                response.data["phlebo_tracking"] = hint
        return response

    @transaction.atomic
    def perform_update(self, serializer):
        booking = serializer.instance
        ensure_booking_active(booking)
        data = self.request.data
        action_type = data.get("action_type")
        remarks = data.get("remarks", "").strip()

        if not remarks:
            raise ValidationError({"remarks": "Remarks are required for updates."})

        old_status = booking.status
        old_payment_status = booking.payment_status
        old_agent = booking.assigned_users

        payment_method = data.get("payment_method")
        payment_status = data.get("payment_status")
        new_status = data.get("status")
        new_agent_id = data.get("assigned_users")

        # Workflow rules enforced server-side (Admin bypasses).
        agent_ids = new_agent_id if isinstance(new_agent_id, (list, tuple)) else (
            [new_agent_id] if new_agent_id not in (None, "") else None
        )
        try:
            enforce_workflow(self.request.user, booking, action_type, new_status=new_status, agent_ids=agent_ids)
        except (TypeError, ValueError):
            raise ValidationError({"assigned_users": "Invalid agent ID"})

        # === 1️⃣ Update Status === (shared with bulk-action)
        if action_type == "update_status":
            apply_update_status(booking, new_status)

        # === 2️⃣ Update Agent === (shared with bulk-action)
        elif action_type == "update_agent":
            apply_update_agent(booking, new_agent_id)

        # === 3️⃣ Payment Update ===
        elif action_type == "update_payment":
            if not payment_method:
                raise ValidationError({"payment_method": "Payment method is required."})

            booking.payment_method = payment_method
            report_uploaders = User.objects.filter(role__name='Report Uploader')
            if report_uploaders:
                for i in report_uploaders:
                    booking.assigned_users.add(i)
            else:
                booking.assigned_users.add(User.objects.get(id=5))

            if payment_method == "cash" or payment_method == "upi" :
                booking.payment_status = "success"
                booking.status = "payment_collected"
                booking.save(update_fields=["payment_method", "payment_status", "status"])

                # 🧾 Upload optional proof file via S3 utility
                file_obj = self.request.FILES.get("file")
                file_url = upload_to_s3(file_obj, prefix="cash_payments/") if file_obj else None

                # 💰 Create payment record
                BookingPayment.objects.create(
                    booking=booking,
                    amount=booking.final_amount,
                    method=payment_method,
                    status="success",
                    remarks=remarks,
                    file_url=file_url,  # proof of payment (optional)
                )

            elif payment_method == "online":
                booking.payment_status = payment_status or "initiated"
                booking.save(update_fields=["payment_method", "payment_status"])

                create_payment_link(
                    booking=booking,
                    amount=booking.final_amount,
                    email=booking.user.email,
                    phone=booking.user.mobile,
                )
        # === 4️⃣ Update Schedule (NEW) ===
        elif action_type == "update_schedule":
            new_date = data.get("scheduled_date")
            new_time = data.get("scheduled_time_slot")
            if not new_date or not new_time:
                raise ValidationError({"schedule": "Both date and time are required."})

            booking.scheduled_time_slot = validate_time_slot(
                new_time, current=booking.scheduled_time_slot
            )
            booking.scheduled_date = parse_request_date(new_date, "scheduled_date")
            booking.status = 'open'
            booking.save(update_fields=["scheduled_date", "scheduled_time_slot","status"])

        # === 5️⃣ Update Items (Revalidated with get_booking_calculations) ===
        elif action_type == "update_items":
            items_data = data.get("items", [])
            if not items_data:
                raise ValidationError({"items": "At least one booking item is required."})

            check_customer_ownership(booking.user_id, patient_ids=item_patient_ids(items_data))
            coupon_id = data.get("coupon")
            ok, result = get_booking_calculations(data, items_data, coupon_id)
            if not ok:
                raise ValidationError({"calculation_error": result})

            # 🧾 Drop old items
            booking.items.all().delete()

            # 🧮 Add new items from validated data
            for item in result["items"]:
                BookingItem.objects.create(
                    booking=booking,
                    patient_id=item.get("patient"),
                    lab_test_id=item["product_id"] if item["product_type"] == "lab_test" else None,
                    profile_id=item["product_id"] if item["product_type"] == "lab_profile" else None,
                    package_id=item["product_id"] if item["product_type"] == "lab_package" else None,
                    base_price=item["base_price"],
                    offer_price=item["offer_price"],
                )

            # ✅ Update booking totals from validated result
            booking.base_total = result["base_total"]
            booking.offer_total = result["offer_total"]
            booking.coupon_discount = result["coupon_discount"]
            booking.admin_discount = result["admin_discount"]
            booking.discount_amount = result["total_discount"]
            booking.final_amount = result["final_amount"]
            booking.total_savings = result["base_total"] - result["final_amount"]
            booking.coupon_id = data.get("coupon") or None
            requester_role = self.request.user.role
            if not (requester_role and requester_role.name == "Phlebo"):
                booking.status = "open"
            booking.save(
                update_fields=[
                    "base_total",
                    "offer_total",
                    "coupon_discount",
                    "admin_discount",
                    "discount_amount",
                    "final_amount",
                    "total_savings",
                    "coupon",
                    "status",
                ]
            )

            # 💡 Optional: Incentive hook
            # for item in booking.items.all():
            #     if item.lab_test_id:
            #         create_incentive(item.lab_test_id, booking.id, self.request.user.id)

            action = "update_items"

        # === 6️⃣ Update Discounts (Coupon / Admin only) ===
        elif action_type == "update_discounts":
            coupon_id = data.get("coupon")
            admin_discount = float(data.get("admin_discount") or 0)

            # Fetch items for recalculation
            items_data = []
            for item in booking.items.all():
                items_data.append({
                    "patient": item.patient_id,
                    "base_price": item.base_price,
                    "offer_price": item.offer_price,
                    "lab_test": item.lab_test_id,
                    "profile": item.profile_id,
                    "package": item.package_id,
                })

            # Validate through shared helper
            ok, result = get_booking_calculations(data, items_data, coupon_id)
            if not ok:
                raise ValidationError({"calculation_error": result})

            # Update verified totals
            booking.coupon_id = coupon_id or None
            booking.admin_discount = result["admin_discount"]
            booking.coupon_discount = result["coupon_discount"]
            booking.discount_amount = result["total_discount"]
            booking.final_amount = result["final_amount"]
            booking.total_savings = result["base_total"] - result["final_amount"]
            booking.save(update_fields=[
                "coupon",
                "admin_discount",
                "coupon_discount",
                "discount_amount",
                "final_amount",
                "total_savings",
            ])

            action = "update_discounts"


        # === 7️⃣ Follow-up date (anyone who can open the booking) ===
        elif action_type == "update_follow_up":
            remarks = apply_update_follow_up(booking, data.get("follow_up_date"), remarks)

        elif action_type == "add_remark":
            pass

        elif action_type == "upload_document":
            pass

        else:
            # A generic update may change the customer and / or the address:
            # the result must still be one customer's address and patients.
            vd = serializer.validated_data
            new_customer = vd.get("user", booking.user)
            changed_customer = "user" in vd and getattr(new_customer, "pk", None) != booking.user_id
            check_customer_ownership(
                getattr(new_customer, "pk", None),
                address=vd.get("address", booking.address if booking.address_id else None)
                if ("address" in vd or changed_customer) else None,
                patient_ids=set(booking.items.exclude(patient__isnull=True).values_list("patient_id", flat=True))
                if changed_customer else (),
            )
            booking = serializer.save()

        # 🚫 Removed redundant booking.save()

        # --- Tracker logging --- (shared with bulk-action)
        log_booking_action(
            booking,
            self.request.user,
            action_type,
            remarks,
            old_status,
            old_payment_status,
            old_agent,
        )


    # ------------------------------------------------------------------
    # Bulk actions (CRM Bookings page). detail=False routes are registered
    # before the <pk> detail route, so these are not swallowed by it.
    # ------------------------------------------------------------------
    def _require_staff(self, request):
        if not getattr(request.user, "role", None):
            raise PermissionDenied("Bulk actions are available to staff only.")

    @action(detail=False, methods=["post"], url_path="bulk-action/options")
    def bulk_action_options(self, request):
        """POST {"booking_ids": [...]} -> eligible actions / target statuses with counts."""
        self._require_staff(request)
        ser = BulkOptionsRequestSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        return Response(build_bulk_options(request.user, ser.validated_data["booking_ids"]))

    @action(detail=False, methods=["post"], url_path="bulk-action")
    def bulk_action(self, request):
        """
        POST {"booking_ids", "action", "status", "agent_id", "remarks", "preview"}.
        preview=true (default) writes nothing; preview=false re-validates and
        applies each eligible booking in its own savepoint.
        """
        self._require_staff(request)
        ser = BulkActionRequestSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        return Response(run_bulk_action(request.user, ser.validated_data))

    # ------------------------------------------------------------------
    # Admin soft delete. .update() so no save() signals / notifications
    # fire; status doesn't change, so the tracker row has no from/to.
    # ------------------------------------------------------------------
    def _soft_delete_response(self, booking_id):
        booking = Booking.objects.select_related("deactivated_by").get(pk=booking_id)
        from bookings.serializers import _display_name
        name = _display_name(booking.deactivated_by) if booking.deactivated_by_id else None
        return Response({
            "id": str(booking.id),
            "ref_id": booking.ref_id,
            "is_active": booking.is_active,
            "deactivated_at": booking.deactivated_at,
            "deactivated_by": booking.deactivated_by_id,
            "deactivated_by_name": name,
            "deactivation_reason": booking.deactivation_reason,
        })

    @action(detail=True, methods=["post"], url_path="deactivate")
    def deactivate(self, request, pk=None):
        """POST {reason} (required, 3+ chars). Admin only."""
        booking = self.get_object()
        reason = str(request.data.get("reason") or "").strip()
        if len(reason) < 3:
            raise ValidationError({"reason": "A reason of at least 3 characters is required."})
        if not booking.is_active:
            raise ValidationError({"detail": "Booking is already deactivated."})
        with transaction.atomic():
            Booking.objects.filter(pk=booking.pk).update(
                is_active=False,
                deactivated_at=timezone.now(),
                deactivated_by=request.user,
                deactivation_reason=reason,
            )
            BookingActionTracker.objects.create(
                booking_id=booking.pk, user=request.user, action="deactivate", notes=reason,
            )
        return self._soft_delete_response(booking.pk)

    @action(detail=True, methods=["post"], url_path="restore")
    def restore(self, request, pk=None):
        """POST {reason} (optional). Admin only."""
        booking = self.get_object()
        if booking.is_active:
            raise ValidationError({"detail": "Booking is already active."})
        reason = str(request.data.get("reason") or "").strip()
        with transaction.atomic():
            Booking.objects.filter(pk=booking.pk).update(
                is_active=True, deactivated_at=None, deactivated_by=None, deactivation_reason="",
            )
            BookingActionTracker.objects.create(
                booking_id=booking.pk, user=request.user, action="restore", notes=reason or "Restored",
            )
        return self._soft_delete_response(booking.pk)


class BookingItemViewSet(viewsets.ModelViewSet):
    queryset = BookingItem.objects.all().select_related("booking", "patient", "lab_test", "profile", "package")
    serializer_class = BookingItemSerializer
    permission_classes = [IsStaffUser]  # no customer caller; adds/removes items on any booking
    pagination_class = StandardResultsSetPagination
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ["patient__first_name", "patient__last_name", "lab_test__name", "profile__name", "package__name"]
    ordering_fields = ["base_price", "offer_price", "created_at"]

    def get_queryset(self):
        qs = super().get_queryset()
        booking_id = self.request.query_params.get("booking")
        patient_id = self.request.query_params.get("patient")

        if not self.request.user.role:
            qs = qs.filter(booking__user=self.request.user)
        else:
            if booking_id:
                qs = qs.filter(booking_id=booking_id)
            if patient_id:
                qs = qs.filter(patient_id=patient_id)
        return qs

    @staticmethod
    def _check_patient(booking, patient):
        if booking is not None and patient is not None:
            check_customer_ownership(booking.user_id, patient_ids=[patient.pk])

    @transaction.atomic
    def perform_create(self, serializer):
        ensure_booking_active(serializer.validated_data.get("booking"))
        self._check_patient(serializer.validated_data.get("booking"), serializer.validated_data.get("patient"))
        item = serializer.save()
        BookingActionTracker.objects.create(
            booking=item.booking,
            user=self.request.user if self.request.user.is_authenticated else None,
            action="add_item",
            notes=f"Item added: {item.id}",
        )

    def perform_update(self, serializer):
        ensure_booking_active(serializer.instance.booking)
        new_booking = serializer.validated_data.get("booking")
        if new_booking is not None:
            ensure_booking_active(new_booking)
        vd = serializer.validated_data
        self._check_patient(vd.get("booking", serializer.instance.booking), vd.get("patient", serializer.instance.patient))
        serializer.save()

    @transaction.atomic
    def perform_destroy(self, instance):
        booking = instance.booking
        ensure_booking_active(booking)
        instance.delete()
        BookingActionTracker.objects.create(
            booking=booking,
            user=self.request.user if self.request.user.is_authenticated else None,
            action="remove_item",
            notes="Item removed",
        )