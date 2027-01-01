"""
Phlebo live tracker (PLAN_geo_phase2_phlebo_tracker.md, section 4).

All new tables (old code never touches them), so the migration is live-safe.
Coordinates are written only by bookings.services.phlebo_tracking and never
logged.
"""
from django.conf import settings
from django.db import models

USER = settings.AUTH_USER_MODEL


class PhleboTrackingSession(models.Model):
    """One continuous run of the app's location service (opened automatically)."""

    TRIGGERS = [
        ("app_open", "App opened"),
        ("foreground", "App foregrounded"),
        ("notification_tap", "Notification tapped"),
        ("resume", "Resumed"),
    ]
    END_REASONS = [
        ("no_stage_bookings", "No visits left today"),
        ("hard_stop", "Safety time limit"),
        ("admin", "Stopped by Admin"),
        ("kill_switch", "Tracking switched off"),
        ("stopped_on_phone", "Stopped on the phone"),
        ("stale_12h", "Closed after 12 h without data"),
    ]

    phlebo = models.ForeignKey(USER, on_delete=models.CASCADE, related_name="+")
    started_at = models.DateTimeField()
    ended_at = models.DateTimeField(null=True, blank=True)
    start_trigger = models.CharField(max_length=20, blank=True, default="")
    end_reason = models.CharField(max_length=20, blank=True, default="")
    last_point_at = models.DateTimeField(null=True, blank=True)
    app_version = models.PositiveIntegerField(null=True, blank=True)
    device_model = models.CharField(max_length=100, blank=True, default="")

    class Meta:
        indexes = [models.Index(fields=["phlebo", "-started_at"], name="pts_phlebo_started_idx")]


class PhleboLatest(models.Model):
    """One row per phlebo: newest point, device status block, last app state report."""

    phlebo = models.OneToOneField(USER, on_delete=models.CASCADE, primary_key=True, related_name="+")
    latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    accuracy_m = models.PositiveIntegerField(null=True, blank=True)
    heading = models.FloatField(null=True, blank=True)
    speed = models.FloatField(null=True, blank=True)
    ts = models.DateTimeField(null=True, blank=True)
    received_at = models.DateTimeField(null=True, blank=True)
    flags = models.JSONField(default=list, blank=True)
    status = models.JSONField(default=dict, blank=True)  # device status block
    session = models.ForeignKey(PhleboTrackingSession, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    # Last POST phlebo/tracking-state/ report.
    state = models.CharField(max_length=30, blank=True, default="")
    state_error = models.CharField(max_length=100, blank=True, default="")
    state_trigger = models.CharField(max_length=20, blank=True, default="")
    state_at = models.DateTimeField(null=True, blank=True)
    app_version = models.PositiveIntegerField(null=True, blank=True)


class PhleboLocationPoint(models.Model):
    """History (30-day retention, purge_phlebo_locations)."""

    phlebo = models.ForeignKey(USER, on_delete=models.CASCADE, related_name="+")
    session = models.ForeignKey(PhleboTrackingSession, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    ts = models.DateTimeField()
    latitude = models.DecimalField(max_digits=9, decimal_places=6)
    longitude = models.DecimalField(max_digits=9, decimal_places=6)
    accuracy_m = models.PositiveIntegerField(null=True, blank=True)
    speed = models.FloatField(null=True, blank=True)
    heading = models.FloatField(null=True, blank=True)
    flags = models.JSONField(default=list, blank=True)  # mocked / jump / low_accuracy
    received_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["phlebo", "-ts"], name="plp_phlebo_ts_idx")]
        # One point per phlebo per timestamp (re-sent backlog batches).
        constraints = [models.UniqueConstraint(fields=["phlebo", "ts"], name="plp_phlebo_ts_unique")]


class PhleboVisit(models.Model):
    """Per booking / phlebo / day: geofence arrival / leaving, "Visit done" (S3, 2.4)."""

    phlebo = models.ForeignKey(USER, on_delete=models.CASCADE, related_name="+")
    booking = models.ForeignKey("bookings.Booking", on_delete=models.CASCADE, related_name="+")
    date = models.DateField()
    near_count = models.PositiveSmallIntegerField(default=0)
    far_count = models.PositiveSmallIntegerField(default=0)
    far_since = models.DateTimeField(null=True, blank=True)  # first fix of the current >300 m streak
    arrived_at = models.DateTimeField(null=True, blank=True)
    arrived_source = models.CharField(max_length=10, blank=True, default="")  # geofence | dwell | action
    # First fix of the current "standing still within 250 m" run (dwell arrival).
    dwell_since = models.DateTimeField(null=True, blank=True)
    left_at = models.DateTimeField(null=True, blank=True)
    done_at = models.DateTimeField(null=True, blank=True)  # prepaid visit ended (moved on to the next stop)
    # The booking was moved to another phlebo today (stop reason "reassigned").
    reassigned_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["booking", "phlebo", "date"], name="phlebo_visit_unique")]


class PhleboNudge(models.Model):
    KINDS = [
        ("assignment_today", "Assignment (today)"),
        ("became_today", "Became today"),
        ("morning", "Morning"),
        ("stale", "Stale reminder"),
        ("stop", "Stop"),
    ]
    phlebo = models.ForeignKey(USER, on_delete=models.CASCADE, related_name="+")
    kind = models.CharField(max_length=20, choices=KINDS)
    booking = models.ForeignKey("bookings.Booking", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    date = models.DateField()
    sent_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["phlebo", "date", "kind"], name="pn_phlebo_date_kind_idx")]


class PhleboTrackingOverride(models.Model):
    """Admin "Stop tracking for today" (until midnight IST, clearable)."""

    phlebo = models.ForeignKey(USER, on_delete=models.CASCADE, related_name="+")
    date = models.DateField()
    stopped_by = models.ForeignKey(USER, null=True, on_delete=models.SET_NULL, related_name="+")
    at = models.DateTimeField(auto_now_add=True)
    cleared_at = models.DateTimeField(null=True, blank=True)
    cleared_by = models.ForeignKey(USER, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")


class PhleboConsent(models.Model):
    phlebo = models.ForeignKey(USER, on_delete=models.CASCADE, related_name="+")
    text_version = models.CharField(max_length=40)
    accepted_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["phlebo", "text_version"], name="phlebo_consent_unique")]


class PhleboViewLog(models.Model):
    """Who looked at whose location (S6)."""

    KINDS = [("tracker", "Tracker page"), ("booking_live", "Booking live view"), ("trail", "Trail")]
    viewer = models.ForeignKey(USER, null=True, on_delete=models.SET_NULL, related_name="+")
    phlebo = models.ForeignKey(USER, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    booking = models.ForeignKey("bookings.Booking", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    kind = models.CharField(max_length=20, choices=KINDS)
    at = models.DateTimeField(auto_now_add=True)


class PhleboTrackingSwitch(models.Model):
    """
    Emergency off without a deploy (section 9): when `force_off` is set in
    Django admin, tracking is off for everyone whatever the env flag says.
    """

    force_off = models.BooleanField(default=False)
    note = models.CharField(max_length=200, blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return "Phlebo tracking: OFF (forced)" if self.force_off else "Phlebo tracking: follows env flag"
