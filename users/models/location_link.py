"""
"Ask geolocation" links (PLAN_ask_geolocation.md A2): a no-login page where
the customer checks one saved address and its pin.

The token is never stored: it is derived as HMAC-SHA256(key, link id +
`secret_nonce`), so the staff endpoints can recompute it to show the current
link again; `token_hash` (SHA-256 of the token) is the lookup key. The nonce
is useless without the server key (users.services.location_links).
"""
from django.conf import settings
from django.db import models

__all__ = ["AddressLocationLink", "AddressLinkSubmission"]


class AddressLocationLink(models.Model):
    CONTEXT_CHOICES = [
        ("booking", "Booking"),
        ("customer", "Customer"),
        ("lead", "Lead"),
        ("enquiry", "Enquiry"),
    ]
    ORIGIN_CHOICES = [("manual", "Sent by staff"), ("auto", "Sent automatically")]
    EMAIL_STATUS_CHOICES = [
        ("sent", "Sent"),
        ("failed", "Failed"),
        ("no_email", "No email on file"),
        ("limit", "Daily email limit reached"),
    ]

    token_hash = models.CharField(max_length=64, unique=True)
    secret_nonce = models.CharField(max_length=64, blank=True, default="", db_default="")
    address = models.ForeignKey("users.Address", on_delete=models.CASCADE, related_name="location_links")
    booking = models.ForeignKey(
        "bookings.Booking", null=True, blank=True, on_delete=models.SET_NULL, related_name="location_links",
    )
    context = models.CharField(max_length=10, choices=CONTEXT_CHOICES)
    context_id = models.CharField(max_length=64)
    origin = models.CharField(max_length=10, choices=ORIGIN_CHOICES, default="manual", db_default="manual")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)

    email_status = models.CharField(max_length=10, blank=True, default="", db_default="",
                                    choices=EMAIL_STATUS_CHOICES)
    email_sent_at = models.DateTimeField(null=True, blank=True)
    email_to_masked = models.CharField(max_length=120, blank=True, default="", db_default="")

    first_opened_at = models.DateTimeField(null=True, blank=True)
    last_opened_at = models.DateTimeField(null=True, blank=True)
    open_count = models.PositiveIntegerField(default=0, db_default=0)
    last_submitted_at = models.DateTimeField(null=True, blank=True)
    submit_count = models.PositiveIntegerField(default=0, db_default=0)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["address", "-created_at"], name="loclink_address_created"),
            models.Index(fields=["booking", "origin"], name="loclink_booking_origin"),
        ]

    def __str__(self):
        return f"Location link #{self.pk} (address {self.address_id})"


class AddressLinkSubmission(models.Model):
    """One customer save through a link: old and new values (staff only)."""

    PIN_CHOICES = [("keep", "Kept current"), ("new", "Set new")]

    link = models.ForeignKey(AddressLocationLink, on_delete=models.CASCADE, related_name="submissions")
    submitted_at = models.DateTimeField()
    old = models.JSONField(default=dict)
    new = models.JSONField(default=dict)
    pin_choice = models.CharField(max_length=4, choices=PIN_CHOICES)
    pin_method = models.CharField(max_length=20, blank=True, default="")
    changed = models.JSONField(default=list)
    ip_hash = models.CharField(max_length=64, blank=True, default="")
    # Set when this submit raised the agent notice (push + CRM toast); null
    # when it was combined into an earlier notice (within 10 minutes).
    notified_at = models.DateTimeField(null=True, blank=True, db_index=True)

    class Meta:
        ordering = ["-submitted_at", "-id"]

    def __str__(self):
        return f"Submission #{self.pk} on link {self.link_id}"
