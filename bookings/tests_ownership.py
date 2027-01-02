"""
A booking's address and every item's patient must be the booking customer's,
for everyone including staff (create, update_items, bulk update, booking-items,
generic update). Fake data only; notifications / S3 / network mocked.
"""
import itertools
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.core.cache import cache
from rest_framework.test import APITestCase

from bookings.models import Booking, BookingItem
from bookings.utils.dates import today_ist
from lab.models import LabTest
from users.models import Address, Location, Patient, Role, User

_m = itertools.count(1)
ADDRESS_MSG = {"address": ["This address belongs to a different customer."]}
PATIENT_MSG = {"patient": ["This patient belongs to a different customer."]}


def mobile():
    return f"99990008{next(_m):02d}"


class OwnershipTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        r_admin = Role.objects.get_or_create(name="Admin", defaults={"view_all": True})[0]
        r_agent = Role.objects.get_or_create(name="Agent")[0]
        cls.admin = User.objects.create(mobile=mobile(), first_name="Adam", role=r_admin)
        cls.agent = User.objects.create(mobile=mobile(), first_name="Asha", role=r_agent)
        cls.cust = User.objects.create(mobile=mobile(), first_name="Cara")
        cls.other = User.objects.create(mobile=mobile(), first_name="Olga")
        loc = Location.objects.get_or_create(pincode="110016", defaults={"city": "New Delhi", "state": "Delhi"})[0]
        cls.addr = Address.objects.create(user=cls.cust, line1="1 Fake St", location=loc)
        cls.other_addr = Address.objects.create(user=cls.other, line1="2 Other St", location=loc)
        cls.pat = Patient.objects.create(user=cls.cust, first_name="Cara", gender="Female")
        cls.family = Patient.objects.create(user=cls.cust, first_name="Kid", gender="Male")
        cls.other_pat = Patient.objects.create(user=cls.other, first_name="Olga", gender="Female")
        cls.test = LabTest.objects.create(name="CBC", price=Decimal("400"), offer_price=Decimal("300"))

    def setUp(self):
        cache.clear()
        for target in ("bookings.signals.send_booking_notifications",
                       "notifications.signals.send_expo_push_notification",
                       "notifications.utils.push_service.send_expo_push_notification",
                       "bookings.utils.s3_utils.upload_to_s3"):
            p = mock.patch(target)
            p.start()
            self.addCleanup(p.stop)
        guard = mock.patch("requests.sessions.Session.request", side_effect=AssertionError("no HTTP in tests"))
        guard.start()
        self.addCleanup(guard.stop)

    def as_user(self, u):
        self.client.force_authenticate(u)
        return self.client

    def item(self, patient):
        return {"patient": patient.id, "product_type": "lab_test", "product_id": self.test.id,
                "base_price": 400, "offer_price": 300}

    def create(self, user=None, address=None, patients=None, **extra):
        body = {"user": self.cust.id, "address": (address or self.addr).id,
                "scheduled_date": (today_ist() + timedelta(days=2)).isoformat(),
                "items": [self.item(p) for p in (patients or [self.pat])], **extra}
        return self.as_user(user or self.agent).post("/api/bookings/", body, format="json")

    def booking(self):
        b = Booking.objects.create(user=self.cust, address=self.addr, status="open")
        b.assigned_users.add(self.agent)
        BookingItem.objects.create(booking=b, patient=self.pat, lab_test=self.test,
                                   base_price=Decimal("400"), offer_price=Decimal("300"))
        return b

    # create -------------------------------------------------------------
    def test_staff_create_with_own_address_and_family_patients(self):
        r = self.create(patients=[self.pat, self.family])
        self.assertEqual(r.status_code, 201, r.content)

    def test_staff_create_with_another_customers_patient(self):
        for u in (self.agent, self.admin):
            r = self.create(u, patients=[self.pat, self.other_pat])
            self.assertEqual((r.status_code, r.json()), (400, PATIENT_MSG), u.first_name)
        self.assertFalse(Booking.objects.exists())

    def test_staff_create_with_another_customers_address(self):
        r = self.create(address=self.other_addr)
        self.assertEqual((r.status_code, r.json()), (400, ADDRESS_MSG))

    def test_unknown_patient(self):
        body_pat = Patient(id=987654)
        r = self.create(patients=[body_pat])
        self.assertEqual((r.status_code, r.json()), (400, {"patient": ["Unknown patient."]}))

    def test_customer_checkout_keeps_its_own_messages(self):
        r = self.as_user(self.cust).post("/api/bookings/", {
            "user": self.cust.id, "scheduled_date": None, "items": [self.item(self.other_pat)]}, format="json")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json(), {"items": "Unknown patient."})

    # updates -------------------------------------------------------------
    def test_update_items_paths(self):
        b = self.booking()
        r = self.as_user(self.agent).patch(f"/api/bookings/{b.id}/", {
            "action_type": "update_items", "remarks": "x", "items": [self.item(self.other_pat)]}, format="json")
        self.assertEqual((r.status_code, r.json()), (400, PATIENT_MSG))
        r = self.as_user(self.agent).patch(f"/api/bookings-bulk-update/{b.id}/", {
            "actions": ["update_items"], "remarks": "x", "items": [self.item(self.other_pat)]}, format="json")
        self.assertEqual((r.status_code, r.json()), (400, PATIENT_MSG))
        self.assertEqual(list(b.items.values_list("patient_id", flat=True)), [self.pat.id])
        r = self.as_user(self.agent).patch(f"/api/bookings-bulk-update/{b.id}/", {
            "actions": ["update_items"], "remarks": "x", "items": [self.item(self.family)]}, format="json")
        self.assertEqual(r.status_code, 200, r.content)

    def test_booking_items_endpoint(self):
        b = self.booking()
        r = self.as_user(self.agent).post("/api/booking-items/", {
            "booking": str(b.id), "patient": self.other_pat.id, "lab_test": self.test.id,
            "base_price": "400", "offer_price": "300"}, format="json")
        self.assertEqual((r.status_code, r.json()), (400, PATIENT_MSG))
        item = b.items.get()
        r = self.as_user(self.agent).patch(f"/api/booking-items/{item.id}/", {"patient": self.other_pat.id,
                                                                            "lab_test": self.test.id},
                                           format="json")
        self.assertEqual((r.status_code, r.json()), (400, PATIENT_MSG))
        r = self.as_user(self.agent).patch(f"/api/booking-items/{item.id}/", {"patient": self.family.id,
                                                                            "lab_test": self.test.id},
                                           format="json")
        self.assertEqual(r.status_code, 200, r.content)

    def test_generic_update_cannot_mix_customers(self):
        b = self.booking()
        # Switching the customer leaves the old address / patients behind.
        r = self.as_user(self.admin).patch(f"/api/bookings/{b.id}/", {"remarks": "x", "user": self.other.id},
                                           format="json")
        self.assertEqual((r.status_code, r.json()), (400, ADDRESS_MSG))
        r = self.as_user(self.admin).patch(f"/api/bookings/{b.id}/", {
            "remarks": "x", "address": self.other_addr.id}, format="json")
        self.assertEqual((r.status_code, r.json()), (400, ADDRESS_MSG))
        Booking.objects.filter(pk=b.pk).update(address=None)
        r = self.as_user(self.admin).patch(f"/api/bookings/{b.id}/", {"remarks": "x", "user": self.other.id},
                                           format="json")
        self.assertEqual((r.status_code, r.json()), (400, PATIENT_MSG))
        b.refresh_from_db()
        self.assertEqual(b.user_id, self.cust.id)
        # A same-customer generic update still works.
        r = self.as_user(self.admin).patch(f"/api/bookings/{b.id}/", {"remarks": "x", "address": self.addr.id},
                                           format="json")
        self.assertEqual(r.status_code, 200, r.content)
