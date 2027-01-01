"""
Shared booking action logic for status / agent / remark updates.

Used by:
- BookingViewSet.perform_update   (PATCH /api/bookings/<id>/, single booking)
- BookingViewSet.bulk_action      (POST /api/bookings/bulk-action/)

so both paths have identical side effects:
- update_status: sample_collected -> invoice PDF; verified -> verification
  snapshot remark (+ initial_amount = final_amount)
- update_agent: replace the assignee holding the same role; Phlebo / Root
  Manager / Health Manager / Dietitian assignment also moves the status to
  that role's name; Phlebo assignment sends a push notification
- one BookingActionTracker entry per call (action derived from what changed)

The code below was moved verbatim from perform_update; behaviour must not
change without also checking the CRM booking drawer.
"""
import logging

from rest_framework.exceptions import PermissionDenied, ValidationError

from bookings.models import BookingActionTracker
from bookings.utils.invoice import generate_invoice_pdf
from notifications.utils.push_service import send_expo_push_notification
from bookings.utils.workflow_rules import (
    allowed_actions,
    allowed_new_statuses,
    assignment_block_reason,
    is_admin,
    status_label,
)
from users.models import User

logger = logging.getLogger(__name__)

# Assigning a user with one of these roles also sets
# booking.status = role.name.lower().replace(" ", "_")
STATUS_SETTING_ROLES = ['Phlebo', 'Root Manager', 'Health Manager', 'Dietitian']


def role_status(role_name):
    """Status a booking moves to when an agent of this role is assigned (or None)."""
    if role_name in STATUS_SETTING_ROLES:
        return role_name.lower().replace(" ", "_")
    return None


def build_verification_notes(booking):
    lines = ["Following are booked items at the time of verification:\n"]

    for item in booking.items.select_related(
        "lab_test", "profile", "package", "patient"
    ):
        # resolve product name
        if item.lab_test:
            product_name = item.lab_test.name
        elif item.profile:
            product_name = item.profile.name
        elif item.package:
            product_name = item.package.name
        else:
            product_name = "Unknown Item"

        patient_name = (
            item.patient.first_name + " " + item.patient.last_name if item.patient else "Unknown Patient"
        )

        lines.append(f"- {product_name} — {patient_name}")

    lines.append("\n")
    lines.append(f"Final booking amount: ₹{booking.final_amount}")

    return "\n".join(lines)


def apply_update_status(booking, new_status):
    if not new_status:
        raise ValidationError({"status": "Status is required for this action."})
    booking.status = new_status

    if new_status == "sample_collected":
        try:
            generate_invoice_pdf(booking.id)
        except Exception:
            logger.exception("Failed to generate invoice PDF for booking %s", booking.id)

    # ✅ SPECIAL CASE: VERIFIED
    if new_status == "verified" and booking.initial_amount:
        booking.initial_amount = booking.final_amount

        # 📝 Create verification snapshot
        verification_notes = build_verification_notes(booking)

        BookingActionTracker.objects.create(
            booking=booking,
            user=None,  # explicitly no user
            action="add_remark",
            notes=verification_notes,
        )

    booking.save()


def apply_update_agent(booking, new_agent_id):
    """`new_agent_id` is a list of user ids (as sent by the CRM drawer)."""
    if not new_agent_id:
        raise ValidationError({"assigned_users": "Agent ID is required."})

    try:
        agents = User.objects.filter(id__in=new_agent_id)
    except User.DoesNotExist:
        raise ValidationError({"assigned_users": "Invalid agent ID"})

    # Replace existing assigned users with this agent
    for user in agents:
        role_id = user.role.id
        to_remove = booking.assigned_users.filter(role_id=role_id)
        if to_remove.exists():
            if user.role.name == "Phlebo":
                # Phlebo tracker: the old phlebo's app shows "moved to another phlebo".
                from bookings.services.phlebo_tracking import note_reassigned
                note_reassigned(booking, [u.id for u in to_remove if u.id != user.id])
            booking.assigned_users.remove(*to_remove)
        booking.assigned_users.add(user.id)

        if user.role.name in STATUS_SETTING_ROLES:
            booking.status = role_status(user.role.name)
            booking.save(update_fields=["status"])
            if user.role.name in ['Phlebo']:
                from bookings.services.phlebo_nudges import assignment_push_text
                body, kind = assignment_push_text(booking, user)
                send_expo_push_notification(
                    user_ids=[user.id],
                    title="Boking Assigned",
                    body=body,
                    extra_data={"booking_id": str(booking.id), "kind": kind},
                )


def log_booking_action(booking, user, action_type, remarks, old_status, old_payment_status, old_agent):
    """Tracker entry written at the end of every PATCH /api/bookings/<id>/."""
    action = action_type or "update"
    if booking.status != old_status:
        action = "status_change"
    elif booking.payment_status != old_payment_status:
        action = "payment_update"
    elif booking.assigned_users != old_agent:
        action = "agent_change"

    return BookingActionTracker.objects.create(
        booking=booking,
        user=user if (user is not None and user.is_authenticated) else None,
        action=action,
        notes=remarks or f"{action.replace('_', ' ').title()} performed.",
    )


# Actions PATCH /api/bookings/<id>/ checks against the workflow rules.
# (Other action types — update_schedule, update_items, update_discounts — are
# not covered by the rules and are left unchanged.)
ENFORCED_ACTIONS = ("update_status", "update_agent", "update_payment", "add_remark")


def enforce_workflow(user, booking, action_type, *, new_status=None, agent_ids=None):
    """
    Server-side check for a single-booking edit (B3). Admin bypasses it
    entirely. Raises PermissionDenied (403, {"detail": reason}) when the
    action, the target status, the chosen agent, or the assignment stage
    isn't allowed for this user at the booking's current status.
    """
    if action_type not in ENFORCED_ACTIONS or is_admin(user):
        return
    cur = booking.status
    if action_type not in allowed_actions(user, cur):
        raise PermissionDenied(f"Not allowed at status {status_label(cur)} for your role.")

    if action_type == "update_status" and new_status and new_status not in allowed_new_statuses(user, cur):
        raise PermissionDenied(f"Status {status_label(new_status)} not allowed from {status_label(cur)}.")

    if action_type == "update_agent" and agent_ids:
        from users.utils import assignable_staff_queryset

        ids = [int(i) for i in agent_ids]
        agents = list(User.objects.filter(id__in=ids).select_related("role"))
        allowed_ids = set(assignable_staff_queryset(user).filter(id__in=ids).values_list("id", flat=True))
        for agent in agents:
            if agent.id not in allowed_ids:
                raise PermissionDenied("You cannot assign this agent.")
            reason = assignment_block_reason(user, agent.role.name if agent.role else None, cur)
            if reason:
                raise PermissionDenied(reason + ".")


SUPPORTED_ACTIONS = ("update_status", "update_agent", "add_remark")


def run_booking_action(booking, user, action_type, remarks, *, status=None, agent_ids=None):
    """
    Apply one of update_status / update_agent / add_remark to a single booking
    exactly as PATCH /api/bookings/<id>/ does, including the tracker entry.
    Caller owns the transaction. Returns the BookingActionTracker created.
    """
    if action_type not in SUPPORTED_ACTIONS:
        raise ValidationError({"action": f"Unsupported action: {action_type}"})

    remarks = (remarks or "").strip()
    if not remarks:
        raise ValidationError({"remarks": "Remarks are required for updates."})

    old_status = booking.status
    old_payment_status = booking.payment_status
    old_agent = booking.assigned_users

    if action_type == "update_status":
        apply_update_status(booking, status)
    elif action_type == "update_agent":
        apply_update_agent(booking, agent_ids)
    # add_remark: no change besides the tracker entry

    return log_booking_action(booking, user, action_type, remarks, old_status, old_payment_status, old_agent)
