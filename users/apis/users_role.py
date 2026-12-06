from rest_framework import viewsets, permissions
from users.models import Role,User
from users.serializers import UserSerializer, RoleSerializer
from drpathcare.pagination import StandardResultsSetPagination
from rest_framework import filters 
from rest_framework import status
from rest_framework.response import Response
from users.utils import filter_assignable_staff

# -----------------------------
# Role CRUD
# -----------------------------
class RoleViewSet(viewsets.ModelViewSet):
    queryset = Role.objects.all()
    serializer_class = RoleSerializer
    permission_classes = [permissions.IsAuthenticated]
    pagination_class = StandardResultsSetPagination


# -----------------------------
# User CRUD
# -----------------------------
class UserViewSet(viewsets.ModelViewSet):
    queryset = User.objects.all()
    serializer_class = UserSerializer
    permission_classes = [permissions.IsAuthenticated]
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

    def get_queryset(self):
        qs = super().get_queryset()
        qs = qs.filter(is_active=True)
        if self.request.query_params.get("staff"):
            # Staff a requester may pick as a booking agent (shared with the
            # bookings bulk-action endpoint).
            qs = filter_assignable_staff(qs, self.request.user)
        return qs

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
    
    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        
        # Instead of deleting from DB, just deactivate
        instance.is_active = False 
        instance.save()
        
        return Response(
            {"detail": "User deactivated successfully."}, 
            status=status.HTTP_204_NO_CONTENT
        )
