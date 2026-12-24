from rest_framework import viewsets, permissions
from users.models import Role,User
from users.serializers import UserSerializer, RoleSerializer
from drpathcare.pagination import StandardResultsSetPagination
from rest_framework import filters 
from rest_framework import status
from rest_framework.response import Response
from users.utils import filter_assignable_staff
from users.permissions import IsAdminRole, IsStaffUser, is_admin_user
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError

ADMIN_ROLE_NAME = "Admin"


def check_can_deactivate(requester, target):
    """400 for deactivating yourself or the last active Admin."""
    if target.pk == requester.pk:
        raise ValidationError({"detail": "You can't deactivate yourself."})
    check_not_last_admin(target, "deactivate")


def check_not_last_admin(target, verb):
    if not (target.is_active and target.role_id and target.role.name == ADMIN_ROLE_NAME):
        return
    others = (
        User.objects.filter(role__name=ADMIN_ROLE_NAME, is_active=True)
        .exclude(pk=target.pk)
        .exists()
    )
    if not others:
        raise ValidationError({"detail": f"You can't {verb} the last active Admin."})

# -----------------------------
# Role CRUD
# -----------------------------
class RoleViewSet(viewsets.ModelViewSet):
    queryset = Role.objects.all()
    serializer_class = RoleSerializer
    permission_classes = [IsStaffUser]
    pagination_class = StandardResultsSetPagination

    def get_permissions(self):
        # Reading roles: any staff (CRM Settings loads them for Admins).
        # Changing a role's name / permissions / view_all: Admin only.
        if self.action in ("list", "retrieve"):
            return [IsStaffUser()]
        return [IsAdminRole()]


# -----------------------------
# User CRUD
# -----------------------------
class UserViewSet(viewsets.ModelViewSet):
    queryset = User.objects.all()
    serializer_class = UserSerializer
    # Staff only: customers (no role) get 403. Field-level rules (mpin
    # visibility, Admin-only role/parent/is_staff/is_active) live in
    # UserSerializer.
    permission_classes = [IsStaffUser]
    pagination_class = StandardResultsSetPagination
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ["email", "mobile", "first_name", "last_name"]
    ordering_fields = [
        "email",
        "mobile",
        "first_name",
        "last_name",
        "date_of_birth",
        "created_at",
        "id",
    ]
    ordering = ["first_name", "last_name"]

    # Actions on one user where an Admin may load an inactive user
    # (open it in Settings, edit it, reactivate it).
    ADMIN_INACTIVE_ACTIONS = ("retrieve", "update", "partial_update", "activate", "destroy")

    def get_queryset(self):
        qs = super().get_queryset().select_related("role", "parent")
        params = self.request.query_params
        admin = is_admin_user(self.request.user)

        # is_active=true (default) | false | all. Non-true values are Admin
        # only; for anyone else the param is ignored (active only).
        active = (params.get("is_active") or "true").strip().lower()
        if self.request.query_params.get("staff"):
            # Staff a requester may pick as a booking agent (shared with the
            # bookings bulk-action endpoint). Always active only.
            qs = filter_assignable_staff(qs.filter(is_active=True), self.request.user)
        elif admin and self.action in self.ADMIN_INACTIVE_ACTIONS:
            pass
        elif admin and active == "false":
            qs = qs.filter(is_active=False)
        elif admin and active == "all":
            pass
        else:
            qs = qs.filter(is_active=True)

        # user_type=all (default) | employee | customer
        user_type = (params.get("user_type") or "all").strip().lower()
        if user_type == "employee":
            qs = qs.filter(role__isnull=False)
        elif user_type == "customer":
            qs = qs.filter(role__isnull=True)
        return qs

    def perform_update(self, serializer):
        # is_active=False / role change through PATCH: same guards as DELETE
        # (the serializer already limits these fields to Admins).
        instance = serializer.instance
        data = serializer.validated_data
        if data.get("is_active") is False and instance.is_active:
            check_can_deactivate(self.request.user, instance)
        if "role" in data:
            new_role = data.get("role")
            if (new_role.pk if new_role else None) != instance.role_id:
                check_not_last_admin(instance, "change the role of")
        serializer.save()

    # ------------------------------------------------------
    # ⭐ FIX: allow email="" or null just like OTP creation
    # ------------------------------------------------------
    def create(self, request, *args, **kwargs):
        data = request.data.copy()

        # convert empty email "" → None
        if not data.get("email"):
            data["email"] = None

        serializer = self.get_serializer(data=data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)

        return Response(serializer.data, status=status.HTTP_201_CREATED)

    # ------------------------------------------------------
    # ⭐ FIX: update also must allow empty email=""
    # ------------------------------------------------------
    def update(self, request, *args, **kwargs):
        partial = kwargs.pop("partial", False)
        instance = self.get_object()

        data = request.data.copy()

        # convert empty "" → None
        if data.get("email") == "":
            data["email"] = None
    
        serializer = self.get_serializer(instance, data=data, partial=partial)
        serializer.is_valid(raise_exception=True)
        self.perform_update(serializer)

        return Response(serializer.data)
    
    def get_permissions(self):
        # DELETE deactivates the user (is_active=False) and POST activate/
        # reactivates: Admin only, same as changing is_active through PATCH.
        if self.action in ("destroy", "activate"):
            return [IsAdminRole()]
        return super().get_permissions()

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        check_can_deactivate(request.user, instance)

        # Instead of deleting from DB, just deactivate
        if instance.is_active:
            instance.is_active = False
            instance.save(update_fields=["is_active", "updated_at"])
        
        return Response(
            {"detail": "User deactivated successfully."}, 
            status=status.HTTP_204_NO_CONTENT
        )

    @action(detail=True, methods=["post"], url_path="activate")
    def activate(self, request, pk=None):
        """POST /crm/users/<id>/activate/ (Admin): reactivate; returns the user."""
        instance = self.get_object()
        if not instance.is_active:
            instance.is_active = True
            instance.save(update_fields=["is_active", "updated_at"])
        return Response(self.get_serializer(instance).data)
