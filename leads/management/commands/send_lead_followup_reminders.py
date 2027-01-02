"""
Send the due lead follow-up reminder pushes now (leads.push).

    python manage.py send_lead_followup_reminders [--dry-run]

Normally not needed: the reminders run lazily on app requests (at most once
a minute). This is for a cron, should one ever exist. Respects
LEAD_REMINDERS_ENABLED and quiet hours; --dry-run only counts.
"""
from django.core.management.base import BaseCommand

from leads.push import send_due_reminders


class Command(BaseCommand):
    help = "Send due lead follow-up reminder pushes (once per follow-up time)."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Count only; send nothing.")

    def handle(self, *args, **opts):
        out = send_due_reminders(dry_run=opts["dry_run"])
        self.stdout.write(
            f"due={out['due']} sent={out['sent']} quiet_hours={out['skipped_quiet']} dry_run={opts['dry_run']}"
        )
