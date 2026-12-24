"""
Crediting each booking to one person in a staff member's branch
(PLAN_direct_report_view.md, BE-2).

Rule, for a selected person X:
- Only assignees in X's branch (X + everyone below X, current tree) count;
  people assigned from outside the branch are ignored.
- The booking goes to the deepest of them; on a tie, the one assigned most
  recently (highest assignment-row id).
- Its bucket is the direct report of X whose branch contains that person,
  or X itself when the deepest assignee is X ("not passed down").
"""
from collections import deque
from typing import Dict, Optional

from users.utils import mask_mobile

from django.contrib.auth import get_user_model


def load_staff_tree() -> Dict[int, dict]:
    """All staff (role set, active or not) in one query:
    {id: {parent_id, role, name, is_active}}."""
    return {
        u["id"]: {
            "parent_id": u["parent_id"],
            "role": u["role__name"],
            "is_active": u["is_active"],
            "name": f"{u['first_name'] or ''} {u['last_name'] or ''}".strip() or mask_mobile(u["mobile"]) or f"User {u['id']}",
        }
        for u in get_user_model().objects.filter(role__isnull=False).values(
            "id", "parent_id", "role__name", "is_active", "first_name", "last_name", "mobile"
        )
    }


def _children(tree: Dict[int, dict]) -> Dict[int, list]:
    kids: Dict[int, list] = {}
    for uid, info in tree.items():
        if info["parent_id"] is not None:
            kids.setdefault(info["parent_id"], []).append(uid)
    return kids


def branch_depths(tree: Dict[int, dict], x: int) -> Dict[int, int]:
    """{user_id: depth} for X's branch, breadth-first; X is at depth 0."""
    kids = _children(tree)
    depths = {x: 0}
    queue = deque([x])
    while queue:
        uid = queue.popleft()
        for child in kids.get(uid, ()):
            if child not in depths:  # guards against cycles
                depths[child] = depths[uid] + 1
                queue.append(child)
    return depths


def top_report_map(tree: Dict[int, dict], x: int) -> Dict[int, int]:
    """{user_id: direct_report_id} for everyone in X's branch below X."""
    kids = _children(tree)
    out: Dict[int, int] = {}
    seen = {x}
    for report in kids.get(x, ()):
        if report in seen:
            continue
        seen.add(report)
        out[report] = report
        queue = deque([report])
        while queue:
            uid = queue.popleft()
            for child in kids.get(uid, ()):
                if child not in seen:
                    seen.add(child)
                    out[child] = report
                    queue.append(child)
    return out


def deepest_assignees(booking_qs, x: int, tree: Dict[int, dict],
                      depths: Optional[Dict[int, int]] = None) -> Dict[int, int]:
    """
    {booking_id: user_id}: the deepest assignee from X's branch on each
    booking (tie -> most recent assignment row). One query. Bookings with
    nobody from the branch on them are left out.
    """
    from bookings.models import Booking

    if depths is None:
        depths = branch_depths(tree, x)
    Through = Booking.assigned_users.through
    best: Dict[int, tuple] = {}
    for booking_id, user_id, row_id in Through.objects.filter(
        booking_id__in=booking_qs.order_by().values("id"), user_id__in=list(depths)
    ).values_list("booking_id", "user_id", "id"):
        key = (depths[user_id], row_id)
        cur = best.get(booking_id)
        if cur is None or key > cur[0]:
            best[booking_id] = (key, user_id)
    return {b: v[1] for b, v in best.items()}


def self_label(tree: Dict[int, dict], x: int) -> str:
    """Label of X's own bucket: "<name> — no <role> assigned" when all of
    X's direct reports share one role, else "<name> — not passed down"."""
    info = tree.get(x)
    name = info["name"] if info else f"User {x}"
    roles = {tree[c]["role"] for c in _children(tree).get(x, ())}
    if len(roles) == 1:
        role = next(iter(roles))
        if role:
            return f"{name} — no {role.lower()} assigned"
    return f"{name} — not passed down"
