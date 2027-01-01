from rest_framework import serializers
from decimal import Decimal
from .models import (
    Cart, CartItem, Coupon, CouponRedemption, 
    Booking, BookingItem, BookingActionTracker,BookingDocument
)
from payments.models import BookingPayment
from users.serializers import (
    PatientSerializer, AddressSerializer, UserSerializer,UserMiniSerializer
)
from users.utils import mask_mobile, should_mask_mobile_for
from lab.serializers import LabTestSerializer, ProfileSerializer, PackageSerializer
from bookings.utils.s3_utils import PresignedFileURLField
from bookings.utils.time_slots import validate_time_slot



# Which role is handling a booking at each status (for the "current" marker in
# the CRM team stack). Statuses not listed (open, verified, completed,
# cancelled, ...) are waiting in a queue or finished: nobody is "current".
STATUS_HANDLER_ROLE = {
    "root_manager": "Root Manager",
    "phlebo": "Phlebo",
    "sample_collected": "Phlebo",
    "payment_collected": "Report Uploader",
    "report_uploaded": "Report Uploader",
    "health_manager": "Health Manager",
    "dietitian": "Dietitian",
}


def build_booking_team(obj, request):
    """
    Everyone involved in a booking, creator first:
    [{id, name, role, mobile, is_creator, is_current}]
    - is_creator: user of the booking's first tracker entry (may not be assigned)
    - is_current: assigned user whose role handles the current status
      (STATUS_HANDLER_ROLE); none while queued/finished
    Uses prefetched data when present (list endpoint); otherwise one query for
    the first action (single-booking endpoint).
    """
    def person(u, **flags):
        mobile = u.mobile or ""
        if mobile and should_mask_mobile_for(request, u):
            mobile = mask_mobile(mobile)
        return {
            "id": u.id,
            "name": u.full_name or mobile,
            "role": u.role.name if u.role else "User",
            "mobile": mobile,
            "is_creator": False,
            "is_current": False,
            **flags,
        }

    assigned = list(obj.assigned_users.all())
    actions = getattr(obj, "prefetched_actions", None)
    if actions is not None:
        first = actions[0] if actions else None
    else:
        first = obj.actions.select_related("user__role").order_by("created_at").first()
    creator = first.user if first is not None and first.user_id else None

    handler_role = STATUS_HANDLER_ROLE.get(obj.status)
    current_id = None
    if handler_role:
        matches = [u for u in assigned if u.role and u.role.name == handler_role]
        current_id = matches[-1].id if matches else None

    team = []
    if creator is not None:
        team.append(person(creator, is_creator=True, is_current=creator.id == current_id))
    for u in assigned:
        if creator is not None and u.id == creator.id:
            continue
        team.append(person(u, is_current=u.id == current_id))
    return team


SOFT_DELETE_FIELDS = ["is_active", "deactivated_at", "deactivated_by", "deactivated_by_name", "deactivation_reason"]


def _display_name(user):
    if not user:
        return None
    name = f"{user.first_name or ''} {user.last_name or ''}".strip()
    return name or user.email or mask_mobile(user.mobile) or f"User {user.pk}"


class BookingGeoFieldsMixin(serializers.Serializer):
    """
    Geo pin fields on a booking (PLAN_geo_location.md 3.1 / 3.5):
    geo_can_edit + geo_edit_reason (booking route rule, from the prefetched
    assigned_users: no extra query), directions_url + directions_kind.
    """
    geo_can_edit = serializers.SerializerMethodField()
    geo_edit_reason = serializers.SerializerMethodField()
    directions_url = serializers.SerializerMethodField()
    directions_kind = serializers.SerializerMethodField()

    def _geo_perm(self, obj):
        cache = self.__dict__.setdefault("_booking_geo_perm", {})
        if obj.pk not in cache:
            from users.services.geo import booking_permission
            request = self.context.get("request")
            cache[obj.pk] = booking_permission(getattr(request, "user", None), obj, request)
        return cache[obj.pk]

    def get_geo_can_edit(self, obj):
        return self._geo_perm(obj)[0]

    def get_geo_edit_reason(self, obj):
        allowed, reason = self._geo_perm(obj)
        return None if allowed else reason

    def _directions(self, obj):
        from users.services.geo import directions
        return directions(obj.address if obj.address_id else None)

    def get_directions_url(self, obj):
        return self._directions(obj)[0]

    def get_directions_kind(self, obj):
        return self._directions(obj)[1]


class SoftDeleteFieldsMixin(serializers.Serializer):
    """Admin soft delete info (read only): is_active, deactivated_at/_by/_by_name, deactivation_reason."""
    deactivated_by_name = serializers.SerializerMethodField()

    def get_deactivated_by_name(self, obj):
        if not getattr(obj, "deactivated_by_id", None):
            return None
        return _display_name(obj.deactivated_by)


class BookingFastListSerializer(BookingGeoFieldsMixin, SoftDeleteFieldsMixin, serializers.ModelSerializer):
    user_str = serializers.SerializerMethodField()
    payment_count = serializers.IntegerField(read_only=True)
    document_count = serializers.IntegerField(read_only=True)
    assigned_users = UserMiniSerializer(many=True, read_only=True)
    location_str = serializers.SerializerMethodField()
    created_by_str = serializers.SerializerMethodField()
    view_stack = serializers.SerializerMethodField()
    team = serializers.SerializerMethodField()
    address_str = serializers.SerializerMethodField()
    # Annotated on the queryset (Count("items", distinct=True)) alongside
    # payment_count/document_count, not computed per-row.
    total_tests = serializers.IntegerField(read_only=True)
    # Address pin, without captured_by (the list never loads that user).
    geo = serializers.SerializerMethodField()

    class Meta:
        model = Booking
        fields = [
            "id",
            "ref_id",
            "user_str",
            "status",
            "payment_status",
            "final_amount",
            "initial_amount",
            "created_at",
            "scheduled_date",
            "scheduled_time_slot",
            "follow_up_date",
            "payment_count",
            "document_count",
            "assigned_users",
            "location_str",
            "address_str",
            "created_by_str",
            "view_stack",
            "team",
            "total_tests",   
            "geo",
            "geo_can_edit",
            "geo_edit_reason",
            "directions_url",
            "directions_kind",
            *SOFT_DELETE_FIELDS,
        ]

    def get_geo(self, obj):
        from users.services.geo import geo_payload
        return geo_payload(obj.address if obj.address_id else None, include_captured_by=False)

    def get_view_stack(self,obj):
        return [i.full_name + " - " + i.role.name  for i in obj.assigned_users.all()]

    def get_team(self, obj):
        return build_booking_team(obj, self.context.get("request"))

    def get_created_by_str(self,obj):
        # obj.prefetched_actions comes from a Prefetch(..., to_attr=...) on
        # the queryset, pre-ordered by created_at. Calling .order_by() on
        # obj.actions here instead would issue a fresh query per row and
        # silently defeat the prefetch.
        actions = obj.prefetched_actions
        if not actions:
            return ""
        action = actions[0]
        if action.user is None:  # e.g. a row written by the system
            return "System"
        return (action.user.full_name or "") + " - " + (action.user.role.name if action.user.role else "User")

    def get_address_str(self,obj):
        try:
            return obj.address.line1 +', '+ obj.address.line2
        except (AttributeError, TypeError):
            return ''

    def get_location_str(self,obj):
        try:
            return obj.address.location.city +', '+ obj.address.location.state+' - '+ obj.address.location.pincode
        except (AttributeError, TypeError):
            return ''

    def get_user_str(self, obj):
        first = obj.user.first_name or ""
        last = obj.user.last_name or ""
        mobile = obj.user.mobile or ""

        if should_mask_mobile_for(self.context.get("request"), obj.user):
            mobile = mask_mobile(mobile)

        full_name = f"{first} {last}".strip()
        if not full_name:
            full_name = mobile

        return f"{full_name} ({mobile})"

# -------------------------
# Coupon Serializers
# -------------------------
class CouponSerializer(serializers.ModelSerializer):
    class Meta:
        model = Coupon
        fields = [
            "id", "code", "description", "discount_type", "discount_value",
            "max_discount_amount", "valid_from", "valid_to",
            "usage_limit", "per_user_limit", "active", "created_at"
        ]
        read_only_fields = ("created_at",)


class CouponRedemptionSerializer(serializers.ModelSerializer):
    coupon_code = serializers.CharField(source="coupon.code", read_only=True)
    user_email = serializers.CharField(source="user.email", read_only=True)

    class Meta:
        model = CouponRedemption
        fields = ["id", "coupon", "coupon_code", "user", "user_email", "booking", "used_at"]
        read_only_fields = ("used_at",)



# -------------------------
# BookingItem Serializer
# -------------------------
class BookingItemSerializer(serializers.ModelSerializer):
    patient_detail = PatientSerializer(source="patient", read_only=True)
    lab_test_detail = LabTestSerializer(source="lab_test", read_only=True)
    profile_detail = ProfileSerializer(source="profile", read_only=True)
    package_detail = PackageSerializer(source="package", read_only=True)

    class Meta:
        model = BookingItem
        fields = [
            "id", "booking", "patient", "patient_detail",
            "lab_test", "lab_test_detail",
            "profile", "profile_detail",
            "package", "package_detail",
            "base_price", "offer_price",
            "created_at", "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]

    def validate(self, attrs):
        # exactly one of lab_test, profile, package must be provided
        refs = [attrs.get("lab_test"), attrs.get("profile"), attrs.get("package")]
        if sum(1 for r in refs if r) != 1:
            raise serializers.ValidationError(
                "Provide exactly one of lab_test, profile, or package."
            )
        return attrs


# -------------------------
# BookingActionTracker Serializer
# -------------------------
class BookingActionTrackerSerializer(serializers.ModelSerializer):
    user_email = serializers.CharField(source="user.email", read_only=True)

    class Meta:
        model = BookingActionTracker
        fields = [
            "id", "booking", "user", "user_email", "action", "notes",
            "from_status", "to_status", "from_payment_status", "to_payment_status",
            "created_at",
        ]
        read_only_fields = ["from_status", "to_status", "from_payment_status", "to_payment_status"]


class ClientPaymentSerializer(serializers.ModelSerializer):
    class Meta:
        model = BookingPayment
        fields = [
            "id", "amount", "status", "method",
            "payment_link", "gateway_payment_id",
            "gateway_order_id", "created_at"
        ]


class ClientDocumentSerializer(serializers.ModelSerializer):
    file_url = PresignedFileURLField()

    class Meta:
        model = BookingDocument
        fields = [
            "id", "name", "file_url", "doc_type", "created_at"
        ]


class ClientBookingSerializer(serializers.ModelSerializer):
    user_detail = UserSerializer(source="user", read_only=True)
    address_detail = AddressSerializer(source="address", read_only=True)

    items = BookingItemSerializer(many=True, read_only=True)

    # 🔥 FIX: removed redundant `source='payments'`
    payments = ClientPaymentSerializer(many=True, read_only=True)

    # 🔥 FIX: removed redundant `source='documents'`
    documents = ClientDocumentSerializer(many=True, read_only=True)

    class Meta:
        model = Booking
        fields = [
            "id", "ref_id",
            "status", "customer_status", "payment_status", "payment_method",
            "scheduled_date", "scheduled_time_slot",
            "remarks",
            
            # Totals
            "base_total", "offer_total", "total_savings",
            "final_amount", "discount_amount",

            # Relations
            "user_detail", "address_detail",

            # Nested
            "items", "payments", "documents",

            "created_at", "updated_at",
        ]
        read_only_fields = fields


# -------------------------
# Booking Serializer
# -------------------------
class BookingSerializer(BookingGeoFieldsMixin, SoftDeleteFieldsMixin, serializers.ModelSerializer):
    user_detail = UserSerializer(source="user", read_only=True)
    coupon_detail = CouponSerializer(source="coupon",read_only=True)
    user_email = serializers.CharField(source="user.email", read_only=True)
    address_detail = AddressSerializer(source="address", read_only=True)

    items = BookingItemSerializer(many=True, read_only=True)
    create_items = BookingItemSerializer(many=True, write_only=True, required=False)

    actions = BookingActionTrackerSerializer(many=True, read_only=True)
    coupon_code = serializers.CharField(write_only=True, required=False, allow_blank=True)
    payment_count = serializers.IntegerField(read_only=True)
    document_count = serializers.IntegerField(read_only=True)
    view_stack = serializers.SerializerMethodField()
    team = serializers.SerializerMethodField()

    class Meta:
        model = Booking
        fields = [
            "id","ref_id", "user", "user_email", "assigned_users", "address", "address_detail",
            "coupon", "coupon_code","coupon_detail", "discount_amount", "coupon_discount", "admin_discount",
            "base_total", "offer_total", "final_amount", "total_savings","initial_amount",
            "status","customer_status", "payment_status", "payment_method",
            "scheduled_date", "scheduled_time_slot", "follow_up_date", "remarks",
            "items", "create_items", "actions","payment_count",
            "document_count","view_stack","team",
            "created_at", "updated_at", "user_detail",
            "geo_can_edit", "geo_edit_reason", "directions_url", "directions_kind",
            *SOFT_DELETE_FIELDS,
        ]
        read_only_fields = [
            "id","ref_id", "base_total", "offer_total", "final_amount", "total_savings",
            "created_at", "updated_at",
            # Changed only via POST /bookings/<id>/deactivate/ and /restore/ (Admin).
            *SOFT_DELETE_FIELDS,
            # Set automatically from scheduled_date; changed only via the
            # update_follow_up action on PATCH /api/bookings/<id>/.
            "follow_up_date",
        ]

    def validate_scheduled_time_slot(self, value):
        # Empty/None = no slot (unchanged behaviour); any text must be a known
        # TimeSlot label (active or inactive) unless it's the stored value.
        if value is None or not str(value).strip():
            return value
        current = self.instance.scheduled_time_slot if self.instance is not None else None
        try:
            return validate_time_slot(value, current=current)
        except serializers.ValidationError:
            raise serializers.ValidationError("Unknown time slot.")

    def get_view_stack(self,obj):
        return [i.full_name + " - " + i.role.name  for i in obj.assigned_users.all()]

    def to_representation(self, instance):
        data = super().to_representation(instance)
        # The nested address takes the booking's rule (booking route, 3.2).
        detail = data.get("address_detail")
        if isinstance(detail, dict):
            detail["geo_can_edit"] = data.get("geo_can_edit")
            detail["geo_edit_reason"] = data.get("geo_edit_reason")
            # Paid / done / cancelled visit: no "Remove location" here either.
            from users.services.geo import booking_geo_locked
            if booking_geo_locked(instance) and "geo_can_clear" in detail:
                detail["geo_can_clear"] = False
        return data

    def get_team(self, obj):
        # Only for single-booking responses (booking detail page): lists using
        # this serializer don't prefetch actions/roles, so skip to avoid N+1.
        view = self.context.get("view")
        if getattr(view, "action", None) != "retrieve":
            return None
        return build_booking_team(obj, self.context.get("request"))
        
    # -------------------------
    # Coupon helper
    # -------------------------
    def _apply_coupon(self, booking: Booking, coupon_code: str | None):
        if not coupon_code:
            return
        try:
            coupon = Coupon.objects.get(code=coupon_code)
        except Coupon.DoesNotExist:
            raise serializers.ValidationError({"coupon_code": "Invalid coupon code."})
        if not coupon.is_valid_now():
            raise serializers.ValidationError({"coupon_code": "Coupon is not active or valid now."})
        booking.coupon = coupon

    # -------------------------
    # Create Booking
    # -------------------------
    def create(self, validated_data):
        """
        ⚠️ Totals and item creation are handled in perform_create() using get_booking_calculations.
        The serializer only creates the bare booking record.
        """
        create_items = validated_data.pop("create_items", [])
        coupon_code = validated_data.pop("coupon_code", None)

        booking = Booking.objects.create(**validated_data)
        self._apply_coupon(booking, coupon_code)

        # Items & totals handled in the view
        return booking

    # -------------------------
    # Update Booking
    # -------------------------
    def update(self, instance: Booking, validated_data):
        """
        ⚠️ All calculation and item replacement logic is handled in perform_update().
        Serializer only updates fields and coupon.
        """
        coupon_code = validated_data.pop("coupon_code", None)
        create_items = validated_data.pop("create_items", [])

        for attr, val in validated_data.items():
            setattr(instance, attr, val)

        if coupon_code is not None:
            self._apply_coupon(instance, coupon_code if coupon_code else None)

        instance.save()
        return instance




# -------------------------
# Cart & CartItem Serializers
# -------------------------
class CartItemSerializer(serializers.ModelSerializer):
    effective_price = serializers.SerializerMethodField()

    class Meta:
        model = CartItem
        fields = [
            "id",
            "product_type",
            "product_id",
            "product_name",
            "base_price",
            "offer_price",
            "effective_price",
            "created_at",
        ]

    def get_effective_price(self, obj):
        return obj.effective_price


class CartSerializer(serializers.ModelSerializer):
    items = CartItemSerializer(many=True, read_only=True)
    total_price = serializers.DecimalField(max_digits=12, decimal_places=2, read_only=True)
    total_items = serializers.IntegerField(read_only=True)

    class Meta:
        model = Cart
        fields = ["id", "user", "items", "total_price", "total_items", "created_at"]
        read_only_fields = ["user", "created_at"]



class PatientBookingDocumentSerializer(serializers.ModelSerializer):
    """
    Booking documents as shown to the patient (website "My Reports").
    Same fields the website reads, but never exposes which staff member
    uploaded the file (no staff user id / name / email).
    """
    file_url = PresignedFileURLField()
    booking_code = serializers.SerializerMethodField()
    uploaded_by_name = serializers.SerializerMethodField()

    class Meta:
        model = BookingDocument
        fields = [
            "id", "booking", "booking_code", "name", "description",
            "file_url", "doc_type", "uploaded_by_name", "created_at",
        ]
        read_only_fields = fields

    def get_booking_code(self, obj):
        return getattr(obj.booking, "ref_id", None) or str(obj.booking_id)

    def get_uploaded_by_name(self, obj):
        return "DrPathCare"


class BookingDocumentSerializer(SoftDeleteFieldsMixin, serializers.ModelSerializer):
    file_url = PresignedFileURLField()
    uploaded_by_name = serializers.SerializerMethodField()
    booking_code = serializers.SerializerMethodField()

    class Meta:
        model = BookingDocument
        fields = [
            "id",
            "booking",
            "booking_code",
            "name",
            "description",
            "file_url",
            "doc_type",
            "uploaded_by",
            "uploaded_by_name",
            "created_at",
            *SOFT_DELETE_FIELDS,
        ]
         # ✅ file_url is now READ-ONLY
        read_only_fields = [
            "id",
            "uploaded_by",
            "uploaded_by_name",
            "created_at",
            "booking_code",
            "file_url",
            # Changed only via DELETE (soft) and POST .../restore/ (Admin).
            *SOFT_DELETE_FIELDS,
        ]

    def get_uploaded_by_name(self, obj):
        user = getattr(obj, "uploaded_by", None)
        if not user:
            return None
        return _display_name(user)

    def get_booking_code(self, obj):
        return getattr(obj.booking, "ref_id", None) or str(obj.booking_id)

    def validate(self, attrs):
        if not attrs.get("name"):
            raise serializers.ValidationError({"name": "Document name is required."})
        return attrs



class BookingActionTrackerListSerializer(serializers.ModelSerializer):
    booking_ref = serializers.CharField(source="booking.ref_id", read_only=True)
    user_str = serializers.SerializerMethodField()
    user_role = serializers.CharField(source="user.role.name", read_only=True, default=None)

    class Meta:
        model = BookingActionTracker
        fields = [
            "id",
            "booking",
            "booking_ref",
            "user_str",
            "user_role",
            "action",
            "notes",
            "from_status",
            "to_status",
            "from_payment_status",
            "to_payment_status",
            "created_at",
        ]
        read_only_fields = ["from_status", "to_status", "from_payment_status", "to_payment_status"]

    def get_user_str(self, obj):
        if not obj.user:
            return "system"
        mobile = obj.user.mobile or ""
        if should_mask_mobile_for(self.context.get("request"), obj.user):
            mobile = mask_mobile(mobile)
        name = (obj.user.first_name or "") + " " + (obj.user.last_name or "")
        name = name.strip() or mobile
        return f"{name} ({mobile})"


class BookingBulkUpdateSerializer(serializers.Serializer):
    actions = serializers.ListField(
        child=serializers.ChoiceField(
            choices=[
                "update_items",
                "update_discounts",
                "update_schedule",
                "update_address",
            ]
        ),
        allow_empty=False,
    )

    remarks = serializers.CharField()

    # Optional (used based on action)
    items = serializers.ListField(required=False)
    coupon = serializers.IntegerField(required=False, allow_null=True)
    admin_discount = serializers.FloatField(required=False)

    scheduled_date = serializers.DateField(required=False)
    scheduled_time_slot = serializers.CharField(required=False)
    address = serializers.CharField(required=False)