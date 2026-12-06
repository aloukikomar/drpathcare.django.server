"""
Booking workflow rules (which actions / target statuses a role may use at a
given booking status).

Originally ported from the CRM's BookingEditDrawer.tsx (`getActionOptions` /
`getStatusOptions`; the mobile app's booking-edit.tsx has the same rules).
This module is the server-side source of truth: PATCH /api/bookings/<id>/
and the bulk-action endpoints enforce it for non-Admin users.

Changes vs the original frontend rules (2026-12-06):
- Add Remark is allowed at every status (was: nothing at unknown statuses).
- Status options are only returned where Update Status is an allowed action
  (dead options removed, e.g. sample_collected/report_uploaded targets).
- Assigning a role that moves the booking's status is only allowed from the
  matching stage (ASSIGN_FROM_STATUSES) — Admin is exempt.

Both functions depend only on `user.role.name` and the booking's current
`status`. Role "Admin" (by name, not `view_all`) gets everything.
"""
from typing import List, Optional

ADMIN = "Admin"

# Every action value the drawer knows about, with its drawer label.
ACTION_LABELS = {
    "update_status": "Update Status",
    "update_agent": "Update Agent",
    "update_payment": "Update Payment Status",
    "upload_document": "Upload Document",
    "add_remark": "Add Remark",
}

# Human-readable status labels. Covers Booking.STATUS_CHOICES plus the
# role-derived statuses set by agent assignment (phlebo, root_manager,
# health_manager, dietitian) and "rescheduled".
STATUS_LABELS = {
    "open": "Open",
    "verified": "Verified",
    "rescheduled": "Rescheduled",
    "root_manager": "Root Manager",
    "phlebo": "Phlebo",
    "feild_agent_assigned": "Feild Agent Assigned",
    "payment_collected": "Payment Collected",
    "sample_collected": "Sample Collected",
    "report_uploaded": "Report Uploaded",
    "health_manager": "Health Manager",
    "health_manger_assigned": "Health Manger Assigned",
    "dietitian": "Dietitian",
    "dietitian_assigned": "Dietitian Assigned",
    "completed": "Completed",
    "cancelled": "Cancelled",
}


def status_label(status: Optional[str]) -> str:
    if not status:
        return "—"
    return STATUS_LABELS.get(status) or status.replace("_", " ").title()


def role_name(user) -> Optional[str]:
    role = getattr(user, "role", None)
    return role.name if role else None


def is_admin(user) -> bool:
    """Admin (by role name) bypasses every workflow rule."""
    return role_name(user) == ADMIN


# Assigning one of these roles moves the booking's status to the role's
# stage (see bookings.services.booking_actions.role_status). For non-Admin
# users that's only allowed when the booking is at the preceding stage (or
# already at that stage, i.e. re-assigning), so the flow can't be skipped or
# reopened by an assignment — e.g. Root Manager on an `open` booking would
# skip verification; Phlebo on a `cancelled` one would reopen it.
ASSIGN_FROM_STATUSES = {
    "Root Manager": {"verified", "root_manager"},
    "Phlebo": {"root_manager", "phlebo"},
    "Health Manager": {"report_uploaded", "health_manager"},
    "Dietitian": {"health_manager", "dietitian"},
}


def assignment_block_reason(user, agent_role_name: Optional[str], current_status: Optional[str]) -> Optional[str]:
    """Reason a non-Admin can't assign this role at this status, or None if allowed."""
    if is_admin(user):
        return None
    allowed_from = ASSIGN_FROM_STATUSES.get(agent_role_name or "")
    if allowed_from is None or current_status in allowed_from:
        return None
    stages = " or ".join(status_label(st) for st in sorted(allowed_from))
    return f"{agent_role_name} can only be assigned at {stages} (booking is {status_label(current_status)})"


_REMARK_ONLY = ["add_remark"]
_STATUS_AGENT_REMARK = ["update_status", "update_agent", "add_remark"]


def allowed_actions(user, current_status: Optional[str]) -> List[str]:
    """Port of BookingEditDrawer.getActionOptions()."""
    role = role_name(user)
    s = current_status

    if role == ADMIN:
        # (update_schedule is commented out in the frontend)
        return ["update_status", "update_agent", "update_payment", "upload_document", "add_remark"]
    if s == "open":
        return list(_STATUS_AGENT_REMARK)
    if s == "rescheduled":
        return list(_STATUS_AGENT_REMARK)
    if s == "verified":
        if role not in ("Verifier",):
            return list(_REMARK_ONLY)
        return list(_STATUS_AGENT_REMARK)
    if s == "root_manager":
        if role not in ("Root Manager",):
            return list(_REMARK_ONLY)
        return list(_STATUS_AGENT_REMARK)
    if s == "phlebo":
        if role not in ("Root Manager", "Phlebo"):
            return list(_REMARK_ONLY)
        return list(_STATUS_AGENT_REMARK)
    if s == "sample_collected":
        if role not in ("Phlebo", "Root Manager", "Verifier", "Report Uploader"):
            return list(_REMARK_ONLY)
        return ["update_payment", "add_remark"]
    if s == "payment_collected":
        if role not in ("Report Uploader",):
            return list(_REMARK_ONLY)
        return ["update_status", "upload_document", "add_remark"]
    if s == "report_uploaded":
        if role not in ("Report Uploader",):
            return list(_REMARK_ONLY)
        return ["update_agent", "add_remark"]
    if s == "health_manager":
        if role not in ("Health Manager",):
            return list(_REMARK_ONLY)
        return ["update_agent", "add_remark"]
    if s == "dietitian":
        if role not in ("Dietitian",):
            return list(_REMARK_ONLY)
        return ["update_status", "upload_document", "add_remark"]
    if s == "completed":
        return list(_REMARK_ONLY)
    if s == "cancelled":
        return ["update_status", "add_remark"]
    # Any other status: remarks only (the original frontend allowed nothing).
    return list(_REMARK_ONLY)


def allowed_new_statuses(user, current_status: Optional[str]) -> List[str]:
    """
    Statuses a user may move a booking to. Empty when Update Status isn't an
    allowed action at this status. Admin's list includes the current status
    (harmless no-op for single edits; bulk removes it).
    """
    role = role_name(user)
    s = current_status

    if role == ADMIN:
        return ["open", "verified", "sample_collected", "report_uploaded", "completed", "cancelled"]
    if "update_status" not in allowed_actions(user, s):
        return []
    if s in ("open", "rescheduled"):
        return ["verified", "cancelled"] if role == "Verifier" else ["cancelled"]
    if s == "verified":  # Verifier only (allowed_actions)
        return ["open", "cancelled"]
    if s in ("root_manager", "phlebo"):  # Root Manager / Phlebo (allowed_actions)
        return ["sample_collected", "cancelled"]
    if s == "payment_collected":  # Report Uploader
        return ["report_uploaded"]
    if s == "dietitian":  # Dietitian
        return ["completed"]
    if s == "cancelled":
        return ["open"]
    return []


def bulk_status_options(user, current_status: Optional[str]) -> List[str]:
    """
    Target statuses offered for a booking in bulk "update_status":
    only when update_status is an allowed action, minus the current status.
    """
    return [st for st in allowed_new_statuses(user, current_status) if st != current_status]
