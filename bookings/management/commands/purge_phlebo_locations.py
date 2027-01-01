"""Daily: delete phlebo location points older than 30 days, and sessions /
nudges / view logs / visits older than 1 year (5k-row batches). Also closes
tracking sessions left open for more than 12 h without data.

    python manage.py purge_phlebo_locations [--dry-run]

--dry-run prints the counts that would be deleted and changes nothing.
Without a server cron the first upload of the day runs the same purge
(bookings.services.phlebo_tracking.lazy_purge)."""
from django.core.management.base import BaseCommand

from bookings.services.phlebo_tracking import purge_counts, purge_old


class Command(BaseCommand):
    help = "Purge old phlebo tracker data (points 30 days, records 1 year)."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Only print counts; delete nothing.")

    def handle(self, *args, **options):
        if options["dry_run"]:
            out = purge_counts()
            self.stdout.write("dry run (nothing deleted): " + ", ".join(f"{k}: {v}" for k, v in out.items()))
            return
        out = purge_old()
        self.stdout.write(", ".join(f"{k}: {v}" for k, v in out.items()))
