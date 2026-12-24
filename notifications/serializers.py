from django.core.exceptions import ObjectDoesNotExist
from rest_framework import serializers
from .models import Notification
from .models import Enquiry
from users.models import User,Role
from users.utils import (
    can_see_full_mobiles,
    guard_mobile_write,
    mask_for,
    mask_mobile,
    mutable_copy,
    should_mask_mobile_for,
)

class NotificationSerializer(serializers.ModelSerializer):
    recipient_mobile = serializers.SerializerMethodField()
    recipient_email = serializers.CharField(source="recipient.email", read_only=True)

    def get_recipient_mobile(self, obj):
        if not obj.recipient:
            return None
        mobile = obj.recipient.mobile or ""
        if should_mask_mobile_for(self.context.get("request"), obj.recipient):
            mobile = mask_mobile(mobile)
        return mobile

    class Meta:
        model = Notification
        fields = [
            "id", "recipient", "recipient_mobile","recipient_email", "notification_type",
            "subject", "message", "status", "error_message",
            "content_type", "object_id", "created_at", "updated_at"
        ]
        read_only_fields = ["status", "error_message", "created_at", "updated_at"]


class EnquirySerializer(serializers.ModelSerializer):
    # mobile = serializers.SerializerMethodField()
    agent_str = serializers.SerializerMethodField()
    lead_id = serializers.SerializerMethodField()

    class Meta:
        model = Enquiry
        fields = "__all__"

    def to_representation(self, instance):
        data = super().to_representation(instance)
        data["mobile"] = mask_for(self.context.get("request"), data.get("mobile"))
        return data

    def to_internal_value(self, data):
        # Editing (CRM / mobile app): only an Admin may change the number; a
        # masked or unchanged echo is dropped. Public create is unchanged.
        if self.instance is not None and hasattr(data, "get") and "mobile" in data:
            request = self.context.get("request")
            data = mutable_copy(data)
            guard_mobile_write(
                data, "mobile", self.instance.mobile,
                can_see_full_mobiles(getattr(request, "user", None)),
                "Only an Admin can change a mobile number.",
                restore=not self.partial,
            )
        return super().to_internal_value(data)

    def get_lead_id(self, obj):
        # Reverse OneToOne (leads.Lead.enquiry) raises when no lead exists.
        try:
            lead = getattr(obj, "lead", None)
        except ObjectDoesNotExist:
            return None
        return lead.id if lead else None

    def get_agent_str(self, obj):
        if obj.agent and obj.agent_id !=40:
            return obj.agent.full_name + " - " + (obj.agent.role.name if obj.agent.role else "User")
        else:
            return "Online"
    # def get_mobile(self, obj):
    #     mobile = obj.mobile or ""
    #     if len(mobile) < 6:
    #         return mobile  # cannot mask properly

    #     # Mask mobile: 800xxxx271
    #     return f"{mobile[:3]}xxxx{mobile[-3:]}"


class EnquiryToUserSerializer(serializers.Serializer):
    first_name = serializers.CharField(required=False, allow_blank=True)
    last_name = serializers.CharField(required=False, allow_blank=True)
    email = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    gender = serializers.CharField(required=False, default="Male")
    age = serializers.IntegerField(required=False, allow_null=True)

    def create(self, validated_data):
        enquiry = self.context["enquiry"]

        # ✔ Email must ALWAYS exist → use blank string if missing
        email = validated_data.get("email") or ""

        # ✔ Mobile comes from enquiry (correct + safe)
        user = User.objects.create(
            mobile=enquiry.mobile,
            email=email,
            first_name=validated_data.get("first_name", enquiry.name.split()[0] if enquiry.name else ""),
            last_name=validated_data.get("last_name", ""),
            gender=validated_data.get("gender", "Male"),
            age=validated_data.get("age"),
        )

        # Link enquiry → user
        enquiry.user = user
        enquiry.save(update_fields=["user"])

        return user

    def update(self, instance, validated_data):
        # Not used for convert()
        pass
