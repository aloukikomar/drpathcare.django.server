"""Lazy trigger for the lead follow-up reminders (leads.push.maybe_tick)."""
import logging

log = logging.getLogger("leads.push")


class LeadReminderTickMiddleware:
    """
    After an authenticated /api/ request, give the reminder tick a chance to
    run (at most once a minute across all workers, in a background thread).
    Off unless LEAD_REMINDERS_ENABLED; costs one float comparison per request
    otherwise.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        try:
            from django.conf import settings
            if getattr(settings, "LEAD_REMINDERS_ENABLED", False) and request.path.startswith("/api/"):
                user = getattr(request, "user", None)  # DRF sets the JWT user here too
                if user is not None and user.is_authenticated:
                    from leads.push import maybe_tick
                    maybe_tick()
        except Exception:  # housekeeping never breaks a response
            log.exception("lead reminder tick hook failed")
        return response
