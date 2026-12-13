from rest_framework.permissions import BasePermission

from .services import is_lead_user


class IsLeadUser(BasePermission):
    """Sales roles only (LEADS_SPEC.md §5.1)."""

    message = "Leads are available to sales staff only."

    def has_permission(self, request, view):
        return is_lead_user(request.user)
