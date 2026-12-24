"""
Admin soft delete (PLAN_admin_soft_delete.md BE-1..BE-7): booking deactivate /
restore, user activate / deactivate guards, document soft delete / restore,
the user_type filter, and every place an inactive booking must disappear.
"""
import itertools
import json
from decimal import Decimal
from unittest import mock

from django.test import override_settings
from rest_framework.test import APITestCase

from bookings.models import Booking, BookingActionTracker, BookingDocument
from payments.models import AgentIncentive, BookingPayment
from users.models import OTP, Role, User

_mobiles = itertools.count(1)


def next_mobile():
    return f"95{next(_mobiles):08d}"


LOCMEM = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "soft-delete-tests"}}


@override_settings(CACHES=LOCMEM)
class SoftDeleteBase(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.r_admin = Role.objects.create(name="Admin", view_all=True)
        cls.r_agent = Role.objects.create(name="Agent")
        cls.r_tl = Role.objects.create(name="Team Lead")
        cls.admin = User.objects.create(mobile=next_mobile(), first_name="Ad", last_name="Min", role=cls.r_admin)
        cls.admin2 = User.objects.create(mobile=next_mobile(), first_name="Ad2", role=cls.r_admin)
        cls.tl = User.objects.create(mobile=next_mobile(), first_name="Tl", role=cls.r_tl)
        cls.agent = User.objects.create(mobile=next_mobile(), first_name="Ag", role=cls.r_agent, parent=cls.tl)
        cls.customer = User.objects.create(mobile=next_mobile(), first_name="Cu")

    def setUp(self):
        self.mocks = {}
        for target in (
            "notifications.signals.send_expo_push_notification",
            "bookings.utils.s3_utils.presigned_url",
            "bookings.signals.send_booking_notifications",
        ):
            p = mock.patch(target, return_value="https://signed.example/x")
            self.mocks[target] = p.start()
            self.addCleanup(p.stop)
        self.live = self.make_booking(Decimal("400"))
        self.gone = self.make_booking(Decimal("600"))
        self.doc = BookingDocument.objects.create(
            booking=self.live, name="Report", file_url="https://bucket.example/r.pdf", doc_type="lab_report"
        )
        self.gone_doc = BookingDocument.objects.create(
            booking=self.gone, name="Rep2", file_url="https://bucket.example/r2.pdf", doc_type="lab_report"
        )

    def make_booking(self, amount, **kw):
        b = Booking.objects.create(user=self.customer, final_amount=amount, ref_id=f"T{next(_mobiles)}", **kw)
        b.assigned_users.add(self.agent)
        return b

    def as_user(self, user):
        self.client.force_authenticate(user)
        return self.client

    def deactivate(self, booking=None, reason="duplicate entry", user=None):
        return self.as_user(user or self.admin).post(
            f"/api/bookings/{(booking or self.gone).id}/deactivate/", {"reason": reason}, format="json"
        )


# --------------------------------------------------------------------------
# BE-1 model helpers
# --------------------------------------------------------------------------
class ModelTests(SoftDeleteBase):
    def test_active_helper_and_default_manager(self):
        self.deactivate()
        self.assertEqual(set(Booking.objects.active()), {self.live})
        self.assertEqual(Booking.objects.count(), 2)  # default manager unfiltered
        self.assertTrue(Booking.objects.filter(pk=self.gone.pk).exists())


# --------------------------------------------------------------------------
# BE-2 deactivate / restore
# --------------------------------------------------------------------------
class DeactivateRestoreTests(SoftDeleteBase):
    def test_admin_only(self):
        for u in (self.tl, self.agent, self.customer):
            self.assertEqual(self.deactivate(user=u).status_code, 403)
            r = self.as_user(u).post(f"/api/bookings/{self.gone.id}/restore/", {}, format="json")
            self.assertEqual(r.status_code, 403)
        self.gone.refresh_from_db()
        self.assertTrue(self.gone.is_active)

    def test_reason_required(self):
        for reason in ("", "  ", " ab "):
            self.assertEqual(self.deactivate(reason=reason).status_code, 400)
        r = self.as_user(self.admin).post(f"/api/bookings/{self.gone.id}/deactivate/", {}, format="json")
        self.assertEqual(r.status_code, 400)

    def test_deactivate_then_restore(self):
        status_before = self.gone.status
        r = self.deactivate(reason="  test entry  ")
        self.assertEqual(r.status_code, 200, r.content)
        d = r.json()
        self.assertFalse(d["is_active"])
        self.assertEqual(d["deactivation_reason"], "test entry")
        self.assertEqual(d["deactivated_by_name"], "Ad Min")
        self.gone.refresh_from_db()
        self.assertFalse(self.gone.is_active)
        self.assertEqual(self.gone.deactivated_by, self.admin)
        self.assertIsNotNone(self.gone.deactivated_at)
        self.assertEqual(self.gone.status, status_before)
        row = BookingActionTracker.objects.get(booking=self.gone, action="deactivate")
        self.assertEqual((row.notes, row.user, row.from_status, row.to_status), ("test entry", self.admin, "", ""))
        # no notifications: .update() bypasses save()
        self.mocks["bookings.signals.send_booking_notifications"].assert_not_called()

        # already inactive -> 400
        self.assertEqual(self.deactivate().status_code, 400)

        r = self.as_user(self.admin).post(f"/api/bookings/{self.gone.id}/restore/", {}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(r.json()["is_active"])
        self.gone.refresh_from_db()
        self.assertTrue(self.gone.is_active)
        self.assertIsNone(self.gone.deactivated_at)
        self.assertIsNone(self.gone.deactivated_by)
        self.assertEqual(self.gone.deactivation_reason, "")
        self.assertEqual(BookingActionTracker.objects.get(booking=self.gone, action="restore").notes, "Restored")
        # restore an active booking -> 400
        r = self.as_user(self.admin).post(f"/api/bookings/{self.gone.id}/restore/", {"reason": "x"}, format="json")
        self.assertEqual(r.status_code, 400)

    def test_restore_reason_in_notes(self):
        self.deactivate()
        self.as_user(self.admin).post(f"/api/bookings/{self.gone.id}/restore/", {"reason": "was real"}, format="json")
        self.assertEqual(BookingActionTracker.objects.get(booking=self.gone, action="restore").notes, "was real")


# --------------------------------------------------------------------------
# BE-3 filters (table rows 1-15)
# --------------------------------------------------------------------------
class FilterTests(SoftDeleteBase):
    def setUp(self):
        super().setUp()
        self.deactivate()

    def ids(self, r):
        self.assertEqual(r.status_code, 200, r.content)
        body = r.json()
        rows = body["results"] if isinstance(body, dict) and "results" in body else body
        return {str(x["id"]) for x in rows}

    # row 1
    def test_crm_list_and_inactive_view(self):
        for u in (self.admin, self.agent):
            self.assertEqual(self.ids(self.as_user(u).get("/api/bookings-list/")), {str(self.live.id)})
        r = self.as_user(self.admin).get("/api/bookings-list/?active=inactive")
        self.assertEqual(self.ids(r), {str(self.gone.id)})
        row = r.json()["results"][0]
        self.assertFalse(row["is_active"])
        self.assertEqual(row["deactivated_by_name"], "Ad Min")
        self.assertEqual(row["deactivated_by"], self.admin.id)
        self.assertEqual(row["deactivation_reason"], "duplicate entry")
        self.assertIsNotNone(row["deactivated_at"])
        # non-admin: param ignored
        self.assertEqual(self.ids(self.as_user(self.agent).get("/api/bookings-list/?active=inactive")),
                         {str(self.live.id)})
        live_row = self.as_user(self.admin).get("/api/bookings-list/").json()["results"][0]
        self.assertTrue(live_row["is_active"])
        self.assertIsNone(live_row["deactivated_by_name"])

    def test_date_counts_and_locations(self):
        c = self.as_user(self.admin).get("/api/bookings-list/date-counts/").json()
        self.assertEqual(c["all"], 1)
        c = self.as_user(self.admin).get("/api/bookings-list/date-counts/?active=inactive").json()
        self.assertEqual(c["all"], 1)
        c = self.as_user(self.agent).get("/api/bookings-list/date-counts/?active=inactive").json()
        self.assertEqual(c["all"], 1)
        self.assertEqual(self.as_user(self.admin).get("/api/bookings-list/locations/?active=inactive").status_code, 200)

    def test_export_uses_same_filter(self):
        with mock.patch("bookings.apis.fast_booking.generate_booking_excel_and_email") as gen:
            self.as_user(self.admin).get("/api/bookings-list/export/")
            self.assertEqual({b.id for b in gen.call_args[0][0]}, {self.live.id})
            self.as_user(self.admin).get("/api/bookings-list/export/?active=inactive")
            self.assertEqual({b.id for b in gen.call_args[0][0]}, {self.gone.id})

    def test_document_count_counts_active_docs(self):
        BookingDocument.objects.create(booking=self.live, name="Old", file_url="https://b/x", is_active=False)
        row = self.as_user(self.admin).get("/api/bookings-list/").json()["results"][0]
        self.assertEqual(row["document_count"], 1)
        self.assertEqual(self.as_user(self.admin).get(f"/api/bookings/{self.live.id}/").json()["document_count"], 1)

    # row 2
    def test_retrieve(self):
        self.assertEqual(self.as_user(self.agent).get(f"/api/bookings/{self.gone.id}/").status_code, 404)
        self.assertEqual(self.as_user(self.tl).get(f"/api/bookings/{self.gone.id}/").status_code, 404)
        r = self.as_user(self.admin).get(f"/api/bookings/{self.gone.id}/")
        self.assertEqual(r.status_code, 200)
        d = r.json()
        self.assertFalse(d["is_active"])
        self.assertEqual(d["deactivated_by_name"], "Ad Min")
        self.assertEqual(d["deactivation_reason"], "duplicate entry")
        self.assertIn("deactivate", [a["action"] for a in d["actions"]])
        # list of /bookings/ is active-only, even for an Admin
        self.assertEqual(self.ids(self.as_user(self.admin).get("/api/bookings/")), {str(self.live.id)})

    def test_writes_refused(self):
        r = self.as_user(self.admin).patch(
            f"/api/bookings/{self.gone.id}/", {"action_type": "add_remark", "remarks": "hi"}, format="json")
        self.assertEqual(r.status_code, 400)
        self.assertIn("deactivated", json.dumps(r.json()))
        r = self.as_user(self.admin).patch(
            f"/api/bookings/{self.gone.id}/",
            {"action_type": "update_payment", "payment_method": "cash", "remarks": "cash"}, format="json")
        self.assertEqual(r.status_code, 400)
        self.assertFalse(BookingPayment.objects.filter(booking=self.gone).exists())
        # the deactivated_* fields can't be written through PATCH
        r = self.as_user(self.admin).patch(
            f"/api/bookings/{self.live.id}/", {"is_active": False, "remarks": "x"}, format="json")
        self.live.refresh_from_db()
        self.assertTrue(self.live.is_active)

    # row 3
    def test_bulk_update(self):
        r = self.as_user(self.admin).patch(
            f"/api/bookings-bulk-update/{self.gone.id}/", {"actions": ["add_remark"], "remarks": "x"}, format="json")
        self.assertEqual(r.status_code, 400, r.content)

    # row 4
    def test_bulk_action_skips_inactive(self):
        ids = [str(self.live.id), str(self.gone.id)]
        r = self.as_user(self.admin).post(
            "/api/bookings/bulk-action/",
            {"booking_ids": ids, "action": "add_remark", "remarks": "hello", "preview": False}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        d = r.json()
        self.assertEqual(d["summary"]["changed"], 1)
        self.assertEqual(d["summary"]["skipped"], 1)
        gone_row = [x for x in d["results"] if x["id"] == str(self.gone.id)][0]
        self.assertEqual(gone_row["reason"], "Booking is deactivated")
        opts = self.as_user(self.admin).post(
            "/api/bookings/bulk-action/options/", {"booking_ids": ids}, format="json").json()
        remark = [a for a in opts["actions"] if a["value"] == "add_remark"][0]
        self.assertEqual(remark["eligible_count"], 1)

    # row 5
    def test_dashboard_excludes_inactive(self):
        AgentIncentive.objects.create(agent=self.agent, booking=self.gone, amount=50)
        AgentIncentive.objects.create(agent=self.agent, booking=self.live, amount=20)
        d = self.as_user(self.admin).get("/api/crm/dashboard/").json()
        self.assertEqual(d["total_bookings"], 1)
        self.assertEqual(d["total_incentive"], 20.0)
        c = self.as_user(self.admin).get("/api/crm/dashboard/charts/", {"date_basis": "created"}).json()
        total = sum(r["total"] for r in c["by_agent"]) + (c["unassigned"] or {"total": 0})["total"]
        self.assertEqual(total, 1)
        # direct report (TL with a direct report, team scope)
        c = self.as_user(self.admin).get(
            "/api/crm/dashboard/charts/", {"date_basis": "created", "staff_id": self.tl.id, "scope": "team"}).json()
        self.assertEqual({r["id"]: r["total"] for r in c["by_report"]["rows"]}, {self.agent.id: 1})
        d = self.as_user(self.admin).get(
            "/api/crm/dashboard/", {"staff_id": self.tl.id, "scope": "team"}).json()
        self.assertEqual(d["total_bookings"], 1)

    # row 6
    def test_recent_activity(self):
        BookingActionTracker.objects.create(booking=self.gone, action="other", notes="old")
        BookingActionTracker.objects.create(booking=self.live, action="other", notes="live")
        admin_actions = {(a["booking"], a["action"]) for a in
                         self.as_user(self.admin).get("/api/booking-actions/").json()["results"]}
        self.assertIn((str(self.gone.id), "deactivate"), admin_actions)
        self.assertNotIn((str(self.gone.id), "other"), admin_actions)
        self.assertIn((str(self.live.id), "other"), admin_actions)
        tl_actions = {(a["booking"], a["action"]) for a in
                      self.as_user(self.tl).get("/api/booking-actions/").json()["results"]}
        self.assertFalse([x for x in tl_actions if x[0] == str(self.gone.id)])
        # ?booking= shows everything
        r = self.as_user(self.admin).get(f"/api/booking-actions/?booking={self.gone.id}").json()["results"]
        self.assertEqual({a["action"] for a in r}, {"deactivate", "other"})

    # row 7
    def test_staff_payments(self):
        p1 = BookingPayment.objects.create(booking=self.gone, amount=10, method="cash", status="success")
        p2 = BookingPayment.objects.create(booking=self.live, amount=10, method="cash", status="success")
        self.assertEqual(self.ids(self.as_user(self.admin).get("/api/payments/")), {str(p2.id)})
        self.assertEqual(self.as_user(self.admin).get(f"/api/payments/{p1.id}/").status_code, 200)
        r = self.as_user(self.admin).post(
            "/api/payments/", {"booking": str(self.gone.id), "amount": "5", "method": "cash", "status": "success"},
            format="json")
        self.assertEqual(r.status_code, 400, r.content)
        # the website reading /api/payments/ with a customer token
        self.assertEqual(self.ids(self.as_user(self.customer).get("/api/payments/")), {str(p2.id)})

    # row 8
    def test_incentives(self):
        i1 = AgentIncentive.objects.create(agent=self.agent, booking=self.gone, amount=50)
        i2 = AgentIncentive.objects.create(agent=self.agent, booking=self.live, amount=20)
        self.assertEqual(self.ids(self.as_user(self.admin).get("/api/crm/incentives/")), {str(i2.id)})
        i1.delete()
        r = self.as_user(self.admin).post(
            "/api/crm/incentives/", {"booking": str(self.gone.id), "items": [{"agent": self.agent.id, "amount": 1}]},
            format="json")
        self.assertEqual(r.status_code, 400, r.content)
        r = self.as_user(self.admin).post(
            "/api/crm/incentives/", {"booking": str(self.gone.id), "agent": self.agent.id, "amount": 1},
            format="json")
        self.assertEqual(r.status_code, 400, r.content)

    # rows 9, 10, 11
    def test_website(self):
        c = self.as_user(self.customer)
        self.assertEqual(self.ids(c.get("/api/client/bookings/")), {str(self.live.id)})
        self.assertEqual(c.get(f"/api/client/bookings/{self.gone.id}/").status_code, 404)
        self.assertEqual(c.patch(f"/api/client/bookings/{self.gone.id}/", {}, format="json").status_code, 404)
        BookingPayment.objects.create(booking=self.gone, amount=600, method="cash", status="success")
        p = BookingPayment.objects.create(booking=self.live, amount=400, method="cash", status="success")
        self.assertEqual(self.ids(c.get("/api/client/payments/")), {str(p.id)})
        stats = c.get("/api/client/me/").json()["stats"]
        self.assertEqual(stats, {"total_bookings": 1, "total_reports": 1, "total_payments": 400.0})
        self.assertEqual(self.ids(c.get("/api/client/booking-documents/")), {str(self.doc.id)})

    # row 12
    def test_public_page(self):
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get(f"/api/booking-details/{self.gone.id}/").status_code, 404)

    # row 14
    def test_call_connect(self):
        for call_type in ("booking", "customer-booking", "whatsapp"):
            r = self.as_user(self.admin).post(
                "/api/calls/connect/", {"call_type": call_type, "booking_id": str(self.gone.id)}, format="json")
            self.assertEqual(r.status_code, 400, (call_type, r.content))
            self.assertIn("deactivated", json.dumps(r.json()))

    # row 15
    def test_notifications_skipped(self):
        from notifications.utils.booking_notifications import send_booking_notifications
        with mock.patch("notifications.utils.booking_notifications.send_sms_from_template") as sms:
            out = send_booking_notifications(str(self.gone.id), "booking_updated")
        sms.assert_not_called()
        self.assertEqual(out["skipped"], "booking deactivated")

    # row 17
    @override_settings(RAZORPAY_WEBHOOK_SECRET="test-secret")
    def test_webhook_records_payment_on_inactive_booking(self):
        pay = BookingPayment.objects.create(
            booking=self.gone, amount=600, method="online", status="initiated", gateway_order_id="plink_T1")
        body = {"event": "payment_link.paid", "payload": {
            "payment_link": {"entity": {"id": "plink_T1", "status": "paid"}},
            "payment": {"entity": {"id": "pay_T1"}},
        }}
        self.client.force_authenticate(None)
        with mock.patch("payments.views.razorpay_client.utility.verify_webhook_signature", return_value=True):
            r = self.client.post("/api/webhook/razorpay/", data=json.dumps(body),
                                 content_type="application/json", HTTP_X_RAZORPAY_SIGNATURE="x")
        self.assertEqual(r.status_code, 200)
        pay.refresh_from_db()
        self.gone.refresh_from_db()
        self.assertEqual((pay.status, pay.gateway_payment_id), ("success", "pay_T1"))
        self.assertEqual(self.gone.payment_status, "success")
        self.assertFalse(self.gone.is_active)

    def test_booking_items_refused(self):
        r = self.as_user(self.admin).post(
            "/api/booking-items/", {"booking": str(self.gone.id), "base_price": "1", "offer_price": "1"},
            format="json")
        self.assertEqual(r.status_code, 400)


# --------------------------------------------------------------------------
# BE-4 / BE-6 users
# --------------------------------------------------------------------------
class UserTests(SoftDeleteBase):
    def setUp(self):
        super().setUp()
        self.gone_user = User.objects.create(mobile=next_mobile(), first_name="Zed", is_active=False)
        self.gone_staff = User.objects.create(mobile=next_mobile(), first_name="Zed", role=self.r_agent,
                                              is_active=False)

    def ids(self, user, qs=""):
        r = self.as_user(user).get(f"/api/crm/users/?page_size=500&{qs}")
        self.assertEqual(r.status_code, 200, r.content)
        return {u["id"] for u in r.json()["results"]}

    def test_is_active_param(self):
        self.assertNotIn(self.gone_user.id, self.ids(self.admin))
        self.assertIn(self.gone_user.id, self.ids(self.admin, "is_active=all"))
        self.assertIn(self.customer.id, self.ids(self.admin, "is_active=all"))
        self.assertEqual(self.ids(self.admin, "is_active=false"), {self.gone_user.id, self.gone_staff.id})
        for v in ("false", "all"):
            self.assertNotIn(self.gone_user.id, self.ids(self.tl, f"is_active={v}"))
        self.assertNotIn(self.gone_staff.id, self.ids(self.admin, "staff=1&is_active=all"))

    def test_user_type(self):
        all_ = self.ids(self.admin)
        emp = self.ids(self.admin, "user_type=employee")
        cus = self.ids(self.admin, "user_type=customer")
        self.assertEqual(emp | cus, all_)
        self.assertFalse(emp & cus)
        self.assertIn(self.customer.id, cus)
        self.assertIn(self.agent.id, emp)
        self.assertEqual(self.ids(self.admin, "user_type=bogus"), all_)
        self.assertEqual(self.ids(self.admin, "user_type=customer&is_active=false&search=Zed"), {self.gone_user.id})

    def test_admin_retrieve_patch_inactive(self):
        url = f"/api/crm/users/{self.gone_user.id}/"
        self.assertEqual(self.as_user(self.tl).get(url).status_code, 404)
        r = self.as_user(self.admin).get(url)
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.json()["is_active"])
        r = self.as_user(self.admin).patch(url, {"first_name": "Zee"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        r = self.as_user(self.admin).patch(url, {"is_active": True}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.gone_user.refresh_from_db()
        self.assertTrue(self.gone_user.is_active)

    def test_activate(self):
        url = f"/api/crm/users/{self.gone_staff.id}/activate/"
        self.assertEqual(self.as_user(self.tl).post(url).status_code, 403)
        r = self.as_user(self.admin).post(url)
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(r.json()["is_active"])
        self.assertEqual(r.json()["id"], self.gone_staff.id)
        self.gone_staff.refresh_from_db()
        self.assertTrue(self.gone_staff.is_active)

    def test_deactivate_guards(self):
        r = self.as_user(self.admin).delete(f"/api/crm/users/{self.admin.id}/")
        self.assertEqual(r.status_code, 400)
        self.assertIn("yourself", r.json()["detail"])
        r = self.as_user(self.admin).patch(f"/api/crm/users/{self.admin.id}/", {"is_active": False}, format="json")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.as_user(self.tl).delete(f"/api/crm/users/{self.agent.id}/").status_code, 403)
        # two active Admins: one may deactivate the other
        self.assertEqual(self.as_user(self.admin).delete(f"/api/crm/users/{self.admin2.id}/").status_code, 204)
        self.admin2.refresh_from_db()
        self.assertFalse(self.admin2.is_active)
        # PATCH is_active=False on a staff member works for an Admin
        r = self.as_user(self.admin).patch(f"/api/crm/users/{self.agent.id}/", {"is_active": False}, format="json")
        self.assertEqual(r.status_code, 200, r.content)

    def test_last_admin_guard(self):
        User.objects.filter(pk=self.admin2.pk).update(is_active=False)
        # admin is the last active Admin: can't demote themself either
        r = self.as_user(self.admin).patch(
            f"/api/crm/users/{self.admin.id}/", {"role": self.r_agent.id}, format="json")
        self.assertEqual(r.status_code, 400, r.content)
        self.assertIn("last active Admin", r.json()["detail"])
        self.admin.refresh_from_db()
        self.assertEqual(self.admin.role_id, self.r_admin.id)
        # unchanged role in a whole-object PATCH is fine
        r = self.as_user(self.admin).patch(
            f"/api/crm/users/{self.admin.id}/", {"role": self.r_admin.id, "first_name": "Ad"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)

    def test_last_admin_guard_other_admin(self):
        # admin2 inactive -> admin is the last active Admin; a staff-less path:
        User.objects.filter(pk=self.admin2.pk).update(is_active=False)
        from users.apis.users_role import check_can_deactivate
        from rest_framework.exceptions import ValidationError
        with self.assertRaises(ValidationError) as cm:
            check_can_deactivate(self.admin2, self.admin)
        self.assertIn("last active Admin", str(cm.exception.detail))

    def test_customer_otp_login_when_deactivated(self):
        mobile = self.gone_user.mobile
        OTP.objects.create(mobile=mobile, code="1234")
        self.client.force_authenticate(None)
        r = self.client.post("/api/auth/verify-customer-otp/", {"mobile": mobile, "otp": "1234"}, format="json")
        self.assertEqual(r.status_code, 400, r.content)
        self.assertIn("disabled", r.json()["error"])
        self.assertNotIn("access", r.json())
        self.assertEqual(User.objects.filter(mobile=mobile).count(), 1)


# --------------------------------------------------------------------------
# BE-5 documents
# --------------------------------------------------------------------------
class DocumentTests(SoftDeleteBase):
    def ids(self, user, qs):
        r = self.as_user(user).get(f"/api/booking-documents/?{qs}")
        self.assertEqual(r.status_code, 200, r.content)
        body = r.json()
        rows = body["results"] if isinstance(body, dict) else body
        return {x["id"] for x in rows}

    def test_soft_delete_and_restore(self):
        with mock.patch("bookings.utils.s3_utils.upload_to_s3") as up, \
                mock.patch("boto3.client") as boto:
            self.assertEqual(self.as_user(self.tl).delete(f"/api/booking-documents/{self.doc.id}/").status_code, 403)
            r = self.as_user(self.admin).delete(f"/api/booking-documents/{self.doc.id}/?reason=wrong%20file")
            self.assertEqual(r.status_code, 204)
            up.assert_not_called()
            boto.assert_not_called()
        self.doc.refresh_from_db()
        self.assertFalse(self.doc.is_active)
        self.assertEqual(self.doc.deactivation_reason, "wrong file")
        self.assertEqual(self.doc.deactivated_by, self.admin)
        self.assertEqual(self.doc.file_url, "https://bucket.example/r.pdf")
        row = BookingActionTracker.objects.get(booking=self.live, action="document_deactivate")
        self.assertEqual(row.notes, "Report (lab_report): wrong file")

        q = f"booking={self.live.id}"
        self.assertEqual(self.ids(self.tl, q), set())
        self.assertEqual(self.ids(self.admin, q), set())
        self.assertEqual(self.ids(self.tl, q + "&include_inactive=1"), set())
        r = self.as_user(self.admin).get(f"/api/booking-documents/?{q}&include_inactive=1").json()
        rows = r["results"] if isinstance(r, dict) else r
        self.assertEqual(len(rows), 1)
        self.assertFalse(rows[0]["is_active"])
        self.assertEqual(rows[0]["deactivated_by_name"], "Ad Min")
        self.assertEqual(rows[0]["deactivation_reason"], "wrong file")
        # website
        c = self.as_user(self.customer)
        body = c.get(f"/api/client/booking-documents/?{q}").json()
        self.assertEqual(body["results"] if isinstance(body, dict) else body, [])
        self.assertEqual(c.get(f"/api/client/bookings/{self.live.id}/").json()["documents"], [])
        # only the other booking's report is left
        self.assertEqual(c.get("/api/client/me/").json()["stats"]["total_reports"], 1)
        # document_count
        row = self.as_user(self.admin).get("/api/bookings-list/").json()["results"]
        self.assertEqual({r_["id"]: r_["document_count"] for r_ in row}[str(self.live.id)], 0)

        # restore
        url = f"/api/booking-documents/{self.doc.id}/restore/"
        self.assertEqual(self.as_user(self.tl).post(url, {}, format="json").status_code, 403)
        r = self.as_user(self.admin).post(url, {"reason": "right file"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(r.json()["is_active"])
        self.assertEqual(
            BookingActionTracker.objects.get(booking=self.live, action="document_restore").notes,
            "Report (lab_report): right file")
        self.assertEqual(self.ids(self.tl, q), {self.doc.id})
        self.assertEqual(self.as_user(self.admin).post(url, {}, format="json").status_code, 400)

    def test_delete_without_reason(self):
        r = self.as_user(self.admin).delete(f"/api/booking-documents/{self.doc.id}/")
        self.assertEqual(r.status_code, 204)
        self.assertEqual(BookingActionTracker.objects.get(action="document_deactivate").notes, "Report (lab_report)")

    def test_docs_of_inactive_booking(self):
        self.deactivate()
        self.assertEqual(self.ids(self.tl, f"booking={self.gone.id}"), set())
        self.assertEqual(self.ids(self.admin, f"booking={self.gone.id}"), {self.gone_doc.id})
        r = self.as_user(self.admin).post(
            "/api/booking-documents/", {"booking": str(self.gone.id), "name": "x"}, format="multipart")
        self.assertEqual(r.status_code, 400)
