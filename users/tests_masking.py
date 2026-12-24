"""
Mobile masking (PLAN_mobile_masking.md, BE-1..BE-8): only Admins see full
numbers (plus a caller's own number, a lead's creator for that lead, and
customers on their own data); only Admins change mobiles; a masked or
unchanged echo never overwrites. External calls (push, Exotel, email) are mocked.
"""
import itertools
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from django.test import SimpleTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from bookings.models import Booking
from bookings.models.booking_tracker import BookingActionTracker
from bookings.serializers import _display_name
from bookings.utils.staff_scope import display_name
from leads.models import Lead
from notifications.models import Enquiry, Notification
from payments.models import BookingPayment
from users.models import Address, Location, OldData, Patient, Role, User
from users.utils import is_masked_echo, mask_for, mask_mobile, should_mask_mobile_for

_mobiles = itertools.count(1)


def next_mobile():
    return f"97{next(_mobiles):08d}"


CUST = "8001234271"
CUST_M = "800xxxx271"
ALT = "9123456780"
ALT_M = "912xxxx780"

LOCMEM = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "masking-tests"}}


# --------------------------------------------------------------------------
# Helpers (no DB)
# --------------------------------------------------------------------------
class MaskMobileFormatTests(SimpleTestCase):
    def test_table(self):
        cases = {
            "8001234271": "800xxxx271",
            "+918001234271": "+91800xxxx271",
            "918001234271": "91800xxxx271",
            "+91 8001234271": "+91 800xxxx271",
            "1234567": "12xxx67",
            "12345678": "12xxxx78",
            "123456789": "12xxxxx89",
            "123456": "xxxxxx",
            "12": "xx",
            "": "",
            None: None,
        }
        for raw, masked in cases.items():
            self.assertEqual(mask_mobile(raw), masked, raw)

    def test_masked_never_digits_only(self):
        for raw in ("8001234271", "+918001234271", "1234567", "123"):
            self.assertFalse(mask_mobile(raw).replace("+", "").replace(" ", "").isdigit(), raw)

    def test_is_masked_echo(self):
        self.assertTrue(is_masked_echo("800xxxx271", CUST))
        self.assertTrue(is_masked_echo("800 XXXX 271", CUST))
        self.assertTrue(is_masked_echo(CUST, CUST))
        self.assertTrue(is_masked_echo("+91" + CUST, CUST))
        self.assertTrue(is_masked_echo("800xxxx271", "+91" + CUST))
        self.assertTrue(is_masked_echo(None, None))
        self.assertTrue(is_masked_echo("", None))
        self.assertFalse(is_masked_echo("800xxxx999", CUST))
        self.assertFalse(is_masked_echo("8001234999", CUST))
        self.assertFalse(is_masked_echo("", CUST))
        self.assertFalse(is_masked_echo(CUST, None))

    def test_no_request_masks(self):
        u = SimpleNamespace(pk=1)
        self.assertTrue(should_mask_mobile_for(None, u))
        self.assertEqual(mask_for(None, CUST), CUST_M)

    def test_name_fallbacks_masked(self):
        u = User(id=5, mobile=CUST, first_name="", last_name="", email=None)
        self.assertEqual(display_name(u), CUST_M)
        self.assertEqual(_display_name(u), CUST_M)


# --------------------------------------------------------------------------
# API fixtures
# --------------------------------------------------------------------------
@override_settings(CACHES=LOCMEM, LEADS_ALLOWED_USER_IDS=[])
class MaskingBase(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.r_admin = Role.objects.create(name="Admin", view_all=True)
        cls.r_verifier = Role.objects.create(name="Verifier", view_all=True)
        cls.r_tl = Role.objects.create(name="Team Lead")
        cls.r_agent = Role.objects.create(name="Agent")
        cls.r_phlebo = Role.objects.create(name="Phlebo")
        cls.system = User.objects.create(id=40, mobile=next_mobile(), first_name="System", role=cls.r_agent)
        cls.admin = User.objects.create(mobile=next_mobile(), first_name="Ad", role=cls.r_admin)
        cls.verifier = User.objects.create(mobile=next_mobile(), first_name="Ve", role=cls.r_verifier)
        cls.tl = User.objects.create(mobile=next_mobile(), first_name="Tl", role=cls.r_tl)
        cls.agent = User.objects.create(mobile=next_mobile(), first_name="Ag", role=cls.r_agent, parent=cls.tl)
        cls.phlebo = User.objects.create(mobile=next_mobile(), first_name="Ph", role=cls.r_phlebo)
        cls.customer = User.objects.create(mobile=CUST, first_name="Cu")
        cls.non_admins = (cls.verifier, cls.tl, cls.agent, cls.phlebo)
        cls.loc = Location.objects.create(pincode="226001", city="Lucknow", state="UP")

    def setUp(self):
        for target in (
            "notifications.signals.send_expo_push_notification",
            "bookings.utils.s3_utils.presigned_url",
        ):
            p = mock.patch(target, return_value="https://signed.example/x")
            p.start()
            self.addCleanup(p.stop)
        self.booking = Booking.objects.create(user=self.customer, final_amount=Decimal("500"))
        self.booking.assigned_users.add(self.agent, self.phlebo)
        BookingActionTracker.objects.create(booking=self.booking, user=self.customer, action="created")
        self.patient = Patient.objects.create(user=self.customer, first_name="P1", gender="Male", alt_mobile=ALT)
        self.address = Address.objects.create(user=self.customer, line1="Home", location=self.loc)

    def as_user(self, user):
        self.client.force_authenticate(user)
        return self.client

    def get(self, user, url, params=None):
        r = self.as_user(user).get(url, params or {})
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()

    def expect(self, user, full, masked):
        return full if user == self.admin else masked


# --------------------------------------------------------------------------
# Reads, per role
# --------------------------------------------------------------------------
class ReadMaskingTests(MaskingBase):
    def test_users_list_and_search(self):
        for u in (self.admin,) + self.non_admins:
            rows = self.get(u, "/api/crm/users/", {"search": CUST})["results"]
            self.assertEqual([r["id"] for r in rows], [self.customer.id])
            self.assertEqual(rows[0]["mobile"], self.expect(u, CUST, CUST_M), u.first_name)

    def test_own_profile_full_other_staff_masked(self):
        for u in self.non_admins:
            self.assertEqual(self.get(u, f"/api/crm/users/{u.id}/")["mobile"], u.mobile)
            other = self.get(u, f"/api/crm/users/{self.admin.id}/")["mobile"]
            self.assertEqual(other, mask_mobile(self.admin.mobile))
        self.assertEqual(self.get(self.admin, f"/api/crm/users/{self.tl.id}/")["mobile"], self.tl.mobile)

    def test_bookings_list_user_str_and_team(self):
        for u in (self.admin, self.verifier, self.tl, self.agent, self.phlebo):
            rows = self.get(u, "/api/bookings-list/")["results"]
            row = next(r for r in rows if r["id"] == str(self.booking.id))
            exp = self.expect(u, CUST, CUST_M)
            self.assertIn(f"({exp})", row["user_str"], u.first_name)
            for p in row["team"]:
                staff = User.objects.get(id=p["id"])
                want = staff.mobile if u in (self.admin, staff) else mask_mobile(staff.mobile)
                self.assertEqual(p["mobile"], want)

    def test_booking_detail_and_history(self):
        for u in (self.admin,) + self.non_admins:
            exp = self.expect(u, CUST, CUST_M)
            d = self.get(u, f"/api/bookings/{self.booking.id}/")
            self.assertEqual(d["user_detail"]["mobile"], exp)
            rows = self.get(u, "/api/booking-actions/", {"booking": self.booking.id})["results"]
            self.assertTrue(rows)
            self.assertIn(f"({exp})", rows[0]["user_str"])

    def test_addresses_and_patients(self):
        for u in (self.admin,) + self.non_admins:
            a = self.get(u, f"/api/crm/addresses/{self.address.id}/")
            self.assertEqual(a["user_mobile"], self.expect(u, CUST, CUST_M))
            self.assertEqual(a["user"]["mobile"], self.expect(u, CUST, CUST_M))
            p = self.get(u, f"/api/crm/patients/{self.patient.id}/")
            self.assertEqual(p["alt_mobile"], self.expect(u, ALT, ALT_M))
            self.assertEqual(p["user_mobile"], self.expect(u, CUST, CUST_M))

    def test_enquiries(self):
        enq = Enquiry.objects.create(name="E", mobile=CUST, enquiry="x", agent=self.agent)
        self.assertEqual(self.get(self.admin, f"/api/crm/enquiries/{enq.id}/")["mobile"], CUST)
        self.assertEqual(self.get(self.agent, f"/api/crm/enquiries/{enq.id}/")["mobile"], CUST_M)

    def test_old_data(self):
        od = OldData.objects.create(mobile=CUST, data={"name": "Old", "mob no": CUST, "whatsapp no": ALT,
                                                       "alt mob no": "9000011111"})
        d = self.get(self.admin, f"/api/crm/old-data/{od.id}/")
        self.assertEqual((d["mobile"], d["data"]["mob no"], d["data"]["whatsapp no"]), (CUST, CUST, ALT))
        for u in self.non_admins:
            d = self.get(u, f"/api/crm/old-data/{od.id}/")
            self.assertEqual(d["mobile"], CUST_M)
            self.assertEqual(d["data"]["mob no"], CUST_M)
            self.assertEqual(d["data"]["whatsapp no"], ALT_M)
            self.assertEqual(d["data"]["alt mob no"], "900xxxx111")
            self.assertEqual(d["data"]["name"], "Old")
        od.refresh_from_db()
        self.assertEqual(od.data["mob no"], CUST)

    def test_notifications(self):
        n = Notification.objects.create(recipient=self.customer, notification_type="sms", message="hi")
        self.assertEqual(self.get(self.admin, f"/api/crm/notifications/{n.id}/")["recipient_mobile"], CUST)
        self.assertEqual(self.get(self.tl, f"/api/crm/notifications/{n.id}/")["recipient_mobile"], CUST_M)

    def test_payments_user_detail(self):
        pay = BookingPayment.objects.create(booking=self.booking, user=self.customer, amount=Decimal("500"),
                                            method="cash", status="success")
        self.assertEqual(self.get(self.admin, f"/api/payments/{pay.id}/")["user_detail"]["mobile"], CUST)
        self.assertEqual(self.get(self.verifier, f"/api/payments/{pay.id}/")["user_detail"]["mobile"], CUST_M)

    def test_customer_client_routes_unchanged(self):
        me = self.get(self.customer, "/api/client/me/")
        self.assertEqual(me["user"]["mobile"], CUST)
        rows = self.get(self.customer, "/api/client/patients/")["results"]
        row = next(r for r in rows if r["id"] == self.patient.id)
        self.assertEqual(row["alt_mobile"], ALT)
        self.assertEqual(row["user_mobile"], CUST)
        rows = self.get(self.customer, "/api/client/addresses/")["results"]
        self.assertEqual(rows[0]["user_mobile"], CUST)
        rows = self.get(self.customer, "/api/client/bookings/")["results"]
        self.assertEqual(rows[0]["user_detail"]["mobile"], CUST)


# --------------------------------------------------------------------------
# Edit rule
# --------------------------------------------------------------------------
class EditRuleTests(MaskingBase):
    def url(self, u):
        return f"/api/crm/users/{u.id}/"

    def test_non_admin_change_403_and_echo_dropped(self):
        new = next_mobile()
        for u in self.non_admins:
            c = self.as_user(u)
            r = c.patch(self.url(self.customer), {"mobile": new}, format="json")
            self.assertEqual(r.status_code, 403, u.first_name)
            self.assertEqual(r.json(), {"mobile": ["Only an Admin can change a mobile number."]})
            for echo in (CUST_M, CUST):
                r = c.patch(self.url(self.customer), {"mobile": echo, "first_name": "Cu"}, format="json")
                self.assertEqual(r.status_code, 200, r.content)
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.mobile, CUST)

    def test_own_mobile_change_403_for_non_admin(self):
        for u in self.non_admins:
            r = self.as_user(u).patch(self.url(u), {"mobile": next_mobile()}, format="json")
            self.assertEqual(r.status_code, 403)

    def test_whole_object_echo_from_customer_form(self):
        c = self.as_user(self.agent)
        body = dict(c.get(self.url(self.customer)).json())
        self.assertEqual(body["mobile"], CUST_M)
        body["first_name"] = "Renamed"
        r = c.patch(self.url(self.customer), body, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.customer.refresh_from_db()
        self.assertEqual((self.customer.mobile, self.customer.first_name), (CUST, "Renamed"))

    def test_put_with_masked_echo(self):
        # full PUT (mobile required): the echo is kept as the stored number
        r = self.as_user(self.agent).put(self.url(self.customer), {"mobile": CUST_M, "first_name": "Put",
                                                                   "email": ""}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.customer.refresh_from_db()
        self.assertEqual((self.customer.mobile, self.customer.first_name), (CUST, "Put"))

    def test_admin_change_works_masked_echo_dropped(self):
        c = self.as_user(self.admin)
        r = c.patch(self.url(self.customer), {"mobile": CUST_M}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.mobile, CUST)
        r = c.patch(self.url(self.customer), {"mobile": "800xxxx999"}, format="json")
        self.assertEqual(r.status_code, 400)
        new = next_mobile()
        r = c.patch(self.url(self.customer), {"mobile": new}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.mobile, new)
        r = c.patch(self.url(self.admin), {"mobile": next_mobile()}, format="json")
        self.assertEqual(r.status_code, 200)

    def test_non_admin_create_works(self):
        for u in self.non_admins:
            r = self.as_user(u).post("/api/crm/users/", {"mobile": next_mobile(), "first_name": "New",
                                                          "email": ""}, format="json")
            self.assertEqual(r.status_code, 201, r.content)

    def test_patient_alt_mobile(self):
        url = f"/api/crm/patients/{self.patient.id}/"
        c = self.as_user(self.tl)
        self.assertEqual(c.patch(url, {"alt_mobile": "9999988888"}, format="json").status_code, 403)
        r = c.patch(url, {"alt_mobile": ALT_M, "first_name": "Px"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.patient.refresh_from_db()
        self.assertEqual((self.patient.alt_mobile, self.patient.first_name), (ALT, "Px"))
        r = self.as_user(self.admin).patch(url, {"alt_mobile": "9999988888"}, format="json")
        self.assertEqual(r.status_code, 200)
        # the customer keeps editing their own on /client/patients/
        r = self.as_user(self.customer).patch(f"/api/client/patients/{self.patient.id}/",
                                              {"alt_mobile": "9999977777"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.patient.refresh_from_db()
        self.assertEqual(self.patient.alt_mobile, "9999977777")

    def test_enquiry_update(self):
        enq = Enquiry.objects.create(name="E", mobile=CUST, enquiry="x", agent=self.agent)
        url = f"/api/crm/enquiries/{enq.id}/"
        c = self.as_user(self.agent)
        self.assertEqual(c.patch(url, {"mobile": "9999988888"}, format="json").status_code, 403)
        r = c.patch(url, {"mobile": CUST_M, "name": "E2"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        enq.refresh_from_db()
        self.assertEqual((enq.mobile, enq.name), (CUST, "E2"))
        self.assertEqual(self.as_user(self.admin).patch(url, {"mobile": "9999988888"},
                                                        format="json").status_code, 200)

    def test_public_enquiry_create(self):
        self.client.force_authenticate(None)
        r = self.client.post("/api/crm/enquiries/", {"name": "Web", "mobile": "9555512345", "enquiry": "x"},
                             format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(Enquiry.objects.get(id=r.json()["id"]).mobile, "9555512345")

    def test_old_data_update(self):
        od = OldData.objects.create(mobile=CUST, data={"name": "Old", "mob no": CUST})
        url = f"/api/crm/old-data/{od.id}/"
        c = self.as_user(self.tl)
        body = c.get(url).json()
        body["data"]["name"] = "Renamed"
        r = c.patch(url, {"mobile": body["mobile"], "data": body["data"]}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        od.refresh_from_db()
        self.assertEqual((od.mobile, od.data["mob no"], od.data["name"]), (CUST, CUST, "Renamed"))
        self.assertEqual(c.patch(url, {"mobile": "9999988888"}, format="json").status_code, 403)
        r = c.patch(url, {"data": {"name": "Old", "mob no": "9999988888"}}, format="json")
        self.assertEqual(r.status_code, 403)


# --------------------------------------------------------------------------
# Export, call-connect
# --------------------------------------------------------------------------
class ExportAndCallTests(MaskingBase):
    def test_export_admin_only(self):
        with mock.patch("bookings.apis.fast_booking.generate_booking_excel_and_email") as gen:
            for u in self.non_admins:
                self.assertEqual(self.as_user(u).get("/api/bookings-list/export/").status_code, 403)
            gen.assert_not_called()
            self.assertEqual(self.as_user(self.admin).get("/api/bookings-list/export/").status_code, 200)
            self.assertEqual(gen.call_count, 1)
            self.assertEqual(gen.call_args.kwargs["context"]["request"].user, self.admin)

    def call(self, user, body, status_code=200, text="ok"):
        with mock.patch("bookings.apis.call_connect.requests.post") as post:
            post.return_value = SimpleNamespace(status_code=status_code, text=text)
            r = self.as_user(user).post("/api/calls/connect/", body, format="json")
        return r, post

    def test_call_response_to_masked(self):
        body = {"call_type": "booking", "booking_id": str(self.booking.id)}
        r, post = self.call(self.agent, body)
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["to"], CUST_M)
        self.assertEqual(post.call_args.kwargs["data"]["To"], CUST)
        r, _ = self.call(self.admin, body)
        self.assertEqual(r.json()["to"], CUST)

    def test_exotel_response_admin_only(self):
        body = {"call_type": "booking", "booking_id": str(self.booking.id)}
        r, _ = self.call(self.agent, body, status_code=500, text=f"bad {CUST}")
        self.assertEqual(r.status_code, 400)
        self.assertNotIn("exotel_response", r.json())
        r, _ = self.call(self.admin, body, status_code=500, text="bad")
        self.assertEqual(r.json()["exotel_response"], "bad")

    def test_old_data_call(self):
        od = OldData.objects.create(mobile=CUST, data={"name": "Old"})
        r, post = self.call(self.tl, {"call_type": "old_data", "old_data_id": od.id})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(post.call_args.kwargs["data"]["To"], CUST)
        self.assertEqual(r.json()["to"], CUST_M)
        r, post = self.call(self.tl, {"call_type": "old_data", "old_data_id": 999999})
        self.assertEqual(r.status_code, 400)
        post.assert_not_called()


# --------------------------------------------------------------------------
# Leads
# --------------------------------------------------------------------------
class LeadMaskingTests(MaskingBase):
    def setUp(self):
        super().setUp()
        # Created by the Team Lead, assigned to their Agent: both can see it.
        self.lead = Lead.objects.create(
            name="Lead", mobile=CUST, alt_mobile=ALT, assigned_to=self.agent,
            assigned_at=timezone.now(), created_by=self.tl, customer=self.customer,
        )
        self.url = f"/api/leads/{self.lead.id}/"

    def test_view(self):
        for u, full in ((self.admin, True), (self.tl, True), (self.agent, False)):
            d = self.get(u, self.url)
            self.assertEqual(d["mobile"], CUST if full else CUST_M, u.first_name)
            self.assertEqual(d["alt_mobile"], ALT if full else ALT_M)
            self.assertEqual(d["customer"]["mobile"], CUST if full else CUST_M)
            self.assertEqual(d["permissions"]["can_view_mobile"], full)
            self.assertEqual(d["permissions"]["can_edit_mobile"], full)
            row = next(r for r in self.get(u, "/api/leads/", {"view": "all"})["results"] if r["id"] == self.lead.id)
            self.assertEqual(row["mobile"], CUST if full else CUST_M)
            self.assertEqual(row["permissions"], {"can_view_mobile": full})

    def test_edit(self):
        r = self.as_user(self.agent).patch(self.url, {"mobile": "9876500000"}, format="json")
        self.assertEqual(r.status_code, 403)
        self.assertEqual(r.json(), {"mobile": ["Only an Admin or the lead's creator can change this number."]})
        self.assertEqual(self.as_user(self.agent).patch(self.url, {"alt_mobile": "9876500000"},
                                                        format="json").status_code, 403)
        for u in (self.agent, self.tl, self.admin):
            r = self.as_user(u).patch(self.url, {"mobile": CUST_M, "alt_mobile": ALT_M, "name": "Lead"},
                                      format="json")
            self.assertEqual(r.status_code, 200, r.content)
        self.lead.refresh_from_db()
        self.assertEqual((self.lead.mobile, self.lead.alt_mobile), (CUST, ALT))
        r = self.as_user(self.tl).patch(self.url, {"mobile": "9876500000"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        r = self.as_user(self.admin).patch(self.url, {"alt_mobile": "9876500001"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.lead.refresh_from_db()
        self.assertEqual((self.lead.mobile, self.lead.alt_mobile), ("9876500000", "9876500001"))

    def test_assignable_staff_masked(self):
        rows = self.get(self.tl, "/api/leads/assignable-staff/")["results"]
        by_id = {r["id"]: r["mobile"] for r in rows}
        self.assertEqual(by_id[self.tl.id], self.tl.mobile)
        self.assertEqual(by_id[self.agent.id], mask_mobile(self.agent.mobile))
        rows = self.get(self.admin, "/api/leads/assignable-staff/")["results"]
        self.assertIn(self.agent.mobile, {r["mobile"] for r in rows})

    def test_lead_call_to(self):
        with mock.patch("bookings.apis.call_connect.requests.post") as post:
            post.return_value = SimpleNamespace(status_code=200, text="ok")
            r = self.as_user(self.agent).post("/api/calls/connect/", {"call_type": "lead", "lead_id": self.lead.id},
                                              format="json")
            self.assertEqual(r.json()["to"], CUST_M)
            r = self.as_user(self.tl).post("/api/calls/connect/", {"call_type": "lead", "lead_id": self.lead.id},
                                           format="json")
            self.assertEqual(r.json()["to"], CUST)
            self.assertEqual(post.call_count, 2)
