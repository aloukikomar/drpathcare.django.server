"""Report (and optionally close) duplicate OPEN leads (PLAN_leads_open_access.md §7.8).

A duplicate group is 2+ open leads sharing a number (mobile or valid alt, after
+91 / 91 / 0 normalisation). Closed leads are never read for grouping and never
changed. With --apply, the earliest-created lead in each group is kept; the
others become lost (reason "duplicate", duplicate_of = kept lead) with an
activity on both. Nothing is deleted.

Output shows refs, statuses and assignee names only, never phone numbers.
Run it on a clone first; on live only with the owner's explicit approval.
"""
from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from bookings.utils.staff_scope import display_name
from leads.constants import OPEN_STATUSES
from leads.models import Lead
from leads.services import lead_numbers, lock_numbers, log_activity


def duplicate_groups():
    """[[lead, ...], ...]: open leads connected through shared numbers, each
    group ordered earliest-created first."""
    leads = list(
        Lead.objects.filter(status__in=OPEN_STATUSES)
        .select_related("assigned_to__role")
        .order_by("created_at", "id")
    )
    parent = {l.id: l.id for l in leads}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    owner_of_number = {}
    for lead in leads:
        for n in lead_numbers(lead.mobile, lead.alt_mobile):
            if n in owner_of_number:
                a, b = find(owner_of_number[n]), find(lead.id)
                if a != b:
                    parent[b] = a
            else:
                owner_of_number[n] = lead.id

    groups = {}
    for lead in leads:  # already in created order
        groups.setdefault(find(lead.id), []).append(lead)
    return [g for g in groups.values() if len(g) > 1]


def describe(lead):
    who = display_name(lead.assigned_to) if lead.assigned_to_id else "-"
    return f"{lead.ref_id or lead.id} ({lead.status}, {who})"


class Command(BaseCommand):
    help = "Report duplicate open leads; --apply keeps the earliest and marks the rest lost (duplicate)."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Actually close the duplicates.")

    def handle(self, *args, **opts):
        apply = opts["apply"]
        groups = duplicate_groups()
        if not groups:
            self.stdout.write("No duplicate open leads.")
            return

        closed = 0
        for i, group in enumerate(groups, 1):
            keep, others = group[0], group[1:]
            self.stdout.write(
                f"Group {i}: keep {describe(keep)}; "
                f"{'closing' if apply else 'would close'} {', '.join(describe(o) for o in others)}"
            )
            if apply:
                closed += self._apply(keep, others)

        if apply:
            self.stdout.write(f"{len(groups)} group(s). Closed {closed} lead(s).")
        else:
            would = sum(len(g) - 1 for g in groups)
            self.stdout.write(f"{len(groups)} group(s). Would close {would} lead(s).")
            self.stdout.write("Report only. Run with --apply to change anything.")

    @transaction.atomic
    def _apply(self, keep, others):
        numbers = set()
        for lead in [keep, *others]:
            numbers.update(lead_numbers(lead.mobile, lead.alt_mobile))
        lock_numbers(numbers)

        keep = Lead.objects.select_for_update().get(pk=keep.pk)
        if not keep.is_open:
            self.stdout.write(f"  skipped: {describe(keep)} is no longer open")
            return 0
        n = 0
        now = timezone.now()
        for other in others:
            lead = Lead.objects.select_for_update().get(pk=other.pk)
            if not lead.is_open:
                continue
            old = lead.status
            lead.status = "lost"
            lead.lost_reason = "duplicate"
            lead.lost_note = f"Duplicate of {keep.ref_id}"
            lead.lost_at = now
            lead.next_follow_up_at = None
            lead.duplicate_of = keep
            lead.save()
            log_activity(
                lead, None, "lost", from_status=old, to_status="lost", notes=lead.lost_note,
                meta={"lost_reason": "duplicate", "duplicate_of": {"id": keep.id, "ref_id": keep.ref_id},
                      "by": "leads_dedupe"},
            )
            log_activity(
                keep, None, "note", notes=f"Duplicate lead {lead.ref_id} closed in favour of this one.",
                meta={"duplicate": {"id": lead.id, "ref_id": lead.ref_id}, "by": "leads_dedupe"},
            )
            n += 1
        return n
