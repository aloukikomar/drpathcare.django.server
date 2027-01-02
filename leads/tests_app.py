"""
Mobile app Leads + Dashboard (PLAN_mobile_leads_dashboard.md BE-1 .. BE-3).

- BE-1: the app's JWT gets exactly what the CRM gets on every endpoint the
  app will use; prepare-conversion carries the booking-prefill objects.
- BE-2: "New lead assigned" push.
- BE-3: "Follow-up due" reminder push (lazy tick + command).

Fake data only; every Expo push is mocked (no network).
"""
import threading
import time
from datetime import datetime, timedelta
from io import StringIO
from unittest import mock

from django.core.cache import cache
from django.core.management import call_command
from django.db import connection
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from bookings.utils.dates import IST
from notifications.models import Enquiry
from users.models import Address, Patient, Role, User

from . import push as lead_push
from .models import Lead, LeadItem
from .tests import LeadAPITestBase, next_mobile

SENDER = "notifications.utils.push_service.send_expo_push_notification"
LOCMEM = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "lead-push-tests"}}


def jwt_client(user):
    c = APIClient()
    c.credentials(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(user).access_token}")
    return c


def ist(y, mo, d, h, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=IST)


# ===========================================================================
# BE-1: the app (JWT) gets what the CRM gets
# ===========================================================================
@override_settings(CACHES=LOCMEM)
class AppParityTests(LeadAPITestBase):
    ENDPOINTS = [
        ("/api/leads/", {"view": "all"}),
        ("/api/leads/", {"view": "follow_ups"}),
        ("/api/leads/", {"view": "open", "source": "whatsapp", "search": "Lead"}),
        ("/api/leads/summary/", {}),
        ("/api/leads/summary/", {"source": "whatsapp"}),
        ("/api/leads/locations/", {}),
        ("/api/leads/assignable-staff/", {}),
        ("/api/crm/dashboard/", {}),
        ("/api/crm/dashboard/", {"scope": "team"}),
        ("/api/crm/dashboard/charts/", {}),
        ("/api/crm/dashboard/staff-options/", {"for": "leads"}),
        ("/api/crm/dashboard/staff-options/", {}),
        ("/api/booking-actions/", {}),
        ("/api/calls/connect/options/", {}),
    ]

    def setUp(self):
        super().setUp()
        now = timezone.now()
        self.l1 = self.make_lead(self.agent1, source="whatsapp", next_follow_up_at=now - timedelta(hours=1))
        self.l2 = self.make_lead(self.agent2, next_follow_up_at=now + timedelta(days=2))
        self.l3 = self.make_lead(self.agent3, status="lost", lost_reason="other")
        self.l4 = self.make_lead(self.tl, source="whatsapp")
        self.make_booking(self.customer, self.agent1, status="open", scheduled_date=now.date())

    def crm(self, user, url, params):
        c = APIClient()
        c.force_authenticate(user)
        return c.get(url, params)

    def test_jwt_matches_the_crm_for_every_role(self):
        for user in (self.agent1, self.tl, self.manager, self.sm, self.admin):
            app = jwt_client(user)
            for url, params in self.ENDPOINTS:
                cache.clear()
                want = self.crm(user, url, params)
                got = app.get(url, params)
                self.assertEqual(got.status_code, want.status_code, (user.first_name, url, params))
                self.assertEqual(got.json(), want.json(), (user.first_name, url, params))

    def test_scope_is_the_same_lead_ids(self):
        expected = {
            self.agent1: {self.l1.id},
            self.tl: {self.l1.id, self.l2.id, self.l4.id},
            self.admin: {self.l1.id, self.l2.id, self.l3.id, self.l4.id},
        }
        for user, ids in expected.items():
            r = jwt_client(user).get("/api/leads/", {"view": "all"})
            self.assertEqual(self.ids(r), ids, user.first_name)

    def test_detail_actions_and_ask_location_with_jwt(self):
        app = jwt_client(self.agent1)
        base = f"/api/leads/{self.l1.id}/"
        r = app.get(base)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), self.crm(self.agent1, base, {}).json())
        self.assertEqual(app.get(base + "activities/").status_code, 200)
        r = app.post(base + "activities/", {"kind": "note", "notes": "From the app"}, format="json")
        self.assertIn(r.status_code, (200, 201), r.content)
        self.assertEqual(app.get("/api/leads/check-mobile/", {"mobile": self.l1.mobile}).status_code, 200)
        r = app.get("/api/crm/location-links/status/", {"context": "lead", "context_id": self.l1.id})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(jwt_client(self.agent3).get(base).status_code, 404)

    def test_non_sales_roles_get_403(self):
        for user in (self.phlebo, self.verifier):
            app = jwt_client(user)
            for url in ("/api/leads/", "/api/leads/summary/", "/api/leads/locations/",
                        f"/api/leads/{self.l1.id}/"):
                self.assertEqual(app.get(url).status_code, 403, (user.first_name, url))
        self.assertEqual(APIClient().get("/api/leads/").status_code, 401)


@override_settings(CACHES=LOCMEM)
class PrepareConversionPrefillTests(LeadAPITestBase):
    def setUp(self):
        super().setUp()
        self.lead = self.make_lead(self.agent1, name="Priya Fake", preferred_time_slot="6-8 AM",
                                   preferred_date=timezone.now().date() + timedelta(days=1))
        LeadItem.objects.create(lead=self.lead, product_type="lab_test", lab_test=self.cbc, name="CBC")
        LeadItem.objects.create(lead=self.lead, product_type="lab_package", package=self.lipid, name="Lipid")
        LeadItem.objects.create(lead=self.lead, product_type="lab_test", lab_test=None, name="Removed test")

    def test_existing_keys_unchanged_and_prefill_added(self):
        r = jwt_client(self.agent1).post(f"/api/leads/{self.lead.id}/prepare-conversion/", {}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        d = r.json()
        self.assertEqual(set(d["customer"]), {"id", "first_name", "last_name", "mobile", "email", "gender", "age"})
        self.assertEqual(set(d["patient"]), {"id", "first_name", "last_name", "gender", "age"})
        self.assertIn("created_customer", d)
        self.assertEqual(d["lead"]["id"], self.lead.id)
        # Added: the shapes the app's booking spine uses.
        self.assertEqual(d["customer_detail"]["id"], d["customer"]["id"])
        self.assertNotIn("mpin", d["customer_detail"])
        self.assertEqual(d["patient_detail"]["id"], d["patient"]["id"])
        self.assertEqual(d["addresses"], [])
        self.assertIsNone(d["default_address_id"])
        pre = d["booking_prefill"]
        self.assertEqual(pre["scheduled_date"], self.lead.preferred_date.isoformat())
        # "6-8 AM" isn't a TimeSlot label: not prefilled, kept as a hint.
        self.assertEqual((pre["scheduled_time_slot"], pre["preferred_time_slot_note"]), ("", "6-8 AM"))
        self.assertEqual([(i["product_type"], i["product_id"]) for i in pre["items"]],
                         [("lab_test", self.cbc.id), ("lab_package", self.lipid.id)])
        test_item, pkg_item = pre["items"]
        self.assertEqual(test_item["lab_test_detail"]["id"], self.cbc.id)
        self.assertIsNone(test_item["package_detail"])
        self.assertEqual(pkg_item["package_detail"]["id"], self.lipid.id)
        self.assertEqual((test_item["patient"], test_item["patient_detail"]["id"]), (d["patient"]["id"],) * 2)
        self.assertEqual(str(test_item["offer_price"]), str(d["booking_prefill"]["items"][0]["lab_test_detail"]["offer_price"]))

    def prefill(self):
        r = jwt_client(self.agent1).post(f"/api/leads/{self.lead.id}/prepare-conversion/", {}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["booking_prefill"]

    def test_only_a_valid_time_slot_is_prefilled(self):
        from bookings.models import TimeSlot
        from datetime import time as t
        TimeSlot.objects.get_or_create(label="7:00 AM - 7:30 AM", defaults={
            "start_time": t(7), "end_time": t(7, 30), "duration_minutes": 30, "is_active": True})
        TimeSlot.objects.get_or_create(label="9:00 AM - 10:00 AM", defaults={
            "start_time": t(9), "end_time": t(10), "duration_minutes": 60, "is_active": False})
        cases = {
            "7:00 AM - 7:30 AM": ("7:00 AM - 7:30 AM", None),
            "  9:00 AM - 10:00 AM ": ("9:00 AM - 10:00 AM", None),   # inactive label: booking create accepts it
            "7-9 AM": ("", "7-9 AM"),
            "": ("", None),
        }
        for stored, (slot, note) in cases.items():
            Lead.objects.filter(pk=self.lead.pk).update(preferred_time_slot=stored)
            pre = self.prefill()
            self.assertEqual((pre["scheduled_time_slot"], pre["preferred_time_slot_note"]), (slot, note), stored)
            # The prefilled slot passes the booking-create check.
            if slot:
                from bookings.utils.time_slots import validate_time_slot
                self.assertEqual(validate_time_slot(slot), slot)

    def test_addresses_default_first(self):
        cust = User.objects.create(mobile=next_mobile(), first_name="Priya")
        Lead.objects.filter(pk=self.lead.pk).update(customer=cust, mobile=cust.mobile)
        a1 = Address.objects.create(user=cust, line1="1 Fake St", location=self.location)
        a2 = Address.objects.create(user=cust, line1="2 Fake St", location=self.location, is_default=True)
        d = jwt_client(self.agent1).post(f"/api/leads/{self.lead.id}/prepare-conversion/", {}, format="json").json()
        self.assertEqual([a["id"] for a in d["addresses"]], [a2.id, a1.id])
        self.assertEqual(d["default_address_id"], a2.id)
        self.assertEqual(d["addresses"][0]["pincode"], "226001")


# ===========================================================================
# BE-2: assignment push
# ===========================================================================
@override_settings(CACHES=LOCMEM, LEAD_PUSH_ENABLED=True)
class AssignmentPushTests(LeadAPITestBase):
    def setUp(self):
        super().setUp()
        self.push = mock.MagicMock()
        p = mock.patch(SENDER, self.push)
        p.start()
        self.addCleanup(p.stop)

    def pushes(self):
        return [c.kwargs for c in self.push.call_args_list if c.kwargs["extra_data"]["kind"] == "lead_assigned"]

    def create(self, user, **body):
        data = {"name": "Priya Fake", "mobile": next_mobile(), "source": "whatsapp", **body}
        with self.captureOnCommitCallbacks(execute=True):
            return self.post(user, "/api/leads/", data)

    def test_create_with_another_owner_pushes_once(self):
        day = (timezone.now().astimezone(IST) + timedelta(days=3)).date()
        fu = ist(day.year, day.month, day.day, 17, 30)
        r = self.create(self.tl, assigned_to=self.agent1.id, next_follow_up_at=fu.isoformat())
        self.assertEqual(r.status_code, 201, r.content)
        (kw,) = self.pushes()
        self.assertEqual(kw["user_ids"], [self.agent1.id])
        self.assertEqual(kw["title"], "New lead assigned")
        self.assertEqual(kw["body"], f"Priya · WhatsApp · follow-up {day.day} {fu.strftime('%b')} 5:30 PM")
        self.assertEqual(kw["extra_data"], {"kind": "lead_assigned", "lead_id": r.json()["id"]})
        self.assertNotIn(r.json()["mobile"], kw["body"])

    def test_self_assignment_sends_nothing(self):
        self.assertEqual(self.create(self.agent1).status_code, 201)             # default owner = caller
        self.assertEqual(self.create(self.tl, assigned_to=self.tl.id).status_code, 201)
        self.assertEqual(self.pushes(), [])

    def test_assign_and_reassign(self):
        lead = self.make_lead(self.agent1)
        url = f"/api/leads/{lead.id}/assign/"
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.post(self.tl, url, {"assigned_to": self.agent2.id}).status_code, 200)
        with self.captureOnCommitCallbacks(execute=True):
            self.post(self.tl, url, {"assigned_to": self.agent2.id})           # unchanged owner
        with self.captureOnCommitCallbacks(execute=True):
            self.post(self.tl, url, {"assigned_to": self.agent1.id})           # back again
        with self.captureOnCommitCallbacks(execute=True):
            self.post(self.tl, url, {"assigned_to": self.tl.id})               # to themselves
        self.assertEqual([k["user_ids"] for k in self.pushes()], [[self.agent2.id], [self.agent1.id]])

    def test_from_enquiry_to_the_enquiry_agent(self):
        e = Enquiry.objects.create(name="Priya", mobile=next_mobile(), enquiry="CBC", agent=self.agent1)
        with self.captureOnCommitCallbacks(execute=True):
            r = self.post(self.admin, "/api/leads/from-enquiry/", {"enquiry_id": e.id})
        self.assertEqual(r.status_code, 201, r.content)
        (kw,) = self.pushes()
        self.assertEqual(kw["user_ids"], [self.agent1.id])
        self.assertTrue(kw["body"].startswith("Priya · Enquiry · follow-up "), kw["body"])

    def test_deduped(self):
        lead = self.make_lead(self.agent1)
        with self.captureOnCommitCallbacks(execute=True):
            lead_push.notify_assigned(lead, self.tl)
            lead_push.notify_assigned(lead, self.tl)
        self.assertEqual(len(self.pushes()), 1)

    def test_failing_push_never_breaks_the_request(self):
        self.push.side_effect = RuntimeError("expo down")
        with self.assertLogs("leads.push", "ERROR"):
            r = self.create(self.tl, assigned_to=self.agent1.id)
        self.assertEqual(r.status_code, 201)

    def test_flag_off(self):
        with override_settings(LEAD_PUSH_ENABLED=False):
            self.create(self.tl, assigned_to=self.agent1.id)
        self.assertEqual(self.pushes(), [])


# ===========================================================================
# BE-3: follow-up reminders
# ===========================================================================
NOW = ist(2030, 1, 3, 11, 0)   # 11:00 IST, outside quiet hours


@override_settings(CACHES=LOCMEM, LEAD_REMINDERS_ENABLED=True, LEAD_REMINDER_LEAD_MINUTES=10,
                   LEAD_REMINDER_CATCHUP_HOURS=2)
class FollowUpReminderTests(LeadAPITestBase):
    def setUp(self):
        super().setUp()
        self.push = mock.MagicMock()
        p = mock.patch(SENDER, self.push)
        p.start()
        self.addCleanup(p.stop)
        lead_push.reset_tick_gate()

    def sent(self):
        return [(c.kwargs["user_ids"], c.kwargs["extra_data"]["lead_id"]) for c in self.push.call_args_list]

    def run_at(self, when=NOW, **kw):
        return lead_push.send_due_reminders(when, **kw)

    def test_sends_once_at_the_due_time_and_again_after_a_change(self):
        lead = self.make_lead(self.agent1, name="Priya Fake", next_follow_up_at=NOW)
        out = self.run_at()
        self.assertEqual((out["due"], out["sent"]), (1, 1))
        kw = self.push.call_args.kwargs
        self.assertEqual((kw["title"], kw["body"]), ("Follow-up due", "Priya · 11:00 AM"))
        self.assertEqual(kw["extra_data"], {"kind": "lead_followup_due", "lead_id": lead.id})
        self.assertEqual(kw["user_ids"], [self.agent1.id])
        self.assertEqual(self.run_at(NOW + timedelta(minutes=1))["sent"], 0)   # not again
        lead.refresh_from_db()
        self.assertEqual(lead.followup_reminded_for, NOW)
        # Snoozed to 11:30: reminded again at 11:20 (10 minutes ahead).
        Lead.objects.filter(pk=lead.pk).update(next_follow_up_at=NOW + timedelta(minutes=30))
        self.assertEqual(self.run_at(NOW + timedelta(minutes=19))["sent"], 0)
        self.assertEqual(self.run_at(NOW + timedelta(minutes=20))["sent"], 1)
        self.assertEqual(len(self.sent()), 2)

    def test_through_the_api_a_new_follow_up_is_reminded_again(self):
        lead = self.make_lead(self.agent1, next_follow_up_at=NOW)
        self.run_at()
        r = self.post(self.agent1, f"/api/leads/{lead.id}/activities/",
                      {"kind": "call", "call_outcome": "call_back_later",
                       "next_follow_up_at": (timezone.now() + timedelta(hours=1)).isoformat()})
        self.assertIn(r.status_code, (200, 201), r.content)
        lead.refresh_from_db()
        with mock.patch("leads.push.in_quiet_hours", return_value=False):
            self.assertEqual(lead_push.send_due_reminders(lead.next_follow_up_at)["sent"], 1)

    def test_only_open_leads_and_only_the_owner(self):
        self.make_lead(self.agent1, status="lost", lost_reason="other", next_follow_up_at=NOW)
        self.make_lead(self.agent1, status="converted", next_follow_up_at=NOW)
        open_lead = self.make_lead(self.agent2, next_follow_up_at=NOW)
        self.assertEqual(self.run_at()["sent"], 1)
        self.assertEqual(self.sent(), [([self.agent2.id], open_lead.id)])

    def test_window_lead_time_and_catch_up(self):
        soon = self.make_lead(self.agent1, next_follow_up_at=NOW + timedelta(minutes=10))
        self.make_lead(self.agent1, next_follow_up_at=NOW + timedelta(minutes=11))   # not yet
        late = self.make_lead(self.agent1, next_follow_up_at=NOW - timedelta(hours=1, minutes=59))
        self.make_lead(self.agent1, next_follow_up_at=NOW - timedelta(hours=2))      # missed: skipped
        self.run_at()
        self.assertEqual({lid for _, lid in self.sent()}, {soon.id, late.id})

    def test_quiet_hours(self):
        self.make_lead(self.agent1, next_follow_up_at=ist(2030, 1, 3, 21, 30))
        out = self.run_at(ist(2030, 1, 3, 21, 30))
        self.assertTrue(out["skipped_quiet"])
        self.assertEqual(self.run_at(ist(2030, 1, 4, 7, 59))["sent"], 0)
        self.assertTrue(lead_push.in_quiet_hours(ist(2030, 1, 4, 0, 0)))
        self.assertFalse(lead_push.in_quiet_hours(ist(2030, 1, 4, 8, 0)))
        self.assertTrue(lead_push.in_quiet_hours(ist(2030, 1, 4, 21, 0)))
        self.assertEqual(self.sent(), [])

    def test_kill_switch(self):
        self.make_lead(self.agent1, next_follow_up_at=NOW)
        with override_settings(LEAD_REMINDERS_ENABLED=False):
            self.assertEqual(self.run_at()["sent"], 0)
            self.assertFalse(lead_push.maybe_tick())
        self.assertEqual(self.sent(), [])

    def test_dry_run_and_command(self):
        self.make_lead(self.agent1, next_follow_up_at=timezone.now())
        out = StringIO()
        with mock.patch("leads.push.in_quiet_hours", return_value=False):
            call_command("send_lead_followup_reminders", "--dry-run", stdout=out)
            self.assertIn("due=1 sent=0", out.getvalue())
            self.assertEqual(self.sent(), [])
            call_command("send_lead_followup_reminders", stdout=out)
        self.assertIn("sent=1", out.getvalue())

    def test_failing_push_is_logged_not_raised(self):
        self.make_lead(self.agent1, next_follow_up_at=NOW)
        self.push.side_effect = RuntimeError("expo down")
        with self.assertLogs("leads.push", "ERROR"):
            self.assertEqual(self.run_at()["sent"], 0)

    def test_tick_runs_at_most_once_a_minute(self):
        with mock.patch("leads.push.threading.Thread") as thread:
            self.assertTrue(lead_push.maybe_tick(1000.0))
            self.assertFalse(lead_push.maybe_tick(1000.5))     # in-process gate
            lead_push.reset_tick_gate()
            self.assertFalse(lead_push.maybe_tick(1001.0))     # another worker: cache lock held
            cache.delete(lead_push.TICK_LOCK_KEY)
            self.assertTrue(lead_push.maybe_tick(1070.0))
        self.assertEqual(thread.call_count, 2)

    def test_middleware_ticks_on_authenticated_api_requests_only(self):
        with mock.patch("leads.push.maybe_tick") as tick:
            self.get(self.agent1, "/api/leads/summary/")
            self.assertEqual(tick.call_count, 1)
            jwt_client(self.agent1).get("/api/leads/summary/")
            self.assertEqual(tick.call_count, 2)
            APIClient().get("/api/leads/")                         # anonymous
            self.assertEqual(tick.call_count, 2)
            with override_settings(LEAD_REMINDERS_ENABLED=False):
                self.get(self.agent1, "/api/leads/summary/")
            self.assertEqual(tick.call_count, 2)

    def test_tick_cost_is_negligible(self):
        lead_push.reset_tick_gate()
        with mock.patch("leads.push.threading.Thread"):
            lead_push.maybe_tick()                          # opens the gate for a minute
            start = time.perf_counter()
            for _ in range(10000):
                lead_push.maybe_tick()
            per_call_us = (time.perf_counter() - start) / 10000 * 1e6
        self.assertLess(per_call_us, 20, f"{per_call_us:.2f} µs per request")


class ConcurrentReminderTests(TransactionTestCase):
    """Two overlapping runs send one reminder (conditional claim)."""

    def setUp(self):
        r_agent = Role.objects.create(name="Agent")
        self.agent = User.objects.create(mobile="9999000601", first_name="Asha", role=r_agent)
        self.lead = Lead.objects.create(name="Priya Fake", mobile="9999000602", assigned_to=self.agent,
                                        assigned_at=timezone.now(), created_by=self.agent, next_follow_up_at=NOW)

    @override_settings(LEAD_REMINDERS_ENABLED=True, LEAD_REMINDER_CATCHUP_HOURS=2, LEAD_REMINDER_LEAD_MINUTES=10)
    def test_two_runs_one_send(self):
        barrier = threading.Barrier(2)
        sender = mock.MagicMock()

        def run():
            try:
                barrier.wait(5)
                lead_push.send_due_reminders(NOW)
            finally:
                connection.close()

        with mock.patch(SENDER, sender):
            threads = [threading.Thread(target=run) for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)
        self.assertEqual(sender.call_count, 1)
