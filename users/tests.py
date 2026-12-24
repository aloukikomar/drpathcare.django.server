"""
Security hotfix BE-0 (PLAN_admin_soft_delete.md S1/S2): a website customer's
JWT (OTP login, no role) must not reach staff APIs; UserSerializer hides the
MPIN and keeps role / parent / is_staff / is_active Admin-only.
"""
import itertools
from decimal import Decimal
from unittest import mock

from django.test import override_settings
from rest_framework.test import APITestCase

from bookings.models import Booking, BookingDocument
from lab.models import LabTest
from notifications.models import Enquiry
from payments.models import BookingPayment
from users.models import Address, Location, Patient, Role, User

_mobiles = itertools.count(1)


def next_mobile():
    return f"96{next(_mobiles):08d}"


LOCMEM = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "be0-tests"}}


@override_settings(CACHES=LOCMEM)
class SecurityTestBase(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.r_admin = Role.objects.create(name="Admin", view_all=True)
        cls.r_tl = Role.objects.create(name="Team Lead")
        cls.r_agent = Role.objects.create(name="Agent")
        cls.r_phlebo = Role.objects.create(name="Phlebo")
        # id 40 = the "system" staff user (default enquiry agent, website bookings)
        cls.system = User.objects.create(id=40, mobile=next_mobile(), first_name="System", role=cls.r_agent)
        cls.admin = User.objects.create(mobile=next_mobile(), first_name="Ad", role=cls.r_admin, mpin=111111)
        cls.tl = User.objects.create(mobile=next_mobile(), first_name="Tl", role=cls.r_tl, mpin=222222)
        cls.agent = User.objects.create(
            mobile=next_mobile(), first_name="Ag", role=cls.r_agent, parent=cls.tl, mpin=333333
        )
        cls.phlebo = User.objects.create(mobile=next_mobile(), first_name="Ph", role=cls.r_phlebo, mpin=444444)
        cls.customer = User.objects.create(mobile=next_mobile(), first_name="Cu")
        cls.other_customer = User.objects.create(mobile=next_mobile(), first_name="Oc")

    def setUp(self):
        for target in (
            "notifications.signals.send_expo_push_notification",
            "bookings.utils.s3_utils.presigned_url",
        ):
            p = mock.patch(target, return_value="https://signed.example/x")
            p.start()
            self.addCleanup(p.stop)
        self.booking = Booking.objects.create(user=self.customer, final_amount=Decimal("500"))
        self.booking.assigned_users.add(self.agent)
        self.other_booking = Booking.objects.create(user=self.other_customer, final_amount=Decimal("700"))
        self.doc = BookingDocument.objects.create(
            booking=self.booking, name="Report", file_url="https://bucket.example/r.pdf", doc_type="lab_report"
        )

    def as_user(self, user):
        self.client.force_authenticate(user)
        return self.client


# --------------------------------------------------------------------------
# 1. Customer token -> 403 on every staff endpoint family
# --------------------------------------------------------------------------
class CustomerBlockedTests(SecurityTestBase):
    def staff_endpoints(self):
        b = self.booking.id
        return [
            ("get", "/api/crm/users/", None),
            ("get", f"/api/crm/users/{self.admin.id}/", None),
            ("patch", f"/api/crm/users/{self.customer.id}/", {"role": self.r_admin.id}),
            ("post", "/api/crm/users/", {"mobile": next_mobile(), "first_name": "X"}),
            ("delete", f"/api/crm/users/{self.agent.id}/", None),
            ("get", "/api/crm/roles/", None),
            ("get", "/api/crm/patients/", None),
            ("get", "/api/crm/addresses/", None),
            ("get", "/api/crm/location/", None),
            ("post", "/api/client/location/", {"pincode": "110001", "city": "X", "state": "Y"}),
            ("get", "/api/crm/old-data/", None),
            ("get", "/api/booking-documents/", None),
            ("get", f"/api/booking-documents/?booking={b}", None),
            ("delete", f"/api/booking-documents/{self.doc.id}/", None),
            ("get", "/api/booking-items/", None),
            ("get", "/api/bookings-list/", None),
            ("get", "/api/bookings-list/date-counts/", None),
            ("get", "/api/bookings-list/export/", None),
            ("get", "/api/booking-actions/", None),
            ("patch", f"/api/bookings/{b}/", {"action_type": "add_remark", "remarks": "x"}),
            ("patch", f"/api/bookings/{b}/", {"action_type": "update_payment", "payment_method": "cash", "remarks": "x"}),
            ("delete", f"/api/bookings/{b}/", None),
            ("post", "/api/bookings/bulk-action/", {"booking_ids": [str(b)], "action": "add_remark"}),
            ("patch", f"/api/bookings-bulk-update/{b}/", {"actions": ["update_items"], "remarks": "x"}),
            ("get", "/api/crm/dashboard/", None),
            ("get", "/api/crm/dashboard/charts/", None),
            ("get", "/api/crm/dashboard/staff-options/", None),
            ("post", "/api/calls/connect/", {"call_type": "customer", "user_id": self.admin.id}),
            ("get", "/api/coupons/", None),
            ("post", "/api/coupons/", {"code": "FREE", "discount_type": "percent", "discount_value": "100"}),
            ("post", "/api/payments/", {"booking": str(b), "amount": "500.00", "method": "cash", "status": "success"}),
            ("post", f"/api/payments/booking/{b}/refresh-latest/", None),
            ("get", "/api/crm/incentives/", None),
            ("post", "/api/crm/incentives/", {"booking": str(b), "agent": self.customer.id, "amount": "10"}),
            ("get", "/api/crm/notifications/", None),
            ("get", "/api/crm/enquiries/", None),
            ("get", "/api/crm/content/", None),
            ("get", "/api/crm/lab-tests/", None),
            ("post", "/api/crm/lab-tests/", {"name": "Hack", "price": "1"}),
            ("get", "/api/crm/lab-category/", None),
            ("get", "/api/crm/lab-profiles/", None),
            ("get", "/api/crm/lab-packages/", None),
            ("post", "/api/crm/lab-tests-bulk/", None),
            ("get", "/api/leads/", None),
        ]

    def test_customer_gets_403_everywhere(self):
        c = self.as_user(self.customer)
        for method, url, body in self.staff_endpoints():
            with self.subTest(method=method, url=url):
                r = getattr(c, method)(url, body, format="json") if body is not None else getattr(c, method)(url)
                self.assertEqual(r.status_code, 403, f"{method.upper()} {url} -> {r.status_code} {r.content[:200]}")

    def test_customer_cannot_make_self_admin(self):
        self.as_user(self.customer).patch(f"/api/crm/users/{self.customer.id}/", {"role": self.r_admin.id}, format="json")
        self.customer.refresh_from_db()
        self.assertIsNone(self.customer.role_id)

    def test_customer_cannot_delete_document(self):
        self.as_user(self.customer).delete(f"/api/booking-documents/{self.doc.id}/")
        self.assertTrue(BookingDocument.objects.filter(id=self.doc.id).exists())

    def test_inactive_staff_blocked(self):
        u = User.objects.create(mobile=next_mobile(), first_name="Gone", role=self.r_agent, is_active=False)
        self.assertEqual(self.as_user(u).get("/api/crm/users/").status_code, 403)


# --------------------------------------------------------------------------
# 2. Staff keep working
# --------------------------------------------------------------------------
class StaffAllowedTests(SecurityTestBase):
    GETS = [
        "/api/crm/users/",
        "/api/crm/users/?staff=true",
        "/api/crm/roles/",
        "/api/crm/patients/",
        "/api/crm/addresses/",
        "/api/crm/location/",
        "/api/client/location/",
        "/api/crm/old-data/",
        "/api/booking-items/",
        "/api/bookings/",
        "/api/bookings-list/",
        "/api/bookings-list/date-counts/",
        "/api/booking-actions/",
        "/api/crm/dashboard/",
        "/api/crm/dashboard/staff-options/",
        "/api/coupons/",
        "/api/payments/",
        "/api/crm/incentives/",
        "/api/crm/notifications/",
        "/api/crm/enquiries/",
        "/api/crm/content/",
        "/api/crm/lab-tests/",
        "/api/crm/lab-category/",
        "/api/crm/lab-profiles/",
        "/api/crm/lab-packages/",
    ]

    def test_staff_get_200(self):
        for user in (self.agent, self.tl, self.phlebo, self.admin):
            c = self.as_user(user)
            for url in self.GETS + [f"/api/booking-documents/?booking={self.booking.id}", "/api/booking-documents/"]:
                with self.subTest(user=user.first_name, url=url):
                    r = c.get(url)
                    self.assertEqual(r.status_code, 200, f"{user.first_name} GET {url} -> {r.status_code}")

    def test_staff_booking_patch_and_bulk_still_work(self):
        r = self.as_user(self.agent).patch(
            f"/api/bookings/{self.booking.id}/", {"action_type": "add_remark", "remarks": "called"}, format="json"
        )
        self.assertEqual(r.status_code, 200, r.content)
        r = self.as_user(self.agent).post(
            "/api/bookings/bulk-action/options/", {"booking_ids": [str(self.booking.id)]}, format="json"
        )
        self.assertEqual(r.status_code, 200, r.content)

    def test_document_delete_admin_only(self):
        r = self.as_user(self.tl).delete(f"/api/booking-documents/{self.doc.id}/")
        self.assertEqual(r.status_code, 403)
        self.assertTrue(BookingDocument.objects.filter(id=self.doc.id).exists())
        r = self.as_user(self.admin).delete(f"/api/booking-documents/{self.doc.id}/")
        self.assertEqual(r.status_code, 204)
        # BE-5: Admin DELETE is a soft delete; the row stays.
        self.assertFalse(BookingDocument.objects.get(id=self.doc.id).is_active)

    def test_booking_delete_admin_only(self):
        self.assertEqual(self.as_user(self.tl).delete(f"/api/bookings/{self.other_booking.id}/").status_code, 403)
        self.assertTrue(Booking.objects.filter(id=self.other_booking.id).exists())

    def test_roles_write_admin_only(self):
        self.assertEqual(self.as_user(self.tl).post("/api/crm/roles/", {"name": "X"}, format="json").status_code, 403)
        self.assertEqual(
            self.as_user(self.tl).patch(f"/api/crm/roles/{self.r_tl.id}/", {"view_all": True}, format="json").status_code,
            403,
        )
        self.assertEqual(self.as_user(self.admin).post("/api/crm/roles/", {"name": "X"}, format="json").status_code, 201)

    def test_coupon_write_admin_only(self):
        body = {"code": "NEW10", "discount_type": "percent", "discount_value": "10"}
        self.assertEqual(self.as_user(self.agent).post("/api/coupons/", body, format="json").status_code, 403)


# --------------------------------------------------------------------------
# 3. UserSerializer: MPIN visibility and Admin-only fields
# --------------------------------------------------------------------------
class UserFieldRulesTests(SecurityTestBase):
    def url(self, u):
        return f"/api/crm/users/{u.id}/"

    def test_mpin_visible_to_self(self):
        r = self.as_user(self.agent).get(self.url(self.agent))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["mpin"], 333333)

    def test_mpin_hidden_from_other_staff(self):
        r = self.as_user(self.agent).get(self.url(self.tl))
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("mpin", r.data)
        rows = self.as_user(self.tl).get("/api/crm/users/?page_size=100").data["results"]
        self.assertTrue(rows)
        for row in rows:
            if row["id"] != self.tl.id:
                self.assertNotIn("mpin", row)

    def test_mpin_visible_to_admin(self):
        r = self.as_user(self.admin).get(self.url(self.tl))
        self.assertEqual(r.data["mpin"], 222222)

    def test_non_admin_cannot_escalate(self):
        c = self.as_user(self.agent)
        for body in (
            {"role": self.r_admin.id},
            {"is_active": False},
            {"is_staff": True},
            {"parent": self.admin.id},
            {"parent": None},
        ):
            with self.subTest(body=body):
                r = c.patch(self.url(self.agent), body, format="json")
                self.assertEqual(r.status_code, 403, r.content)
        self.agent.refresh_from_db()
        self.assertEqual(self.agent.role_id, self.r_agent.id)
        self.assertTrue(self.agent.is_active)
        self.assertFalse(self.agent.is_staff)
        self.assertEqual(self.agent.parent_id, self.tl.id)

    def test_whole_object_patch_with_unchanged_values_works(self):
        # CRM Settings: a manager GETs their own record and PATCHes it all back.
        for user in (self.tl, self.agent):
            c = self.as_user(user)
            body = dict(c.get(self.url(user)).data)
            body["first_name"] = "Renamed"
            r = c.patch(self.url(user), body, format="json")
            self.assertEqual(r.status_code, 200, r.content)
            user.refresh_from_db()
            self.assertEqual(user.first_name, "Renamed")

    def test_own_mpin_editable(self):
        # mobile edit-profile PATCH payload
        body = {"first_name": "Ag", "last_name": "", "email": "", "gender": "Male",
                "user_code": "", "age": None, "mpin": 987654}
        r = self.as_user(self.agent).patch(self.url(self.agent), body, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.agent.refresh_from_db()
        self.assertEqual(self.agent.mpin, 987654)

    def test_non_admin_cannot_edit_other_staff(self):
        r = self.as_user(self.agent).patch(self.url(self.tl), {"first_name": "X"}, format="json")
        self.assertEqual(r.status_code, 403)
        r = self.as_user(self.tl).patch(self.url(self.admin), {"mobile": next_mobile()}, format="json")
        self.assertEqual(r.status_code, 403)

    def test_non_admin_edits_customer_but_not_privileged_fields(self):
        c = self.as_user(self.agent)
        r = c.patch(self.url(self.customer), {"first_name": "Cust", "age": 40}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(c.patch(self.url(self.customer), {"role": self.r_agent.id}, format="json").status_code, 403)
        self.assertEqual(c.patch(self.url(self.customer), {"mpin": 123456}, format="json").status_code, 403)
        self.customer.refresh_from_db()
        self.assertIsNone(self.customer.role_id)
        self.assertIsNone(self.customer.mpin)

    def test_non_admin_create_is_always_a_customer(self):
        r = self.as_user(self.tl).post("/api/crm/users/", {
            "mobile": next_mobile(), "first_name": "New", "email": "",
            "role": self.r_admin.id, "is_staff": True, "parent": self.admin.id, "mpin": 123456,
        }, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        u = User.objects.get(id=r.data["id"])
        self.assertIsNone(u.role_id)
        self.assertFalse(u.is_staff)
        self.assertIsNone(u.parent_id)
        self.assertIsNone(u.mpin)

    def test_admin_can_manage_staff(self):
        c = self.as_user(self.admin)
        r = c.post("/api/crm/users/", {"mobile": next_mobile(), "first_name": "Staff", "email": "",
                                       "role": self.r_agent.id, "parent": self.tl.id, "mpin": 555555}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        u = User.objects.get(id=r.data["id"])
        self.assertEqual((u.role_id, u.parent_id, u.mpin), (self.r_agent.id, self.tl.id, 555555))
        r = c.patch(self.url(self.agent), {"role": self.r_tl.id, "parent": None}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.agent.refresh_from_db()
        self.assertEqual(self.agent.role_id, self.r_tl.id)

    def test_deactivate_admin_only(self):
        self.assertEqual(self.as_user(self.tl).delete(self.url(self.customer)).status_code, 403)
        self.customer.refresh_from_db()
        self.assertTrue(self.customer.is_active)
        self.assertEqual(self.as_user(self.admin).delete(self.url(self.customer)).status_code, 204)


# --------------------------------------------------------------------------
# 4. Customer / public endpoints keep working
# --------------------------------------------------------------------------
class CustomerStillWorksTests(SecurityTestBase):
    def test_client_endpoints(self):
        loc = Location.objects.create(pincode="560001", city="Bengaluru", state="KA")
        Patient.objects.create(user=self.customer, first_name="P1", gender="Male")
        Patient.objects.create(user=self.other_customer, first_name="P2", gender="Male")
        Address.objects.create(user=self.customer, line1="Home", location=loc)
        c = self.as_user(self.customer)
        for url in (
            "/api/client/me/", "/api/client/patients/", "/api/client/addresses/", "/api/client/location/",
            "/api/client/bookings/", "/api/client/booking-documents/", "/api/client/payments/", "/api/carts/",
            "/api/payments/", "/api/coupon-redemptions/",
        ):
            with self.subTest(url=url):
                self.assertEqual(c.get(url).status_code, 200, url)
        patients = c.get("/api/client/patients/").data["results"]
        names = {p["first_name"] for p in patients}
        self.assertIn("P1", names)
        self.assertNotIn("P2", names)

    def test_customer_sees_only_own_bookings_and_payments(self):
        BookingPayment.objects.create(booking=self.booking, amount=Decimal("500"), method="cash", status="success")
        BookingPayment.objects.create(booking=self.other_booking, amount=Decimal("700"), method="cash", status="success")
        c = self.as_user(self.customer)
        pays = c.get("/api/payments/").data["results"]
        self.assertEqual({p["booking"] for p in pays}, {self.booking.id})
        bookings = c.get("/api/client/bookings/").data["results"]
        self.assertEqual({b["id"] for b in bookings}, {str(self.booking.id)})
        self.assertEqual(c.get(f"/api/client/bookings/{self.other_booking.id}/").status_code, 404)
        # /api/bookings/ (staff team, action log) is staff-only to read
        self.assertEqual(c.get("/api/bookings/").status_code, 403)
        self.assertEqual(c.get(f"/api/bookings/{self.booking.id}/").status_code, 403)

    def test_customer_checkout_create(self):
        test = LabTest.objects.create(name="CBC", price=Decimal("400"), offer_price=Decimal("300"))
        patient = Patient.objects.create(user=self.customer, first_name="P1", gender="Male")
        r = self.as_user(self.customer).post("/api/bookings/", {
            "user": self.other_customer.id,  # ignored: a customer books for themself
            "admin_discount": "300",         # ignored: no self-granted discount
            "scheduled_date": None,
            "items": [{"patient": patient.id, "product_type": "lab_test", "product_id": test.id,
                       "base_price": 400, "offer_price": 300}],
        }, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        b = Booking.objects.get(id=r.data["id"])
        self.assertEqual(b.user_id, self.customer.id)
        self.assertEqual(b.final_amount, Decimal("300"))
        self.assertEqual(b.admin_discount, Decimal("0"))

    def _checkout(self, **extra):
        test, _ = LabTest.objects.get_or_create(name="CBC2", defaults={"price": Decimal("400"), "offer_price": Decimal("300")})
        patient = extra.pop("patient", None) or Patient.objects.create(user=self.customer, first_name="P1", gender="Male")
        body = {"user": self.customer.id, "scheduled_date": None,
                "items": [{"patient": patient.id, "product_type": "lab_test", "product_id": test.id,
                           "base_price": 400, "offer_price": 300}]}
        body.update(extra)
        return self.as_user(self.customer).post("/api/bookings/", body, format="json")

    def test_checkout_forces_open_unpaid(self):
        r = self._checkout(status="report_uploaded", payment_status="success",
                           customer_status="completed", payment_method="cash")
        self.assertEqual(r.status_code, 201, r.content)
        b = Booking.objects.get(id=r.data["id"])
        self.assertEqual((b.status, b.payment_status, b.payment_method), ("open", "pending", None))

    def test_checkout_rejects_other_customers_address_and_patient(self):
        loc = Location.objects.create(pincode="560002", city="Bengaluru", state="KA")
        other_addr = Address.objects.create(user=self.other_customer, line1="Theirs", location=loc)
        own_addr = Address.objects.create(user=self.customer, line1="Mine", location=loc)
        before = Booking.objects.count()
        self.assertEqual(self._checkout(address=other_addr.id).status_code, 400)
        other_patient = Patient.objects.create(user=self.other_customer, first_name="X", gender="Male")
        self.assertEqual(self._checkout(patient=other_patient).status_code, 400)
        self.assertEqual(Booking.objects.count(), before)
        self.assertEqual(self._checkout(address=own_addr.id).status_code, 201)

    def test_client_address_and_patient_always_own(self):
        loc = Location.objects.create(pincode="560003", city="Bengaluru", state="KA")
        c = self.as_user(self.customer)
        r = c.post("/api/client/addresses/", {"user_id": self.other_customer.id, "location_id": loc.id,
                                              "line1": "Planted"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(Address.objects.get(line1="Planted").user_id, self.customer.id)
        addr = Address.objects.get(line1="Planted")
        r = c.patch(f"/api/client/addresses/{addr.id}/", {"user_id": self.other_customer.id}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        addr.refresh_from_db()
        self.assertEqual(addr.user_id, self.customer.id)
        r = c.post("/api/client/patients/", {"user": self.other_customer.id, "first_name": "Planted",
                                             "gender": "Male"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(Patient.objects.get(first_name="Planted").user_id, self.customer.id)
        # CRM route still lets staff pick the customer
        r = self.as_user(self.tl).post("/api/crm/addresses/", {"user_id": self.other_customer.id,
                                       "location_id": loc.id, "line1": "ByStaff"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(Address.objects.get(line1="ByStaff").user_id, self.other_customer.id)

    def test_customer_cannot_delete_or_put_own_booking(self):
        c = self.as_user(self.customer)
        self.assertEqual(c.delete(f"/api/client/bookings/{self.booking.id}/").status_code, 405)
        self.assertEqual(c.put(f"/api/client/bookings/{self.booking.id}/", {}, format="json").status_code, 405)
        self.assertTrue(Booking.objects.filter(id=self.booking.id).exists())

    def test_customer_payments_hide_staff_profile(self):
        BookingPayment.objects.create(booking=self.booking, user=self.tl, amount=Decimal("1"), method="cash")
        rows = self.as_user(self.customer).get("/api/payments/").data["results"]
        self.assertTrue(rows)
        for row in rows:
            self.assertNotIn("user_detail", row)
        rows = self.as_user(self.tl).get("/api/payments/").data["results"]
        self.assertTrue(any(r.get("user_detail") for r in rows))

    def test_lab_and_content_writes_need_crm_permission(self):
        test = LabTest.objects.create(name="ESR", price=Decimal("100"), offer_price=Decimal("90"))
        self.assertEqual(self.as_user(self.tl).get("/api/crm/lab-tests/").status_code, 200)
        self.assertEqual(self.as_user(self.tl).patch(f"/api/crm/lab-tests/{test.id}/", {"price": "1"},
                                                     format="json").status_code, 403)
        self.assertEqual(self.as_user(self.tl).post("/api/crm/content/", {}, format="multipart").status_code, 403)
        self.assertEqual(self.as_user(self.admin).patch(f"/api/crm/lab-tests/{test.id}/", {"name": "ESR 2"},
                                                        format="json").status_code, 200)
        self.tl.custome_permissions = ["lab_products"]
        self.tl.save(update_fields=["custome_permissions"])
        self.assertEqual(self.as_user(self.tl).patch(f"/api/crm/lab-tests/{test.id}/", {"name": "ESR 3"},
                                                     format="json").status_code, 200)

    def test_coupon_validate_reachable(self):
        r = self.as_user(self.customer).post("/api/coupons/validate/", {"coupon_code": "NOPE"}, format="json")
        self.assertEqual(r.status_code, 400)  # not 403

    def test_public_endpoints_anonymous(self):
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get("/api/time-slots/").status_code, 200)
        self.assertEqual(self.client.get("/api/client/lab-tests/").status_code, 200)
        self.assertEqual(self.client.get("/api/client/content/").status_code, 200)
        self.assertEqual(self.client.get("/api/app/version/").status_code, 200)
        r = self.client.post("/api/crm/enquiries/", {"name": "Web", "mobile": next_mobile(), "enquiry": "call me"},
                             format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertTrue(Enquiry.objects.filter(name="Web").exists())

    def test_mpin_login_still_works_for_staff_only(self):
        self.client.force_authenticate(None)
        r = self.client.post("/api/auth/verify-mpin/", {"mobile": self.tl.mobile, "mpin": "222222"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertIn("access", r.data)
        r = self.client.post("/api/auth/verify-mpin/", {"mobile": self.customer.mobile, "mpin": "123456"}, format="json")
        self.assertEqual(r.status_code, 403)

    def test_nested_user_detail_hides_other_mpin(self):
        # a customer's own payment rows nest UserSerializer; staff MPINs never leak
        BookingPayment.objects.create(booking=self.booking, user=self.admin, amount=Decimal("1"), method="cash")
        rows = self.as_user(self.customer).get("/api/payments/").data["results"]
        for row in rows:
            if row.get("user_detail"):
                self.assertNotIn("mpin", row["user_detail"])
