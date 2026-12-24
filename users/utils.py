"""
Mobile-number masking (PLAN_mobile_masking.md).

Rules:
- Only Admins (FULL_MOBILE_ROLES) see full numbers in the CRM. Every other
  staff role sees the masked form, except their own number.
- Customers (no role) only reach their own data, so they always see it in full.
- With no request (internal / background use) numbers are masked: callers
  that legitimately need full numbers pass the request.
- A masked or unchanged value sent back on save never overwrites the real
  number (is_masked_echo / guard_mobile_write).
"""
import re

from rest_framework.exceptions import PermissionDenied, ValidationError

FULL_MOBILE_ROLES = ["Admin"]

MASKED_VALUE_ERROR = "Enter the full number, not a masked one."


def mask_mobile(mobile):
    """
    Mask a mobile number.

    - 10+ digits: the last 10 digits become first 3 + "xxxx" + last 3;
      anything before them (+91, 91, spaces) is kept:
      8001234271 -> 800xxxx271, +918001234271 -> +91800xxxx271.
    - otherwise 7-9 characters: keep the first 2 and last 2, the middle is x.
    - 6 characters or fewer: all x.
    - empty / None: returned as is.
    """
    if not mobile:
        return mobile
    s = str(mobile)
    digit_positions = [i for i, ch in enumerate(s) if ch.isdigit()]
    if len(digit_positions) >= 10:
        last10 = digit_positions[-10:]
        hide = set(last10[3:7])
        return "".join("x" if i in hide else ch for i, ch in enumerate(s))
    if len(s) >= 7:
        return s[:2] + "x" * (len(s) - 4) + s[-2:]
    return "x" * len(s)


def _caller(request):
    user = getattr(request, "user", None) if request is not None else None
    if user is None or not getattr(user, "is_authenticated", False):
        return None
    return user


def can_see_full_mobiles(user):
    """True for an authenticated, active user whose role is in FULL_MOBILE_ROLES (Admin)."""
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    if not getattr(user, "is_active", True):
        return False
    role = getattr(user, "role", None)
    return bool(role and role.name in FULL_MOBILE_ROLES)


def should_mask_mobile_for(request, target_user):
    """
    True if `target_user`'s mobile must be masked for `request`'s caller:
    no request / not logged in -> mask; customer (no role) -> don't;
    Admin -> don't; the caller's own number -> don't; anyone else -> mask.
    """
    caller = _caller(request)
    if caller is None:
        return True
    if not getattr(caller, "role_id", None):
        return False
    if can_see_full_mobiles(caller):
        return False
    if target_user is not None and getattr(target_user, "pk", None) == caller.pk:
        return False
    return True


def mask_for(request, raw, owner=None):
    """
    `raw` (a plain mobile string: enquiry, old data, alt_mobile, lead, ...) as
    `request`'s caller may see it: full for an Admin, for `owner` (a user or a
    user id; for leads the creator) and for a customer (no role, own data);
    masked for everyone else and when there is no request.
    """
    if not raw:
        return raw
    caller = _caller(request)
    if caller is None:
        return mask_mobile(raw)
    if not getattr(caller, "role_id", None) or can_see_full_mobiles(caller):
        return raw
    owner_id = getattr(owner, "pk", owner)
    if owner_id is not None and owner_id == caller.pk:
        return raw
    return mask_mobile(raw)


def _norm(value):
    """Digits and x's only (spaces, +, - dropped), lower case."""
    return re.sub(r"[^0-9x]", "", str(value if value is not None else "").lower())


def looks_masked(value):
    return "x" in str(value or "").lower()


def is_masked_echo(value, current):
    """
    True when `value` is `current` sent back unchanged or in its masked form
    (mask_mobile(current)), ignoring spaces / + / - and the +91 / 91 / 0
    prefix in front of a 10-digit number.
    """
    v, c = _norm(value), _norm(current)
    if v == c:
        return True
    if not c:
        return False
    if v == _norm(mask_mobile(current)):
        return True
    if len(v) >= 10 and len(c) >= 10:
        v10, c10 = v[-10:], c[-10:]
        if v[:-10] in ("", "91", "0", c[:-10]) and v10 in (c10, mask_mobile(c10)):
            return True
    return False


def guard_mobile_write(data, field, current, allowed, message, restore=False):
    """
    Edit rule for one mobile `field` in the mutable payload `data`:
    - a masked or unchanged echo of `current` is dropped (never saved), for
      everyone; with restore=True (a full PUT, where the field is required)
      it is replaced by `current` instead
    - any other value from a caller who isn't `allowed` -> 403 {field: [message]}
    - an allowed caller sending a masked value that isn't an echo -> 400
    """
    if field not in data:
        return
    value = data.get(field)
    if is_masked_echo(value, current):
        if restore:
            data[field] = current
        else:
            data.pop(field)
        return
    if not allowed:
        raise PermissionDenied({field: [message]})
    if looks_masked(value):
        raise ValidationError({field: [MASKED_VALUE_ERROR]})


def mutable_copy(data):
    """A mutable copy of request data (QueryDict or dict)."""
    if hasattr(data, "copy"):
        data = data.copy()
    else:
        data = dict(data)
    return data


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
