"""Lead business rules shared by the views (LEADS_SPEC.md §3, §5)."""
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import connection
from django.db.models import Q
from django.utils import timezone
from rest_framework import serializers

from bookings.utils.dates import IST, ist_day_bounds
from bookings.utils.staff_scope import display_name, get_descendant_ids, is_view_all

from .constants import (
    LEADS_ALLOWED_USER_IDS_DEFAULT,
    ACTIVITY_KIND_LABELS,
    CALL_OUTCOME_LABELS,
    MAX_ITEMS,
    OPEN_STATUSES,
    SALES_ROLES,
)
from .models import MOBILE_RE, Lead, LeadActivity, LeadItem, canonical_mobile

MOBILE_ERROR = "Enter a valid 10-digit Indian mobile number."


class LeadError(Exception):
    """A coded error rendered verbatim as JSON (409 duplicates, 400 lead_closed, ...)."""

    def __init__(self, payload: dict, status: int = 400):
        super().__init__(payload.get("detail") or payload.get("code"))
        self.payload = payload
        self.status = status


# --------------------------------------------------------------------------
# Mobile
# --------------------------------------------------------------------------
def normalize_mobile(raw) -> str:
    digits = canonical_mobile(raw)
    if not digits:
        raise serializers.ValidationError({"mobile": [MOBILE_ERROR]})
    return digits


def lead_numbers(mobile, alt_mobile="") -> list:
    """Sorted, de-duplicated normalised numbers of a lead: mobile + alt when valid."""
    return sorted({n for n in (canonical_mobile(mobile), canonical_mobile(alt_mobile)) if n})


def mobile_variants(m: str):
    return [m, "91" + m, "+91" + m]


def link_customer(mobile: str):
    """Customer (role NULL) owning this mobile, or None. Never a staff user (§3.5)."""
    if not mobile:
        return None
    User = get_user_model()
    return (
        User.objects.filter(role__isnull=True, mobile__in=mobile_variants(mobile))
        .order_by("id")
        .first()
    )


def link_customer_for(mobile, alt_mobile=""):
    """Customer for the lead's mobile, else for its alt number when that is valid (BE-E1)."""
    customer = link_customer(canonical_mobile(mobile))
    if customer is None:
        alt = canonical_mobile(alt_mobile)
        if alt and alt != canonical_mobile(mobile):
            customer = link_customer(alt)
    return customer


# --------------------------------------------------------------------------
# Roles / visibility
# --------------------------------------------------------------------------
def role_name(user):
    role = getattr(user, "role", None)
    return role.name if role else None


def leads_allowed_user_ids():
    """Soft-launch allow-list ([] = no restriction beyond the sales roles)."""
    return getattr(settings, "LEADS_ALLOWED_USER_IDS", LEADS_ALLOWED_USER_IDS_DEFAULT)


def is_lead_user(user) -> bool:
    if not (user and user.is_authenticated and role_name(user) in SALES_ROLES):
        return False
    allowed = leads_allowed_user_ids()
    return not allowed or user.id in allowed


def is_leads_admin(user) -> bool:
    return role_name(user) == "Admin"


def lead_team_ids(user) -> set:
    """The user plus every staff member below them (any depth), ignoring view_all.

    Unlike User.get_assigned_users (used by bookings / dashboard), a view_all
    role such as Super Manager gets only their own branch here.
    """
    return {user.id} | get_descendant_ids([user.id])


def visible_leads_for(user):
    """Admin: every lead. Other sales roles: leads they created, plus leads
    assigned to them or anyone below them (PLAN_leads_open_access.md BE-1)."""
    if not is_lead_user(user):
        return Lead.objects.none()
    if is_leads_admin(user):
        return Lead.objects.all()
    return Lead.objects.filter(Q(created_by=user) | Q(assigned_to_id__in=lead_team_ids(user)))


def assignable_staff_for(user):
    User = get_user_model()
    qs = User.objects.filter(is_active=True, role__name__in=SALES_ROLES)
    if role_name(user) == "Agent":
        return qs.filter(id=user.id)
    if is_view_all(user):
        return qs
    ids = user.get_assigned_users
    return qs if ids is None else qs.filter(id__in=ids)


def staff_ref(user):
    if user is None:
        return None
    return {"id": user.id, "name": display_name(user), "role": role_name(user)}


# --------------------------------------------------------------------------
# Follow-ups (§3.3)
# --------------------------------------------------------------------------
@dataclass
class FollowUpBounds:
    now: datetime
    today_start: datetime
    tomorrow_start: datetime


def follow_up_bounds(now=None) -> FollowUpBounds:
    now = now or timezone.now()
    today = now.astimezone(IST).date()
    today_start, tomorrow_start = ist_day_bounds(today, today)
    return FollowUpBounds(now, today_start, tomorrow_start)


def today_ist(now=None):
    return (now or timezone.now()).astimezone(IST).date()


def follow_up_q(view: str, b: FollowUpBounds) -> Q:
    """Filter for a list view tab. Unknown view -> ValueError."""
    open_q = Q(status__in=OPEN_STATUSES)
    if view == "open":
        return open_q
    if view == "follow_ups":
        return open_q & Q(next_follow_up_at__lt=b.tomorrow_start)
    if view == "overdue":
        return open_q & Q(next_follow_up_at__lt=b.now)
    if view == "due_today":
        return open_q & Q(next_follow_up_at__gte=b.now, next_follow_up_at__lt=b.tomorrow_start)
    if view == "upcoming":
        return open_q & Q(next_follow_up_at__gte=b.tomorrow_start)
    if view == "no_follow_up":
        return open_q & Q(next_follow_up_at__isnull=True)
    if view in ("converted", "lost"):
        return Q(status=view)
    if view == "all":
        return Q()
    raise ValueError(view)


def follow_up_state(lead, b: FollowUpBounds) -> str:
    fu = lead.next_follow_up_at
    if lead.status not in OPEN_STATUSES or fu is None:
        return "none"
    if fu < b.now:
        return "overdue"
    if fu < b.tomorrow_start:
        return "due_today"
    return "upcoming"


def validate_follow_up(value, field="next_follow_up_at"):
    if value is None:
        return None
    b = follow_up_bounds()
    if value < b.today_start:
        raise serializers.ValidationError({field: ["Follow-up can't be in a past day."]})
    if value > b.now + timedelta(days=365):
        raise serializers.ValidationError({field: ["Follow-up can't be more than 365 days ahead."]})
    return value


# --------------------------------------------------------------------------
# Activities
# --------------------------------------------------------------------------
def log_activity(lead, user, kind, **fields) -> LeadActivity:
    act = LeadActivity.objects.create(lead=lead, user=user, kind=kind, **fields)
    Lead.objects.filter(pk=lead.pk).update(last_activity_at=act.created_at)
    lead.last_activity_at = act.created_at
    return act


def render_note(kind, outcome, notes) -> str:
    if not kind:
        return ""
    text = ACTIVITY_KIND_LABELS.get(kind, kind)
    if outcome:
        text += " · " + CALL_OUTCOME_LABELS.get(outcome, outcome)
    notes = (notes or "").strip()
    if notes:
        text += " — " + notes
    return text if len(text) <= 120 else text[:119] + "…"


# --------------------------------------------------------------------------
# Items (§2.3)
# --------------------------------------------------------------------------
def resolve_items(raw_items):
    """Validate [{product_type, product_id}] -> [(product_type, product)] (deduped, ordered)."""
    from lab.models import LabTest, Package

    if raw_items is None:
        return []
    if not isinstance(raw_items, list):
        raise serializers.ValidationError({"items": ["Expected a list of items."]})

    keys = []
    for it in raw_items:
        if not isinstance(it, dict):
            raise serializers.ValidationError({"items": ["Each item needs product_type and product_id."]})
        ptype = it.get("product_type")
        if ptype not in ("lab_test", "lab_package"):
            raise serializers.ValidationError({"items": [f"Invalid product_type '{ptype}'."]})
        try:
            pid = int(it.get("product_id"))
        except (TypeError, ValueError):
            raise serializers.ValidationError({"items": ["product_id must be an integer."]})
        if (ptype, pid) not in keys:
            keys.append((ptype, pid))

    if len(keys) > MAX_ITEMS:
        raise serializers.ValidationError({"items": [f"At most {MAX_ITEMS} items are allowed."]})

    tests = LabTest.objects.in_bulk([pid for t, pid in keys if t == "lab_test"])
    packages = Package.objects.in_bulk([pid for t, pid in keys if t == "lab_package"])
    resolved = []
    for ptype, pid in keys:
        product = (tests if ptype == "lab_test" else packages).get(pid)
        if product is None:
            raise serializers.ValidationError({"items": [f"Product {ptype} #{pid} not found."]})
        resolved.append((ptype, product))
    return resolved


def item_keys(lead):
    return [
        (i.product_type, i.lab_test_id if i.product_type == "lab_test" else i.package_id)
        for i in lead.items.all().order_by("id")
    ]


def set_items(lead, resolved) -> None:
    """Replace the lead's items wholesale with snapshots; recompute estimated_value."""
    lead.items.all().delete()
    total = Decimal("0.00")
    rows = []
    for ptype, product in resolved:
        rows.append(LeadItem(
            lead=lead,
            product_type=ptype,
            lab_test=product if ptype == "lab_test" else None,
            package=product if ptype == "lab_package" else None,
            name=product.name,
            price=product.price,
            offer_price=product.offer_price,
        ))
        value = product.offer_price if product.offer_price is not None else product.price
        total += value or Decimal("0.00")
    LeadItem.objects.bulk_create(rows)
    lead.estimated_value = total
    Lead.objects.filter(pk=lead.pk).update(estimated_value=total)


# --------------------------------------------------------------------------
# Duplicates (§3.7)
# --------------------------------------------------------------------------
def matching_leads(numbers, exclude_id=None):
    """Leads whose mobile or normalised alt matches any of `numbers`."""
    if not numbers:
        return Lead.objects.none()
    qs = Lead.objects.filter(Q(mobile__in=numbers) | Q(alt_mobile_norm__in=numbers))
    if exclude_id:
        qs = qs.exclude(pk=exclude_id)
    return qs


def find_open_duplicate(numbers, exclude_id=None):
    """Oldest open lead sharing any of `numbers` (mobile or alt), or None."""
    return (
        matching_leads(numbers, exclude_id).filter(status__in=OPEN_STATUSES)
        .select_related("assigned_to__role").order_by("created_at", "id").first()
    )


def lock_numbers(numbers) -> None:
    """Transaction-scoped advisory lock per number (sorted, so no deadlocks).

    The partial unique constraint covers mobile vs mobile only; this serialises
    concurrent writers so mobile vs alt can't race either. Must run inside
    transaction.atomic().
    """
    if connection.vendor != "postgresql":
        return
    with connection.cursor() as cur:
        for n in sorted(set(numbers)):
            cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ["lead-phone:" + n])


def check_no_open_duplicate(numbers, requester, exclude_id=None) -> None:
    """409 duplicate_open_lead when another OPEN lead shares a number (BE-D2).

    Closed (converted / lost) leads and existing customers never block.
    """
    numbers = sorted(set(numbers))
    lock_numbers(numbers)
    existing = find_open_duplicate(numbers, exclude_id)
    if existing:
        raise LeadError(duplicate_payload(existing, requester), status=409)


def existing_payload(existing, requester) -> dict:
    """What a caller may learn about another lead (§7.4).

    Visible to the caller: id, ref_id, status and the assignee.
    Not visible: the assignee's name and role only (no ref, customer name or number).
    """
    can_view = visible_leads_for(requester).filter(pk=existing.pk).exists()
    assignee = existing.assigned_to
    if can_view:
        return {
            "id": existing.id,
            "ref_id": existing.ref_id,
            "status": existing.status,
            "assigned_to": staff_ref(assignee),
            "can_view": True,
        }
    return {
        "id": None,
        "ref_id": None,
        "status": None,
        "assigned_to": {"id": None, "name": display_name(assignee), "role": role_name(assignee)}
        if assignee else None,
        "can_view": False,
    }


def duplicate_payload(existing, requester) -> dict:
    return {
        "code": "duplicate_open_lead",
        "detail": "An open lead already exists for this mobile.",
        "existing": existing_payload(existing, requester),
    }


def previous_leads_for(numbers, requester, exclude_id=None, limit=5):
    """Closed leads sharing a number that the requester can see (information only)."""
    if not numbers:
        return [], 0
    qs = (
        visible_leads_for(requester)
        .filter(Q(mobile__in=numbers) | Q(alt_mobile_norm__in=numbers))
        .exclude(status__in=OPEN_STATUSES)
    )
    if exclude_id:
        qs = qs.exclude(pk=exclude_id)
    rows = qs.select_related("assigned_to__role").order_by("-created_at", "-id")[:limit]
    return [
        {"id": l.id, "ref_id": l.ref_id, "status": l.status, "assigned_to": staff_ref(l.assigned_to)}
        for l in rows
    ], qs.count()


def closed_error(lead) -> LeadError:
    detail = (
        "Converted leads can't be changed." if lead.status == "converted"
        else "This lead is closed. Reopen it to make changes."
    )
    return LeadError({"code": "lead_closed", "detail": detail}, status=400)


def assign_ref_id(lead):
    lead.ref_id = f"LD{lead.id:06d}"
    Lead.objects.filter(pk=lead.pk).update(ref_id=lead.ref_id)
