"""
Shared staff visibility / scope resolution for CRM dashboard-style endpoints.

Used by:
- GET /api/crm/dashboard/                 (DashboardAPIView)
- GET /api/crm/dashboard/staff-options/   (DashboardStaffOptionsAPIView)
- GET /api/booking-actions/               (BookingActionTrackerCRMViewSet)

Concepts
--------
- Staff = users with a role (customers have role=NULL).
- Hierarchy = User.parent (related_name "children").
- A viewer whose role has view_all=True can see every staff member.
  Everyone else sees themselves + every staff member below them (any depth).
- `staff_id` + `scope` ("self" | "team") pick whose data to show:
    self -> [staff_id]
    team -> staff_id + all staff descendants (regardless of that person's role)
- Bookings (staff_bookings_q):
    team -> bookings assigned to anyone in the team
    self -> bookings assigned to the person and to nobody below them
            ("not passed down"); same as before for people with no staff
            under them.
"""
from dataclasses import dataclass
from typing import Iterable, List, Optional, Set

from django.contrib.auth import get_user_model
from django.db.models import Q
from rest_framework.exceptions import PermissionDenied, ValidationError

from users.utils import mask_mobile

SCOPE_SELF = "self"
SCOPE_TEAM = "team"
VALID_SCOPES = (SCOPE_SELF, SCOPE_TEAM)


def is_view_all(user) -> bool:
    role = getattr(user, "role", None)
    return bool(role and role.view_all)


def display_name(user) -> str:
    # Name fallback: the masked mobile (never the full number; PLAN_mobile_masking.md).
    return (user.full_name or "").strip() or (mask_mobile(user.mobile) or "") or f"User {user.id}"


def get_descendant_ids(root_ids: Iterable[int]) -> Set[int]:
    """
    All staff (role not null, active or not) below the given users, any depth.
    Walks the parent tree level by level: one query per level.
    Does NOT include the roots themselves.
    """
    User = get_user_model()
    seen = set(root_ids)
    found: Set[int] = set()
    frontier = list(seen)

    while frontier:
        children = list(
            User.objects.filter(parent_id__in=frontier, role__isnull=False)
            .exclude(id__in=seen)
            .values_list("id", flat=True)
        )
        if not children:
            break
        seen.update(children)
        found.update(children)
        frontier = children

    return found


def get_visible_staff_ids(viewer) -> Optional[Set[int]]:
    """
    None   -> unrestricted (view_all viewer)
    Set    -> ids the viewer may see (self + all staff descendants)
    """
    if is_view_all(viewer):
        return None
    if not getattr(viewer, "role", None):
        # customer: only themselves (mirrors User.get_assigned_users)
        return {viewer.id}
    return {viewer.id} | get_descendant_ids([viewer.id])


def parse_int(value, param_name):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        raise ValidationError({param_name: "Must be an integer."})


def check_staff_visible(viewer, staff_id: int, visible: Optional[Set[int]] = None):
    """
    Raise 403 unless `staff_id` is a user the viewer may see.
    Returns the target User instance (with role loaded).
    """
    User = get_user_model()
    if visible is None and not is_view_all(viewer):
        visible = get_visible_staff_ids(viewer)

    if visible is not None and staff_id not in visible:
        raise PermissionDenied("You are not allowed to view this staff member's data.")

    target = User.objects.select_related("role").filter(id=staff_id).first()
    if target is None:
        raise PermissionDenied("You are not allowed to view this staff member's data.")
    if is_view_all(viewer) and target.role_id is None:
        # view_all viewers may pick any *staff* user, not customers
        raise PermissionDenied("You are not allowed to view this staff member's data.")
    return target


@dataclass
class StaffScope:
    user_ids: Optional[List[int]]   # None = no restriction (all staff)
    staff_id: Optional[int]
    scope: Optional[str]
    label: str
    # staff below staff_id (any depth); None when there is no restriction
    descendant_ids: Optional[List[int]] = None

    def as_filter_dict(self):
        return {"staff_id": self.staff_id, "scope": self.scope, "label": self.label}


def resolve_staff_scope(viewer, params, default_to_viewer_team: bool = True) -> StaffScope:
    """
    Resolve `staff_id` / `scope` query params into a user-id set.

    Raises:
      ValidationError (400) -> non-integer staff_id, invalid scope
      PermissionDenied (403) -> staff_id outside the viewer's visible set

    When no staff_id is given:
      - view_all viewer -> no restriction
      - other viewer    -> viewer's team (if default_to_viewer_team)
    """
    raw_staff = params.get("staff_id")
    raw_scope = params.get("scope")

    scope = (raw_scope or "").strip().lower() or None
    if scope is not None and scope not in VALID_SCOPES:
        raise ValidationError({"scope": f"Must be one of: {', '.join(VALID_SCOPES)}."})

    raw_staff = (raw_staff or "").strip() if isinstance(raw_staff, str) else raw_staff
    if raw_staff in (None, ""):
        if is_view_all(viewer) or not default_to_viewer_team:
            return StaffScope(user_ids=None, staff_id=None, scope=None, label="All staff")
        staff_id = viewer.id
        scope = SCOPE_TEAM
    else:
        staff_id = parse_int(raw_staff, "staff_id")
        scope = scope or SCOPE_SELF

    visible = get_visible_staff_ids(viewer)
    target = check_staff_visible(viewer, staff_id, visible)
    name = display_name(target)

    if visible is not None and staff_id == viewer.id:
        descendants = set(visible) - {staff_id}  # visible = self + all descendants
    else:
        descendants = get_descendant_ids([staff_id])
    descendant_ids = sorted(descendants)

    # Self for someone with staff under them = bookings not passed down.
    # A "team" with nobody under the person is just that person — report it
    # as self so the label doesn't read "<Name>'s team" for an agent.
    if scope == SCOPE_SELF or not descendants:
        return StaffScope(
            user_ids=[staff_id], staff_id=staff_id, scope=SCOPE_SELF,
            label=f"{name} (not passed down)" if descendants else name,
            descendant_ids=descendant_ids,
        )

    return StaffScope(
        user_ids=sorted({staff_id} | descendants),
        staff_id=staff_id,
        scope=SCOPE_TEAM,
        label=f"{name}'s team",
        descendant_ids=descendant_ids,
    )


def staff_bookings_q(scope: StaffScope) -> Q:
    """
    Booking filter for a resolved scope (id subqueries: no JOIN, no DISTINCT).
      no restriction -> Q()
      team           -> assigned to anyone in user_ids
      self           -> assigned to staff_id and to nobody below them
    """
    from bookings.models import Booking

    if scope.user_ids is None:
        return Q()
    Through = Booking.assigned_users.through
    if scope.scope == SCOPE_TEAM:
        return Q(id__in=Through.objects.filter(user_id__in=scope.user_ids).values("booking_id"))
    q = Q(id__in=Through.objects.filter(user_id=scope.staff_id).values("booking_id"))
    if scope.descendant_ids:
        q &= ~Q(id__in=Through.objects.filter(user_id__in=scope.descendant_ids).values("booking_id"))
    return q


def build_staff_options(viewer, team_only: bool = False) -> dict:
    """Payload for GET /api/crm/dashboard/staff-options/.

    team_only: ignore view_all and list only the viewer + staff below them
    (`?for=leads` for everyone except Admin; PLAN_leads_open_access.md BE-3).
    """
    User = get_user_model()
    view_all = is_view_all(viewer) and not team_only

    staff_qs = User.objects.filter(role__isnull=False, is_active=True).select_related("role")

    descendants: Set[int] = set()
    if not view_all:
        descendants = get_descendant_ids([viewer.id]) if viewer.role_id else set()
        staff_qs = staff_qs.filter(id__in={viewer.id} | descendants)

    staff = list(staff_qs.only("id", "first_name", "last_name", "mobile", "role__name"))
    staff_ids = [u.id for u in staff]

    # has_team: has at least one staff child (active or not). One query.
    parents_with_staff = set(
        User.objects.filter(role__isnull=False, parent_id__in=staff_ids)
        .values_list("parent_id", flat=True)
        .distinct()
    ) if staff_ids else set()

    def option(u):
        return {
            "id": u.id,
            "name": display_name(u),
            "role": u.role.name if u.role_id else None,
            "has_team": u.id in parents_with_staff,
        }

    me = [u for u in staff if u.id == viewer.id]
    others = sorted((u for u in staff if u.id != viewer.id), key=lambda u: display_name(u).lower())
    options = [option(u) for u in me + others]

    if not me and not view_all:
        # Viewer inactive / without a role: still show themselves.
        options.insert(0, {
            "id": viewer.id,
            "name": display_name(viewer),
            "role": viewer.role.name if viewer.role_id else None,
            "has_team": bool(descendants),
        })

    if view_all:
        return {
            "can_filter": True,
            "is_view_all": True,
            "default": {"staff_id": None, "scope": None},
            "options": options,
        }

    has_team = bool(descendants)
    return {
        "can_filter": has_team,
        "is_view_all": False,
        "default": {"staff_id": viewer.id, "scope": SCOPE_TEAM if has_team else SCOPE_SELF},
        "options": options,
    }
