import threading
import logging
from contextlib import contextmanager
from django.db.models.signals import pre_save, post_save
from django.dispatch import receiver
from django.utils import timezone
from django.db import connection, transaction
from .models import Booking
from notifications.utils.booking_notifications import send_booking_notifications
from .services.status_journal import note_change, record_status_change

logger = logging.getLogger(__name__)

# ------------------------------------------------------------
# Post-commit dispatch: normally one background thread per saved booking.
# Inside `collect_booking_notifications()` (used by bulk actions) the work is
# queued instead and run sequentially in ONE background thread when the block
# ends, so a 100-booking bulk update doesn't open ~100 DB connections and
# fire ~100 SMS/email/WhatsApp calls concurrently.
# ------------------------------------------------------------
_collector = threading.local()


def _dispatch_after_commit(fn):
    queue = getattr(_collector, "queue", None)
    if queue is not None:
        queue.append(fn)
    else:
        threading.Thread(target=fn, daemon=True).start()


def _run_sequentially(queue):
    try:
        for fn in queue:
            fn()  # each callback catches and logs its own errors
    finally:
        connection.close()


@contextmanager
def collect_booking_notifications():
    previous = getattr(_collector, "queue", None)
    _collector.queue = []
    try:
        yield
    finally:
        queue = _collector.queue
        _collector.queue = previous
        if queue:
            threading.Thread(target=_run_sequentially, args=(queue,), daemon=True).start()

# ============================================================
# 🔹 Generate human-readable booking ref_id
# ============================================================
def generate_ref_id_for_booking(instance: Booking):
    if instance.ref_id:
        return instance.ref_id

    booking_date = instance.created_at.date() if instance.created_at else timezone.now().date()
    date_str = booking_date.strftime("%y%m%d")
    prefix = "dp"

    today_count = (
        Booking.objects.filter(created_at__date=booking_date)
        .exclude(ref_id__isnull=True)
        .count()
        + 1
    )

    sequence = str(today_count).zfill(4)
    instance.ref_id = f"{prefix}{date_str}{sequence}"
    return instance.ref_id


@receiver(pre_save, sender=Booking)
def pre_save_generate_ref_id(sender, instance, dispatch_uid="booking_pre_save_ref_id", **kwargs):
    if not instance.ref_id:
        generate_ref_id_for_booking(instance)


# ============================================================
# 🔹 Capture old state before save
# ============================================================
@receiver(pre_save, sender=Booking, dispatch_uid="booking_capture_old_state")
def capture_old_booking_state(sender, instance, **kwargs):
    if not instance.pk:
        return
    try:
        old = Booking.objects.get(pk=instance.pk)
        # print(old.status ,"1")
        instance._old_status = old.status
        instance._old_payment_status = old.payment_status
        instance._old_customer_status = old.customer_status
        # Phlebo tracker "became today" push (bookings.services.phlebo_nudges).
        instance._old_scheduled_date = old.scheduled_date
        instance._old_is_active = old.is_active
    except Booking.DoesNotExist:
        instance._old_status = None
        instance._old_payment_status = None
        instance._old_customer_status = None


# ============================================================
# 🔹 Status journal: from -> to on BookingActionTracker rows
# Runs synchronously (not in the background thread) and is connected before
# the unified handler, so its on_commit flush runs before that handler's
# background work (the P8 "payment_collected" row comes after).
# ============================================================
@receiver(post_save, sender=Booking, dispatch_uid="booking_status_journal")
def post_save_status_journal(sender, instance: Booking, created, **kwargs):
    note_change(instance, created, kwargs.get("update_fields"))


# ============================================================
# 🔹 Unified post-save handler (status sync + notifications)
# ============================================================
@receiver(post_save, sender=Booking,dispatch_uid="booking_unified_handler")
def post_save_booking_handler(sender, instance: Booking, created, **kwargs):
    """
    Unified handler that:
    - Updates customer_status
    - Auto-sets status to 'payment_collected' on payment success
    - Sends booking notifications (created/updated)
    """

    def _process_after_commit():
        try:
            old_status = getattr(instance, "_old_status", None)
            old_payment_status = getattr(instance, "_old_payment_status", None)
            old_customer_status = getattr(instance, "_old_customer_status", None)
            refreshed = Booking.objects.filter(pk=instance.pk).first()
            if not refreshed:
                return

            # 🟢 Step 1: Handle new booking
            if created:
                # send_booking_notifications(str(instance.id), "booking_created")
                return

            # 🟢 Step 2: Define status-to-customer_status mapping
            customer_status_map = {
                "open":"registered",
                "rescheduled":"rescheduled",
                "verified": "verified",
                "manager_assigned": "verified",
                "field_agent_assigned": "verified",
                "payment_collected": "payment_collected",
                "sample_collected": "sample_collected",
                "report_uploaded": "report_uploaded",
                "health_manager_assigned": "report_uploaded",
                "dietitian_assigned": "report_uploaded",
                "completed": "report_uploaded",
                "cancelled": "cancelled",
            }

            # 🟢 Step 3: Handle payment success
            if (
                old_payment_status != instance.payment_status
                and instance.payment_status == "success"
            ):
                if refreshed.status != "payment_collected":
                    record_status_change(
                        instance.pk,
                        from_status=refreshed.status,
                        to_status="payment_collected",
                        notes="Moved to Payment collected after payment",
                    )
                Booking.objects.filter(pk=instance.pk).update(
                    status="payment_collected",
                    customer_status="payment_collected",
                )
                logger.info(f"Booking {instance.id}: marked as payment_collected")
                # Still send notification after marking success
                send_booking_notifications(str(instance.id), "booking_updated")
                return

            # 🟢 Step 4: Sync customer_status with booking status
            new_customer_status = customer_status_map.get(instance.status)
            if (
                new_customer_status
                and refreshed.customer_status != new_customer_status
            ):
                Booking.objects.filter(pk=instance.pk).update(customer_status=new_customer_status)

            # 🟢 Step 5: Send notification only if key fields changed.
            # No customer message for a reschedule (owner's decision): the
            # booking goes back through verification and the next status
            # change notifies them.
            if instance.status == "rescheduled":
                return
            if (
                old_status != instance.status
                or old_payment_status != instance.payment_status
                or old_customer_status != instance.customer_status
            ):
                send_booking_notifications(str(instance.id), "booking_updated")

        except Exception as e:
            logger.error(f"[Booking Signal] Error processing {instance.id}: {e}")

    # Run after commit, async (so no blocking)
    transaction.on_commit(lambda: _dispatch_after_commit(_process_after_commit))


# ============================================================
# Phlebo live tracker: "DP...12 is now today" push (plan 2.4(5) / 2.6(2)).
# Behind PHLEBO_NUDGES_ENABLED; sent after commit; one per booking/phlebo/day.
# ============================================================
@receiver(post_save, sender=Booking, dispatch_uid="phlebo_became_today")
def post_save_phlebo_became_today(sender, instance: Booking, created, **kwargs):
    if created:
        return
    from bookings.services.phlebo_nudges import booking_saved
    booking_saved(instance)


# ============================================================
# "Ask geolocation": email the customer a location link when a booking is
# created on an address without a pin (PLAN_ask_geolocation.md A1-9).
# Behind LOCATION_LINK_AUTOSEND; after commit, in the background; never
# affects booking creation.
# ============================================================
@receiver(post_save, sender=Booking, dispatch_uid="location_link_autosend")
def post_save_location_link_autosend(sender, instance: Booking, created, **kwargs):
    if not created:
        return
    from django.conf import settings
    if not getattr(settings, "LOCATION_LINK_AUTOSEND", False):
        return
    booking_id = instance.pk

    def _send():
        try:
            from users.services.location_links import auto_send_for_booking
            auto_send_for_booking(booking_id)
        except Exception:
            logger.exception("location link auto-send failed booking=%s", booking_id)

    transaction.on_commit(lambda: _dispatch_after_commit(_send))
