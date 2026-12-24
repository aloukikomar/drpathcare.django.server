"""Lead management tests (LEADS_SPEC.md §7). External calls (push, Exotel) are mocked."""
import itertools
from datetime import date, datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from django.core.cache import cache
from django.db import connection
from django.test import SimpleTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import serializers
from rest_framework.test import APITestCase

from bookings.models import Booking
from lab.models import LabTest, Package
from notifications.models import Enquiry
from users.models import Location, Patient, Role, User

from .constants import VIEW_KEYS
from .models import Lead, LeadActivity, LeadItem
from .services import follow_up_bounds, follow_up_state, log_activity, normalize_mobile

LIST_KEYS = {
    "id", "ref_id", "name", "mobile", "status", "source", "assigned_to", "city", "state",
    "pincode", "items_count", "items_preview", "estimated_value", "preferred_date",
    "preferred_time_slot", "next_follow_up_at", "follow_up_state", "last_activity_at",
    "last_note", "customer_id", "booking", "lost_reason", "created_by", "created_at",
    "permissions",
}
DETAIL_KEYS = LIST_KEYS | {
    "alt_mobile", "email", "gender", "age", "address_line", "location", "remarks",
    "lost_note", "lost_at", "converted_at", "converted_by", "enquiry_id", "customer",
    "items", "updated_at",
}
ACTIVITY_KEYS = {
    "id", "kind", "call_outcome", "notes", "from_status", "to_status", "follow_up_at",
    "meta", "user_str", "user_role", "created_at",
}

_mobiles = itertools.count(1)


def next_mobile():
    return f"98{next(_mobiles):08d}"


def iso(dt):
    return dt.isoformat()


# ==========================================================================
# Pure helpers
# ==========================================================================
class NormalizeMobileTests(SimpleTestCase):
    def test_valid_variants(self):
        for raw in ["+91 98765-43210", "09876543210", "919876543210", "9876543210", " 98765 43210 "]:
            self.assertEqual(normalize_mobile(raw), "9876543210", raw)

    def test_invalid(self):
        for raw in ["12345", "5876543210", "", None, "98765432101", "abc"]:
            with self.assertRaises(serializers.ValidationError) as cm:
                normalize_mobile(raw)
            self.assertEqual(cm.exception.detail["mobile"][0], "Enter a valid 10-digit Indian mobile number.")


class FollowUpBucketTests(SimpleTestCase):
    def lead(self, fu, status="new"):
        return SimpleNamespace(next_follow_up_at=fu, status=status)

    def test_bounds_just_before_ist_midnight(self):
        now = datetime(2026, 12, 8, 18, 29, 59, tzinfo=dt_timezone.utc)  # 23:59:59 IST, Dec 8
        b = follow_up_bounds(now)
        self.assertEqual(b.today_start, datetime(2026, 12, 7, 18, 30, tzinfo=dt_timezone.utc))
        self.assertEqual(b.tomorrow_start, datetime(2026, 12, 8, 18, 30, tzinfo=dt_timezone.utc))
        self.assertEqual(follow_up_state(self.lead(now - timedelta(seconds=1)), b), "overdue")
        self.assertEqual(follow_up_state(self.lead(now), b), "due_today")
        self.assertEqual(follow_up_state(self.lead(now + timedelta(milliseconds=500)), b), "due_today")
        self.assertEqual(follow_up_state(self.lead(b.tomorrow_start), b), "upcoming")
        self.assertEqual(follow_up_state(self.lead(None), b), "none")
        self.assertEqual(follow_up_state(self.lead(now - timedelta(hours=1), "lost"), b), "none")
        self.assertEqual(follow_up_state(self.lead(now + timedelta(days=3), "converted"), b), "none")

    def test_bounds_at_ist_midnight(self):
        now = datetime(2026, 12, 8, 18, 30, tzinfo=dt_timezone.utc)  # 00:00 IST, Dec 9
        b = follow_up_bounds(now)
        self.assertEqual(b.today_start, now)
        self.assertEqual(b.tomorrow_start, datetime(2026, 12, 9, 18, 30, tzinfo=dt_timezone.utc))
        self.assertEqual(follow_up_state(self.lead(datetime(2026, 12, 9, 10, 0, tzinfo=dt_timezone.utc)), b),
                         "due_today")


# ==========================================================================
# API fixtures
# ==========================================================================
@override_settings(LEADS_ALLOWED_USER_IDS=[])
class LeadAPITestBase(APITestCase):
    @classmethod
    def setUpTestData(cls):
        def role(name, view_all=False):
            return Role.objects.create(name=name, view_all=view_all)

        cls.r_admin = role("Admin", True)
        cls.r_sm = role("Super Manager", True)
        cls.r_mgr = role("Manager")
        cls.r_tl = role("Team Lead")
        cls.r_agent = role("Agent")
        cls.r_phlebo = role("Phlebo")
        cls.r_verifier = role("Verifier")

        def user(first, role=None, parent=None, mobile=None):
            return User.objects.create(
                mobile=mobile or next_mobile(), first_name=first, last_name="Test",
                role=role, parent=parent,
            )

        cls.admin = user("Admin", cls.r_admin)
        cls.sm = user("Super", cls.r_sm)
        cls.manager = user("Manager", cls.r_mgr)
        cls.tl = user("Tina", cls.r_tl, cls.manager)
        cls.agent1 = user("Ravi", cls.r_agent, cls.tl)
        cls.agent2 = user("Asha", cls.r_agent, cls.tl)
        cls.tl2 = user("Tom", cls.r_tl)
        cls.agent3 = user("Zed", cls.r_agent, cls.tl2)
        cls.phlebo = user("Phil", cls.r_phlebo)
        cls.verifier = user("Vera", cls.r_verifier)
        cls.customer = user("Cust", None, mobile="9000000001")

        cls.cbc = LabTest.objects.create(name="CBC", price=Decimal("400"), offer_price=Decimal("299"))
        cls.lipid = Package.objects.create(name="Lipid Profile", price=Decimal("1500"), offer_price=Decimal("1200"))
        cls.location = Location.objects.create(pincode="226001", city="Lucknow", state="Uttar Pradesh")

    def setUp(self):
        cache.clear()  # throttle counters
        p = mock.patch("notifications.signals.send_expo_push_notification")
        p.start()
        self.addCleanup(p.stop)

    # helpers ---------------------------------------------------------------
    def as_user(self, user):
        self.client.force_authenticate(user)
        return self.client

    def post(self, user, url, data=None):
        return self.as_user(user).post(url, data or {}, format="json")

    def patch(self, user, url, data):
        return self.as_user(user).patch(url, data, format="json")

    def get(self, user, url, params=None):
        return self.as_user(user).get(url, params or {})

    def make_lead(self, owner, mobile=None, **kw):
        lead = Lead.objects.create(
            name=kw.pop("name", "Lead Person"), mobile=mobile or next_mobile(),
            assigned_to=owner, assigned_at=timezone.now(), created_by=owner, **kw,
        )
        lead.ref_id = f"LD{lead.id:06d}"
        lead.save(update_fields=["ref_id"])
        return lead

    def make_booking(self, user, assignee, **kw):
        b = Booking.objects.create(user=user, **kw)
        b.assigned_users.add(assignee)
        return b

    def ids(self, resp):
        self.assertEqual(resp.status_code, 200, resp.content)
        return {r["id"] for r in resp.json()["results"]}


# ==========================================================================
# Access
# ==========================================================================
class AccessTests(LeadAPITestBase):
    def test_non_sales_roles_forbidden(self):
        for u in (self.phlebo, self.verifier, self.customer):
            r = self.get(u, "/api/leads/")
            self.assertEqual(r.status_code, 403, u)
            self.assertEqual(r.json()["detail"], "Leads are available to sales staff only.")
            self.assertEqual(self.post(u, "/api/leads/", {"name": "Xy", "mobile": "9876543210"}).status_code, 403)

    def test_unauthenticated(self):
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get("/api/leads/").status_code, 401)


# ==========================================================================
# Create
# ==========================================================================
class CreateTests(LeadAPITestBase):
    def test_create_minimal_normalises_mobile(self):
        r = self.post(self.agent1, "/api/leads/", {"name": "  Asha Verma ", "mobile": "+91 98765 43210"})
        self.assertEqual(r.status_code, 201, r.content)
        d = r.json()
        self.assertEqual(set(d.keys()), DETAIL_KEYS)
        self.assertEqual(d["mobile"], "9876543210")
        self.assertEqual(d["name"], "Asha Verma")
        self.assertEqual(d["ref_id"], f"LD{d['id']:06d}")
        self.assertEqual(d["status"], "new")
        self.assertEqual(d["source"], "other")
        self.assertEqual(d["assigned_to"], {"id": self.agent1.id, "name": "Ravi Test", "role": "Agent"})
        self.assertEqual(d["created_by"]["id"], self.agent1.id)
        self.assertEqual(d["follow_up_state"], "none")
        self.assertEqual(d["last_note"], "Created — Lead created")
        self.assertEqual(d["permissions"], {"can_edit": True, "can_assign": False, "can_delete": False,
                                            "can_convert": True, "can_view_mobile": True,
                                            "can_edit_mobile": True})
        acts = LeadActivity.objects.filter(lead_id=d["id"])
        self.assertEqual(acts.count(), 1)
        self.assertEqual(acts[0].kind, "created")
        self.assertEqual(acts[0].meta, {"source": "other"})
        self.assertIsNotNone(d["last_activity_at"])

    def test_validation_errors(self):
        r = self.post(self.agent1, "/api/leads/", {"name": "A", "mobile": "12345"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("name", r.json())
        self.assertEqual(r.json()["mobile"], ["Enter a valid 10-digit Indian mobile number."])
        r = self.post(self.agent1, "/api/leads/", {"name": "Abc", "mobile": "9876543210", "pincode": "12"})
        self.assertIn("pincode", r.json())
        r = self.post(self.agent1, "/api/leads/", {"name": "Abc", "mobile": "9876543210", "age": 130})
        self.assertIn("age", r.json())
        r = self.post(self.agent1, "/api/leads/", {"name": "Abc", "mobile": "9876543210",
                                                   "preferred_date": "2020-01-01"})
        self.assertIn("preferred_date", r.json())
        self.assertFalse(Lead.objects.exists())

    def test_full_payload_items_location_followup(self):
        fu = timezone.now() + timedelta(days=2)
        r = self.post(self.agent1, "/api/leads/", {
            "name": "Asha Verma", "mobile": "9876543210", "source": "inbound_call", "gender": "Female",
            "age": 34, "pincode": "226001", "city": "ignored", "state": "", "address_line": "12 Park Road",
            "preferred_time_slot": "7:00 AM - 8:00 AM", "next_follow_up_at": iso(fu), "email": None,
            "items": [{"product_type": "lab_test", "product_id": self.cbc.id},
                      {"product_type": "lab_package", "product_id": self.lipid.id},
                      {"product_type": "lab_test", "product_id": self.cbc.id}],
        })
        self.assertEqual(r.status_code, 201, r.content)
        d = r.json()
        self.assertEqual(d["city"], "Lucknow")
        self.assertEqual(d["state"], "Uttar Pradesh")
        self.assertEqual(d["location"], self.location.id)
        self.assertEqual(d["items_count"], 2)
        self.assertEqual(d["items_preview"], "CBC, Lipid Profile")
        self.assertEqual(d["estimated_value"], "1499.00")
        self.assertEqual(d["items"][0], {"id": d["items"][0]["id"], "product_type": "lab_test",
                                         "product_id": self.cbc.id, "name": "CBC", "price": "400.00",
                                         "offer_price": "299.00", "available": True})
        self.assertEqual(d["follow_up_state"], "upcoming")
        # follow-up rides on the created activity; no separate follow_up activity
        acts = list(LeadActivity.objects.filter(lead_id=d["id"]))
        self.assertEqual([a.kind for a in acts], ["created"])
        self.assertIsNotNone(acts[0].follow_up_at)

    def test_unknown_pincode_keeps_payload_city(self):
        r = self.post(self.agent1, "/api/leads/", {"name": "Abc", "mobile": "9876543210", "pincode": "110001",
                                                   "city": "Delhi", "state": "Delhi"})
        self.assertEqual(r.status_code, 201)
        self.assertEqual((r.json()["city"], r.json()["location"]), ("Delhi", None))

    def test_unknown_product(self):
        r = self.post(self.agent1, "/api/leads/", {"name": "Abc", "mobile": "9876543210",
                                                   "items": [{"product_type": "lab_test", "product_id": 999}]})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json(), {"items": ["Product lab_test #999 not found."]})

    def test_unavailable_item_uses_snapshot(self):
        test = LabTest.objects.create(name="Temp", price=Decimal("100"))
        r = self.post(self.agent1, "/api/leads/", {"name": "Abc", "mobile": "9876543210",
                                                   "items": [{"product_type": "lab_test", "product_id": test.id}]})
        lead_id = r.json()["id"]
        test.delete()
        d = self.get(self.agent1, f"/api/leads/{lead_id}/").json()
        self.assertEqual(d["items"][0]["available"], False)
        self.assertEqual(d["items"][0]["product_id"], None)
        self.assertEqual(d["items"][0]["price"], "100.00")

    def test_follow_up_in_past_day_rejected(self):
        r = self.post(self.agent1, "/api/leads/", {"name": "Abc", "mobile": "9876543210",
                                                   "next_follow_up_at": iso(timezone.now() - timedelta(days=2))})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json(), {"next_follow_up_at": ["Follow-up can't be in a past day."]})
        # earlier today is fine (it becomes overdue)
        b = follow_up_bounds()
        r = self.post(self.agent1, "/api/leads/", {"name": "Abc", "mobile": "9876543210",
                                                   "next_follow_up_at": iso(b.today_start)})
        self.assertEqual(r.status_code, 201, r.content)

    def test_duplicate_open_lead_409_visible(self):
        existing = self.make_lead(self.agent1, mobile="9876543210", name="Asha Verma", status="contacted")
        r = self.post(self.tl, "/api/leads/", {"name": "Other", "mobile": "09876543210"})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json(), {
            "code": "duplicate_open_lead",
            "detail": "An open lead already exists for this mobile.",
            "existing": {"id": existing.id, "ref_id": existing.ref_id, "name": "Asha Verma",
                         "status": "contacted",
                         "assigned_to": {"id": self.agent1.id, "name": "Ravi Test", "role": "Agent"},
                         "can_view": True},
        })

    def test_duplicate_hidden_from_requester(self):
        existing = self.make_lead(self.agent1, mobile="9876543210")
        r = self.post(self.agent2, "/api/leads/", {"name": "Other", "mobile": "9876543210"})
        self.assertEqual(r.status_code, 409)
        ex = r.json()["existing"]
        self.assertEqual((ex["id"], ex["can_view"], ex["ref_id"]), (None, False, existing.ref_id))
        self.assertEqual(ex["assigned_to"]["id"], self.agent1.id)

    def test_closed_leads_do_not_block(self):
        self.make_lead(self.agent1, mobile="9876543210", status="lost", lost_reason="other")
        self.make_lead(self.agent1, mobile="9876543210", status="converted")
        r = self.post(self.agent1, "/api/leads/", {"name": "Abc", "mobile": "9876543210"})
        self.assertEqual(r.status_code, 201)

    def test_duplicate_race_integrity_error_409(self):
        self.make_lead(self.agent1, mobile="9876543210")
        with mock.patch("leads.views.raise_if_duplicate"):
            r = self.post(self.agent1, "/api/leads/", {"name": "Abc", "mobile": "9876543210"})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["code"], "duplicate_open_lead")
        self.assertEqual(Lead.objects.count(), 1)

    def test_customer_autolink_never_staff(self):
        r = self.post(self.agent1, "/api/leads/", {"name": "Cust", "mobile": "+919000000001"})
        self.assertEqual(r.json()["customer_id"], self.customer.id)
        self.assertEqual(r.json()["customer"], {"id": self.customer.id, "name": "Cust Test",
                                                "mobile": "9000000001"})
        r = self.post(self.agent1, "/api/leads/", {"name": "Staff", "mobile": self.agent2.mobile})
        self.assertIsNone(r.json()["customer_id"])

    def test_assigned_to_rules(self):
        r = self.post(self.agent1, "/api/leads/", {"name": "Abc", "mobile": next_mobile(),
                                                   "assigned_to": self.agent2.id})
        self.assertEqual(r.json(), {"assigned_to": ["Agents can only create leads for themselves."]})
        r = self.post(self.agent1, "/api/leads/", {"name": "Abc", "mobile": next_mobile(),
                                                   "assigned_to": self.agent1.id})
        self.assertEqual(r.status_code, 201)
        r = self.post(self.tl, "/api/leads/", {"name": "Abc", "mobile": next_mobile(),
                                               "assigned_to": self.agent2.id})
        self.assertEqual(r.json()["assigned_to"]["id"], self.agent2.id)
        r = self.post(self.tl, "/api/leads/", {"name": "Abc", "mobile": next_mobile(),
                                               "assigned_to": self.agent3.id})
        self.assertEqual(r.json(), {"assigned_to": ["You can't assign leads to this user."]})
        r = self.post(self.admin, "/api/leads/", {"name": "Abc", "mobile": next_mobile(),
                                                  "assigned_to": self.phlebo.id})
        self.assertEqual(r.status_code, 400)
        r = self.post(self.admin, "/api/leads/", {"name": "Abc", "mobile": next_mobile(),
                                                  "assigned_to": self.agent3.id})
        self.assertEqual(r.status_code, 201)


# ==========================================================================
# Visibility + list
# ==========================================================================
class VisibilityTests(LeadAPITestBase):
    def setUp(self):
        super().setUp()
        self.l1 = self.make_lead(self.agent1)
        self.l2 = self.make_lead(self.agent2)
        self.l3 = self.make_lead(self.agent3)
        self.ltl = self.make_lead(self.tl)

    def test_visibility_by_role(self):
        self.assertEqual(self.ids(self.get(self.agent1, "/api/leads/")), {self.l1.id})
        self.assertEqual(self.ids(self.get(self.tl, "/api/leads/")), {self.l1.id, self.l2.id, self.ltl.id})
        self.assertEqual(self.ids(self.get(self.manager, "/api/leads/")), {self.l1.id, self.l2.id, self.ltl.id})
        everyone = {self.l1.id, self.l2.id, self.l3.id, self.ltl.id}
        self.assertEqual(self.ids(self.get(self.admin, "/api/leads/")), everyone)
        self.assertEqual(self.ids(self.get(self.sm, "/api/leads/")), everyone)

    def test_object_endpoints_404_outside_visibility(self):
        self.assertEqual(self.get(self.agent2, f"/api/leads/{self.l1.id}/").status_code, 404)
        self.assertEqual(self.patch(self.agent2, f"/api/leads/{self.l1.id}/", {"name": "Hack"}).status_code, 404)
        self.assertEqual(self.post(self.agent2, f"/api/leads/{self.l1.id}/activities/",
                                   {"kind": "note", "notes": "x"}).status_code, 404)
        self.assertEqual(self.get(self.tl, f"/api/leads/{self.l1.id}/").status_code, 200)

    def test_staff_scope(self):
        r = self.get(self.tl, "/api/leads/", {"staff_id": self.agent1.id, "scope": "self"})
        self.assertEqual(self.ids(r), {self.l1.id})
        r = self.get(self.tl, "/api/leads/", {"staff_id": self.tl.id, "scope": "team"})
        self.assertEqual(self.ids(r), {self.l1.id, self.l2.id, self.ltl.id})
        self.assertEqual(self.get(self.tl, "/api/leads/", {"staff_id": self.agent3.id}).status_code, 403)
        self.assertEqual(self.get(self.tl, "/api/leads/", {"staff_id": "x"}).status_code, 400)
        self.assertEqual(self.get(self.tl, "/api/leads/", {"scope": "bogus"}).status_code, 400)
        r = self.get(self.admin, "/api/leads/", {"staff_id": self.tl2.id, "scope": "team"})
        self.assertEqual(self.ids(r), {self.l3.id})


class ListTests(LeadAPITestBase):
    def setUp(self):
        super().setUp()
        b = follow_up_bounds()
        now = timezone.now()
        mk = self.make_lead
        self.overdue = mk(self.agent1, name="Overdue", next_follow_up_at=now - timedelta(hours=1), source="whatsapp")
        self.today = mk(self.agent1, name="Today", status="contacted",
                        next_follow_up_at=now + (b.tomorrow_start - now) / 2)
        self.upcoming = mk(self.agent1, name="Upcoming", status="interested",
                           next_follow_up_at=b.tomorrow_start + timedelta(hours=3))
        self.upcoming2 = mk(self.agent1, name="Later", next_follow_up_at=b.tomorrow_start + timedelta(days=3))
        self.none = mk(self.agent1, name="Nofollow")
        self.converted = mk(self.agent1, name="Conv", status="converted")
        self.lost = mk(self.agent1, name="Lostone", status="lost", lost_reason="price_high",
                       next_follow_up_at=None)

    def view(self, v, **params):
        return self.ids(self.get(self.agent1, "/api/leads/", {"view": v, **params}))

    def test_view_buckets(self):
        self.assertEqual(self.view("open"), {self.overdue.id, self.today.id, self.upcoming.id,
                                             self.upcoming2.id, self.none.id})
        self.assertEqual(self.view("follow_ups"), {self.overdue.id, self.today.id})
        self.assertEqual(self.view("overdue"), {self.overdue.id})
        self.assertEqual(self.view("due_today"), {self.today.id})
        self.assertEqual(self.view("upcoming"), {self.upcoming.id, self.upcoming2.id})
        self.assertEqual(self.view("no_follow_up"), {self.none.id})
        self.assertEqual(self.view("converted"), {self.converted.id})
        self.assertEqual(self.view("lost"), {self.lost.id})
        self.assertEqual(len(self.view("all")), 7)
        # default view = open
        self.assertEqual(self.ids(self.get(self.agent1, "/api/leads/")), self.view("open"))
        r = self.get(self.agent1, "/api/leads/", {"view": "nope"})
        self.assertEqual((r.status_code, r.json()), (400, {"view": ["Invalid view."]}))

    def test_follow_up_state_in_rows(self):
        rows = {r["id"]: r for r in self.get(self.agent1, "/api/leads/", {"view": "all"}).json()["results"]}
        self.assertEqual(rows[self.overdue.id]["follow_up_state"], "overdue")
        self.assertEqual(rows[self.today.id]["follow_up_state"], "due_today")
        self.assertEqual(rows[self.upcoming.id]["follow_up_state"], "upcoming")
        self.assertEqual(rows[self.none.id]["follow_up_state"], "none")
        self.assertEqual(rows[self.lost.id]["follow_up_state"], "none")
        self.assertEqual(set(rows[self.none.id].keys()), LIST_KEYS)

    def test_status_filter_comma_list(self):
        self.assertEqual(self.view("all", status="contacted,interested"), {self.today.id, self.upcoming.id})
        self.assertEqual(self.view("open", status="lost"), set())
        self.assertEqual(self.get(self.agent1, "/api/leads/", {"status": "weird"}).status_code, 400)

    def test_source_city_search(self):
        self.assertEqual(self.view("all", source="whatsapp"), {self.overdue.id})
        Lead.objects.filter(pk=self.none.pk).update(city="Lucknow", state="Uttar Pradesh")
        self.assertEqual(self.view("all", city="LUCKNOW"), {self.none.id})
        self.assertEqual(self.view("all", state="uttar pradesh"), {self.none.id})
        self.assertEqual(self.view("all", search="nofol"), {self.none.id})
        self.assertEqual(self.view("all", search=self.lost.ref_id), {self.lost.id})
        self.assertEqual(self.view("all", search=self.today.mobile[-6:]), {self.today.id})

    def test_created_range_ist_boundary(self):
        # 23:59 IST on Nov 7 vs 00:01 IST on Nov 8
        Lead.objects.filter(pk=self.none.pk).update(created_at=datetime(2026, 11, 7, 18, 29, tzinfo=dt_timezone.utc))
        Lead.objects.filter(pk=self.lost.pk).update(created_at=datetime(2026, 11, 7, 18, 31, tzinfo=dt_timezone.utc))
        self.assertEqual(self.view("all", created_from="2026-11-08", created_to="2026-11-08"), {self.lost.id})
        self.assertEqual(self.view("all", created_from="2026-11-07", created_to="2026-11-07"), {self.none.id})
        self.assertEqual(self.get(self.agent1, "/api/leads/", {"created_from": "2026-11-08"}).status_code, 400)
        self.assertEqual(self.get(self.agent1, "/api/leads/", {"created_from": "08-12-2026",
                                                               "created_to": "2026-11-08"}).status_code, 400)

    def test_ordering(self):
        def names(params):
            return [r["name"] for r in self.get(self.agent1, "/api/leads/", params).json()["results"]]

        # follow-up views default to next_follow_up_at asc
        self.assertEqual(names({"view": "follow_ups"}), ["Overdue", "Today"])
        self.assertEqual(names({"view": "upcoming"}), ["Upcoming", "Later"])
        # nulls last in both directions
        asc = names({"view": "open", "ordering": "next_follow_up_at"})
        self.assertEqual(asc, ["Overdue", "Today", "Upcoming", "Later", "Nofollow"])
        desc = names({"view": "open", "ordering": "-next_follow_up_at"})
        self.assertEqual(desc, ["Later", "Upcoming", "Today", "Overdue", "Nofollow"])
        self.assertEqual(names({"view": "open", "ordering": "name"}),
                         ["Later", "Nofollow", "Overdue", "Today", "Upcoming"])
        # unknown field ignored -> default -created_at
        self.assertEqual(names({"view": "open", "ordering": "mobile"})[0], "Nofollow")

    def test_summary_matches_list_counts(self):
        for params in ({}, {"source": "whatsapp"}, {"search": "o"}):
            summary = self.get(self.agent1, "/api/leads/summary/", params).json()
            self.assertEqual(set(summary.keys()), set(VIEW_KEYS))
            for key in VIEW_KEYS:
                count = self.get(self.agent1, "/api/leads/", {"view": key, **params}).json()["count"]
                self.assertEqual(summary[key], count, (key, params))
        s = self.get(self.agent1, "/api/leads/summary/").json()
        self.assertEqual(s, {"open": 5, "follow_ups": 2, "overdue": 1, "due_today": 1, "upcoming": 2,
                             "no_follow_up": 1, "converted": 1, "lost": 1, "all": 7})

    def test_locations(self):
        Lead.objects.filter(pk=self.none.pk).update(city="Lucknow", state="Uttar Pradesh")
        Lead.objects.filter(pk=self.lost.pk).update(city="lucknow ", state="uttar pradesh")
        Lead.objects.filter(pk=self.today.pk).update(city="Kanpur", state="Uttar Pradesh")
        r = self.get(self.agent1, "/api/leads/locations/", {"city": "Kanpur", "view": "all"}).json()
        self.assertEqual(r, {
            "states": [{"state": "UTTAR PRADESH", "count": 3}],
            "cities": [{"city": "KANPUR", "state": "UTTAR PRADESH", "count": 1},
                       {"city": "LUCKNOW", "state": "UTTAR PRADESH", "count": 2}],
        })
        # view applies too (the lost lead drops out of "open")
        r = self.get(self.agent1, "/api/leads/locations/", {"view": "open"}).json()
        self.assertEqual(r["states"], [{"state": "UTTAR PRADESH", "count": 2}])

    def test_last_note(self):
        log_activity(self.none, self.agent1, "call", call_outcome="no_answer", notes="will try evening")
        rows = {r["id"]: r for r in self.get(self.agent1, "/api/leads/", {"view": "all"}).json()["results"]}
        self.assertEqual(rows[self.none.id]["last_note"], "Call · No answer — will try evening")
        self.assertEqual(rows[self.overdue.id]["last_note"], "")
        log_activity(self.none, self.agent1, "note", notes="x" * 300)
        row = self.get(self.agent1, f"/api/leads/{self.none.id}/").json()
        self.assertEqual(len(row["last_note"]), 120)


class ListQueryCountTests(LeadAPITestBase):
    def seed(self, n):
        for i in range(n):
            lead = self.make_lead(self.agent1, name=f"L{i}", next_follow_up_at=timezone.now() + timedelta(days=2))
            LeadItem.objects.create(lead=lead, product_type="lab_test", lab_test=self.cbc, name="CBC",
                                    price=400, offer_price=299)
            LeadItem.objects.create(lead=lead, product_type="lab_package", package=self.lipid,
                                    name="Lipid Profile", price=1500, offer_price=1200)
            log_activity(lead, self.agent1, "call", call_outcome="busy")
            if i % 2:
                lead.customer = self.customer
                lead.save(update_fields=["customer"])

    def count_queries(self, user):
        self.as_user(user)
        with CaptureQueriesContext(connection) as ctx:
            r = self.client.get("/api/leads/", {"page_size": 25, "view": "all"})
        self.assertEqual(r.status_code, 200)
        return len(ctx.captured_queries), len(r.json()["results"])

    def test_no_n_plus_one(self):
        self.seed(5)
        q5, n5 = self.count_queries(self.tl)
        self.seed(20)
        q25, n25 = self.count_queries(self.tl)
        self.assertEqual((n5, n25), (5, 25))
        self.assertEqual(q5, q25)
        self.assertLessEqual(q25, 8)
        q_admin, _ = self.count_queries(self.admin)
        self.assertLessEqual(q_admin, 8)


# ==========================================================================
# PATCH / DELETE
# ==========================================================================
class EditTests(LeadAPITestBase):
    def setUp(self):
        super().setUp()
        self.lead = self.make_lead(self.agent1, name="Asha", mobile="9876543210")

    def url(self, lead=None):
        return f"/api/leads/{(lead or self.lead).id}/"

    def test_patch_logs_changed_fields(self):
        r = self.patch(self.agent1, self.url(), {"name": "Asha Verma", "remarks": "weekend",
                                                 "pincode": "226001"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["city"], "Lucknow")
        act = LeadActivity.objects.get(lead=self.lead, kind="edit")
        self.assertEqual(set(act.meta["changed"]), {"name", "remarks", "pincode", "city", "state", "location"})
        # nothing changed -> no new activity
        self.patch(self.agent1, self.url(), {"name": "Asha Verma"})
        self.assertEqual(LeadActivity.objects.filter(lead=self.lead, kind="edit").count(), 1)

    def test_patch_items(self):
        r = self.patch(self.agent1, self.url(), {"items": [{"product_type": "lab_test", "product_id": self.cbc.id}]})
        self.assertEqual(r.json()["estimated_value"], "299.00")
        self.assertEqual(LeadActivity.objects.get(lead=self.lead, kind="edit").meta, {"changed": ["items"]})
        r = self.patch(self.agent1, self.url(), {"items": []})
        self.assertEqual((r.json()["items_count"], r.json()["estimated_value"]), (0, "0.00"))

    def test_patch_rejects_dedicated_fields(self):
        for field, value in (("status", "lost"), ("assigned_to", self.agent2.id),
                             ("next_follow_up_at", None), ("booking", None), ("customer", None)):
            r = self.patch(self.agent1, self.url(), {field: value})
            self.assertEqual(r.status_code, 400)
            self.assertEqual(r.json(), {field: ["Use the dedicated action to change this."]})

    def test_put_not_allowed(self):
        r = self.as_user(self.agent1).put(self.url(), {"name": "X", "mobile": "9876543210"}, format="json")
        self.assertEqual(r.status_code, 405)

    def test_closed_lead_guard(self):
        self.lead.status = "lost"
        self.lead.save()
        r = self.patch(self.agent1, self.url(), {"name": "New"})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json(), {"code": "lead_closed",
                                    "detail": "This lead is closed. Reopen it to make changes."})
        self.lead.status = "converted"
        self.lead.save()
        r = self.patch(self.agent1, self.url(), {"name": "New"})
        self.assertEqual(r.json()["detail"], "Converted leads can't be changed.")

    def test_mobile_change_dup_and_relink(self):
        other = self.make_lead(self.agent2, mobile="9123456789")
        r = self.patch(self.agent1, self.url(), {"mobile": "9123456789"})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["existing"]["ref_id"], other.ref_id)
        r = self.patch(self.agent1, self.url(), {"mobile": "9000000001"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["customer_id"], self.customer.id)
        r = self.patch(self.agent1, self.url(), {"mobile": "9876543210"})
        self.assertIsNone(r.json()["customer_id"])

    def test_delete_admin_only(self):
        for u in (self.agent1, self.tl, self.sm):
            self.assertEqual(self.as_user(u).delete(self.url()).status_code, 403)
        log_activity(self.lead, self.agent1, "note", notes="x")
        self.assertEqual(self.as_user(self.admin).delete(self.url()).status_code, 204)
        self.assertFalse(Lead.objects.exists())
        self.assertFalse(LeadActivity.objects.exists())

    def test_detail_permissions(self):
        p = self.get(self.tl, self.url()).json()["permissions"]
        self.assertEqual(p, {"can_edit": True, "can_assign": True, "can_delete": False, "can_convert": True,
                             "can_view_mobile": False, "can_edit_mobile": False})
        p = self.get(self.admin, self.url()).json()["permissions"]
        self.assertTrue(p["can_delete"])


# ==========================================================================
# Activities
# ==========================================================================
class ActivityTests(LeadAPITestBase):
    def setUp(self):
        super().setUp()
        self.lead = self.make_lead(self.agent1)
        self.url = f"/api/leads/{self.lead.id}/activities/"

    def test_connected_call_moves_new_to_contacted(self):
        r = self.post(self.agent1, self.url, {"kind": "call", "call_outcome": "connected", "notes": "ok"})
        self.assertEqual(r.status_code, 201, r.content)
        body = r.json()
        self.assertEqual(set(body.keys()), {"activity", "lead"})
        self.assertEqual(set(body["activity"].keys()), ACTIVITY_KEYS)
        self.assertEqual((body["activity"]["from_status"], body["activity"]["to_status"]), ("new", "contacted"))
        self.assertEqual(body["activity"]["user_str"], "Ravi Test")
        self.assertEqual(body["activity"]["user_role"], "Agent")
        self.assertEqual(body["lead"]["status"], "contacted")
        self.assertEqual(body["lead"]["last_note"], "Call · Connected — ok")
        self.assertEqual(LeadActivity.objects.filter(lead=self.lead).count(), 1)
        # explicit status wins over the auto rule
        lead2 = self.make_lead(self.agent1)
        r = self.post(self.agent1, f"/api/leads/{lead2.id}/activities/",
                      {"kind": "call", "call_outcome": "connected", "status": "interested"})
        self.assertEqual(r.json()["lead"]["status"], "interested")

    def test_non_connected_call_keeps_status(self):
        r = self.post(self.agent1, self.url, {"kind": "call", "call_outcome": "no_answer"})
        self.assertEqual(r.json()["lead"]["status"], "new")
        self.assertEqual(r.json()["activity"]["to_status"], "")

    def test_validation(self):
        self.assertIn("call_outcome", self.post(self.agent1, self.url, {"kind": "call"}).json())
        self.assertIn("notes", self.post(self.agent1, self.url, {"kind": "note", "notes": "  "}).json())
        self.assertIn("next_follow_up_at", self.post(self.agent1, self.url, {"kind": "follow_up"}).json())
        self.assertIn("kind", self.post(self.agent1, self.url, {"kind": "lost"}).json())
        r = self.post(self.agent1, self.url, {"kind": "note", "notes": "x", "status": "converted"})
        self.assertEqual(r.json(), {"status": ["Use the convert action to convert a lead."]})
        r = self.post(self.agent1, self.url, {"kind": "note", "notes": "x", "status": "lost"})
        self.assertEqual(r.status_code, 400)
        self.assertFalse(LeadActivity.objects.exists())

    def test_follow_up_set_clear_unchanged(self):
        fu = timezone.now() + timedelta(days=1)
        r = self.post(self.agent1, self.url, {"kind": "follow_up", "next_follow_up_at": iso(fu)})
        self.assertEqual(r.status_code, 201)
        self.lead.refresh_from_db()
        self.assertEqual(self.lead.next_follow_up_at, fu)
        self.assertIsNotNone(r.json()["activity"]["follow_up_at"])
        # absent key = unchanged
        self.post(self.agent1, self.url, {"kind": "note", "notes": "hi"})
        self.lead.refresh_from_db()
        self.assertEqual(self.lead.next_follow_up_at, fu)
        # null = clear
        r = self.post(self.agent1, self.url, {"kind": "call", "call_outcome": "busy", "next_follow_up_at": None})
        self.assertEqual(r.json()["activity"]["meta"], {"cleared_follow_up": True})
        self.lead.refresh_from_db()
        self.assertIsNone(self.lead.next_follow_up_at)
        self.assertEqual(self.lead.last_activity_at, LeadActivity.objects.order_by("-id")[0].created_at)
        r = self.post(self.agent1, self.url, {"kind": "follow_up",
                                              "next_follow_up_at": iso(timezone.now() - timedelta(days=3))})
        self.assertEqual(r.json(), {"next_follow_up_at": ["Follow-up can't be in a past day."]})

    def test_closed_lead_only_notes(self):
        self.lead.status = "lost"
        self.lead.save()
        r = self.post(self.agent1, self.url, {"kind": "note", "notes": "still not interested"})
        self.assertEqual(r.status_code, 201)
        for payload in ({"kind": "call", "call_outcome": "busy"},
                        {"kind": "note", "notes": "x", "status": "new"},
                        {"kind": "note", "notes": "x", "next_follow_up_at": None}):
            r = self.post(self.agent1, self.url, payload)
            self.assertEqual(r.status_code, 400, payload)
            self.assertEqual(r.json()["code"], "lead_closed")

    def test_list_activities_paginated_newest_first(self):
        for i in range(12):
            log_activity(self.lead, self.agent1, "note", notes=f"n{i}")
        r = self.get(self.agent1, self.url).json()
        self.assertEqual(r["count"], 12)
        self.assertEqual(len(r["results"]), 10)
        self.assertEqual(r["results"][0]["notes"], "n11")
        r = self.get(self.agent1, self.url, {"page_size": 100}).json()
        self.assertEqual(len(r["results"]), 12)


# ==========================================================================
# Status + assign
# ==========================================================================
class StatusTests(LeadAPITestBase):
    def setUp(self):
        super().setUp()
        self.lead = self.make_lead(self.agent1, mobile="9876543210",
                                   next_follow_up_at=timezone.now() + timedelta(days=1))
        self.url = f"/api/leads/{self.lead.id}/status/"

    def test_open_to_open(self):
        r = self.post(self.agent1, self.url, {"status": "interested", "notes": "keen"})
        self.assertEqual(r.json()["status"], "interested")
        act = LeadActivity.objects.get(lead=self.lead)
        self.assertEqual((act.kind, act.from_status, act.to_status, act.notes),
                         ("status_change", "new", "interested", "keen"))
        r = self.post(self.agent1, self.url, {"status": "interested"})
        self.assertEqual(r.json(), {"status": ["Lead is already in this status."]})

    def test_lost_requires_reason_and_clears_follow_up(self):
        r = self.post(self.agent1, self.url, {"status": "lost"})
        self.assertEqual(r.json(), {"lost_reason": ["This field is required."]})
        r = self.post(self.agent1, self.url, {"status": "lost", "lost_reason": "price_high",
                                              "lost_note": "Found cheaper lab"})
        d = r.json()
        self.assertEqual((d["status"], d["lost_reason"], d["lost_note"]), ("lost", "price_high", "Found cheaper lab"))
        self.assertIsNone(d["next_follow_up_at"])
        self.assertIsNotNone(d["lost_at"])
        act = LeadActivity.objects.get(lead=self.lead)
        self.assertEqual((act.kind, act.notes, act.meta), ("lost", "Found cheaper lab", {"lost_reason": "price_high"}))

    def test_converted_rejected(self):
        r = self.post(self.agent1, self.url, {"status": "converted"})
        self.assertEqual(r.json(), {"status": ["Use the convert action to convert a lead."]})
        self.lead.status = "converted"
        self.lead.save()
        r = self.post(self.agent1, self.url, {"status": "new"})
        self.assertEqual(r.json()["code"], "lead_closed")

    def test_reopen(self):
        self.post(self.agent1, self.url, {"status": "lost", "lost_reason": "other"})
        r = self.post(self.agent1, self.url, {"status": "contacted", "notes": "called back"})
        d = r.json()
        self.assertEqual((d["status"], d["lost_reason"], d["lost_note"], d["lost_at"]), ("contacted", "", "", None))
        self.assertEqual(LeadActivity.objects.filter(lead=self.lead).order_by("-id")[0].kind, "reopened")

    def test_reopen_blocked_by_other_open_lead(self):
        self.post(self.agent1, self.url, {"status": "lost", "lost_reason": "other"})
        other = self.make_lead(self.agent2, mobile="9876543210")
        r = self.post(self.agent1, self.url, {"status": "new"})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["existing"]["ref_id"], other.ref_id)
        self.lead.refresh_from_db()
        self.assertEqual(self.lead.status, "lost")


class AssignTests(LeadAPITestBase):
    def setUp(self):
        super().setUp()
        self.lead = self.make_lead(self.agent1)
        self.url = f"/api/leads/{self.lead.id}/assign/"

    def test_agent_cannot_assign(self):
        self.assertEqual(self.post(self.agent1, self.url, {"assigned_to": self.agent1.id}).status_code, 403)

    def test_team_lead_assigns_within_team(self):
        r = self.post(self.tl, self.url, {"assigned_to": self.agent2.id, "notes": "Covering"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["assigned_to"]["id"], self.agent2.id)
        act = LeadActivity.objects.get(lead=self.lead)
        self.assertEqual(act.kind, "assignment")
        self.assertEqual(act.meta, {"from_user": {"id": self.agent1.id, "name": "Ravi Test"},
                                    "to_user": {"id": self.agent2.id, "name": "Asha Test"}})
        r = self.post(self.tl, self.url, {"assigned_to": self.agent3.id})
        self.assertEqual(r.json(), {"assigned_to": ["You can't assign leads to this user."]})

    def test_same_assignee_noop(self):
        r = self.post(self.tl, self.url, {"assigned_to": self.agent1.id})
        self.assertEqual(r.status_code, 200)
        self.assertFalse(LeadActivity.objects.exists())

    def test_closed_lead(self):
        self.lead.status = "lost"
        self.lead.save()
        r = self.post(self.admin, self.url, {"assigned_to": self.agent3.id})
        self.assertEqual(r.json()["code"], "lead_closed")


# ==========================================================================
# Conversion
# ==========================================================================
class ConversionTests(LeadAPITestBase):
    def setUp(self):
        super().setUp()
        self.lead = self.make_lead(self.agent1, name="Asha Verma", mobile="9876543210", gender="Female",
                                   age=34, next_follow_up_at=timezone.now() + timedelta(days=1))

    def prep(self, user=None, data=None):
        return self.post(user or self.agent1, f"/api/leads/{self.lead.id}/prepare-conversion/", data)

    def convert(self, data, user=None):
        return self.post(user or self.agent1, f"/api/leads/{self.lead.id}/convert/", data)

    def test_prepare_creates_customer_and_patient_idempotent(self):
        r = self.prep()
        self.assertEqual(r.status_code, 200, r.content)
        d = r.json()
        self.assertTrue(d["created_customer"])
        self.assertEqual(d["customer"]["mobile"], "9876543210")
        self.assertEqual((d["customer"]["first_name"], d["customer"]["last_name"]), ("Asha", "Verma"))
        self.assertEqual(d["customer"]["gender"], "Female")
        self.assertEqual(d["patient"]["first_name"], "Asha")
        self.assertEqual(d["lead"]["customer_id"], d["customer"]["id"])
        self.assertEqual(d["lead"]["status"], "new")
        self.assertIsNone(User.objects.get(id=d["customer"]["id"]).role_id)
        r2 = self.prep().json()
        self.assertFalse(r2["created_customer"])
        self.assertEqual((r2["customer"]["id"], r2["patient"]["id"]), (d["customer"]["id"], d["patient"]["id"]))

    def test_prepare_existing_customer_without_patient(self):
        Patient.objects.filter(user=self.customer).delete()
        Lead.objects.filter(pk=self.lead.pk).update(mobile="9000000001")
        d = self.prep().json()
        self.assertFalse(d["created_customer"])
        self.assertEqual(d["customer"]["id"], self.customer.id)
        self.assertEqual(Patient.objects.get(user=self.customer).id, d["patient"]["id"])

    def test_prepare_rejects_staff_mobile_and_closed(self):
        Lead.objects.filter(pk=self.lead.pk).update(mobile=self.agent2.mobile)
        r = self.prep()
        self.assertEqual(r.json(), {"mobile": ["This mobile belongs to a staff account."]})
        Lead.objects.filter(pk=self.lead.pk).update(status="lost")
        self.assertEqual(self.prep().json()["code"], "lead_closed")

    def setup_customer_booking(self, **kw):
        self.prep()
        self.lead.refresh_from_db()
        return self.make_booking(self.lead.customer, self.agent1, **kw)

    def test_convert_by_id(self):
        booking = self.setup_customer_booking()
        r = self.convert({"booking_id": str(booking.id)})
        self.assertEqual(r.status_code, 200, r.content)
        d = r.json()
        self.assertEqual(d["status"], "converted")
        self.assertEqual(d["booking"], {"id": str(booking.id), "ref_id": booking.ref_id})
        self.assertIsNone(d["next_follow_up_at"])
        self.assertEqual(d["converted_by"]["id"], self.agent1.id)
        self.assertIsNotNone(d["converted_at"])
        self.assertEqual(d["permissions"]["can_convert"], False)
        act = LeadActivity.objects.get(lead=self.lead, kind="converted")
        self.assertEqual(act.meta, {"booking_id": str(booking.id), "booking_ref": booking.ref_id})
        self.assertEqual((act.from_status, act.to_status), ("new", "converted"))
        # idempotent with the same booking
        r = self.convert({"booking_ref": booking.ref_id})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(LeadActivity.objects.filter(lead=self.lead, kind="converted").count(), 1)
        # a different booking -> closed
        other = self.make_booking(self.lead.customer, self.agent1)
        self.assertEqual(self.convert({"booking_id": str(other.id)}).json()["code"], "lead_closed")

    def test_convert_by_ref_case_insensitive(self):
        booking = self.setup_customer_booking()
        r = self.convert({"booking_ref": booking.ref_id.upper()})
        self.assertEqual(r.json()["status"], "converted")

    def test_convert_payload_rules(self):
        booking = self.setup_customer_booking()
        self.assertEqual(self.convert({}).status_code, 400)
        self.assertEqual(self.convert({"booking_id": str(booking.id), "booking_ref": "x"}).status_code, 400)
        self.assertEqual(self.convert({"booking_id": "not-a-uuid"}).json(), {"booking": ["Booking not found."]})

    def test_convert_booking_must_be_visible(self):
        self.prep()
        self.lead.refresh_from_db()
        booking = self.make_booking(self.lead.customer, self.agent3)
        r = self.convert({"booking_id": str(booking.id)})
        self.assertEqual(r.json(), {"booking": ["Booking not found."]})
        # admin sees every booking
        r = self.convert({"booking_id": str(booking.id)}, user=self.admin)
        self.assertEqual(r.status_code, 200)

    def test_convert_cancelled(self):
        booking = self.setup_customer_booking(status="cancelled")
        r = self.convert({"booking_id": str(booking.id)})
        self.assertEqual(r.json(), {"booking": ["Cancelled bookings can't be linked."]})

    def test_convert_mismatch(self):
        self.prep()
        booking = self.make_booking(self.customer, self.agent1)
        r = self.convert({"booking_id": str(booking.id)})
        self.assertEqual(r.json(), {"code": "booking_mismatch",
                                    "detail": "This booking belongs to a different customer."})

    def test_convert_links_customer_by_mobile(self):
        cust = User.objects.create(mobile="919876543210", first_name="Asha")
        booking = self.make_booking(cust, self.agent1)
        self.assertIsNone(self.lead.customer_id)
        r = self.convert({"booking_id": str(booking.id)})
        self.assertEqual(r.json()["customer_id"], cust.id)

    def test_convert_already_linked(self):
        booking = self.setup_customer_booking()
        other = self.make_lead(self.agent1, status="converted", booking=booking)
        r = self.convert({"booking_id": str(booking.id)})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json(), {"code": "booking_already_linked",
                                    "detail": f"Booking is already linked to lead {other.ref_id}."})

    def test_link_booking_on_lost_lead_closed(self):
        booking = self.setup_customer_booking()
        Lead.objects.filter(pk=self.lead.pk).update(status="lost")
        self.assertEqual(self.convert({"booking_id": str(booking.id)}).json()["code"], "lead_closed")


# ==========================================================================
# check-mobile / assignable-staff / from-enquiry / call
# ==========================================================================
class CheckMobileTests(LeadAPITestBase):
    def test_invalid(self):
        r = self.get(self.agent1, "/api/leads/check-mobile/", {"mobile": "123"}).json()
        self.assertEqual(r, {"mobile": "123", "valid": False, "open_lead": None, "customer": None,
                             "closed_leads_count": 0})

    def test_open_lead_customer_closed_count(self):
        lead = self.make_lead(self.agent2, mobile="9000000001", status="contacted")
        self.make_lead(self.agent1, mobile="9000000001", status="lost")
        self.make_booking(self.customer, self.agent1)
        r = self.get(self.agent1, "/api/leads/check-mobile/", {"mobile": "+91 90000 00001"}).json()
        self.assertEqual(r["mobile"], "9000000001")
        self.assertTrue(r["valid"])
        self.assertEqual(r["open_lead"]["can_view"], False)
        self.assertIsNone(r["open_lead"]["id"])
        self.assertEqual(r["customer"], {"id": self.customer.id, "name": "Cust Test", "bookings_count": 1})
        self.assertEqual(r["closed_leads_count"], 1)
        r = self.get(self.tl, "/api/leads/check-mobile/", {"mobile": "9000000001"}).json()
        self.assertEqual((r["open_lead"]["id"], r["open_lead"]["can_view"]), (lead.id, True))
        r = self.get(self.tl, "/api/leads/check-mobile/", {"mobile": "9000000001", "exclude": lead.id}).json()
        self.assertIsNone(r["open_lead"])


class AssignableStaffTests(LeadAPITestBase):
    def names(self, user, params=None):
        return [r["id"] for r in self.get(user, "/api/leads/assignable-staff/", params).json()["results"]]

    def test_scopes(self):
        self.assertEqual(self.names(self.agent1), [self.agent1.id])
        tl = self.names(self.tl)
        self.assertEqual(tl[0], self.tl.id)
        self.assertEqual(set(tl), {self.tl.id, self.agent1.id, self.agent2.id})
        admin = set(self.names(self.admin))
        self.assertNotIn(self.phlebo.id, admin)
        self.assertNotIn(self.customer.id, admin)
        self.assertIn(self.agent3.id, admin)
        self.assertEqual(self.names(self.tl, {"search": "asha"}), [self.agent2.id])
        row = self.get(self.agent1, "/api/leads/assignable-staff/").json()["results"][0]
        self.assertEqual(row, {"id": self.agent1.id, "name": "Ravi Test", "role": "Agent",
                               "mobile": self.agent1.mobile})


class FromEnquiryTests(LeadAPITestBase):
    def setUp(self):
        super().setUp()
        self.enq = Enquiry.objects.create(name="Asha Verma", mobile="+919876543210", enquiry="Need CBC",
                                          agent=self.agent1)

    def test_create_from_enquiry(self):
        r = self.post(self.agent1, "/api/leads/from-enquiry/", {"enquiry_id": self.enq.id})
        self.assertEqual(r.status_code, 201, r.content)
        d = r.json()
        self.assertEqual((d["name"], d["mobile"], d["source"], d["remarks"], d["enquiry_id"]),
                         ("Asha Verma", "9876543210", "enquiry", "Need CBC", self.enq.id))
        self.assertEqual(d["assigned_to"]["id"], self.agent1.id)
        self.enq.refresh_from_db()
        self.assertFalse(self.enq.is_active)
        act = LeadActivity.objects.get(lead_id=d["id"])
        self.assertEqual((act.kind, act.notes, act.meta),
                         ("created", f"Created from enquiry #{self.enq.id}", {"enquiry_id": self.enq.id}))
        # idempotent
        r2 = self.post(self.agent1, "/api/leads/from-enquiry/", {"enquiry_id": self.enq.id})
        self.assertEqual((r2.status_code, r2.json()["id"]), (200, d["id"]))
        self.assertEqual(Lead.objects.count(), 1)
        # enquiry list exposes lead_id
        rows = self.get(self.agent1, "/api/crm/enquiries/").json()["results"]
        self.assertEqual(rows[0]["lead_id"], d["id"])

    def test_enquiry_without_lead_has_null_lead_id(self):
        rows = self.get(self.agent1, "/api/crm/enquiries/").json()["results"]
        self.assertIsNone(rows[0]["lead_id"])

    def test_visibility_mirrors_enquiry_viewset(self):
        self.assertEqual(self.post(self.agent2, "/api/leads/from-enquiry/", {"enquiry_id": self.enq.id}).status_code, 404)
        self.assertEqual(self.post(self.tl, "/api/leads/from-enquiry/", {"enquiry_id": self.enq.id}).status_code, 404)
        r = self.post(self.admin, "/api/leads/from-enquiry/", {"enquiry_id": self.enq.id})
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.json()["assigned_to"]["id"], self.agent1.id)  # enquiry agent kept

    def test_duplicate_leaves_enquiry_untouched(self):
        self.make_lead(self.agent2, mobile="9876543210")
        r = self.post(self.agent1, "/api/leads/from-enquiry/", {"enquiry_id": self.enq.id})
        self.assertEqual((r.status_code, r.json()["code"]), (409, "duplicate_open_lead"))
        self.enq.refresh_from_db()
        self.assertTrue(self.enq.is_active)

    def test_already_converted_not_visible(self):
        lead = self.make_lead(self.agent3, mobile="9876543210", enquiry=self.enq, status="lost")
        r = self.post(self.agent1, "/api/leads/from-enquiry/", {"enquiry_id": self.enq.id})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["code"], "enquiry_already_converted")
        self.assertEqual(r.json()["existing"]["id"], None)
        self.assertEqual(r.json()["existing"]["ref_id"], lead.ref_id)
        self.assertFalse(r.json()["existing"]["can_view"])

    def test_invalid_mobile(self):
        self.enq.mobile = "12345"
        self.enq.save()
        r = self.post(self.agent1, "/api/leads/from-enquiry/", {"enquiry_id": self.enq.id})
        self.assertEqual(r.json(), {"mobile": ["Enter a valid 10-digit Indian mobile number."]})


class CallConnectLeadTests(LeadAPITestBase):
    def test_lead_call(self):
        lead = self.make_lead(self.agent1, mobile="9876543210")
        with mock.patch("bookings.apis.call_connect.requests.post") as post:
            post.return_value = SimpleNamespace(status_code=200, text="ok")
            r = self.post(self.agent1, "/api/calls/connect/", {"call_type": "lead", "lead_id": lead.id})
            self.assertEqual(r.status_code, 200, r.content)
            self.assertEqual(r.json()["to"], "9876543210")
            self.assertEqual(post.call_args.kwargs["data"]["To"], "9876543210")
            for u in (self.agent2, self.phlebo):
                r = self.post(u, "/api/calls/connect/", {"call_type": "lead", "lead_id": lead.id})
                self.assertEqual(r.json(), {"lead_id": "Invalid lead"})
            self.assertEqual(post.call_count, 1)


class SoftLaunchAllowListTests(LeadAPITestBase):
    def test_only_allow_listed_users_can_use_leads(self):
        with override_settings(LEADS_ALLOWED_USER_IDS=[self.agent1.id]):
            self.client.force_authenticate(self.agent1)
            self.assertEqual(self.client.get("/api/leads/").status_code, 200)
            self.client.force_authenticate(self.admin)
            self.assertEqual(self.client.get("/api/leads/").status_code, 403)
