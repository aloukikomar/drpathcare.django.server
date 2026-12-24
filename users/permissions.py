"""
Shared DRF permissions: who counts as CRM staff and who counts as Admin.

Website customers log in with an OTP (auth/verify-customer-otp/) and get the
same SimpleJWT token as staff; the only difference is that a customer has no
`role`. The project's default permission is plain IsAuthenticated, so every
staff-only endpoint has to say so explicitly with one of these classes.

- Staff  = logged in, active, `role` set (same rule the CRM / mobile logins
  use: auth/verify-otp/ and auth/verify-mpin/ refuse users without a role).
- Admin  = staff whose role is named "Admin" (bookings.utils.workflow_rules
  .is_admin; the CRM's ADMIN_ROLES=[1] is the same row).
"""
from rest_framework.permissions import SAFE_METHODS, BasePermission

from bookings.utils.workflow_rules import is_admin

STAFF_ONLY_MESSAGE = "This endpoint is available to CRM staff only."
ADMIN_ONLY_MESSAGE = "Only an Admin can do this."


def is_staff_user(user) -> bool:
    return bool(
        user
        and getattr(user, "is_authenticated", False)
        and getattr(user, "is_active", False)
        and getattr(user, "role_id", None)
    )


def is_admin_user(user) -> bool:
    return is_staff_user(user) and is_admin(user)


class IsStaffUser(BasePermission):
    """Logged-in, active user with a CRM role (customers get 403)."""

    message = STAFF_ONLY_MESSAGE

    def has_permission(self, request, view):
        return is_staff_user(request.user)


class IsAdminRole(BasePermission):
    """Staff whose role is "Admin"."""

    message = ADMIN_ONLY_MESSAGE

    def has_permission(self, request, view):
        return is_admin_user(request.user)


class IsStaffOrReadOnly(BasePermission):
    """Any logged-in user may read; writes need staff."""

    message = STAFF_ONLY_MESSAGE

    def has_permission(self, request, view):
        if not (request.user and request.user.is_authenticated):
            return False
        return request.method in SAFE_METHODS or is_staff_user(request.user)


class IsStaffOnCRMRoute(BasePermission):
    """
    For viewsets registered under both /api/crm/... and /api/client/...
    (patients, addresses, location): the CRM registration (router basename
    starting with "crm-") needs staff, the client one only a login.
    """

    message = STAFF_ONLY_MESSAGE

    def has_permission(self, request, view):
        if not (request.user and request.user.is_authenticated):
            return False
        if str(getattr(view, "basename", "") or "").startswith("crm-"):
            return is_staff_user(request.user)
        return True


def has_crm_permission(user, key: str) -> bool:
    """
    Same rule as the CRM's hasPermission(): staff whose role has view_all, or
    whose role.permissions / own custome_permissions list contains `key`
    (e.g. "lab_products", "content_management").
    """
    if not is_staff_user(user):
        return False
    role = user.role
    if getattr(role, "view_all", False):
        return True
    role_perms = getattr(role, "permissions", None) or []
    user_perms = getattr(user, "custome_permissions", None) or []
    return (isinstance(role_perms, list) and key in role_perms) or (
        isinstance(user_perms, list) and key in user_perms
    )


def staff_read_crm_permission_write(key: str):
    """
    Permission class: any staff may read (booking forms, the mobile app and
    lead pickers read the catalogue); writes need CRM permission `key` -
    the same users who see that page in the CRM sidebar.
    """

    class _Perm(BasePermission):
        message = "You don't have permission to change this."

        def has_permission(self, request, view):
            if request.method in SAFE_METHODS:
                return is_staff_user(request.user)
            return has_crm_permission(request.user, key)

    _Perm.__name__ = f"StaffReadWrite_{key}"
    return _Perm
