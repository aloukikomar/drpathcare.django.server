"""
"Ask geolocation" customer links (PLAN_ask_geolocation.md, BE-1 .. BE-8).

Fake data only (mobiles 99990007xx, example.com emails, made-up pins). No
real network: requests is patched to fail, every Expo push is mocked and
email goes to Django's locmem outbox.
"""
import itertools
import logging
import threading
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.core import mail
from django.core.cache import cache
from django.core.management import call_command
from django.db import connection
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase

from bookings.models import Booking, BookingActionTracker, PhleboVisit
from bookings.utils.dates import today_ist
from leads.models import Lead
from notifications.models import Enquiry, Notification
from users.models import (
    Address, AddressGeoEvent, AddressLinkSubmission, AddressLocationLink, Location, Role, User,
)
from users.services import location_links as svc

_mobiles = itertools.count(1)
LOCMEM = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "loclink-tests"}}
PIN = (Decimal("28.613900"), Decimal("77.209000"))
NEW_PIN = (28.620000, 77.215000)
SETTINGS = dict(CACHES=LOCMEM, GOOGLE_MAPS_SERVER_KEY=None, GOOGLE_MAPS_BROWSER_KEY="browser-test-key",
                GOOGLE_MAPS_MAP_ID=None, PUBLIC_SITE_URL="https://site.test", LOCATION_LINK_AUTOSEND=False,
                EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
VIEW_KEYS = {"first_name", "visit", "address", "pin", "browser_key", "map_id"}
ADDRESS_KEYS = {"flat_building", "area", "landmark", "pincode", "city", "state"}


def next_mobile():
    return f"99990007{next(_mobiles) % 100:02d}"


def make_people(cls):
    def role(name, view_all=False):
        return Role.objects.get_or_create(name=name, defaults={"view_all": view_all})[0]

    def user(first, r=None, parent=None, **kw):
        return User.objects.create(mobile=next_mobile(), first_name=first, last_name="Fake", role=r,
                                   parent=parent, **kw)

    r_admin, r_mgr, r_tl = role("Admin", True), role("Manager"), role("Team Lead")
    r_agent, r_phlebo = role("Agent"), role("Phlebo")
    cls.admin = user("Adam", r_admin)
    cls.manager = user("Mona", r_mgr)
    cls.tl = user("Tina", r_tl, cls.manager)
    cls.agent = user("Asha", r_agent, cls.tl)
    cls.agent_b = user("Bela", r_agent, cls.tl)
    cls.phlebo = user("Ravi", r_phlebo, cls.tl)
    cls.tl2 = user("Tom", r_tl)
    cls.outsider = user("Zed", r_agent, cls.tl2)
    # Sees every booking (view_all) but is in nobody's stack.
    cls.viewer = user("Vera", role("Verifier", True))
    cls.customer = user("Priya", email="priya@example.com")
    cls.customer.last_name = "Sharma"
    cls.customer.save(update_fields=["last_name"])
    cls.customer_noemail = user("Karan")
    cls.loc = Location.objects.get_or_create(pincode="110016", defaults={"city": "New Delhi", "state": "Delhi"})[0]
    cls.loc2 = Location.objects.get_or_create(pincode="110017", defaults={"city": "New Delhi", "state": "Delhi"})[0]


class LinkBase(APITestCase):
    @classmethod
    def setUpTestData(cls):
        make_people(cls)
        cls.addr = Address.objects.create(user=cls.customer, line1="12 Fake Park", line2="Block C",
                                          location=cls.loc, latitude=PIN[0], longitude=PIN[1],
                                          geo_source="map_pin", is_default=True)
        cls.addr_nopin = Address.objects.create(user=cls.customer, line1="7 Sample Road", location=cls.loc2)
        cls.addr_other = Address.objects.create(user=cls.customer_noemail, line1="9 Other Street", location=cls.loc)
        cls.lead = Lead.objects.create(name="Priya Sharma", mobile=next_mobile(), customer=cls.customer,
                                       assigned_to=cls.agent, assigned_at=timezone.now(), created_by=cls.agent)
        cls.enquiry = Enquiry.objects.create(name="Priya", mobile=next_mobile(), enquiry="x",
                                             agent=cls.agent, user=cls.customer)

    def setUp(self):
        super().setUp()
        cache.clear()
        self.push = mock.MagicMock()
        for target in (
            "bookings.signals.send_booking_notifications",
            "notifications.signals.send_expo_push_notification",
            "notifications.utils.booking_notifications.send_sms_from_template",
            "bookings.services.booking_actions.generate_invoice_pdf",
            "bookings.utils.s3_utils.upload_to_s3",
        ):
            p = mock.patch(target)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch("notifications.utils.push_service.send_expo_push_notification", self.push)
        p.start()
        self.addCleanup(p.stop)
        guard = mock.patch("requests.sessions.Session.request",
                           side_effect=AssertionError("real HTTP attempted in a test"))
        guard.start()
        self.addCleanup(guard.stop)
        self.booking = self.make_booking(self.addr, [self.agent, self.phlebo])

    # helpers ---------------------------------------------------------------
    def make_booking(self, address, users, status="phlebo", day=None, **kw):
        b = Booking.objects.create(user=address.user, address=address, status=status,
                                   scheduled_date=day or today_ist(), scheduled_time_slot="6-8 AM", **kw)
        b.assigned_users.set(users)
        return b

    def as_user(self, u):
        self.client.force_authenticate(u)
        return self.client

    def create(self, u=None, context="booking", context_id=None, **extra):
        body = {"context": context, "context_id": str(context_id or self.booking.id), **extra}
        return self.as_user(u or self.agent).post("/api/crm/location-links/", body, format="json")

    def new_link(self, **kw):
        r = self.create(**kw)
        self.assertEqual(r.status_code, 201, r.data)
        return r.data["url"].rsplit("/", 1)[1], r.data

    def public(self, op, body, **headers):
        c = APIClient()
        return c.post(f"/api/public/location-link/{op}/", body, format="json", **headers)

    def form(self, token, **kw):
        body = {"token": token, "line1": "12 Fake Park", "line2": "Block C", "landmark": "",
                "pincode": "110016", "pin": {"choice": "keep"}}
        body.update(kw)
        return body

    def notices(self):
        return [c for c in self.push.call_args_list
                if (c.kwargs.get("extra_data") or {}).get("kind") == "location_link_update"]

    def phlebo_pushes(self):
        return [c for c in self.push.call_args_list
                if (c.kwargs.get("extra_data") or {}).get("kind") == "address_change"]


# ===========================================================================
# BE-1: migrations, settings
# ===========================================================================
@override_settings(**SETTINGS)
class MigrationTests(LinkBase):
    def test_sql_is_additive(self):
        out = StringIO()
        call_command("sqlmigrate", "users", "0023", stdout=out)
        sql = out.getvalue().upper()
        self.assertIn("CREATE TABLE \"USERS_ADDRESSLOCATIONLINK\"", sql)
        for bad in ("DROP ", "RENAME", "ALTER COLUMN", "TYPE "):
            self.assertNotIn(bad, sql)
        self.assertIn("ADD COLUMN \"LANDMARK\" VARCHAR(150) DEFAULT '' NOT NULL", sql)

    def test_old_code_can_still_insert_addresses(self):
        with connection.cursor() as cur:
            cur.execute("INSERT INTO users_address (user_id, line1, is_default) VALUES (%s, %s, false) RETURNING id",
                        [self.customer.id, "Old code row"])
            pk = cur.fetchone()[0]
        a = Address.objects.get(pk=pk)
        self.assertEqual(a.landmark, "")
        self.assertIsNone(a.customer_link_updated_at)

    def test_settings(self):
        from django.conf import settings
        self.assertEqual(settings.PUBLIC_SITE_URL, "https://site.test")
        self.assertFalse(settings.LOCATION_LINK_AUTOSEND)

    def test_confirm_choice(self):
        self.assertEqual(dict(AddressGeoEvent.ACTION_CHOICES)["confirm"], "Confirmed by customer")


# ===========================================================================
# BE-2: service (token, validity, permission)
# ===========================================================================
@override_settings(**SETTINGS)
class ServiceTests(LinkBase):
    def test_token_is_43_chars_derived_and_never_stored(self):
        token, data = self.new_link()
        self.assertEqual(len(token), 43)
        link = AddressLocationLink.objects.get(pk=data["link_id"])
        self.assertEqual(link.token_hash, svc.token_hash(token))
        self.assertGreaterEqual(len(link.secret_nonce), 43)
        self.assertEqual(svc.derive_token(link.pk, link.secret_nonce), token)
        row = AddressLocationLink.objects.filter(pk=link.pk).values()[0]
        self.assertFalse(any(isinstance(v, str) and token in v for v in row.values()))

    def test_derivation_depends_on_key_id_and_nonce(self):
        token, data = self.new_link()
        link = AddressLocationLink.objects.get(pk=data["link_id"])
        self.assertEqual(svc.current_url(link), data["url"])
        self.assertNotEqual(svc.derive_token(link.pk + 1, link.secret_nonce), token)
        self.assertNotEqual(svc.derive_token(link.pk, link.secret_nonce + "x"), token)
        with override_settings(LOCATION_LINK_KEY="another-key"):
            self.assertNotEqual(svc.derive_token(link.pk, link.secret_nonce), token)
            self.assertIsNone(svc.current_url(link))        # staff can't re-show it
            self.assertEqual(self.public("view", {"token": token}).status_code, 200)  # customer link still works
        link.secret_nonce = ""
        self.assertIsNone(svc.current_url(link))
        # Two links never share a token.
        token2, _ = self.new_link()
        self.assertNotEqual(token, token2)

    def test_pre_visit_statuses_valid_others_locked(self):
        token, data = self.new_link()
        link = AddressLocationLink.objects.get(pk=data["link_id"])
        for status in svc.PRE_VISIT_STATUSES:
            Booking.objects.filter(pk=self.booking.pk).update(status=status)
            link.booking.refresh_from_db()
            self.assertEqual(svc.link_state(link), "valid", status)
        for status in ("sample_collected", "payment_collected", "report_uploaded", "completed",
                       "cancelled", "something_new"):
            Booking.objects.filter(pk=self.booking.pk).update(status=status)
            link.booking.refresh_from_db()
            self.assertEqual(svc.link_state(link), "locked", status)
            r = self.public("view", {"token": token})
            self.assertEqual(r.status_code, 410)
            self.assertEqual(r.data["code"], "locked")
        Booking.objects.filter(pk=self.booking.pk).update(status="phlebo", is_active=False)
        link.booking.refresh_from_db()
        self.assertEqual(svc.link_state(link), "locked")

    def test_expiry_30_and_7_days(self):
        _t, data = self.new_link()
        link = AddressLocationLink.objects.get(pk=data["link_id"])
        self.assertAlmostEqual((link.expires_at - link.created_at).total_seconds(), 30 * 86400, delta=5)
        self.assertEqual(svc.link_state(link, now=link.expires_at - timedelta(seconds=1)), "valid")
        self.assertEqual(svc.link_state(link, now=link.expires_at), "expired")
        # Address-only (customer context, address without an open booking): 7 days.
        _t2, data2 = self.new_link(context="customer", context_id=self.customer.id, address_id=self.addr_nopin.id)
        link2 = AddressLocationLink.objects.get(pk=data2["link_id"])
        self.assertIsNone(link2.booking_id)
        self.assertAlmostEqual((link2.expires_at - link2.created_at).total_seconds(), 7 * 86400, delta=5)
        self.assertEqual(data2["valid_text"], svc.VALID_TEXT_ADDRESS)

    def test_customer_link_attaches_the_single_open_booking(self):
        _t, data = self.new_link(context="lead", context_id=self.lead.id, address_id=self.addr.id)
        link = AddressLocationLink.objects.get(pk=data["link_id"])
        self.assertEqual(link.booking_id, self.booking.id)
        self.assertEqual(link.context, "lead")
        # A second open booking on the address: address-only.
        self.make_booking(self.addr, [self.agent], status="verified")
        _t, data = self.new_link(context="lead", context_id=self.lead.id, address_id=self.addr.id)
        self.assertIsNone(AddressLocationLink.objects.get(pk=data["link_id"]).booking_id)

    def test_new_link_revokes_the_old_one(self):
        old, _ = self.new_link()
        new, _ = self.new_link()
        self.assertEqual(self.public("view", {"token": old}).data["code"], "replaced")
        self.assertEqual(self.public("view", {"token": new}).status_code, 200)
        # Also across contexts: a lead link for the same address replaces it.
        self.new_link(context="lead", context_id=self.lead.id, address_id=self.addr.id)
        self.assertEqual(self.public("view", {"token": new}).data["code"], "replaced")

    def test_booking_moved_to_another_address_replaces_the_link(self):
        token, _ = self.new_link()
        Booking.objects.filter(pk=self.booking.pk).update(address=self.addr_nopin)
        self.assertEqual(self.public("view", {"token": token}).data["code"], "replaced")

    def test_permission_matrix_booking(self):
        for u in (self.agent, self.tl, self.manager, self.admin):
            self.assertEqual(self.create(u).status_code, 201, u.first_name)
        r = self.create(self.outsider)
        self.assertIn(r.status_code, (403, 404))
        self.assertEqual(self.create(self.agent_b).status_code, 404)  # can't see the booking
        r = self.create(self.viewer)                                  # sees it, not in the stack
        self.assertEqual((r.status_code, r.data["code"]), (403, "geo_not_allowed"))
        r = self.as_user(self.customer).post("/api/crm/location-links/",
                                             {"context": "booking", "context_id": str(self.booking.id)},
                                             format="json")
        self.assertEqual(r.status_code, 403)

    def test_permission_matrix_lead_enquiry_customer(self):
        for ctx, cid in (("lead", self.lead.id), ("enquiry", self.enquiry.id), ("customer", self.customer.id)):
            for u in (self.agent, self.tl, self.manager, self.admin):
                r = self.create(u, context=ctx, context_id=cid, address_id=self.addr.id)
                self.assertEqual(r.status_code, 201, (ctx, u.first_name, r.data))
            r = self.create(self.outsider, context=ctx, context_id=cid, address_id=self.addr.id)
            self.assertEqual(r.status_code, 403, ctx)
            self.assertEqual(r.data["code"], "geo_not_allowed")

    def test_customer_context_by_address_rule(self):
        # agent_b owns no lead / enquiry but is on a booking at addr_other.
        self.make_booking(self.addr_other, [self.agent_b], status="open")
        r = self.create(self.agent_b, context="customer", context_id=self.customer_noemail.id)
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data["email"]["status"], "no_email")

    def test_no_address_and_address_picker(self):
        bare = User.objects.create(mobile=next_mobile(), first_name="Nia")
        Lead.objects.filter(pk=self.lead.pk).update(customer=bare)
        r = self.create(context="lead", context_id=self.lead.id)
        self.assertEqual((r.status_code, r.data["code"], r.data["detail"]), (400, "no_address", "Add an address first."))
        Lead.objects.filter(pk=self.lead.pk).update(customer=self.customer)
        r = self.create(context="lead", context_id=self.lead.id)
        self.assertEqual((r.status_code, r.data["code"]), (400, "address_required"))
        self.assertEqual({a["id"] for a in r.data["addresses"]}, {self.addr.id, self.addr_nopin.id})
        r = self.create(context="lead", context_id=self.lead.id, address_id=self.addr_other.id)
        self.assertEqual((r.status_code, r.data["code"]), (400, "address_not_customer"))
        # Booking without an address.
        b = self.make_booking(self.addr, [self.agent])
        Booking.objects.filter(pk=b.pk).update(address=None)
        r = self.create(context_id=b.id)
        self.assertEqual((r.status_code, r.data["code"]), (400, "no_address"))

    def test_locked_booking_cannot_get_a_link(self):
        for status in ("sample_collected", "payment_collected", "cancelled"):
            Booking.objects.filter(pk=self.booking.pk).update(status=status)
            r = self.create()
            self.assertEqual((r.status_code, r.data["code"]), (400, "booking_locked"), status)


# ===========================================================================
# BE-3: staff endpoints
# ===========================================================================
@override_settings(**SETTINGS)
class StaffEndpointTests(LinkBase):
    def test_create_shape(self):
        r = self.create()
        self.assertEqual(r.status_code, 201)
        self.assertEqual(set(r.data), {"url", "link_id", "address", "has_pin", "valid_text", "email", "status"})
        self.assertTrue(r.data["url"].startswith("https://site.test/location/"))
        self.assertEqual(r.data["address"]["id"], self.addr.id)
        self.assertTrue(r.data["has_pin"])
        self.assertEqual(r.data["valid_text"], svc.VALID_TEXT_BOOKING)
        self.assertEqual(r.data["email"], {"status": "sent", "to_masked": "p***@example.com"})
        self.assertNotIn("url", r.data["status"])
        self.assertEqual(r.data["status"]["status"], "sent")
        self.assertEqual(r.data["status"]["created_by_name"], "Asha Fake")

    def test_status_returns_current_url_to_allowed_staff_only(self):
        token, created = self.new_link()
        r = self.as_user(self.tl).get("/api/crm/location-links/status/",
                                      {"context": "booking", "context_id": str(self.booking.id)})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.data["can_create"])
        self.assertIsNone(r.data["reason"])
        self.assertEqual(len(r.data["links"]), 1)
        row = r.data["links"][0]
        self.assertEqual(row["url"], created["url"])
        self.assertEqual(row["link_id"], created["link_id"])
        self.assertNotIn("token", row)
        # Sees the booking but not in its stack: disabled with the reason, no link data.
        r = self.as_user(self.viewer).get("/api/crm/location-links/status/",
                                           {"context": "booking", "context_id": str(self.booking.id)})
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.data["can_create"])
        self.assertEqual(r.data["reason"], svc.REASON_NOT_ALLOWED)
        self.assertEqual((r.data["links"], r.data["addresses"]), ([], []))
        # A replaced / locked link: status without a URL.
        Booking.objects.filter(pk=self.booking.pk).update(status="sample_collected")
        r = self.as_user(self.tl).get("/api/crm/location-links/status/",
                                      {"context": "booking", "context_id": str(self.booking.id)})
        self.assertFalse(r.data["can_create"])
        self.assertEqual(r.data["links"][0]["status"], "locked")
        self.assertIsNone(r.data["links"][0]["url"])

    def test_status_per_address_for_a_customer(self):
        self.new_link(context="customer", context_id=self.customer.id, address_id=self.addr_nopin.id)
        r = self.as_user(self.agent).get("/api/crm/location-links/status/",
                                         {"context": "customer", "context_id": self.customer.id})
        self.assertEqual({a["id"] for a in r.data["addresses"]}, {self.addr.id, self.addr_nopin.id})
        self.assertEqual([l["address_id"] for l in r.data["links"]], [self.addr_nopin.id])

    def test_status_no_address(self):
        bare = User.objects.create(mobile=next_mobile(), first_name="Nia")
        e = Enquiry.objects.create(name="Nia", mobile=next_mobile(), enquiry="x", agent=self.agent, user=bare)
        r = self.as_user(self.agent).get("/api/crm/location-links/status/", {"context": "enquiry", "context_id": e.id})
        self.assertEqual((r.data["can_create"], r.data["reason"]), (False, "Add an address first."))

    def test_status_shows_progress(self):
        token, _ = self.new_link()
        self.public("view", {"token": token})
        self.public("view", {"token": token})
        with self.captureOnCommitCallbacks(execute=True):
            self.public("submit", self.form(token, landmark="Near the temple"))
        row = self.as_user(self.agent).get("/api/crm/location-links/status/", {
            "context": "booking", "context_id": str(self.booking.id)}).data["links"][0]
        self.assertEqual(row["status"], "submitted")
        self.assertEqual((row["open_count"], row["submit_count"]), (2, 1))
        self.assertIsNotNone(row["first_opened_at"])
        self.assertIsNotNone(row["last_submitted_at"])
        self.assertEqual(row["email"]["status"], "sent")

    def test_updates_only_the_callers_items_since(self):
        token, _ = self.new_link(u=self.tl)       # creator: Tina; booking Agent: Asha
        with self.captureOnCommitCallbacks(execute=True):
            self.public("submit", self.form(token, landmark="Gate 2"))
        for u in (self.tl, self.agent):
            r = self.as_user(u).get("/api/crm/location-links/updates/")
            self.assertEqual(r.status_code, 200)
            self.assertEqual(len(r.data["results"]), 1, u.first_name)
            item = r.data["results"][0]
            self.assertEqual(item["booking_id"], str(self.booking.id))
            self.assertEqual(item["first_name"], "Priya")
            self.assertEqual(item["ref"], Booking.objects.get(pk=self.booking.pk).ref_id)
            self.assertIn("server_time", r.data)
        for u in (self.manager, self.agent_b, self.outsider, self.phlebo):
            self.assertEqual(self.as_user(u).get("/api/crm/location-links/updates/").data["results"], [], u.first_name)
        later = (timezone.now() + timedelta(seconds=1)).isoformat()
        self.assertEqual(self.as_user(self.tl).get("/api/crm/location-links/updates/", {"since": later})
                         .data["results"], [])
        self.assertEqual(self.as_user(self.tl).get("/api/crm/location-links/updates/", {"since": "nope"})
                         .status_code, 400)
        self.assertEqual(self.as_user(self.customer).get("/api/crm/location-links/updates/").status_code, 403)

    def test_create_throttle(self):
        for _ in range(20):
            self.assertEqual(self.create(self.admin).status_code, 201)
        self.assertEqual(self.create(self.admin).status_code, 429)


# ===========================================================================
# BE-4: public endpoints
# ===========================================================================
@override_settings(**SETTINGS)
class PublicEndpointTests(LinkBase):
    def test_view_returns_only_the_allowed_fields(self):
        token, _ = self.new_link()
        r = self.public("view", {"token": token})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(set(r.data), VIEW_KEYS)
        self.assertEqual(set(r.data["address"]), ADDRESS_KEYS)
        self.assertEqual(r.data["first_name"], "Priya")
        self.assertEqual(r.data["address"]["flat_building"], "12 Fake Park")
        self.assertEqual(r.data["address"]["pincode"], "110016")
        self.assertEqual(r.data["pin"], {"lat": float(PIN[0]), "lng": float(PIN[1])})
        self.assertEqual(set(r.data["visit"]), {"date", "date_label", "slot"})
        self.assertEqual(r.data["browser_key"], "browser-test-key")
        flat = str(r.data)
        for secret in ("Sharma", self.customer.mobile, "priya@example.com", "7 Sample Road"):
            self.assertNotIn(secret, flat)

    def test_every_failure_is_the_same_410_shape(self):
        bodies = {}
        bodies["invalid"] = self.public("view", {"token": "x" * 43})
        bodies["missing"] = self.public("view", {})
        old, _ = self.new_link()
        cur, data = self.new_link()
        bodies["replaced"] = self.public("view", {"token": old})
        AddressLocationLink.objects.filter(pk=data["link_id"]).update(expires_at=timezone.now() - timedelta(seconds=1))
        bodies["expired"] = self.public("view", {"token": cur})
        t3, _ = self.new_link()
        Booking.objects.filter(pk=self.booking.pk).update(status="sample_collected")
        bodies["locked"] = self.public("view", {"token": t3})
        for name, r in bodies.items():
            self.assertEqual(r.status_code, 410, name)
            self.assertEqual(set(r.data), {"code", "detail"}, name)
        self.assertEqual(bodies["invalid"].data, bodies["missing"].data)
        self.assertEqual(bodies["invalid"].data["code"], "invalid")
        self.assertEqual({bodies[k].data["code"] for k in ("replaced", "expired", "locked")},
                         {"replaced", "expired", "locked"})
        # Submit / pincode / proxies on a dead link: the same 410.
        for op, body in (("submit", self.form(old)), ("pincode", {"token": old, "pincode": "110016"}),
                         ("geo/center", {"token": old})):
            r = self.public(op, body)
            self.assertEqual((r.status_code, r.data["code"]), (410, "replaced"), op)

    def test_text_and_keep_confirms_and_clears_stale(self):
        Address.objects.filter(pk=self.addr.pk).update(geo_stale=True)
        token, _ = self.new_link()
        with self.captureOnCommitCallbacks(execute=True):
            r = self.public("submit", self.form(token, line1="12A Fake Park", landmark="Opp. school"))
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data, {"ok": True, "changed": ["line1", "landmark"]})
        a = Address.objects.get(pk=self.addr.pk)
        self.assertEqual((a.line1, a.landmark, a.geo_stale), ("12A Fake Park", "Opp. school", False))
        self.assertEqual((a.latitude, a.longitude), PIN)
        self.assertIsNotNone(a.customer_link_updated_at)
        ev = AddressGeoEvent.objects.filter(address=a).first()
        self.assertEqual((ev.action, ev.by_id, ev.booking_id), ("confirm", self.customer.id, self.booking.id))

    def test_new_pin_source_mapping(self):
        cases = [
            ({"method": "device", "lat": NEW_PIN[0], "lng": NEW_PIN[1], "accuracy_m": 12}, "customer_device"),
            ({"method": "pin", "lat": NEW_PIN[0] + 0.001, "lng": NEW_PIN[1]}, "map_pin"),
            ({"method": "coordinates", "link": f"{NEW_PIN[0] + 0.002}, {NEW_PIN[1]}"}, "coordinates"),
        ]
        for pin, source in cases:
            token, _ = self.new_link()
            with self.captureOnCommitCallbacks(execute=True):
                r = self.public("submit", self.form(token, pin={"choice": "new", **pin}))
            self.assertEqual(r.status_code, 200, r.data)
            self.assertIn("pin", r.data["changed"])
            a = Address.objects.get(pk=self.addr.pk)
            self.assertEqual((a.geo_source, a.geo_captured_by_id), (source, self.customer.id), source)
            ev = AddressGeoEvent.objects.filter(address=a).first()
            self.assertEqual((ev.action, ev.booking_id), ("replace", self.booking.id))
        # No extra "location_update" history row: one address_change row per submit.
        self.assertFalse(BookingActionTracker.objects.filter(booking=self.booking, action="location_update").exists())

    def test_field_errors(self):
        token, _ = self.new_link()
        r = self.public("submit", self.form(token, pincode="999999"))
        self.assertEqual((r.status_code, r.data["code"]), (400, "invalid"))
        self.assertEqual(r.data["fields"], {"pincode": "We don't recognise this pincode."})
        r = self.public("submit", self.form(token, line1="   ", pincode="12"))
        self.assertEqual(set(r.data["fields"]), {"line1", "pincode"})
        r = self.public("submit", self.form(token, landmark="x" * 151))
        self.assertEqual(set(r.data["fields"]), {"landmark"})
        r = self.public("submit", self.form(token, pin={"choice": "new", "method": "pin", "lat": 51.5, "lng": -0.1}))
        self.assertEqual((r.status_code, r.data["code"]), (400, "outside_india"))
        r = self.public("submit", self.form(token, pin={"choice": "new", "method": "teleport"}))
        self.assertEqual(r.data["code"], "invalid_method")
        self.assertEqual(AddressLinkSubmission.objects.count(), 0)
        self.assertEqual(Address.objects.get(pk=self.addr.pk).line1, "12 Fake Park")

    def test_repeat_submits_record_old_and_new(self):
        token, _ = self.new_link()
        with self.captureOnCommitCallbacks(execute=True):
            self.public("submit", self.form(token, landmark="First"))
        with self.captureOnCommitCallbacks(execute=True):
            r = self.public("submit", self.form(token, landmark="Second", pincode="110017"))
        self.assertEqual(r.data["changed"], ["landmark", "pincode"])
        first, second = AddressLinkSubmission.objects.order_by("submitted_at", "id")
        self.assertEqual((first.old["landmark"], first.new["landmark"]), ("", "First"))
        self.assertEqual((second.old["landmark"], second.new["landmark"]), ("First", "Second"))
        self.assertEqual((second.old["pincode"], second.new["pincode"]), ("110016", "110017"))
        self.assertEqual(second.pin_choice, "keep")
        self.assertEqual(AddressLocationLink.objects.get().submit_count, 2)
        # The page reopened: prefilled with what was saved.
        v = self.public("view", {"token": token}).data
        self.assertEqual((v["address"]["landmark"], v["address"]["pincode"]), ("Second", "110017"))

    def test_keep_without_a_pin_saves_text_only(self):
        token, _ = self.new_link(context="customer", context_id=self.customer.id, address_id=self.addr_nopin.id)
        self.assertIsNone(self.public("view", {"token": token}).data["pin"])
        with self.captureOnCommitCallbacks(execute=True):
            r = self.public("submit", self.form(token, line1="7 Sample Road", line2="", pincode="110017"))
        self.assertEqual(r.data["changed"], [])
        self.assertFalse(AddressGeoEvent.objects.filter(address=self.addr_nopin).exists())

    def test_pincode_lookup(self):
        token, _ = self.new_link()
        r = self.public("pincode", {"token": token, "pincode": "110017"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data, {"id": self.loc2.id, "pincode": "110017", "city": "New Delhi", "state": "Delhi"})
        self.assertEqual(self.public("pincode", {"token": token, "pincode": "999999"}).status_code, 404)
        self.assertEqual(self.public("pincode", {"token": token, "pincode": "11"}).status_code, 400)

    def test_proxy_forces_near_to_the_link_address(self):
        token, _ = self.new_link()
        with mock.patch("users.services.google_maps.is_enabled", return_value=True), \
                mock.patch("users.services.google_maps.area_bounds", return_value=None) as bounds, \
                mock.patch("users.services.google_maps.autocomplete", return_value=[]) as ac:
            r = self.public("geo/autocomplete", {"token": token, "q": "fake park", "near": self.addr_other.id})
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data, {"results": []})
        bounds.assert_called_once_with("110016, New Delhi, Delhi, India")
        ac.assert_called_once()
        r = self.public("geo/center", {"token": token})
        self.assertEqual((r.data["kind"], r.data["lat"]), ("pin", float(PIN[0])))
        r = self.public("geo/parse", {"token": token, "text": "28.62, 77.21"})
        self.assertEqual(r.data["kind"], "coordinates")
        r = self.public("geo/reverse", {"token": token, "lat": 28.62, "lng": 77.21})
        self.assertEqual(r.status_code, 503)   # no server key in tests
        self.assertEqual(self.public("geo/search", {"token": token, "q": "abc"}).status_code, 404)

    def test_public_routes_ignore_logins(self):
        token, _ = self.new_link()
        c = APIClient()
        c.force_authenticate(self.outsider)
        r = c.post("/api/public/location-link/view/", {"token": token}, format="json")
        self.assertEqual(r.status_code, 200)

    def test_view_throttle_per_ip(self):
        token, _ = self.new_link()
        ip = {"HTTP_X_FORWARDED_FOR": "203.0.113.9"}
        for _ in range(30):
            self.assertEqual(self.public("view", {"token": token}, **ip).status_code, 200)
        self.assertEqual(self.public("view", {"token": token}, **ip).status_code, 429)
        self.assertEqual(self.public("view", {"token": token}, HTTP_X_FORWARDED_FOR="203.0.113.10").status_code, 200)

    def test_submit_throttle_per_token_and_ip(self):
        token, _ = self.new_link()
        for i in range(20):
            self.assertEqual(self.public("submit", self.form(token, landmark=f"L{i}")).status_code, 200)
        self.assertEqual(self.public("submit", self.form(token)).status_code, 429)
        cache.clear()
        for i in range(30):
            self.public("submit", self.form(f"unknown-{i}"), HTTP_X_FORWARDED_FOR="203.0.113.20")
        self.assertEqual(self.public("submit", self.form(token), HTTP_X_FORWARDED_FOR="203.0.113.20").status_code, 429)

    def test_proxy_throttle_per_token(self):
        token, _ = self.new_link()
        for _ in range(40):
            self.assertEqual(self.public("geo/center", {"token": token}).status_code, 200)
        self.assertEqual(self.public("geo/center", {"token": token}).status_code, 429)

    def test_no_token_or_coordinates_in_logs(self):
        token, data = self.new_link()
        with self.assertLogs(level="DEBUG") as logs:
            logging.getLogger("users.location_links").info("marker")
            self.public("view", {"token": token})
            with self.captureOnCommitCallbacks(execute=True):
                self.public("submit", self.form(token, line1="12B Fake Park",
                                                pin={"choice": "new", "method": "pin",
                                                     "lat": NEW_PIN[0], "lng": NEW_PIN[1]}))
            self.public("view", {"token": "bad-token-value"})
            self.new_link()
            self.public("view", {"token": token})
        text = "\n".join(logs.output)
        self.assertIn("location link submit", text)
        nonces = list(AddressLocationLink.objects.values_list("secret_nonce", flat=True))
        for secret in (token, "bad-token-value", *nonces, str(NEW_PIN[0]), "28.6139", "12B Fake Park", data["url"]):
            self.assertNotIn(secret, text)


class ConcurrentSubmitTests(TransactionTestCase):
    """Two submits at once are applied one after the other (link row locked)."""

    def setUp(self):
        make_people(self)
        self.addr = Address.objects.create(user=self.customer, line1="12 Fake Park", location=self.loc)
        self.link, self.url = svc.create_link(address=self.addr, context="customer",
                                              context_id=self.customer.id, user=self.admin, channels=())
        self.token = self.url.rsplit("/", 1)[1]

    def test_two_threads_two_ordered_rows(self):
        barrier = threading.Barrier(2)
        errors = []

        def run(landmark):
            try:
                barrier.wait(5)
                svc.submit(self.token, {"line1": "12 Fake Park", "landmark": landmark, "pincode": "110016",
                                        "pin": {"choice": "keep"}})
            except Exception as exc:  # pragma: no cover - surfaced below
                errors.append(exc)
            finally:
                connection.close()

        with mock.patch("notifications.utils.push_service.send_expo_push_notification"):
            threads = [threading.Thread(target=run, args=(m,)) for m in ("One", "Two")]
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)
        self.assertEqual(errors, [])
        rows = list(AddressLinkSubmission.objects.order_by("id"))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1].old["landmark"], rows[0].new["landmark"])  # no lost update
        self.assertEqual(AddressLocationLink.objects.get(pk=self.link.pk).submit_count, 2)


# ===========================================================================
# BE-5: email
# ===========================================================================
@override_settings(**SETTINGS)
class EmailTests(LinkBase):
    def test_sent_and_notification_row_is_redacted(self):
        token, data = self.new_link()
        self.assertEqual(len(mail.outbox), 1)
        msg = mail.outbox[0]
        self.assertEqual(msg.to, ["priya@example.com"])
        self.assertEqual(msg.subject, "DrPathCare: please confirm your address and location")
        html = msg.alternatives[0][0]
        self.assertIn(data["url"], html)
        self.assertIn("Hi Priya", html)
        self.assertIn("for your visit on", html)
        note = Notification.objects.filter(notification_type="email").latest("id")
        self.assertEqual(note.message, f"Location link sent (link #{data['link_id']})")
        self.assertNotIn(token, f"{note.message}{note.subject}{note.error_message}")

    def test_no_email_and_failed(self):
        b = self.make_booking(self.addr_other, [self.agent])
        r = self.create(context_id=b.id)
        self.assertEqual(r.data["email"], {"status": "no_email", "to_masked": None})
        self.assertEqual(len(mail.outbox), 0)
        with mock.patch("django.core.mail.EmailMultiAlternatives.send", side_effect=OSError("smtp down")):
            r = self.create()
        self.assertEqual(r.data["email"]["status"], "failed")
        self.assertEqual(r.status_code, 201)

    def test_daily_cap_per_address(self):
        for i in range(5):
            self.assertEqual(self.create(self.admin).data["email"]["status"], "sent", i)
        r = self.create(self.admin)
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.data["email"]["status"], "limit")
        self.assertEqual(len(mail.outbox), 5)
        # Another address of the same customer has its own cap.
        r = self.create(self.admin, context="customer", context_id=self.customer.id, address_id=self.addr_nopin.id)
        self.assertEqual(r.data["email"]["status"], "sent")

    def test_masking(self):
        self.assertEqual(svc.mask_email("asha.k@gmail.com"), "a***@gmail.com")
        self.assertEqual(svc.mask_email("x@y.in"), "x***@y.in")
        self.assertEqual(svc.mask_email("nope"), "")


# ===========================================================================
# BE-6: side effects (history, phlebo push, agent notice)
# ===========================================================================
@override_settings(**SETTINGS)
class SideEffectTests(LinkBase):
    def test_history_row_without_text_or_coordinates(self):
        token, _ = self.new_link()
        with self.captureOnCommitCallbacks(execute=True):
            self.public("submit", self.form(token, line1="12C Fake Park", pincode="110017",
                                            pin={"choice": "new", "method": "device",
                                                 "lat": NEW_PIN[0], "lng": NEW_PIN[1], "accuracy_m": 9}))
        row = BookingActionTracker.objects.filter(booking=self.booking, action="address_change").latest("created_at")
        self.assertEqual(row.notes,
                         "Updated by customer via link: address text, pincode 110016 → 110017, pin (Use my location)")
        self.assertEqual(row.user_id, self.customer.id)
        self.assertNotIn("Fake Park", row.notes)
        with self.captureOnCommitCallbacks(execute=True):
            self.public("submit", self.form(token, line1="12C Fake Park", pincode="110017"))
        notes = set(BookingActionTracker.objects.filter(booking=self.booking, action="address_change")
                    .values_list("notes", flat=True))
        self.assertEqual(notes, {
            "Updated by customer via link: address text, pincode 110016 → 110017, pin (Use my location)",
            "Confirmed by customer via link (no changes)",
        })

    def test_phlebo_push_on_change_not_on_plain_keep(self):
        token, _ = self.new_link()
        PhleboVisit.objects.create(booking=self.booking, phlebo=self.phlebo, date=today_ist())
        with self.captureOnCommitCallbacks(execute=True):
            self.public("submit", self.form(token))                    # keep, no edits
        self.assertEqual(self.phlebo_pushes(), [])
        self.assertTrue(PhleboVisit.objects.filter(booking=self.booking).exists())
        with self.captureOnCommitCallbacks(execute=True):
            self.public("submit", self.form(token, pin={"choice": "new", "method": "pin",
                                                        "lat": NEW_PIN[0], "lng": NEW_PIN[1]}))
        pushes = self.phlebo_pushes()
        self.assertEqual(len(pushes), 1)
        self.assertEqual(pushes[0].kwargs["user_ids"], [self.phlebo.id])
        self.assertEqual(pushes[0].kwargs["title"], "Address updated")
        self.assertFalse(PhleboVisit.objects.filter(booking=self.booking).exists())  # arrival restarts

    def test_no_phlebo_push_for_a_future_visit(self):
        Booking.objects.filter(pk=self.booking.pk).update(scheduled_date=today_ist() + timedelta(days=2))
        token, _ = self.new_link()
        with self.captureOnCommitCallbacks(execute=True):
            self.public("submit", self.form(token, landmark="Gate"))
        self.assertEqual(self.phlebo_pushes(), [])

    def test_agent_notice_recipients_and_combining(self):
        token, _ = self.new_link(u=self.tl)
        with self.captureOnCommitCallbacks(execute=True):
            self.public("submit", self.form(token, landmark="One"))
        notices = self.notices()
        self.assertEqual(len(notices), 1)
        kw = notices[0].kwargs
        self.assertEqual(kw["user_ids"], [self.tl.id, self.agent.id])
        self.assertEqual(kw["title"], "Customer updated address")
        ref = Booking.objects.get(pk=self.booking.pk).ref_id
        self.assertEqual(kw["body"], f"Priya updated the address for {ref}.")
        self.assertEqual(kw["extra_data"]["booking_id"], str(self.booking.id))
        # A second submit within 10 minutes: combined (no new notice).
        with self.captureOnCommitCallbacks(execute=True):
            self.public("submit", self.form(token, landmark="Two"))
        self.assertEqual(len(self.notices()), 1)
        self.assertEqual(AddressLinkSubmission.objects.filter(notified_at__isnull=False).count(), 1)
        # After 10 minutes: a new notice.
        AddressLinkSubmission.objects.update(notified_at=timezone.now() - timedelta(minutes=11))
        with self.captureOnCommitCallbacks(execute=True):
            self.public("submit", self.form(token, landmark="Three"))
        self.assertEqual(len(self.notices()), 2)

    def test_creator_who_is_the_agent_is_notified_once(self):
        token, _ = self.new_link(u=self.agent)
        with self.captureOnCommitCallbacks(execute=True):
            self.public("submit", self.form(token, landmark="One"))
        self.assertEqual(self.notices()[0].kwargs["user_ids"], [self.agent.id])

    def test_booking_address_change_still_pushes_through_the_shared_helper(self):
        from bookings.services.booking_address import change_booking_address
        with self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(change_booking_address(self.booking, self.addr_nopin.id, self.admin))
        self.assertEqual(len(self.phlebo_pushes()), 1)


# ===========================================================================
# BE-7: auto-send on booking create
# ===========================================================================
@override_settings(**{**SETTINGS, "LOCATION_LINK_AUTOSEND": True})
class AutoSendTests(LinkBase):
    def setUp(self):
        super().setUp()
        p = mock.patch("bookings.signals._dispatch_after_commit", side_effect=lambda fn: fn())
        p.start()
        self.addCleanup(p.stop)
        mail.outbox = []

    def book(self, address, **kw):
        with self.captureOnCommitCallbacks(execute=True):
            return Booking.objects.create(user=address.user, address=address, status=kw.pop("status", "open"),
                                          scheduled_date=today_ist() + timedelta(days=1), **kw)

    def auto_links(self, booking):
        return AddressLocationLink.objects.filter(booking=booking, origin="auto")

    def test_sends_once_for_an_eligible_booking(self):
        b = self.book(self.addr_nopin)
        link = self.auto_links(b).get()
        self.assertEqual((link.created_by_id, link.context, link.email_status), (None, "booking", "sent"))
        self.assertEqual(len(mail.outbox), 1)
        with self.captureOnCommitCallbacks(execute=True):
            b.status = "verified"
            b.save()
        self.assertEqual(self.auto_links(b).count(), 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(svc.auto_send_for_booking(b.pk), None)   # once per booking
        status = self.as_user(self.admin).get("/api/crm/location-links/status/",
                                              {"context": "booking", "context_id": str(b.id)}).data
        self.assertEqual(status["links"][0]["origin"], "auto")

    def test_not_sent(self):
        cases = {
            "pinned": dict(address=self.addr),
            "no email": dict(address=self.addr_other),
            "cancelled": dict(address=self.addr_nopin, status="cancelled"),
            "inactive": dict(address=self.addr_nopin, is_active=False),
        }
        for name, kw in cases.items():
            b = self.book(kw.pop("address"), **kw)
            self.assertFalse(self.auto_links(b).exists(), name)
        self.assertEqual(len(mail.outbox), 0)

    def test_test_customer_excluded(self):
        tester = User.objects.create(mobile=next_mobile(), first_name="Test", last_name="User",
                                     email="qa@example.com")
        a = Address.objects.create(user=tester, line1="1 QA Lane", location=self.loc)
        self.assertFalse(self.auto_links(self.book(a)).exists())

    def test_kill_switch_off(self):
        with override_settings(LOCATION_LINK_AUTOSEND=False):
            b = self.book(self.addr_nopin)
        self.assertFalse(self.auto_links(b).exists())

    def test_cap_used_up(self):
        for _ in range(5):
            self.create(self.admin, context="customer", context_id=self.customer.id, address_id=self.addr_nopin.id)
        mail.outbox = []
        b = self.book(self.addr_nopin)
        self.assertFalse(self.auto_links(b).exists())
        self.assertEqual(len(mail.outbox), 0)

    def test_failure_never_blocks_booking_creation(self):
        with mock.patch("users.services.location_links.create_link", side_effect=RuntimeError("boom")), \
                self.assertLogs("users.location_links", "ERROR"):
            b = self.book(self.addr_nopin)
        self.assertTrue(Booking.objects.filter(pk=b.pk).exists())
        self.assertFalse(self.auto_links(b).exists())


# ===========================================================================
# BE-8: serializers, admin
# ===========================================================================
@override_settings(**SETTINGS)
class SerializerTests(LinkBase):
    def submit_once(self):
        token, _ = self.new_link()
        with self.captureOnCommitCallbacks(execute=True):
            self.public("submit", self.form(token, landmark="Near park"))

    def test_fields_in_address_payloads(self):
        self.submit_once()
        crm = self.as_user(self.admin).get(f"/api/crm/addresses/{self.addr.id}/").data
        self.assertEqual(crm["landmark"], "Near park")
        self.assertIsNotNone(crm["customer_link_updated_at"])
        client = self.as_user(self.customer).get(f"/api/client/addresses/{self.addr.id}/").data
        self.assertEqual(client["landmark"], "Near park")
        self.assertIn("customer_link_updated_at", client)
        detail = self.as_user(self.admin).get(f"/api/bookings/{self.booking.id}/").data["address_detail"]
        self.assertEqual(detail["landmark"], "Near park")
        self.assertIsNotNone(detail["customer_link_updated_at"])
        m = self.as_user(self.admin).get(f"/api/crm/bookings/{self.booking.id}/map/").data["address"]
        self.assertEqual(m["landmark"], "Near park")
        self.assertIsNotNone(m["customer_link_updated_at"])

    def test_landmark_writable_timestamp_read_only(self):
        r = self.as_user(self.customer).patch(f"/api/client/addresses/{self.addr.id}/",
                                              {"landmark": "Blue gate", "customer_link_updated_at":
                                                  "2020-01-01T00:00:00Z"}, format="json")
        self.assertEqual(r.status_code, 200, r.data)
        a = Address.objects.get(pk=self.addr.pk)
        self.assertEqual(a.landmark, "Blue gate")
        self.assertIsNone(a.customer_link_updated_at)

    def test_admin_is_read_only_and_hides_the_token(self):
        from django.contrib import admin as dj_admin
        ma = dj_admin.site._registry[AddressLocationLink]
        self.assertFalse(ma.has_add_permission(None))
        self.assertFalse(ma.has_change_permission(None))
        self.assertIn("token_hash", ma.exclude)
        self.assertIn("secret_nonce", ma.exclude)
        self.assertIn(AddressLinkSubmission, dj_admin.site._registry)
