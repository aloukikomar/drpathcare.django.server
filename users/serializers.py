from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied
from .models import Patient, Address,Role,User,Location,OldData
from .utils import (
    can_see_full_mobiles,
    guard_mobile_write,
    mask_for,
    mask_mobile,
    mutable_copy,
    should_mask_mobile_for,
)
from .permissions import is_admin_user
# from django.contrib.auth import get_user_model

# User = get_user_model()


class PatientSerializer(serializers.ModelSerializer):
    user_email = serializers.CharField(source="user.email", read_only=True)
    user_mobile = serializers.SerializerMethodField()
    user_name = serializers.SerializerMethodField()
    user_str = serializers.SerializerMethodField()

    def get_user_name(self, obj):
        if obj.user:
            return f"{obj.user.first_name or ''} {obj.user.last_name or ''}".strip()
        return ""

    def _mobile(self, obj):
        if not obj.user:
            return ""
        mobile = obj.user.mobile or ""
        if should_mask_mobile_for(self.context.get("request"), obj.user):
            mobile = mask_mobile(mobile)
        return mobile

    def get_user_mobile(self, obj):
        return self._mobile(obj)

    def get_user_str(self, obj):
        if obj.user:
            first = obj.user.first_name or ""
            last = obj.user.last_name or ""
            return f"{first} {last} | {self._mobile(obj)}".strip()
        return ""

    def _is_crm_route(self):
        request = self.context.get("request")
        return bool(request and str(getattr(request, "path", "")).startswith("/api/crm/"))

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if "alt_mobile" in data:
            # Full for Admins and the patient's own customer (/client/patients/).
            data["alt_mobile"] = mask_for(self.context.get("request"), data["alt_mobile"], owner=instance.user_id)
        return data

    def to_internal_value(self, data):
        # CRM route, editing: only an Admin may change alt_mobile; a masked or
        # unchanged echo is dropped. Customers keep editing their own on
        # /api/client/patients/.
        if self.instance is not None and self._is_crm_route() and hasattr(data, "get") and "alt_mobile" in data:
            request = self.context.get("request")
            data = mutable_copy(data)
            guard_mobile_write(
                data, "alt_mobile", self.instance.alt_mobile,
                can_see_full_mobiles(getattr(request, "user", None)),
                "Only an Admin can change a mobile number.",
                restore=not self.partial,
            )
        return super().to_internal_value(data)

    class Meta:
        model = Patient
        fields = "__all__"


class LocationSerializer(serializers.ModelSerializer):
    class Meta:
        model = Location
        fields = ["id", "pincode", "city", "state", "country"]


# -----------------------------
# Role Serializer
# -----------------------------
class RoleSerializer(serializers.ModelSerializer):
    class Meta:
        model = Role
        fields = "__all__"


class UserMiniSerializer(serializers.ModelSerializer):
    name = serializers.SerializerMethodField()
    mobile = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = ("id", "name","mobile")

    def _mobile(self, obj):
        mobile = obj.mobile or ""
        if should_mask_mobile_for(self.context.get("request"), obj):
            mobile = mask_mobile(mobile)
        return mobile

    def get_name(self, obj):
        if obj.first_name or obj.last_name:
            return f"{obj.first_name or ''} {obj.last_name or ''}".strip()
        return self._mobile(obj)

    def get_mobile(self, obj):
        return self._mobile(obj)

# -----------------------------
# User Serializer
# -----------------------------
class UserSerializer(serializers.ModelSerializer):
    role_name = serializers.CharField(source="role.name", read_only=True)

    # 👇 NEW FIELDS
    parent = serializers.PrimaryKeyRelatedField(
        queryset=User.objects.all(),
        required=False,
        allow_null=True
    )
    parent_name = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = (
            "id",
            "email",
            "mobile",
            "first_name",
            "last_name",
            "gender",
            "date_of_birth",
            "age",
            "user_code",        # ✅ ADD
            "role",
            "role_name",
            "mpin",
            "parent",           # ✅ ADD (id only, writeable)
            "parent_name",      # ✅ ADD (read-only display)
            "is_staff",
            "is_active",
            "created_at",
            "updated_at",
        )
        read_only_fields = (
            "id",
            "role_name",
            "parent_name",
            "created_at",
            "updated_at",
        )

    # -----------------------------
    # Helpers
    # -----------------------------
    def get_parent_name(self, obj):
        if not obj.parent:
            return None
        return f"{obj.parent.first_name} {obj.parent.last_name}".strip()

    # Only an Admin may change these (on anyone, including themselves).
    ADMIN_ONLY_FIELDS = ("role", "parent", "is_staff", "is_active")

    def _requester(self):
        request = self.context.get("request")
        user = getattr(request, "user", None)
        if user is None or not getattr(user, "is_authenticated", False):
            return None
        return user

    @staticmethod
    def _value_key(value):
        # FK values arrive as model instances; compare by pk.
        return getattr(value, "pk", value)

    def _current_key(self, instance, field):
        if field in ("role", "parent"):
            return getattr(instance, f"{field}_id")
        return getattr(instance, field)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if should_mask_mobile_for(self.context.get("request"), instance):
            data["mobile"] = mask_mobile(data["mobile"])
        # MPIN is a login secret: only the user themself (the mobile app's
        # edit-profile pre-fills it) and Admins (CRM Settings) may read it.
        requester = self._requester()
        if not (
            requester is not None
            and (requester.pk == instance.pk or is_admin_user(requester))
        ):
            data.pop("mpin", None)
        return data

    def to_internal_value(self, data):
        # Editing: a masked or unchanged mobile echo is dropped for everyone;
        # any other value needs an Admin (own profile included). Creating
        # (customer forms) keeps mobile required and editable.
        if self.instance is not None and hasattr(data, "get") and "mobile" in data:
            request = self.context.get("request")
            allowed = request is None or can_see_full_mobiles(self._requester())
            data = mutable_copy(data)
            guard_mobile_write(
                data, "mobile", self.instance.mobile, allowed,
                "Only an Admin can change a mobile number.",
                restore=not self.partial,
            )
        return super().to_internal_value(data)

    def validate(self, attrs):
        attrs = super().validate(attrs)
        requester = self._requester()
        if requester is None or is_admin_user(requester):
            return attrs  # internal use / Admin: no extra limits

        instance = self.instance
        if instance is None:
            # Non-Admin create (customer forms in the CRM / mobile app): always
            # a plain active customer, never staff, no parent, no MPIN.
            for field in self.ADMIN_ONLY_FIELDS + ("mpin",):
                attrs.pop(field, None)
            return attrs

        is_self = instance.pk == requester.pk
        if instance.role_id and not is_self:
            raise PermissionDenied(
                {"detail": "Only an Admin can edit another staff member's profile."}
            )

        guarded = list(self.ADMIN_ONLY_FIELDS)
        if not is_self:
            guarded.append("mpin")  # own MPIN stays editable (mobile edit-profile)
        for field in guarded:
            if field not in attrs:
                continue
            if self._value_key(attrs[field]) == self._current_key(instance, field):
                # CRM Settings PATCHes the whole object: unchanged = ignore.
                attrs.pop(field)
                continue
            raise PermissionDenied({field: [f"Only an Admin can change {field}."]})
        return attrs


class SendOTPSerializer(serializers.Serializer):
    mobile = serializers.CharField(max_length=15)

class VerifyOTPSerializer(serializers.Serializer):
    mobile = serializers.CharField(max_length=15)
    otp = serializers.CharField(max_length=6)


class AddressSerializer(serializers.ModelSerializer):
    pincode = serializers.CharField(source="location.pincode", read_only=True)
    city = serializers.CharField(source="location.city", read_only=True)
    state = serializers.CharField(source="location.state", read_only=True)
    user_mobile = serializers.SerializerMethodField()
    user_name = serializers.SerializerMethodField()
    user_str = serializers.SerializerMethodField()
    location = LocationSerializer(read_only=True)
    user = UserSerializer(read_only=True)
    # Writable IDs
    location_id = serializers.PrimaryKeyRelatedField(
        queryset=Location.objects.all(), source="location", write_only=True
    )
    user_id = serializers.PrimaryKeyRelatedField(
        queryset=User.objects.all(), source="user", write_only=True
    )

    def get_user_name(self, obj):
        if obj.user:
            return f"{obj.user.first_name or ''} {obj.user.last_name or ''}".strip()
        return ""

    def _mobile(self, obj):
        if not obj.user:
            return ""
        mobile = obj.user.mobile or ""
        if should_mask_mobile_for(self.context.get("request"), obj.user):
            mobile = mask_mobile(mobile)
        return mobile

    def get_user_mobile(self, obj):
        return self._mobile(obj)

    def get_user_str(self, obj):
        if obj.user:
            first = obj.user.first_name or ""
            last = obj.user.last_name or ""
            return f"{first} {last} | {self._mobile(obj)}".strip()
        return ""

    class Meta:
        model = Address
        fields = "__all__"


class VerifyMPINSerializer(serializers.Serializer):
    mobile = serializers.CharField(max_length=15)
    mpin = serializers.CharField(min_length=6, max_length=6)

    def validate_mpin(self, value):
        if not value.isdigit():
            raise serializers.ValidationError("MPIN must be numeric")
        return value


# Phone columns inside OldData.data (users.constants.OLD_DATA_ALLOWED_COLUMNS).
OLD_DATA_PHONE_KEYS = ("mob no", "alt mob no", "whatsapp no")
OLD_DATA_MOBILE_MESSAGE = "Only an Admin can change a mobile number."


class OldDataSerializer(serializers.ModelSerializer):
    class Meta:
        model = OldData
        fields = "__all__"

    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get("request")
        data["mobile"] = mask_for(request, data.get("mobile"))
        if isinstance(data.get("data"), dict):
            row = dict(data["data"])  # a copy: never touch the instance's dict
            for key in OLD_DATA_PHONE_KEYS:
                if row.get(key):
                    row[key] = mask_for(request, row[key])
            data["data"] = row
        return data

    def to_internal_value(self, data):
        # Editing: masked / unchanged phone values are kept as stored; any
        # other change needs an Admin.
        if self.instance is not None and hasattr(data, "get"):
            request = self.context.get("request")
            allowed = can_see_full_mobiles(getattr(request, "user", None))
            data = mutable_copy(data)
            guard_mobile_write(
                data, "mobile", self.instance.mobile, allowed, OLD_DATA_MOBILE_MESSAGE,
                restore=not self.partial,
            )
            row = data.get("data")
            if isinstance(row, dict):
                current = self.instance.data if isinstance(self.instance.data, dict) else {}
                row = dict(row)
                for key in OLD_DATA_PHONE_KEYS:
                    if key not in row:
                        continue
                    guard_mobile_write(row, key, current.get(key), allowed, OLD_DATA_MOBILE_MESSAGE)
                    if key not in row and key in current:
                        row[key] = current[key]  # echo dropped: keep the stored value
                data["data"] = row
        return super().to_internal_value(data)