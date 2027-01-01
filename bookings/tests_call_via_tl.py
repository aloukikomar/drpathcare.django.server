"""
"Call via TL" (PLAN_call_via_tl.md): POST /api/calls/connect/ {via: "tl"} and
GET /api/calls/connect/options/. Exotel is always mocked (requests.post);
fake numbers only.
"""
from types import SimpleNamespace
from unittest import mock

from django.core.cache import cache
from django.test import override_settings
from rest_framework.test import APITestCase

from bookings.models import Booking
from users.models import Role, User

LOCMEM = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "call-tl-tests"}}
EXOTEL = dict(EXOTEL_API_KEY="k", EXOTEL_API_TOKEN="t", EXOTEL_ACCOUNT_SID="sid", EXOTEL_CALLER_ID="0800000000")

AGENT_M, TL_M, CUST_M = "9300000001", "9300000002", "9300000003"


@override_settings(CACHES=LOCMEM, **EXOTEL)
class CallViaTLTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        def role(name, view_all=False):
            return Role.objects.get_or_create(name=name, defaults={"view_all": view_all})[0]

        cls.r = {n: role(n, n == "Admin") for n in ("Admin", "Manager", "Root Manager", "Team Lead", "Agent")}
        cls.admin = User.objects.create(mobile="9300000009", first_name="Adam", role=cls.r["Admin"])
        cls.tl = User.objects.create(mobile=TL_M, first_name="Tina", last_name="Lead", role=cls.r["Team Lead"])
        cls.agent = User.objects.create(mobile=AGENT_M, first_name="Asha", role=cls.r["Agent"], parent=cls.tl)
        cls.customer = User.objects.create(mobile=CUST_M, first_name="Cara")
        cls.booking = Booking.objects.create(user=cls.customer)
        cls.booking.assigned_users.set([cls.agent])

    def setUp(self):
        cache.clear()
        for target in ("bookings.signals.send_booking_notifications",
                       "notifications.signals.send_expo_push_notification"):
            p = mock.patch(target)
            p.start()
            self.addCleanup(p.stop)
        self.post = mock.patch("bookings.apis.call_connect.requests.post",
                               return_value=SimpleNamespace(status_code=200, text="ok")).start()
        self.addCleanup(mock.patch.stopall)
        self.wa = mock.patch("bookings.apis.call_connect.send_whatsapp_template").start()

    def call(self, user=None, **body):
        self.client.force_authenticate(user or self.agent)
        body = {"call_type": "booking", "booking_id": str(self.booking.id), **body}
        return self.client.post("/api/calls/connect/", body, format="json")

    def options(self, user=None):
        self.client.force_authenticate(user or self.agent)
        return self.client.get("/api/calls/connect/options/")

    def set_parent(self, parent):
        self.agent.parent = parent
        self.agent.save(update_fields=["parent"])

    def test_via_tl_rings_tl_first(self):
        r = self.call(via="tl")
        self.assertEqual(r.status_code, 200, r.data)
        data = self.post.call_args.kwargs["data"]
        self.assertEqual(data["From"], TL_M)
        self.assertEqual(data["To"], CUST_M)
        self.assertEqual(data["CallerId"], "0800000000")
        self.assertEqual(r.data["via"], "tl")
        self.assertEqual(r.data["via_name"], "Tina Lead")
        self.assertNotEqual(r.data["from"], TL_M)  # masked for an agent
        self.assertIn("x", r.data["from"])

    def test_without_via_unchanged(self):
        r = self.call()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.post.call_args.kwargs["data"]["From"], AGENT_M)
        self.assertNotIn("via", r.data)

    def test_to_unchanged_for_other_call_types(self):
        r = self.call(call_type="customer", user_id=self.customer.id, via="tl")
        self.assertEqual(r.status_code, 200)
        data = self.post.call_args.kwargs["data"]
        self.assertEqual((data["From"], data["To"]), (TL_M, CUST_M))
        r = self.call(call_type="customer-booking", via="tl")
        self.assertEqual(self.post.call_args.kwargs["data"]["From"], TL_M)

    def test_no_effect_on_whatsapp(self):
        self.set_parent(None)  # would be a 400 for a call
        r = self.call(call_type="whatsapp", via="tl")
        self.assertEqual(r.status_code, 200)
        self.post.assert_not_called()
        self.assertNotIn("via", r.data)

    def test_only_a_team_lead(self):
        others = {
            "Manager": User.objects.create(mobile="9300000011", first_name="Mona", role=self.r["Manager"]),
            "Admin": User.objects.create(mobile="9300000012", first_name="Ada", role=self.r["Admin"]),
            "Root Manager": User.objects.create(mobile="9300000013", first_name="Rob", role=self.r["Root Manager"]),
            "inactive TL": User.objects.create(mobile="9300000014", first_name="Ina", role=self.r["Team Lead"], is_active=False),
            "TL without mobile": User.objects.create(mobile="  ", first_name="Nom", role=self.r["Team Lead"]),
            "no parent": None,
        }
        for label, parent in others.items():
            self.set_parent(parent)
            r = self.call(via="tl")
            self.assertEqual(r.status_code, 400, label)
            self.assertEqual(r.json(), {"via": "No team lead with a phone is set for you"}, label)
            o = self.options().data["via_tl"]
            self.assertFalse(o["available"], label)
            self.assertIsNone(o["name"], label)
        self.post.assert_not_called()

    def test_no_walk_up(self):
        # Agent -> Agent -> Team Lead: the direct parent isn't a TL, so no.
        mid = User.objects.create(mobile="9300000021", first_name="Mid", role=self.r["Agent"], parent=self.tl)
        self.set_parent(mid)
        self.assertEqual(self.call(via="tl").status_code, 400)

    def test_options(self):
        r = self.options()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data, {"via_tl": {"available": True, "name": "Tina Lead", "role": "Team Lead"}})
        self.assertNotIn(TL_M, str(r.data))
        self.assertEqual(r["Cache-Control"], "no-store")
        self.client.force_authenticate(self.customer)
        self.assertEqual(self.client.get("/api/calls/connect/options/").status_code, 403)

    def test_admin_sees_full_tl_number_and_bad_via(self):
        User.objects.filter(pk=self.admin.pk).update(parent=self.tl)
        self.admin.refresh_from_db()
        r = self.call(self.admin, via="tl")
        self.assertEqual(r.data["from"], TL_M)
        self.assertEqual(self.call(via="boss").status_code, 400)


    def test_exotel_connection_error_is_json_502(self):
        import requests
        self.post.side_effect = requests.ConnectionError("down")
        r = self.call()
        self.assertEqual(r.status_code, 502)
        self.assertEqual(r.json(), {"success": False, "message": "Call service unavailable"})
        self.post.side_effect = requests.Timeout("slow")
        self.assertEqual(self.call(via="tl").status_code, 502)

# ===========================================================================
# Access: only records the caller can already see in their CRM list
# ===========================================================================
@override_settings(CACHES=LOCMEM, **EXOTEL)
class CallAccessTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        def role(name, view_all=False):
            return Role.objects.get_or_create(name=name, defaults={"view_all": view_all})[0]

        r_admin, r_tl, r_agent, r_phlebo = role("Admin", True), role("Team Lead"), role("Agent"), role("Phlebo")
        r_sm = role("Super Manager", True)
        n = iter(range(100, 200))

        def user(first, r=None, parent=None, **kw):
            return User.objects.create(mobile=f"93000{next(n):05d}", first_name=first, role=r, parent=parent, **kw)

        cls.admin = user("Adam", r_admin)
        cls.sm = user("Sam", r_sm)
        cls.tl = user("Tina", r_tl)
        cls.agent = user("Asha", r_agent, cls.tl)
        cls.agent2 = user("Zed", r_agent)
        cls.phlebo = user("Ravi", r_phlebo, cls.tl)
        cls.phlebo2 = user("Pia", r_phlebo)
        cls.customer = user("Cara")
        cls.customer2 = user("Cody")
        cls.gone_customer = user("Gone", is_active=False)
        cls.mine = Booking.objects.create(user=cls.customer)
        cls.mine.assigned_users.set([cls.agent, cls.phlebo])
        cls.other = Booking.objects.create(user=cls.customer2)
        cls.other.assigned_users.set([cls.agent2, cls.phlebo2])
        from notifications.models import Enquiry
        from users.models import OldData
        cls.enq_mine = Enquiry.objects.create(name="E1", mobile="9300000201", enquiry="x", agent=cls.agent)
        cls.enq_other = Enquiry.objects.create(name="E2", mobile="9300000202", enquiry="x", agent=cls.agent2)
        cls.old = OldData.objects.create(mobile="9300000203", data={})

    def setUp(self):
        cache.clear()
        for target in ("bookings.signals.send_booking_notifications",
                       "notifications.signals.send_expo_push_notification"):
            mock.patch(target).start()
        self.post = mock.patch("bookings.apis.call_connect.requests.post",
                               return_value=SimpleNamespace(status_code=200, text="ok")).start()
        self.wa = mock.patch("bookings.apis.call_connect.send_whatsapp_template").start()
        self.addCleanup(mock.patch.stopall)

    def call(self, user, **body):
        self.client.force_authenticate(user)
        return self.client.post("/api/calls/connect/", body, format="json")

    def assert_hidden(self, r, field, message):
        self.assertEqual(r.status_code, 400, r.content)
        self.assertEqual(r.json(), {field: message})

    def test_bookings(self):
        for call_type in ("booking", "customer-booking", "whatsapp"):
            for u in (self.agent, self.phlebo, self.tl, self.admin, self.sm):
                r = self.call(u, call_type=call_type, booking_id=str(self.mine.id))
                self.assertEqual(r.status_code, 200, (call_type, u.first_name, r.content))
            for u in (self.agent, self.phlebo, self.tl):
                r = self.call(u, call_type=call_type, booking_id=str(self.other.id))
                self.assert_hidden(r, "booking_id", "Invalid booking")
            # Not-visible looks exactly like a nonexistent id.
            missing = self.call(self.agent, call_type=call_type, booking_id="00000000-0000-0000-0000-000000000000")
            self.assert_hidden(missing, "booking_id", "Invalid booking")
            self.assert_hidden(self.call(self.agent, call_type=call_type, booking_id="nope"), "booking_id", "Invalid booking")

    def test_phlebo_own_vs_other(self):
        r = self.call(self.phlebo, call_type="booking", booking_id=str(self.mine.id))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.post.call_args.kwargs["data"]["To"], self.customer.mobile)
        self.assert_hidden(self.call(self.phlebo, call_type="booking", booking_id=str(self.other.id)),
                           "booking_id", "Invalid booking")

    def test_customer(self):
        for u in (self.agent, self.phlebo, self.admin):
            self.assertEqual(self.call(u, call_type="customer", user_id=self.customer2.id).status_code, 200)
        for target in (self.admin, self.agent2, self.gone_customer):
            self.assert_hidden(self.call(self.agent, call_type="customer", user_id=target.id), "user_id", "Invalid user")
        self.assert_hidden(self.call(self.agent, call_type="customer", user_id=999999), "user_id", "Invalid user")
        # Admin may call a staff user.
        self.assertEqual(self.call(self.admin, call_type="customer", user_id=self.agent2.id).status_code, 200)

    def test_enquiry(self):
        self.assertEqual(self.call(self.agent, call_type="enquiry", enquiry_id=self.enq_mine.id).status_code, 200)
        self.assert_hidden(self.call(self.agent, call_type="enquiry", enquiry_id=self.enq_other.id),
                           "enquiry_id", "Invalid enquiry")
        self.assert_hidden(self.call(self.agent, call_type="enquiry", enquiry_id=999999), "enquiry_id", "Invalid enquiry")
        self.assertEqual(self.call(self.admin, call_type="enquiry", enquiry_id=self.enq_other.id).status_code, 200)

    def test_old_data_follows_unrestricted_list(self):
        for u in (self.agent, self.phlebo, self.admin):
            self.assertEqual(self.call(u, call_type="old_data", old_data_id=self.old.id).status_code, 200)
        self.assert_hidden(self.call(self.agent, call_type="old_data", old_data_id=999999), "old_data_id", "Invalid old data")

    def test_via_tl_same_rules(self):
        self.assert_hidden(self.call(self.agent, call_type="booking", booking_id=str(self.other.id), via="tl"),
                           "booking_id", "Invalid booking")
        r = self.call(self.agent, call_type="booking", booking_id=str(self.mine.id), via="tl")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.post.call_args.kwargs["data"]["From"], self.tl.mobile)


