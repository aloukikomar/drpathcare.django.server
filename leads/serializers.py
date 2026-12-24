"""Lead serializers — output shapes follow LEADS_SPEC.md §4.0 exactly."""
import re

from rest_framework import serializers

from bookings.utils.staff_scope import display_name
from users.utils import can_see_full_mobiles, mask_for

from .constants import (
    ASSIGNER_ROLES,
    CALL_OUTCOME_VALUES,
    DELETE_ROLES,
    GENDER_VALUES,
    LOST_REASON_VALUES,
    OPEN_STATUSES,
    SOURCE_VALUES,
    STATUS_VALUES,
)
from .models import Lead, LeadActivity
from .services import (
    follow_up_bounds,
    follow_up_state,
    normalize_mobile,
    render_note,
    role_name,
    staff_ref,
    today_ist,
    validate_follow_up,
)

# --------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------
LIST_FIELDS = [
    "id", "ref_id", "name", "mobile", "status", "source", "assigned_to", "city", "state",
    "pincode", "items_count", "items_preview", "estimated_value", "preferred_date",
    "preferred_time_slot", "next_follow_up_at", "follow_up_state", "last_activity_at",
    "last_note", "customer_id", "booking", "lost_reason", "created_by", "created_at",
    "permissions",
]
DETAIL_FIELDS = LIST_FIELDS + [
    "alt_mobile", "email", "gender", "age", "address_line", "location", "remarks",
    "lost_note", "lost_at", "converted_at", "converted_by", "enquiry_id", "customer",
    "items", "updated_at",
]


def can_view_lead_mobile(request, lead):
    """Full lead mobile / alt_mobile (and its customer's mobile): Admin or the lead's creator."""
    user = getattr(request, "user", None) if request is not None else None
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    return can_see_full_mobiles(user) or (lead.created_by_id is not None and lead.created_by_id == user.pk)


# Same people may change them (PLAN_mobile_masking.md rule 3).
can_edit_lead_mobile = can_view_lead_mobile


class LeadListSerializer(serializers.ModelSerializer):
    """Expects a queryset from views.annotate_lead_qs (items prefetched, last_* annotated)."""

    assigned_to = serializers.SerializerMethodField()
    created_by = serializers.SerializerMethodField()
    items_count = serializers.SerializerMethodField()
    items_preview = serializers.SerializerMethodField()
    follow_up_state = serializers.SerializerMethodField()
    last_note = serializers.SerializerMethodField()
    customer_id = serializers.IntegerField(read_only=True, allow_null=True)
    booking = serializers.SerializerMethodField()
    permissions = serializers.SerializerMethodField()

    class Meta:
        model = Lead
        fields = LIST_FIELDS

    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get("request")
        for f in ("mobile", "alt_mobile"):
            if f in data:
                data[f] = mask_for(request, data[f], owner=instance.created_by_id)
        return data

    def get_permissions(self, obj):
        # List rows only say whether the mobile is shown in full.
        return {"can_view_mobile": can_view_lead_mobile(self.context.get("request"), obj)}

    def _bounds(self):
        b = self.context.get("bounds")
        if b is None:
            b = self.context["bounds"] = follow_up_bounds()
        return b

    def get_assigned_to(self, obj):
        return staff_ref(obj.assigned_to)

    def get_created_by(self, obj):
        return staff_ref(obj.created_by)

    def get_items_count(self, obj):
        return len(obj.items.all())

    def get_items_preview(self, obj):
        return ", ".join(i.name for i in obj.items.all())

    def get_follow_up_state(self, obj):
        return follow_up_state(obj, self._bounds())

    def get_last_note(self, obj):
        if hasattr(obj, "last_kind"):
            return render_note(obj.last_kind, obj.last_outcome, obj.last_notes)
        act = obj.activities.order_by("-created_at", "-id").first()
        return render_note(act.kind, act.call_outcome, act.notes) if act else ""

    def get_booking(self, obj):
        if not obj.booking_id:
            return None
        return {"id": str(obj.booking_id), "ref_id": obj.booking.ref_id}


class LeadDetailSerializer(LeadListSerializer):
    converted_by = serializers.SerializerMethodField()
    enquiry_id = serializers.IntegerField(read_only=True, allow_null=True)
    location = serializers.IntegerField(source="location_id", read_only=True, allow_null=True)
    customer = serializers.SerializerMethodField()
    items = serializers.SerializerMethodField()
    permissions = serializers.SerializerMethodField()

    class Meta:
        model = Lead
        fields = DETAIL_FIELDS

    def get_converted_by(self, obj):
        return staff_ref(obj.converted_by)

    def get_customer(self, obj):
        c = obj.customer
        if c is None:
            return None
        return {
            "id": c.id, "name": display_name(c),
            "mobile": mask_for(self.context.get("request"), c.mobile, owner=obj.created_by_id),
        }

    def get_items(self, obj):
        out = []
        for i in obj.items.all():
            product = i.lab_test if i.product_type == "lab_test" else i.package
            available = product is not None
            src = product if available else i
            out.append({
                "id": i.id,
                "product_type": i.product_type,
                "product_id": product.id if available else None,
                "name": i.name,
                "price": _dec(src.price),
                "offer_price": _dec(src.offer_price),
                "available": available,
            })
        return out

    def get_permissions(self, obj):
        request = self.context.get("request")
        role = role_name(request.user) if request else None
        is_open = obj.status in OPEN_STATUSES
        return {
            "can_edit": is_open,
            # Admins may also reassign closed leads (BE-D4); others open leads only.
            "can_assign": (is_open and role in ASSIGNER_ROLES) or role == "Admin",
            "can_delete": role in DELETE_ROLES,
            "can_convert": is_open,
            "can_view_mobile": can_view_lead_mobile(request, obj),
            "can_edit_mobile": can_edit_lead_mobile(request, obj),
        }


def _dec(v):
    return None if v is None else f"{v:.2f}"


class LeadActivitySerializer(serializers.ModelSerializer):
    user_str = serializers.SerializerMethodField()
    user_role = serializers.SerializerMethodField()

    class Meta:
        model = LeadActivity
        fields = [
            "id", "kind", "call_outcome", "notes", "from_status", "to_status",
            "follow_up_at", "meta", "user_str", "user_role", "created_at",
        ]

    def get_user_str(self, obj):
        return display_name(obj.user) if obj.user_id else None

    def get_user_role(self, obj):
        return role_name(obj.user) if obj.user_id else None


# --------------------------------------------------------------------------
# Input
# --------------------------------------------------------------------------
def _blank(v):
    return "" if v is None else str(v).strip()


class LeadWriteSerializer(serializers.Serializer):
    """Create (§4.4) and PATCH (§4.6) payload. Owner/follow-up are create-only."""

    name = serializers.CharField(max_length=120, allow_blank=True, trim_whitespace=True)
    mobile = serializers.CharField(max_length=30, allow_blank=True)
    alt_mobile = serializers.CharField(required=False, allow_blank=True, allow_null=True, max_length=40)
    email = serializers.EmailField(required=False, allow_blank=True, allow_null=True)
    gender = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    age = serializers.IntegerField(required=False, allow_null=True, min_value=0, max_value=120)
    source = serializers.ChoiceField(choices=SOURCE_VALUES, required=False, allow_null=True, allow_blank=True)
    assigned_to = serializers.IntegerField(required=False, allow_null=True)
    pincode = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    city = serializers.CharField(required=False, allow_blank=True, allow_null=True, max_length=100)
    state = serializers.CharField(required=False, allow_blank=True, allow_null=True, max_length=100)
    address_line = serializers.CharField(required=False, allow_blank=True, allow_null=True, max_length=255)
    preferred_date = serializers.DateField(required=False, allow_null=True)
    preferred_time_slot = serializers.CharField(required=False, allow_blank=True, allow_null=True, max_length=50)
    next_follow_up_at = serializers.DateTimeField(required=False, allow_null=True)
    remarks = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    items = serializers.ListField(child=serializers.DictField(), required=False, allow_null=True)

    def validate_name(self, v):
        v = (v or "").strip()
        if len(v) < 2:
            raise serializers.ValidationError("Name must be at least 2 characters.")
        return v

    def validate_mobile(self, v):
        try:
            return normalize_mobile(v)
        except serializers.ValidationError as e:
            raise serializers.ValidationError(e.detail["mobile"])

    def validate_alt_mobile(self, v):
        v = re.sub(r"\D", "", v or "")
        if len(v) > 15:
            raise serializers.ValidationError("Ensure this field has no more than 15 digits.")
        return v

    def validate_email(self, v):
        return v or None

    def validate_gender(self, v):
        v = _blank(v)
        if v not in GENDER_VALUES:
            raise serializers.ValidationError("Must be one of: Male, Female, Other.")
        return v

    def validate_pincode(self, v):
        v = _blank(v)
        if v and not re.fullmatch(r"\d{6}", v):
            raise serializers.ValidationError("Pincode must be 6 digits.")
        return v

    def validate_city(self, v):
        return _blank(v)

    def validate_state(self, v):
        return _blank(v)

    def validate_address_line(self, v):
        return _blank(v)

    def validate_preferred_time_slot(self, v):
        return _blank(v)

    def validate_remarks(self, v):
        return _blank(v)

    def validate_preferred_date(self, v):
        if v and v < today_ist():
            raise serializers.ValidationError("Preferred date can't be in the past.")
        return v

    def validate_next_follow_up_at(self, v):
        if v is None:
            return None
        try:
            return validate_follow_up(v)
        except serializers.ValidationError as e:
            raise serializers.ValidationError(e.detail["next_follow_up_at"])


class ActivityCreateSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=["call", "note", "follow_up"])
    call_outcome = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    notes = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    next_follow_up_at = serializers.DateTimeField(required=False, allow_null=True)
    status = serializers.CharField(required=False, allow_blank=True, allow_null=True)

    def validate_call_outcome(self, v):
        v = _blank(v)
        if v and v not in CALL_OUTCOME_VALUES:
            raise serializers.ValidationError("Invalid call outcome.")
        return v

    def validate_notes(self, v):
        return _blank(v)

    def validate_status(self, v):
        v = _blank(v)
        if not v:
            return ""
        if v == "converted":
            raise serializers.ValidationError("Use the convert action to convert a lead.")
        if v == "lost":
            raise serializers.ValidationError("Use the status action to mark a lead lost.")
        if v not in OPEN_STATUSES:
            raise serializers.ValidationError("Invalid status.")
        return v

    def validate_next_follow_up_at(self, v):
        if v is None:
            return None
        try:
            return validate_follow_up(v)
        except serializers.ValidationError as e:
            raise serializers.ValidationError(e.detail["next_follow_up_at"])

    def validate(self, attrs):
        kind = attrs["kind"]
        if kind == "call" and not attrs.get("call_outcome"):
            raise serializers.ValidationError({"call_outcome": ["This field is required for calls."]})
        if kind == "note" and not attrs.get("notes"):
            raise serializers.ValidationError({"notes": ["This field is required for notes."]})
        if kind == "follow_up" and "next_follow_up_at" not in attrs:
            raise serializers.ValidationError({"next_follow_up_at": ["This field is required."]})
        if kind != "call":
            attrs["call_outcome"] = ""
        return attrs


class StatusChangeSerializer(serializers.Serializer):
    status = serializers.CharField()
    lost_reason = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    lost_note = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    notes = serializers.CharField(required=False, allow_blank=True, allow_null=True)

    def validate_status(self, v):
        v = _blank(v)
        if v == "converted":
            raise serializers.ValidationError("Use the convert action to convert a lead.")
        if v not in STATUS_VALUES:
            raise serializers.ValidationError("Invalid status.")
        return v

    def validate_lost_note(self, v):
        return _blank(v)

    def validate_notes(self, v):
        return _blank(v)

    def validate(self, attrs):
        if attrs["status"] == "lost":
            reason = _blank(attrs.get("lost_reason"))
            if not reason:
                raise serializers.ValidationError({"lost_reason": ["This field is required."]})
            if reason not in LOST_REASON_VALUES:
                raise serializers.ValidationError({"lost_reason": ["Invalid lost reason."]})
            attrs["lost_reason"] = reason
        return attrs


class PrepareConversionSerializer(serializers.Serializer):
    first_name = serializers.CharField(required=False, allow_blank=True, allow_null=True, max_length=50)
    last_name = serializers.CharField(required=False, allow_blank=True, allow_null=True, max_length=50)
    email = serializers.EmailField(required=False, allow_blank=True, allow_null=True)
    gender = serializers.CharField(required=False, allow_blank=True, allow_null=True, max_length=10)
    age = serializers.IntegerField(required=False, allow_null=True, min_value=0, max_value=120)
