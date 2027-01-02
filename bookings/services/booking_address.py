"""
Change a booking's visit address (CRM Map drawer, and the bulk-update
"update_address" action).

Rules (approved 2026-12-31):
- the address must belong to the booking's customer;
- allowed only at open / verified / root_manager / phlebo / rescheduled
  (locked from sample_collected onwards and when cancelled);
- the status and the assignees don't change;
- same address -> no-op (no history row);
- history row "address_change": pincode change + remarks only (no street
  text, no coordinates);
- today's phlebo arrival detection restarts at the new pin;
- the assigned phlebo gets an "Address updated" push (after commit) when the
  booking is at phlebo stage and the visit is today. No customer notification,
  no invoice / report regeneration.
"""
import logging

from django.db import transaction

from bookings.utils.dates import today_ist

log = logging.getLogger(__name__)

ADDRESS_CHANGE_STATUSES = ("open", "verified", "root_manager", "phlebo", "rescheduled")
LOCKED_TEXT = "The visit address can't be changed after the sample is collected."
CANCELLED_TEXT = "The visit address can't be changed on a cancelled booking."
INACTIVE_TEXT = "The booking is deactivated; restore it first."
PHLEBO_TEXT = "Only office staff can change the visit address."


class AddressChangeError(Exception):
    def __init__(self, status, code, detail):
        super().__init__(detail)
        self.status, self.code, self.detail = status, code, detail

    def payload(self):
        return {"code": self.code, "detail": self.detail}


def _is_phlebo(user):
    role = getattr(user, "role", None) if user is not None else None
    return bool(role and role.name == "Phlebo")


def change_block_reason(booking, user=None):
    """None when the address may be changed, else the reason text."""
    if _is_phlebo(user):
        return PHLEBO_TEXT
    if not booking.is_active:
        return INACTIVE_TEXT
    if booking.status == "cancelled":
        return CANCELLED_TEXT
    if booking.status not in ADDRESS_CHANGE_STATUSES:
        return LOCKED_TEXT
    return None


def _customer_address(booking, address_id):
    from users.models import Address
    try:
        pk = int(str(address_id).strip())
    except (TypeError, ValueError):
        pk = None
    if pk is None:
        raise AddressChangeError(400, "address_required", "Choose an address.")
    address = Address.objects.select_related("location").filter(pk=pk, user_id=booking.user_id).first()
    if address is None:
        raise AddressChangeError(400, "address_not_customer", "This address doesn't belong to the booking's customer.")
    return address


def notify_phlebo_address_changed(booking, *, reset_visit=True):
    """
    The visit address (or its pin) changed. Shared by the booking address
    change and the customer location link (PLAN_ask_geolocation.md A1-7):
    - today's phlebo arrival detection restarts at the new pin;
    - the assigned phlebo gets "Address updated" (after commit) when the
      booking is at phlebo stage and the visit is today.
    """
    from bookings.models import PhleboVisit

    if reset_visit:
        PhleboVisit.objects.filter(booking=booking, date=today_ist()).delete()
    if booking.status != "phlebo" or booking.scheduled_date != today_ist():
        return
    phlebo_ids = list(booking.assigned_users.filter(role__name="Phlebo").values_list("id", flat=True))
    if not phlebo_ids:
        return
    ref, bid = booking.ref_id, str(booking.id)

    def push():
        try:
            from notifications.utils.push_service import send_expo_push_notification
            send_expo_push_notification(
                user_ids=phlebo_ids,
                title="Address updated",
                body=f"Address updated for {ref}. Open the booking for the new location.",
                extra_data={"booking_id": bid, "kind": "address_change"},
            )
        except Exception:
            log.exception("address change push failed")

    transaction.on_commit(push)


def change_booking_address(booking, address_id, user, remarks="", *, save=True) -> bool:
    """
    Apply the change (inside the caller's transaction). Returns False for a
    no-op. With save=False the caller saves the booking (bulk update).
    """
    from bookings.models import BookingActionTracker

    if _is_phlebo(user):  # office staff only (user decision); pin updates are separate
        raise AddressChangeError(403, "not_allowed", PHLEBO_TEXT)
    address = _customer_address(booking, address_id)
    if booking.address_id == address.id:
        return False
    reason = change_block_reason(booking)
    if reason:
        status = 400 if reason == INACTIVE_TEXT else 409
        raise AddressChangeError(status, "status_locked" if status == 409 else "booking_inactive", reason)

    old = booking.address if booking.address_id else None
    old_pin = old.location.pincode if old is not None and old.location_id else None
    new_pin = address.location.pincode if address.location_id else None

    booking.address = address
    if save:
        booking.save(update_fields=["address", "updated_at"])

    notes = "Visit address changed"
    if old_pin != new_pin and (old_pin or new_pin):
        notes += f" (pincode {old_pin or '-'} → {new_pin or '-'})"
    remarks = (remarks or "").strip()
    if remarks:
        notes += f": {remarks}"
    BookingActionTracker.objects.create(booking=booking, user=user, action="address_change", notes=notes)

    notify_phlebo_address_changed(booking)
    return True
