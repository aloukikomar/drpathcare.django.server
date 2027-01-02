import re
from decimal import Decimal

from django.conf import settings
from django.db import models
from django.db.models import Q

from .constants import (
    ACTIVITY_KIND_CHOICES,
    CALL_OUTCOME_CHOICES,
    LOST_REASON_CHOICES,
    OPEN_STATUSES,
    PRODUCT_TYPE_CHOICES,
    SOURCE_CHOICES,
    STATUS_CHOICES,
)


MOBILE_RE = re.compile(r"^[6-9]\d{9}$")


def canonical_mobile(raw) -> str:
    """10-digit Indian mobile with +91 / 91 / 0 stripped, or "" when it isn't one."""
    digits = re.sub(r"\D", "", str(raw or ""))
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[-10:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[-10:]
    return digits if MOBILE_RE.match(digits) else ""


class Lead(models.Model):
    """A prospective booking (see LEADS_SPEC.md §2.2)."""

    ref_id = models.CharField(max_length=20, unique=True, null=True, blank=True)

    name = models.CharField(max_length=120)
    mobile = models.CharField(max_length=10, db_index=True)
    alt_mobile = models.CharField(max_length=15, blank=True, default="")
    # Normalised alt_mobile (blank unless a valid Indian mobile); set on every save.
    # Lets the open-duplicate check match mobile vs alt (PLAN_leads_open_access.md §7.3).
    # db_default: the column has a DB-level default too, so code that predates it
    # (e.g. old code running after the migration) can still insert leads.
    alt_mobile_norm = models.CharField(max_length=10, blank=True, default="", db_default="", db_index=True)
    email = models.EmailField(null=True, blank=True)
    gender = models.CharField(max_length=10, blank=True, default="")
    age = models.PositiveSmallIntegerField(null=True, blank=True)

    customer = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="customer_leads",
    )
    enquiry = models.OneToOneField(
        "notifications.Enquiry", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="lead",
    )

    source = models.CharField(max_length=20, choices=SOURCE_CHOICES, default="other", db_index=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="new", db_index=True)

    assigned_to = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="assigned_leads",
    )
    assigned_at = models.DateTimeField()
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="created_leads",
    )

    pincode = models.CharField(max_length=10, blank=True, default="")
    location = models.ForeignKey(
        "users.Location", null=True, blank=True, on_delete=models.SET_NULL, related_name="leads",
    )
    city = models.CharField(max_length=100, blank=True, default="")
    state = models.CharField(max_length=100, blank=True, default="")
    address_line = models.CharField(max_length=255, blank=True, default="")

    preferred_date = models.DateField(null=True, blank=True)
    preferred_time_slot = models.CharField(max_length=50, blank=True, default="")
    estimated_value = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    remarks = models.TextField(blank=True, default="")

    next_follow_up_at = models.DateTimeField(null=True, blank=True, db_index=True)
    # Follow-up reminder push (leads.push): the next_follow_up_at value a
    # reminder was sent for. A new follow-up time differs, so it is reminded
    # again; nothing to reset on the write paths.
    followup_reminded_for = models.DateTimeField(null=True, blank=True)
    followup_reminded_at = models.DateTimeField(null=True, blank=True)
    last_activity_at = models.DateTimeField(null=True, blank=True)

    lost_reason = models.CharField(max_length=30, blank=True, default="", choices=LOST_REASON_CHOICES)
    lost_note = models.TextField(blank=True, default="")
    lost_at = models.DateTimeField(null=True, blank=True)

    booking = models.OneToOneField(
        "bookings.Booking", null=True, blank=True, on_delete=models.SET_NULL, related_name="lead",
    )
    converted_at = models.DateTimeField(null=True, blank=True)
    duplicate_of = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL, related_name="duplicates",
    )
    converted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="converted_leads",
    )

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["-created_at"], name="lead_created_desc_idx"),
            models.Index(fields=["assigned_to", "status", "next_follow_up_at"], name="lead_owner_status_fu_idx"),
            models.Index(fields=["status", "next_follow_up_at"], name="lead_status_fu_idx"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["mobile"], condition=Q(status__in=OPEN_STATUSES),
                name="lead_one_open_per_mobile",
            ),
        ]

    def __str__(self):
        return f"{self.ref_id or self.pk} {self.name} ({self.mobile})"

    def save(self, *args, **kwargs):
        self.alt_mobile_norm = canonical_mobile(self.alt_mobile)
        update_fields = kwargs.get("update_fields")
        if update_fields is not None and "alt_mobile" in update_fields \
                and "alt_mobile_norm" not in update_fields:
            kwargs["update_fields"] = list(update_fields) + ["alt_mobile_norm"]
        super().save(*args, **kwargs)

    @property
    def is_open(self):
        return self.status in OPEN_STATUSES


class LeadItem(models.Model):
    lead = models.ForeignKey(Lead, on_delete=models.CASCADE, related_name="items")
    product_type = models.CharField(max_length=20, choices=PRODUCT_TYPE_CHOICES)
    lab_test = models.ForeignKey(
        "lab.LabTest", null=True, blank=True, on_delete=models.SET_NULL, related_name="lead_items",
    )
    package = models.ForeignKey(
        "lab.Package", null=True, blank=True, on_delete=models.SET_NULL, related_name="lead_items",
    )
    name = models.CharField(max_length=255)
    price = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    offer_price = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["id"]

    def __str__(self):
        return f"{self.product_type}: {self.name}"


class LeadActivity(models.Model):
    lead = models.ForeignKey(Lead, on_delete=models.CASCADE, related_name="activities")
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="lead_activities",
    )
    kind = models.CharField(max_length=20, choices=ACTIVITY_KIND_CHOICES)
    call_outcome = models.CharField(max_length=20, blank=True, default="", choices=CALL_OUTCOME_CHOICES)
    notes = models.TextField(blank=True, default="")
    from_status = models.CharField(max_length=20, blank=True, default="")
    to_status = models.CharField(max_length=20, blank=True, default="")
    follow_up_at = models.DateTimeField(null=True, blank=True)
    meta = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["lead", "-created_at"], name="leadact_lead_created_idx")]

    def __str__(self):
        return f"{self.lead_id} {self.kind}"
