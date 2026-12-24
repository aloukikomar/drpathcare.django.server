"""
Bulk booking actions for the CRM Bookings page.

  POST /api/bookings/bulk-action/options/  -> build_bulk_options()
  POST /api/bookings/bulk-action/          -> run_bulk_action()  (preview or apply)

Eligibility uses bookings.utils.workflow_rules (port of the CRM drawer rules);
writes go through bookings.services.booking_actions.run_booking_action, the
same code PATCH /api/bookings/<id>/ uses, so side effects are identical.
"""
import logging
from dataclasses import dataclass
from typing import Dict, List, Optional

from django.db import transaction
from rest_framework import serializers
from rest_framework.exceptions import ValidationError

from bookings.models import Booking
from bookings.services.booking_actions import role_status, run_booking_action
from bookings.utils.staff_scope import display_name
from bookings.utils.workflow_rules import (
    STATUS_LABELS,
    allowed_actions,
    allowed_new_statuses,
    assignment_block_reason,
    bulk_status_options,
    status_label,
)
from users.utils import assignable_staff_queryset

logger = logging.getLogger(__name__)

MAX_BOOKINGS = 100

BULK_ACTIONS = [
    ("update_status", "Update Status"),
    ("update_agent", "Assign Agent"),
    ("add_remark", "Add Remark"),
]
BULK_ACTION_VALUES = [a for a, _ in BULK_ACTIONS]

NOT_VISIBLE = "Not found or not in your access"
REMARK_PREVIEW_LEN = 60


# ------------------------------------------------------------------
# Request validation
# ------------------------------------------------------------------
class _BookingIdsSerializer(serializers.Serializer):
    booking_ids = serializers.ListField(child=serializers.UUIDField(), allow_empty=False)

    def validate_booking_ids(self, value):
        seen, unique = set(), []
        for v in value:
            if v not in seen:
                seen.add(v)
                unique.append(v)
        if not 1 <= len(unique) <= MAX_BOOKINGS:
            raise serializers.ValidationError(f"Select between 1 and {MAX_BOOKINGS} bookings.")
        return unique


class BulkOptionsRequestSerializer(_BookingIdsSerializer):
    pass


class BulkActionRequestSerializer(_BookingIdsSerializer):
    action = serializers.ChoiceField(choices=BULK_ACTION_VALUES)
    status = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    agent_id = serializers.IntegerField(required=False, allow_null=True)
    remarks = serializers.CharField(required=False, allow_null=True, allow_blank=True, trim_whitespace=True)
    preview = serializers.BooleanField(required=False, default=True)

    def validate(self, attrs):
        remarks = (attrs.get("remarks") or "").strip()
        if not remarks:
            raise ValidationError({"remarks": "Remarks are required."})
        attrs["remarks"] = remarks

        action = attrs["action"]
        if action == "update_status":
            st = (attrs.get("status") or "").strip()
            if not st:
                raise ValidationError({"status": "Status is required for update_status."})
            if st not in STATUS_LABELS:
                raise ValidationError({"status": f"Unknown status: {st}."})
            attrs["status"] = st
        if action == "update_agent" and not attrs.get("agent_id"):
            raise ValidationError({"agent_id": "agent_id is required for update_agent."})
        return attrs


# ------------------------------------------------------------------
# Loading / visibility
# ------------------------------------------------------------------
DEACTIVATED_REASON = "Booking is deactivated"


def restrict_to_visible(qs, user):
    """
    Same visibility as GET /api/bookings-list/ (BookingFastListViewSet):
    customers see nothing, view_all roles see everything, everyone else sees
    bookings assigned to anyone in user.get_assigned_users (self + team).
    """
    if not getattr(user, "role", None):
        return qs.none()
    assigned_ids = user.get_assigned_users
    if assigned_ids:
        visible = Booking.objects.filter(assigned_users__in=assigned_ids).values("id")
        qs = qs.filter(id__in=visible)
    return qs


def load_bookings(user, booking_ids) -> Dict[str, Booking]:
    """Visible bookings among `booking_ids`, keyed by str(id). Bounded queries."""
    qs = restrict_to_visible(Booking.objects.filter(id__in=booking_ids), user)
    qs = qs.select_related("user").prefetch_related("assigned_users__role")
    return {str(b.id): b for b in qs}


def customer_name(booking) -> Optional[str]:
    u = booking.user
    if not u:
        return None
    return display_name(u)


# ------------------------------------------------------------------
# Options
# ------------------------------------------------------------------
def build_bulk_options(user, booking_ids) -> dict:
    bookings = load_bookings(user, booking_ids)

    action_counts = {a: 0 for a in BULK_ACTION_VALUES}
    status_counts: Dict[str, int] = {}
    for b in bookings.values():
        if not b.is_active:  # deactivated bookings are never eligible
            continue
        acts = allowed_actions(user, b.status)
        for a in BULK_ACTION_VALUES:
            if a in acts:
                action_counts[a] += 1
        for st in bulk_status_options(user, b.status):
            status_counts[st] = status_counts.get(st, 0) + 1

    order = {s: i for i, s in enumerate(STATUS_LABELS)}
    status_options = [
        {"value": st, "label": status_label(st), "eligible_count": n}
        for st, n in sorted(status_counts.items(), key=lambda kv: order.get(kv[0], len(order)))
    ]
    return {
        "total": len(booking_ids),
        "actions": [
            {"value": a, "label": label, "eligible_count": action_counts[a]}
            for a, label in BULK_ACTIONS
        ],
        "status_options": status_options,
    }


# ------------------------------------------------------------------
# Preview / apply
# ------------------------------------------------------------------
@dataclass
class Evaluation:
    ok: bool
    reason: Optional[str]
    current: str
    new: str
    changes_status: bool = False


def resolve_agent(user, agent_id):
    agent = (
        assignable_staff_queryset(user)
        .select_related("role")
        .filter(id=agent_id)
        .first()
    )
    if agent is None:
        raise ValidationError({"agent_id": "You cannot assign this agent (not in your assignable staff)."})
    return agent


def _truncate(text, n=REMARK_PREVIEW_LEN):
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def evaluate(user, booking, action, *, status=None, agent=None, remarks="") -> Evaluation:
    """
    Decide whether `action` may be applied to `booking` by `user`, and describe
    the change. Uses only the booking row and its prefetched assigned_users.
    """
    cur_label = status_label(booking.status)
    if not booking.is_active:
        return Evaluation(False, DEACTIVATED_REASON, cur_label, "—")
    not_allowed = f"Not allowed at status {cur_label} for your role"
    acts = allowed_actions(user, booking.status)

    if action == "update_status":
        cur, new = cur_label, status_label(status)
        if "update_status" not in acts:
            return Evaluation(False, not_allowed, cur, new)
        if booking.status == status:
            return Evaluation(False, f"Already {cur_label}", cur, new)
        if status not in allowed_new_statuses(user, booking.status):
            return Evaluation(False, f"Status {status_label(status)} not allowed from {cur_label}", cur, new)
        return Evaluation(True, None, cur, new, changes_status=True)

    if action == "update_agent":
        assignees = list(booking.assigned_users.all())  # prefetched
        same_role = [u for u in assignees if u.role_id == agent.role_id]
        cur = ", ".join(display_name(u) for u in same_role) or "—"
        new = display_name(agent)
        target_status = role_status(agent.role.name)
        changes_status = bool(target_status and target_status != booking.status)
        if changes_status:
            new += f" · status → {status_label(target_status)}"
        if "update_agent" not in acts:
            return Evaluation(False, not_allowed, cur, new)
        if any(u.id == agent.id for u in assignees):
            return Evaluation(False, "Agent already assigned", cur, new)
        block = assignment_block_reason(user, agent.role.name, booking.status)
        if block:
            return Evaluation(False, block, cur, new)
        return Evaluation(True, None, cur, new, changes_status=changes_status)

    # add_remark
    cur, new = "—", _truncate(remarks)
    if "add_remark" not in acts:
        return Evaluation(False, not_allowed, cur, new)
    return Evaluation(True, None, cur, new)


def _row(booking_id, booking, ev: Evaluation):
    return {
        "id": str(booking_id),
        "ref_id": booking.ref_id if booking else None,
        "customer": customer_name(booking) if booking else None,
        "current": ev.current,
        "new": ev.new,
        "ok": ev.ok,
        "reason": ev.reason,
        "applied": False,
        "error": None,
    }


def _error_text(exc) -> str:
    if isinstance(exc, ValidationError):
        detail = exc.detail
        if isinstance(detail, dict):
            return "; ".join(f"{k}: {' '.join(map(str, v)) if isinstance(v, list) else v}" for k, v in detail.items())
        if isinstance(detail, list):
            return "; ".join(map(str, detail))
        return str(detail)
    return str(exc) or exc.__class__.__name__


def run_bulk_action(user, data) -> dict:
    """
    `data` = BulkActionRequestSerializer.validated_data.
    Preview never writes. Apply re-validates everything here (never trusts a
    previous preview) and applies each eligible booking in its own savepoint.
    """
    action = data["action"]
    booking_ids = data["booking_ids"]
    remarks = data["remarks"]
    status = data.get("status")
    preview = data.get("preview", True)
    agent = resolve_agent(user, data["agent_id"]) if action == "update_agent" else None

    bookings = load_bookings(user, booking_ids)

    results: List[dict] = []
    evaluations = []
    for bid in booking_ids:
        b = bookings.get(str(bid))
        if b is None:
            ev = Evaluation(False, NOT_VISIBLE, "—", "—")
        else:
            ev = evaluate(user, b, action, status=status, agent=agent, remarks=remarks)
        evaluations.append((bid, b, ev))
        results.append(_row(bid, b, ev))

    eligible = [(i, bid, ev) for i, (bid, b, ev) in enumerate(evaluations) if ev.ok]
    summary = {
        "total": len(booking_ids),
        "will_change": len(eligible),
        "skipped": len(booking_ids) - len(eligible),
        "customers_notified": 0 if action == "add_remark" else sum(1 for _, _, ev in eligible if ev.changes_status),
        "changed": 0,
        "failed": 0,
    }

    if not preview:
        changed = failed = notified = 0
        # Customer notifications for all changed bookings run one after
        # another in a single background thread once the loop is done.
        from bookings.signals import collect_booking_notifications

        with collect_booking_notifications():
            for i, bid, _ in eligible:
                row = results[i]
                try:
                    with transaction.atomic():
                        locked = (
                            Booking.objects.select_for_update()
                            .filter(pk=bid)
                            .first()
                        )
                        if locked is None:
                            raise ValidationError(NOT_VISIBLE)
                        # Re-check against the locked row (status may have moved
                        # since the bookings were loaded above).
                        ev = evaluate(user, locked, action, status=status, agent=agent, remarks=remarks)
                        if not ev.ok:
                            raise ValidationError(ev.reason)
                        run_booking_action(
                            locked,
                            user,
                            action,
                            remarks,
                            status=status,
                            agent_ids=[agent.id] if agent else None,
                        )
                    row["applied"] = True
                    changed += 1
                    if action != "add_remark" and ev.changes_status:
                        notified += 1
                except Exception as exc:  # one failure must not stop the others
                    if not isinstance(exc, ValidationError):
                        logger.exception("Bulk %s failed for booking %s", action, bid)
                    row["applied"] = False
                    row["error"] = _error_text(exc)
                    failed += 1
        summary["changed"] = changed
        summary["failed"] = failed
        summary["customers_notified"] = notified

    return {
        "action": action,
        "preview": bool(preview),
        "summary": summary,
        "results": results,
    }
