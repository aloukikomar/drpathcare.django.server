"""Every 5 minutes: morning and stale-reminder pushes for phlebos with visits
today who aren't sharing (PLAN_geo_phase2_phlebo_tracker.md 2.6).

    python manage.py send_phlebo_nudges [--dry-run]

Does nothing unless PHLEBO_TRACKING_ENABLED and PHLEBO_NUDGES_ENABLED are on.
--dry-run only counts (no push, no PhleboNudge rows)."""
from django.core.management.base import BaseCommand

from bookings.services.phlebo_nudges import run_nudges


class Command(BaseCommand):
    help = "Send phlebo tracker morning / stale reminder pushes."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **options):
        out = run_nudges(dry_run=options["dry_run"])
        if out.get("skipped") == -1:
            self.stdout.write("Nudges are switched off (PHLEBO_NUDGES_ENABLED / PHLEBO_TRACKING_ENABLED).")
            return
        self.stdout.write(f"morning: {out['morning']}, stale: {out['stale']}")
