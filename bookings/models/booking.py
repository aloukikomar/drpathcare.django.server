import uuid
from decimal import Decimal
from django.db import models
from django.conf import settings
from bookings.models.coupons import Coupon
from users.models import Address  # adjust if different


class BookingQuerySet(models.QuerySet):
    def active(self):
        """Bookings not soft-deleted (deactivated) by an Admin."""
        return self.filter(is_active=True)


class Booking(models.Model):
    STATUS_CHOICES = [
        ("open", "Open"),
        ("verified", "Verified"),
        ("root_manager","Root Manager"),
        ("feild_agent_assigned", "Feild Agent Assigned"),
        ("payment_collected", "Payment Collected"),
        ("sample_collected", "Sample Collected"),
        ("report_uploaded", "Report Uploaded"),
        ("health_manger_assigned", "Health Manger Assigned"),
        ("dietitian_assigned", "Dietitian Assigned"),
        ("completed", "Completed"),
        ("cancelled", "Cancelled"),
    ]

    CUSTOMER_STATUS_CHOICES = [
        ("registered", "Registered"),
        ("verified", "Verified"),
        ("payment_collected", "Payment Collected"),
        ("sample_collected", "Sample Collected"),
        ("report_uploaded", "Report Uploaded"),
        ("completed", "Completed"),
        ("cancelled", "Cancelled"),
    ]

    PAYMENT_STATUS_CHOICES = [
        ("not_required", "Not Required"),
        ("pending", "Pending"),
        ("initiated", "Initiated"),
        ("success", "Success"),
        ("failed", "Failed"),
        ("refunded", "Refunded"),
    ]

    PAYMENT_METHOD_CHOICES = [
        ("cash", "Cash"),
        ("online", "Online"),
        ("upi", "UPI"),
        ("card", "Card"),
        ("other", "Other"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    ref_id = models.CharField(
        max_length=20,
        unique=True,
        null=True,
        blank=True,
        help_text="Human-readable reference ID (e.g., DP2510080001)"
    )

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="bookings"
    )

    # NEW FIELD — supports multiple users per booking
    assigned_users = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        blank=True,
        related_name="booking_roles",
        help_text="All users associated with this booking (agent, manager, dietitian, etc.)"
    )

    address = models.ForeignKey(
        Address,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="bookings"
    )

    coupon = models.ForeignKey(
        Coupon,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="bookings"
    )

    # 🧮 Calculated totals
    discount_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    base_total = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    offer_total = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    final_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    total_savings = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    coupon_discount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    admin_discount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    initial_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))

    status = models.CharField(max_length=30, choices=STATUS_CHOICES, default="open", db_index=True)
    customer_status = models.CharField(max_length=30, choices=CUSTOMER_STATUS_CHOICES, default="registered")
    payment_status = models.CharField(max_length=30, choices=PAYMENT_STATUS_CHOICES, default="pending", db_index=True)
    payment_method = models.CharField(max_length=30, choices=PAYMENT_METHOD_CHOICES, null=True, blank=True)

    scheduled_date = models.DateField(null=True, blank=True, db_index=True)

    # 🆕 Replaced scheduled_time
    scheduled_time_slot = models.CharField(
        max_length=50,
        null=True,
        blank=True,
        help_text="Example: '6-8 AM', '10-12 AM', or custom text"
    )

    # Day staff should call the customer before the visit. Defaults to the
    # day before scheduled_date (clamped to [today, scheduled_date]) and is
    # recomputed whenever scheduled_date changes, unless it was set by hand
    # in the same save. See save() / bookings.utils.dates.default_follow_up.
    follow_up_date = models.DateField(null=True, blank=True, db_index=True)

    remarks = models.TextField(blank=True, null=True)

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    # Admin soft delete ("deactivate"): a wrong / duplicate / test entry.
    # Not the same as "cancelled". The default manager stays UNFILTERED so
    # signals, payment sync, the Razorpay webhook and the admin still see
    # inactive bookings; entry points filter with Booking.objects.active().
    is_active = models.BooleanField(default=True, db_index=True)
    deactivated_at = models.DateTimeField(null=True, blank=True)
    deactivated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    deactivation_reason = models.TextField(blank=True, default="")

    objects = BookingQuerySet.as_manager()

    def __str__(self):
        return f"Booking {self.id} ({self.user})"

    # ------------------------------------------------------------------
    # follow_up_date sync
    # ------------------------------------------------------------------
    @classmethod
    def from_db(cls, db, field_names, values):
        instance = super().from_db(db, field_names, values)
        # __dict__.get: deferred fields (.only()/.defer()) aren't loaded.
        instance._loaded_scheduled_date = instance.__dict__.get("scheduled_date")
        instance._loaded_follow_up_date = instance.__dict__.get("follow_up_date")
        return instance

    def _sync_follow_up_date(self, update_fields):
        from bookings.utils.dates import default_follow_up, today_ist

        field = self._meta.get_field("scheduled_date")
        # Views assign the raw request string ("2026-12-18"); normalise it.
        if isinstance(self.__dict__.get("scheduled_date"), str):
            self.scheduled_date = field.to_python(self.scheduled_date)

        if update_fields is not None and "scheduled_date" not in update_fields:
            return update_fields

        if self._state.adding:
            if self.follow_up_date is None:
                self.follow_up_date = default_follow_up(self.scheduled_date, today_ist())
        elif "scheduled_date" in self.__dict__:
            loaded_sched = getattr(self, "_loaded_scheduled_date", None)
            loaded_follow = getattr(self, "_loaded_follow_up_date", None)
            known = hasattr(self, "_loaded_scheduled_date")
            if known and self.scheduled_date != loaded_sched and self.follow_up_date == loaded_follow:
                self.follow_up_date = default_follow_up(self.scheduled_date, today_ist())

        if update_fields is not None:
            update_fields = set(update_fields) | {"follow_up_date"}
        return update_fields

    def save(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields")
        new_fields = self._sync_follow_up_date(update_fields)
        if update_fields is not None:
            kwargs["update_fields"] = new_fields
        super().save(*args, **kwargs)
        self._loaded_scheduled_date = self.__dict__.get("scheduled_date")
        self._loaded_follow_up_date = self.__dict__.get("follow_up_date")
