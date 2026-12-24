from rest_framework import viewsets, filters
from rest_framework.permissions import IsAuthenticated, AllowAny
from .models import Notification, Enquiry, PushDevice
from .serializers import (
    NotificationSerializer,
    EnquirySerializer,
    EnquiryToUserSerializer,
)
from drpathcare.pagination import StandardResultsSetPagination
from rest_framework.decorators import action,api_view,permission_classes
from rest_framework.response import Response
from rest_framework import status
from users.models import User
from datetime import datetime
from django.utils.timezone import make_aware
from users.permissions import IsStaffUser


class NotificationViewSet(viewsets.ModelViewSet):
    # select_related: the serializer reads recipient.mobile / recipient.email
    # on every row (was one extra query per row).
    queryset = Notification.objects.select_related("recipient")
    serializer_class = NotificationSerializer
    permission_classes = [IsStaffUser]
    pagination_class = StandardResultsSetPagination
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = [
        "recipient__first_name",
        "recipient__last_name",
        "recipient__mobile",
    ]
    ordering_fields = ["created_at"]

    def get_queryset(self):
        qs = super().get_queryset()
        recipient_id = self.request.query_params.get("recipient")
        notification_type = self.request.query_params.get("notification_type")
        status = self.request.query_params.get("status")

        if recipient_id:
            qs = qs.filter(recipient_id=recipient_id)
        if notification_type:
            qs = qs.filter(notification_type=notification_type)
        if status:
            qs = qs.filter(status=status)

        # ----------------------------------
        # DATE RANGE FILTER
        # ----------------------------------
        date_from = self.request.query_params.get("date_from")
        date_to = self.request.query_params.get("date_to")

        if date_from:
            try:
                start = make_aware(datetime.strptime(date_from, "%Y-%m-%d"))
                qs = qs.filter(created_at__gte=start)
            except ValueError:
                pass

        if date_to:
            try:
                end = make_aware(
                    datetime.strptime(date_to, "%Y-%m-%d")
                    .replace(hour=23, minute=59, second=59)
                )
                qs = qs.filter(created_at__lte=end)
            except ValueError:
                pass

        return qs


class EnquiryViewSet(viewsets.ModelViewSet):
    queryset = Enquiry.objects.all().order_by("-created_at")
    serializer_class = EnquirySerializer
    pagination_class = StandardResultsSetPagination
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = [
        "name","mobile"
    ]

    def get_permissions(self):
        # Only creating is public (website "Get a callback" / footer forms).
        # Listing, viewing, editing and deleting need a logged-in user
        # (get_queryset then limits it to CRM staff).
        if self.action == "create":
            return [AllowAny()]
        return [IsStaffUser()]
    ordering_fields = ["id","name","created_at"]

    def get_queryset(self):
        user = self.request.user

        # ✔ CRM-only access (customers have no role)
        if not user.role:
            return Enquiry.objects.none()

        # serializer reads agent + agent.role on every row
        qs = Enquiry.objects.select_related("agent__role", "user", "lead").order_by("-created_at")
        if user.role.name != 'Admin':
            qs = qs.filter(agent = user)

        # ----------------------------------
        # DATE RANGE FILTER
        # ----------------------------------
        date_from = self.request.query_params.get("date_from")
        date_to = self.request.query_params.get("date_to")

        if date_from:
            try:
                start = make_aware(datetime.strptime(date_from, "%Y-%m-%d"))
                qs = qs.filter(created_at__gte=start)
            except ValueError:
                pass

        if date_to:
            try:
                end = make_aware(
                    datetime.strptime(date_to, "%Y-%m-%d")
                    .replace(hour=23, minute=59, second=59)
                )
                qs = qs.filter(created_at__lte=end)
            except ValueError:
                pass

        return qs


    # ----------------------------------------------
    # ⭐ NEW: Auto-link enquiry → existing user
    # ----------------------------------------------
    def create(self, request, *args, **kwargs):
        mobile = request.data.get("mobile")
        agent_code = request.data.get("agent_code")
        # find user by mobile
        user = None
        if mobile:
            user = User.objects.filter(mobile=mobile).first()

        if agent_code:
            agent = User.objects.filter(user_code=agent_code,role__isnull=False).first()

        # pass user into serializer context
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        enquiry = serializer.save(user=user)
        if agent_code:
            enquiry = serializer.save(agent=agent)

        return Response(
            EnquirySerializer(enquiry, context=self.get_serializer_context()).data,
            status=status.HTTP_201_CREATED
        )

    # ----------------------------------------------
    # ⭐ NEW: Convert Enquiry → Customer (User)
    #    (Fully aligned with OTP method)
    # ----------------------------------------------
    @action(detail=True, methods=["post"])
    def convert(self, request, pk=None):
        enquiry = self.get_object()

        # same logic as VerifyCustomerOTPView
        email = request.data.get("email") or None
        first_name = request.data.get("first_name")
        last_name = request.data.get("last_name")
        gender = request.data.get("gender") or "Male"
        age = request.data.get("age")
        dob = request.data.get("date_of_birth")

        # Prevent duplicate-user creation
        existing = User.objects.filter(mobile=enquiry.mobile).first()
        if existing:
            return Response(
                {"error": "A customer already exists for this mobile"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            user = User.objects.create(
                mobile=enquiry.mobile,
                email=email,  # NULL allowed, behaves same as OTP
                first_name=first_name or enquiry.name,
                last_name=last_name or "",
                gender=gender,
                date_of_birth=dob,
                age=age,
            )
        except Exception as e:
            return Response(
                {"error": "Failed to create customer", "details": str(e)},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Link enquiry to this new user
        enquiry.user = user
        enquiry.save(update_fields=["user"])

        return Response(
            {
                "message": "Customer created successfully",
                "user_id": user.id,
            },
            status=status.HTTP_201_CREATED,
        )



@api_view(["POST"])
@permission_classes([IsAuthenticated])
def register_push_device(request):
    token = request.data.get("token")
    platform = request.data.get("platform")

    if not token:
        return Response(
            {"error": "Expo push token is required"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if platform not in ("android", "ios"):
        return Response(
            {"error": "Invalid platform"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    PushDevice.objects.update_or_create(
        expo_push_token=token.strip(),
        defaults={
            "user": request.user,
            "platform": platform,
            "role": getattr(request.user.role, "name", None),
            "is_active": True,
        },
    )

    return Response({"ok": True})


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def logout_push_device(request):
    token = request.data.get("token")
    if token:
        PushDevice.objects.filter(expo_push_token=token).update(is_active=False)
    return Response({"ok": True})