import uuid
from django.db import models
from django.conf import settings
from bookings.models import Booking

class BookingActionTracker(models.Model):
    ACTION_CHOICES = [
        ("create", "Created"),
        ("item_update", "Item Updated"),
        ("status_change", "Status Change"),
        ("payment_update", "Payment Update"),
        ("add_item", "Item Added"),
        ("remove_item", "Item Removed"),
        ("cancel", "Cancelled"),
        ("deactivate", "Deactivated"),
        ("restore", "Restored"),
        ("document_deactivate", "Document Removed"),
        ("document_restore", "Document Restored"),
        # Customer geo pin set / replaced / removed from this booking
        # (users.services.geo; notes never carry coordinates).
        ("location_update", "Location Updated"),
        # Phlebo live tracker (geofence / "I'm here" / prepaid "Visit done";
        # notes never carry coordinates).
        ("phlebo_arrived", "Phlebo Arrived"),
        ("phlebo_left", "Phlebo Left"),
        ("visit_done", "Visit Done"),
        # Visit address switched to another saved address of the customer
        # (bookings.services.booking_address; notes: pincode + remarks only).
        ("address_change", "Address Changed"),
        ("other", "Other"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    booking = models.ForeignKey(Booking, on_delete=models.CASCADE, related_name="actions")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    action = models.CharField(max_length=50, choices=ACTION_CHOICES)
    notes = models.TextField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    # The status / payment-status change this action made (filled by
    # bookings.services.status_journal). Blank when the action changed
    # nothing, or for rows written before this feature.
    from_status = models.CharField(max_length=30, blank=True, default="")
    to_status = models.CharField(max_length=30, blank=True, default="")
    from_payment_status = models.CharField(max_length=30, blank=True, default="")
    to_payment_status = models.CharField(max_length=30, blank=True, default="")

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            # Recent Activity (dashboard) lists the newest actions across all bookings.
            models.Index(fields=["-created_at"], name="bat_created_at_desc_idx"),
        ]

    def save(self, *args, **kwargs):
        from bookings.services.status_journal import claim
        claim(self)
        super().save(*args, **kwargs)

    def __str__(self):
        uname = self.user.email if self.user else "system"
        return f"{self.action} by {uname} on {self.booking.id}"
