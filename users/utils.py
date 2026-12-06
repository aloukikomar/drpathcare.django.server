MASK_ROLE_NAME = "Phlebo"


def mask_mobile(mobile):
    """Mask the middle 5 characters of a mobile number, e.g. 8001234567 -> 80xxxxx67."""
    if not mobile or len(mobile) < 6:
        return mobile

    length = len(mobile)
    if length <= 5:
        return "x" * length

    prefix_len = (length - 5) // 2
    suffix_len = length - 5 - prefix_len
    prefix = mobile[:prefix_len]
    suffix = mobile[length - suffix_len:] if suffix_len else ""
    return f"{prefix}{'x' * 5}{suffix}"


def should_mask_mobile_for(request, target_user):
    """True if `request`'s caller is a Phlebo and `target_user` isn't the caller themself."""
    if request is None:
        return False

    caller = getattr(request, "user", None)
    if not caller or not getattr(caller, "is_authenticated", False):
        return False

    role = getattr(caller, "role", None)
    if not role or role.name != MASK_ROLE_NAME:
        return False

    if target_user is not None and target_user.pk == caller.pk:
        return False

    return True


def filter_assignable_staff(qs, requester):
    """
    Narrow a User queryset to the staff `requester` may pick as a booking
    agent. Extracted unchanged from UserViewSet.get_queryset (?staff=1):

      Admin            -> all staff (role not null)
      Verifier         -> Root Managers
      Report Uploader  -> Health Managers
      Health Manager   -> Dietitians
      anyone else      -> requester.get_assigned_users (self + team);
                          a view_all role other than Admin/Verifier gets
                          None from get_assigned_users -> empty list.

    Does not filter is_active; callers decide (assignable_staff_queryset does).
    """
    qs = qs.filter(role__isnull=False)
    role = getattr(requester, "role", None)
    role_name = role.name if role else None
    if requester and role_name != 'Admin':
        if role_name == 'Verifier':
            qs = qs.filter(role__name='Root Manager')
        elif role_name == 'Report Uploader':
            qs = qs.filter(role__name='Health Manager')
        elif role_name == 'Health Manager':
            qs = qs.filter(role__name='Dietitian')
        else:
            user_list = requester.get_assigned_users if requester.get_assigned_users else []
            qs = qs.filter(id__in=user_list)
    return qs


def assignable_staff_queryset(requester):
    """Active staff `requester` may assign to a booking (same as GET /api/crm/users/?staff=1)."""
    from users.models import User
    return filter_assignable_staff(User.objects.filter(is_active=True), requester)
