from decimal import Decimal
from unittest import mock

from rest_framework.test import APITestCase

from bookings.models import Booking
from payments.models import BookingPayment
from users.models import Role, User


class StaffPaymentCreateTests(APITestCase):
    """POST /api/payments/ used to save the payment, then crash (undefined
    variable) inside the transaction, so it rolled back and returned 500."""

    @classmethod
    def setUpTestData(cls):
        role = Role.objects.create(name="Admin", view_all=True)
        cls.admin = User.objects.create(mobile="9000000101", first_name="Ad", role=role)
        cls.customer = User.objects.create(mobile="9000000102", first_name="Cu")

    def setUp(self):
        p = mock.patch("notifications.signals.send_expo_push_notification")
        p.start()
        self.addCleanup(p.stop)
        self.booking = Booking.objects.create(user=self.customer, final_amount=Decimal("1200"))
        self.client.force_authenticate(self.admin)

    def post(self, **data):
        body = {"booking": str(self.booking.id), "amount": "1200.00", "method": "cash", **data}
        return self.client.post("/api/payments/", body, format="json")

    def test_success_payment_is_saved_and_updates_booking(self):
        r = self.post(status="success")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(BookingPayment.objects.filter(booking=self.booking).count(), 1)
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.payment_status, "success")
        self.assertEqual(self.booking.payment_method, "cash")

    def test_initiated_payment_leaves_booking_unpaid(self):
        r = self.post(status="initiated")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(BookingPayment.objects.filter(booking=self.booking).count(), 1)
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.payment_status, "initiated")  # synced from the payment, not paid
