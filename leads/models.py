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


class Lead(models.Model):
    """A prospective booking (see LEADS_SPEC.md §2.2)."""

    ref_id = models.CharField(max_length=20, unique=True, null=True, blank=True)

    name = models.CharField(max_length=120)
    mobile = models.CharField(max_length=10, db_index=True)
    alt_mobile = models.CharField(max_length=15, blank=True, default="")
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
    last_activity_at = models.DateTimeField(null=True, blank=True)

    lost_reason = models.CharField(max_length=30, blank=True, default="", choices=LOST_REASON_CHOICES)
    lost_note = models.TextField(blank=True, default="")
    lost_at = models.DateTimeField(null=True, blank=True)

    booking = models.OneToOneField(
        "bookings.Booking", null=True, blank=True, on_delete=models.SET_NULL, related_name="lead",
    )
    converted_at = models.DateTimeField(null=True, blank=True)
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
