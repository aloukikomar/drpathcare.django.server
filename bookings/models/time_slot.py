from datetime import datetime, date

from django.core.exceptions import ValidationError
from django.db import models


def slot_minutes(start, end):
    """Length of a slot in whole minutes (0 if end is not after start)."""
    if not start or not end:
        return 0
    delta = datetime.combine(date.min, end) - datetime.combine(date.min, start)
    return max(int(delta.total_seconds() // 60), 0)


class TimeSlot(models.Model):
    """
    Bookable visit time slots shown in the CRM / website dropdowns
    (GET /api/time-slots/). Booking.scheduled_time_slot stays free text and
    stores the label, so a slot's label/times are never edited and slots are
    never deleted: to change one, add a new slot and deactivate the old one.
    """

    label = models.CharField(
        max_length=50,
        unique=True,
        help_text='Exact text stored on bookings, e.g. "5:00 AM - 5:30 AM".',
    )
    start_time = models.TimeField()
    end_time = models.TimeField()
    duration_minutes = models.PositiveSmallIntegerField(
        default=0,
        editable=False,
        help_text="Set automatically from the start/end time.",
    )
    is_active = models.BooleanField(
        default=True,
        help_text="Inactive = hidden from dropdowns; old bookings/app builds using it still work",
    )
    sort_order = models.PositiveIntegerField(default=0)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["sort_order", "start_time"]

    def __str__(self):
        return self.label

    def clean(self):
        super().clean()
        if self.start_time and self.end_time and self.end_time <= self.start_time:
            raise ValidationError({"end_time": "End time must be after start time."})

    def save(self, *args, **kwargs):
        self.duration_minutes = slot_minutes(self.start_time, self.end_time)
        update_fields = kwargs.get("update_fields")
        if update_fields is not None and (
            "start_time" in update_fields or "end_time" in update_fields
        ):
            kwargs["update_fields"] = set(update_fields) | {"duration_minutes"}
        super().save(*args, **kwargs)
