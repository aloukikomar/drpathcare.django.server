from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied
from .models import Patient, Address,Role,User,Location,OldData
from .utils import mask_mobile, should_mask_mobile_for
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

    def update(self, instance, validated_data):
        # A Phlebo must not be able to change another user's mobile number —
        # they only ever see the masked value, so any "edit" would just be
        # them overwriting it with garbage (or a guessed real number).
        if should_mask_mobile_for(self.context.get("request"), instance):
            validated_data.pop("mobile", None)
        return super().update(instance, validated_data)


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


class OldDataSerializer(serializers.ModelSerializer):
    class Meta:
        model = OldData
        fields = "__all__"