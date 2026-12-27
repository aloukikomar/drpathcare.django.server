"""
Geo pins, phase 1 (PLAN_geo_location.md BE-1..BE-11).

No real network: every test runs with requests' Session.request patched to
fail, socket.getaddrinfo is mocked for the short-link resolver, and the Google
wrapper's _get / _post are mocked. No notifications are sent.
"""
import importlib.util
import itertools
import os
import re
import socket
from decimal import Decimal
from unittest import mock

import requests
from django.core.cache import cache
from django.db import connection
from django.test import SimpleTestCase, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APITestCase

from bookings.models import Booking
from bookings.utils import staff_scope
from bookings.models.booking_tracker import BookingActionTracker
from users.models import Address, AddressGeoEvent, Location, Role, User
from users.services import geo as geo_service

from users.services.geo_parse import GeoParseError, parse_location_text

_mobiles = itertools.count(1)
LOCMEM = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "geo-tests"}}
KEYS = dict(GOOGLE_MAPS_SERVER_KEY="srv-test-key", GOOGLE_MAPS_BROWSER_KEY="browser-test-key", GOOGLE_MAPS_MAP_ID="map-test-id")
NO_KEYS = dict(GOOGLE_MAPS_SERVER_KEY=None, GOOGLE_MAPS_BROWSER_KEY=None, GOOGLE_MAPS_MAP_ID=None)

# Fake coordinates only.
LAT, LNG = "28.613900", "77.209000"


def next_mobile():
    return f"96{next(_mobiles):08d}"


class _NoNetworkMixin:
    def setUp(self):
        super().setUp()
        cache.clear()
        for target in (
            "bookings.signals.send_booking_notifications",
            "notifications.signals.send_expo_push_notification",
            "notifications.utils.booking_notifications.send_sms_from_template",
        ):
            p = mock.patch(target)
            p.start()
            self.addCleanup(p.stop)
        guard = mock.patch(
            "requests.sessions.Session.request",
            side_effect=AssertionError("real HTTP attempted in a test"),
        )
        guard.start()
        self.addCleanup(guard.stop)


def resp(status=200, location=None, json_data=None):
    r = mock.Mock()
    r.status_code = status
    r.headers = {"Location": location} if location else {}
    r.json.return_value = json_data if json_data is not None else {}
    return r


PUBLIC_DNS = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("142.250.0.1", 443))]
PRIVATE_DNS = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 443))]


# ===========================================================================
# Parser (pure)
# ===========================================================================
@override_settings(CACHES=LOCMEM)
class ParserTests(_NoNetworkMixin, SimpleTestCase):
    def point(self, text, kind):
        r = parse_location_text(text)
        self.assertEqual(r.kind, kind, text)
        return float(r.lat), float(r.lng)

    def test_decimal(self):
        for text in ("28.613900, 77.209000", "28.6139 77.2090", "28.6139,77.2090", " (28.6139, 77.209) "):
            self.assertEqual(self.point(text, "coordinates"), (28.6139, 77.209), text)

    def test_negative_decimal(self):
        self.assertEqual(self.point("-33.8688, 151.2093", "coordinates"), (-33.8688, 151.2093))

    def test_dms(self):
        lat, lng = self.point("28°36'50.0\"N 77°12'32.4\"E", "coordinates")
        self.assertAlmostEqual(lat, 28.613889, places=5)
        self.assertAlmostEqual(lng, 77.209, places=5)
        lat, lng = self.point("33°52'08\"S 151°12'33\"E", "coordinates")
        self.assertLess(lat, 0)

    def test_place_link_prefers_pin(self):
        url = ("https://www.google.com/maps/place/Some+Place/@28.61,77.20,17z/"
               "data=!3m1!4b1!4m6!3m5!1s0x0:0x0!8m2!3d28.6139!4d77.209!16s")
        self.assertEqual(self.point(url, "link"), (28.6139, 77.209))

    def test_map_view(self):
        self.assertEqual(self.point("https://www.google.com/maps/@28.6139,77.2090,15z", "link"), (28.6139, 77.209))

    def test_query_links(self):
        for url in (
            "https://maps.google.com/?q=28.6139,77.2090",
            "https://maps.google.com/?ll=28.6139,77.2090&z=15",
            "https://www.google.com/maps/search/?api=1&query=28.6139,77.2090",
            "https://www.google.com/maps/dir/?api=1&destination=28.6139%2C77.2090",
            "https://www.google.co.in/maps?q=loc:28.6139,77.2090",
            "https://maps.google.co.in/maps?q=28.6139+77.2090",
        ):
            self.assertEqual(self.point(url, "link"), (28.6139, 77.209), url)

    def test_whatsapp_text_with_link(self):
        text = "My location: https://maps.google.com/?q=28.6139,77.2090 see you"
        self.assertEqual(self.point(text, "link"), (28.6139, 77.209))

    def test_path_coordinates(self):
        self.assertEqual(self.point("https://www.google.com/maps/place/28.6139,77.2090", "link"), (28.6139, 77.209))
        self.assertEqual(self.point("https://www.google.com/maps/search/28.6139,+77.2090", "link"), (28.6139, 77.209))

    def test_place_name_link_goes_to_search(self):
        r = parse_location_text("https://maps.google.com/?q=Green+Park+Society")
        self.assertEqual((r.kind, r.query), ("address", "Green Park Society"))
        r = parse_location_text("https://www.google.com/maps/place/Green+Park+Society/")
        self.assertEqual((r.kind, r.query), ("address", "Green Park Society"))

    def test_plus_code_and_address_go_to_search(self):
        self.assertEqual(parse_location_text("7JWVH5V2+2X").kind, "address")
        self.assertEqual(parse_location_text("H5V2+2X New Delhi").kind, "address")
        r = parse_location_text("12 Green Park, New Delhi")
        self.assertEqual((r.kind, r.query), ("address", "12 Green Park, New Delhi"))

    def test_refusals(self):
        cases = {
            "": "empty",
            "https://evil.example.com/maps/@28.6,77.2,15z": "not_google_link",
            "https://goo.gl/abc": "not_google_link",
            "91.0, 77.0": "invalid_coordinates",
            "0, 0": "invalid_coordinates",
            "12": "parse_failed",
            "https://www.google.com/maps": "no_point_in_link",
            "x" * 2001: "too_long",
        }
        for text, code in cases.items():
            with self.assertRaises(GeoParseError, msg=text) as ctx:
                parse_location_text(text)
            self.assertEqual(ctx.exception.code, code, text)


# ===========================================================================
# Short-link resolver (mocked network + DNS)
# ===========================================================================
@override_settings(CACHES=LOCMEM)
class ShortLinkTests(_NoNetworkMixin, SimpleTestCase):
    SHORT = "https://maps.app.goo.gl/AbC123"
    FULL = "https://www.google.com/maps/place/X/@28.61,77.20,17z/data=!3d28.6139!4d77.209"

    def run_chain(self, responses, dns=PUBLIC_DNS, text=None):
        with mock.patch("socket.getaddrinfo", return_value=dns) as gai, \
                mock.patch("requests.sessions.Session.get", side_effect=responses) as get:
            try:
                result = parse_location_text(text or self.SHORT)
                error = None
            except GeoParseError as exc:
                result, error = None, exc
        return result, error, get, gai

    def test_good_chain(self):
        result, error, get, _ = self.run_chain([resp(302, self.FULL)])
        self.assertIsNone(error)
        self.assertEqual((result.kind, float(result.lat), float(result.lng)), ("link", 28.6139, 77.209))
        kwargs = get.call_args.kwargs
        self.assertFalse(kwargs["allow_redirects"])
        self.assertTrue(kwargs["stream"])
        self.assertEqual(kwargs["timeout"], 3)
        self.assertNotIn("Cookie", kwargs["headers"])
        self.assertNotIn("Authorization", kwargs["headers"])

    def test_body_never_read_and_closed(self):
        r = resp(302, self.FULL)
        self.run_chain([r])
        r.close.assert_called_once()
        r.json.assert_not_called()
        r.iter_content.assert_not_called()

    def test_legacy_goo_gl_maps(self):
        result, error, _, _ = self.run_chain([resp(301, self.FULL)], text="https://goo.gl/maps/xyz")
        self.assertIsNone(error)
        self.assertEqual(result.kind, "link")

    def test_consent_continue(self):
        consent = "https://consent.google.com/m?continue=" + requests.utils.quote(self.FULL, safe="")
        result, error, get, _ = self.run_chain([resp(302, consent)])
        self.assertIsNone(error)
        self.assertEqual(float(result.lat), 28.6139)
        self.assertEqual(get.call_count, 1)

    def test_foreign_host_mid_chain_refused(self):
        result, error, get, _ = self.run_chain([
            resp(302, "https://maps.app.goo.gl/next"),
            resp(302, "https://evil.example.com/steal"),
        ])
        self.assertEqual(error.code, "short_link_failed")
        self.assertEqual(get.call_count, 2)

    def test_http_hop_refused(self):
        _, error, _, _ = self.run_chain([resp(302, "http://www.google.com/maps/@28.6,77.2,15z")])
        self.assertEqual(error.code, "short_link_failed")

    def test_private_ip_refused(self):
        _, error, get, gai = self.run_chain([resp(302, self.FULL)], dns=PRIVATE_DNS)
        self.assertEqual(error.code, "short_link_failed")
        get.assert_not_called()
        self.assertTrue(gai.called)

    def test_loopback_and_link_local_refused(self):
        for ip in ("127.0.0.1", "169.254.169.254", "::1"):
            dns = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443))]
            cache.clear()
            _, error, get, _ = self.run_chain([resp(302, self.FULL)], dns=dns)
            self.assertEqual(error.code, "short_link_failed", ip)
            get.assert_not_called()

    def test_five_redirects_ok_six_refused(self):
        hops = [resp(302, f"https://maps.app.goo.gl/h{i}") for i in range(4)] + [resp(302, self.FULL)]
        result, error, get, _ = self.run_chain(hops)
        self.assertIsNone(error)
        self.assertEqual(get.call_count, 5)
        cache.clear()
        hops = [resp(302, f"https://maps.app.goo.gl/h{i}") for i in range(6)]
        _, error, get, _ = self.run_chain(hops)
        self.assertEqual(error.code, "short_link_failed")
        self.assertEqual(get.call_count, 6)

    def test_timeout_refused(self):
        _, error, _, _ = self.run_chain(requests.Timeout())
        self.assertEqual(error.code, "short_link_failed")

    def test_non_redirect_refused(self):
        _, error, _, _ = self.run_chain([resp(404)])
        self.assertEqual(error.code, "short_link_failed")

    def test_http_short_link_refused_without_fetch(self):
        _, error, get, _ = self.run_chain([resp(302, self.FULL)], text="http://maps.app.goo.gl/AbC")
        self.assertEqual(error.code, "short_link_failed")
        get.assert_not_called()

    def test_cached_for_a_day(self):
        self.run_chain([resp(302, self.FULL)])
        result, error, get, _ = self.run_chain([resp(302, self.FULL)])
        self.assertIsNone(error)
        get.assert_not_called()
        self.assertEqual(float(result.lat), 28.6139)

    def test_logs_have_no_link_or_coordinates(self):
        with self.assertLogs("users.geo", level="INFO") as logs:
            self.run_chain([resp(302, self.FULL)])
        text = "\n".join(logs.output)
        self.assertNotIn("AbC123", text)
        self.assertNotIn("28.6", text)
        self.assertNotIn("77.2", text)


# ===========================================================================
# API fixtures
# ===========================================================================
@override_settings(CACHES=LOCMEM, **NO_KEYS)
class GeoAPIBase(_NoNetworkMixin, APITestCase):
    @classmethod
    def setUpTestData(cls):
        def role(name, view_all=False):
            return Role.objects.get_or_create(name=name, defaults={"view_all": view_all})[0]

        r_admin = role("Admin", True)
        r_sm = role("Super Manager", True)
        r_mgr = role("Manager")
        r_tl = role("Team Lead")
        r_agent = role("Agent")
        r_phlebo = role("Phlebo")
        r_verifier = role("Verifier", True)

        def user(first, role=None, parent=None):
            return User.objects.create(mobile=next_mobile(), first_name=first, last_name="Test", role=role, parent=parent)

        cls.admin = user("Adam", r_admin)
        cls.manager = user("Mona", r_mgr)
        cls.tl = user("Tina", r_tl, cls.manager)
        cls.phlebo = user("Ravi", r_phlebo, cls.tl)
        cls.agent = user("Asha", r_agent, cls.tl)
        cls.tl2 = user("Tom", r_tl)
        cls.phlebo2 = user("Pia", r_phlebo, cls.tl2)
        cls.agent2 = user("Zed", r_agent, cls.tl2)
        cls.verifier = user("Vera", r_verifier)
        cls.sm = user("Sam", r_sm)
        cls.sm_child = user("Sid", r_agent, cls.sm)
        cls.customer = user("Cara")
        cls.customer2 = user("Cody")

        cls.loc = Location.objects.create(pincode="110016", city="New Delhi", state="Delhi")
        cls.addr = Address.objects.create(user=cls.customer, line1="12 Green Park", line2="Near Park", location=cls.loc)
        cls.addr2 = Address.objects.create(user=cls.customer2, line1="5 Hauz Khas", line2="", location=cls.loc)
        cls.addr_old = Address.objects.create(user=cls.customer, line1="Old house", line2="", location=cls.loc)
        cls.addr_dead = Address.objects.create(user=cls.customer2, line1="Wrong entry", line2="", location=cls.loc)

        def booking(cust, address, users, **kw):
            b = Booking.objects.create(user=cust, address=address, **kw)
            b.assigned_users.set(users)
            return b

        cls.b1 = booking(cls.customer, cls.addr, [cls.agent, cls.phlebo])
        cls.b2 = booking(cls.customer2, cls.addr2, [cls.agent2, cls.phlebo2])
        cls.b_done = booking(cls.customer, cls.addr_old, [cls.phlebo], status="completed")
        cls.b_dead = booking(cls.customer2, cls.addr_dead, [cls.agent], is_active=False)

    def as_user(self, user):
        self.client.force_authenticate(user)
        return self.client

    def lookup(self, user, url):
        """POST a geo lookup: "path/?a=1&b=2" -> POST path/ with JSON {a, b} (S8: no inputs in URLs)."""
        from urllib.parse import parse_qsl
        path, _, qs = url.partition("?")
        body = dict(parse_qsl(qs, keep_blank_values=True))
        return self.as_user(user).post(path, body, format="json")

    def post_geo(self, user, url, **body):
        return self.as_user(user).post(url, body, format="json")

    @staticmethod
    def booking_url(b):
        return f"/api/crm/bookings/{b.pk}/geo/"

    @staticmethod
    def crm_addr_url(a):
        return f"/api/crm/addresses/{a.pk}/geo/"

    @staticmethod
    def client_addr_url(a):
        return f"/api/client/addresses/{a.pk}/geo/"

    def pin(self, **extra):
        return {"method": "pin", "lat": LAT, "lng": LNG, **extra}


# ===========================================================================
# Migration / model
# ===========================================================================
class MigrationSafetyTests(TestCase):
    def test_raw_insert_without_geo_columns(self):
        u = User.objects.create(mobile=next_mobile(), first_name="Raw")
        with connection.cursor() as cur:
            cur.execute(
                "INSERT INTO users_address (user_id, line1, is_default) VALUES (%s, %s, false) RETURNING id",
                [u.id, "Raw insert"],
            )
            new_id = cur.fetchone()[0]
        a = Address.objects.get(pk=new_id)
        self.assertEqual(a.geo_source, "")
        self.assertFalse(a.geo_stale)
        self.assertIsNone(a.latitude)

    def test_check_constraint(self):
        from django.db import IntegrityError, transaction
        u = User.objects.create(mobile=next_mobile(), first_name="Chk")
        with self.assertRaises(IntegrityError), transaction.atomic():
            Address.objects.create(user=u, line1="x", latitude=Decimal("10"))
        with self.assertRaises(IntegrityError), transaction.atomic():
            Address.objects.create(user=u, line1="x", latitude=Decimal("95"), longitude=Decimal("10"))


# ===========================================================================
# Permissions (the stack rule)
# ===========================================================================
class PermissionTests(GeoAPIBase):
    def test_booking_route_stack(self):
        allowed = [self.phlebo, self.tl, self.manager, self.agent, self.admin]
        for u in allowed:
            r = self.post_geo(u, self.booking_url(self.b1), **self.pin(replace=True))
            self.assertEqual(r.status_code, 200, (u.first_name, r.data))

    def test_booking_route_outside_stack_403(self):
        for u in (self.verifier, self.sm):  # view_all: can see it, not in its stack
            r = self.post_geo(u, self.booking_url(self.b1), **self.pin())
            self.assertEqual(r.status_code, 403, u.first_name)
            self.assertEqual(r.data["code"], "geo_not_allowed")
            self.assertEqual(r.data["detail"], geo_service.REASON_NOT_IN_STACK)

    def test_booking_route_not_visible_404(self):
        for u in (self.phlebo, self.agent2, self.sm_child):
            r = self.post_geo(u, self.booking_url(self.b2 if u is self.phlebo else self.b1), **self.pin())
            self.assertEqual(r.status_code, 404, u.first_name)

    def test_customer_on_crm_routes_403(self):
        self.assertEqual(self.post_geo(self.customer, self.booking_url(self.b1), **self.pin()).status_code, 403)
        self.assertEqual(self.post_geo(self.customer, self.crm_addr_url(self.addr), **self.pin()).status_code, 403)

    def test_inactive_booking_400(self):
        r = self.post_geo(self.agent, self.booking_url(self.b_dead), **self.pin())
        self.assertEqual((r.status_code, r.data["code"]), (400, "booking_inactive"))

    def test_address_route(self):
        # agent2 (other team), verifier, Super Manager outside the tree: 403
        for u in (self.agent2, self.verifier, self.sm, self.sm_child):
            r = self.post_geo(u, self.crm_addr_url(self.addr), **self.pin())
            self.assertEqual(r.status_code, 403, u.first_name)
            self.assertEqual(r.data["code"], "geo_not_allowed")
        # via any active booking, any status (completed)
        r = self.post_geo(self.phlebo, self.crm_addr_url(self.addr_old), **self.pin())
        self.assertEqual(r.status_code, 200)
        r = self.post_geo(self.tl, self.crm_addr_url(self.addr_old), **self.pin(replace=True))
        self.assertEqual(r.status_code, 200)
        r = self.post_geo(self.admin, self.crm_addr_url(self.addr2), **self.pin())
        self.assertEqual(r.status_code, 200)

    def test_soft_deleted_booking_does_not_count(self):
        r = self.post_geo(self.agent, self.crm_addr_url(self.addr_dead), **self.pin())
        self.assertEqual(r.status_code, 403)

    def test_customer_client_route(self):
        r = self.post_geo(self.customer, self.client_addr_url(self.addr), method="device", lat=LAT, lng=LNG, accuracy_m=12)
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data["geo"]["source"], "customer_device")
        self.assertIsNone(r.data["geo"]["captured_by"])
        r = self.post_geo(self.customer, self.client_addr_url(self.addr2), **self.pin())
        self.assertEqual(r.status_code, 404)

    def test_can_edit_helper(self):
        self.assertTrue(geo_service.can_edit_address_geo(self.phlebo, self.addr, booking=self.b1))
        self.assertFalse(geo_service.can_edit_address_geo(self.verifier, self.addr, booking=self.b1))
        self.assertTrue(geo_service.can_edit_address_geo(self.customer, self.addr, client_route=True))
        self.assertFalse(geo_service.can_edit_address_geo(self.customer, self.addr2, client_route=True))
        self.assertTrue(geo_service.can_edit_address_geo(self.tl, self.addr))
        self.assertFalse(geo_service.can_edit_address_geo(self.agent2, self.addr))


# ===========================================================================
# Writes: sources, events, tracker, validation, 409
# ===========================================================================
class WriteTests(GeoAPIBase):
    def source_for(self, user, url, **body):
        Address.objects.filter(pk=self.addr.pk).update(latitude=None, longitude=None)
        r = self.post_geo(user, url, **body)
        self.assertEqual(r.status_code, 200, r.data)
        return r.data["geo"]["source"]

    def test_server_decided_source(self):
        b, ca, cl = self.booking_url(self.b1), self.crm_addr_url(self.addr), self.client_addr_url(self.addr)
        dev = {"method": "device", "lat": LAT, "lng": LNG, "accuracy_m": 9, "source": "phlebo_device"}
        self.assertEqual(self.source_for(self.customer, cl, **dev), "customer_device")
        self.assertEqual(self.source_for(self.phlebo, b, **dev), "phlebo_device")
        self.assertEqual(self.source_for(self.phlebo, ca, **dev), "phlebo_device")
        for staff in (self.agent, self.tl, self.admin):
            self.assertEqual(self.source_for(staff, b, **{**dev, "source": "customer_device"}), "staff_device")
        for u, url in ((self.customer, cl), (self.agent, b), (self.admin, ca)):
            self.assertEqual(self.source_for(u, url, method="pin", lat=LAT, lng=LNG, source="phlebo_device"), "map_pin")
            self.assertEqual(self.source_for(u, url, method="link", link="https://maps.google.com/?q=28.6139,77.2090"), "map_link")
            self.assertEqual(self.source_for(u, url, method="coordinates", text="28.6139, 77.2090"), "coordinates")
            self.assertEqual(self.source_for(u, url, method="link", text="28.6139, 77.2090"), "coordinates")

    @override_settings(**KEYS)
    def test_search_method_re_resolves_place_id(self):
        g = {"status": "OK", "results": [{"formatted_address": "Somewhere", "place_id": "ChIJplace0001",
                                           "geometry": {"location": {"lat": 28.6, "lng": 77.2}}}]}
        with mock.patch("users.services.google_maps._get", return_value=resp(200, json_data=g)) as get:
            r = self.post_geo(self.agent, self.booking_url(self.b1), method="search", place_id="ChIJplace0001")
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data["geo"]["source"], "address_search")
        self.assertEqual((r.data["geo"]["lat"], r.data["geo"]["lng"]), (28.6, 77.2))
        self.assertEqual(get.call_args_list[0].kwargs["params"]["place_id"], "ChIJplace0001")
        self.addr.refresh_from_db()
        self.assertEqual(self.addr.geo_place_id, "")  # not served by a search / place call: not kept

    def test_search_method_without_key_503(self):
        r = self.post_geo(self.agent, self.booking_url(self.b1), method="search", place_id="ChIJplace0001")
        self.assertEqual((r.status_code, r.data["code"]), (503, "geo_search_unavailable"))

    def test_link_method_with_address_text(self):
        r = self.post_geo(self.agent, self.booking_url(self.b1), method="link", link="https://maps.google.com/?q=Green+Park")
        self.assertEqual((r.status_code, r.data["code"]), (400, "not_a_point"))

    def test_event_and_tracker(self):
        r = self.post_geo(self.phlebo, self.booking_url(self.b1), method="device", lat=LAT, lng=LNG, accuracy_m=8)
        self.assertEqual(r.data["action"], "set")
        ev = AddressGeoEvent.objects.get(address=self.addr)
        self.assertEqual((ev.action, ev.source, ev.booking_id, ev.by_id, ev.accuracy_m), ("set", "phlebo_device", self.b1.pk, self.phlebo.pk, 8))
        row = BookingActionTracker.objects.get(booking=self.b1, action="location_update")
        self.assertIn("Customer location saved", row.notes)
        self.assertIn("Ravi", row.notes)
        self.assertNotRegex(row.notes, r"\d")  # no coordinates (no digits at all)
        self.addr.refresh_from_db()
        self.assertEqual((str(self.addr.latitude), str(self.addr.longitude)), (LAT, LNG))
        self.assertEqual(self.addr.geo_captured_by_id, self.phlebo.pk)

    def test_address_route_writes_no_tracker(self):
        self.post_geo(self.tl, self.crm_addr_url(self.addr), **self.pin())
        self.assertFalse(BookingActionTracker.objects.filter(action="location_update").exists())
        self.assertIsNone(AddressGeoEvent.objects.get(address=self.addr).booking_id)

    def test_409_then_replace(self):
        self.post_geo(self.phlebo, self.booking_url(self.b1), method="device", lat=LAT, lng=LNG, accuracy_m=8)
        r = self.post_geo(self.agent, self.booking_url(self.b1), method="pin", lat="28.635500", lng=LNG)
        self.assertEqual((r.status_code, r.data["code"]), (409, "geo_exists"))
        self.assertEqual(r.data["existing"]["captured_by"], {"name": "Ravi Test", "role": "Phlebo"})
        self.assertEqual(r.data["existing"]["source_label"], "Phlebo at the door")
        self.assertEqual(r.data["existing"]["accuracy_m"], 8)
        self.assertTrue(2300 < r.data["distance_m"] < 2500)
        r = self.post_geo(self.agent, self.booking_url(self.b1), method="pin", lat="28.635500", lng=LNG, replace=True)
        self.assertEqual((r.status_code, r.data["action"]), (200, "replace"))
        ev = AddressGeoEvent.objects.filter(address=self.addr, action="replace").get()
        self.assertEqual(str(ev.prev_latitude), LAT)
        self.assertTrue(2300 < ev.distance_from_prev_m < 2500)
        self.assertEqual(BookingActionTracker.objects.filter(booking=self.b1, action="location_update").count(), 2)

    def test_customer_409_hides_staff(self):
        self.post_geo(self.phlebo, self.booking_url(self.b1), **self.pin())
        r = self.post_geo(self.customer, self.client_addr_url(self.addr), **self.pin())
        self.assertEqual(r.status_code, 409)
        self.assertIsNone(r.data["existing"]["captured_by"])

    def test_outside_india(self):
        body = {"method": "pin", "lat": "51.5", "lng": "-0.12"}
        r = self.post_geo(self.agent, self.booking_url(self.b1), **body)
        self.assertEqual((r.status_code, r.data["code"]), (400, "outside_india"))
        r = self.post_geo(self.agent, self.booking_url(self.b1), **body, allow_outside_india=True)
        self.assertEqual(r.status_code, 200)

    def test_validation(self):
        url = self.booking_url(self.b1)
        cases = [
            ({"method": "pin", "lat": "0", "lng": "0"}, "invalid_coordinates"),
            ({"method": "pin", "lat": "91", "lng": LNG}, "invalid_coordinates"),
            ({"method": "pin", "lat": LAT, "lng": "181"}, "invalid_coordinates"),
            ({"method": "pin", "lat": "abc", "lng": LNG}, "invalid_coordinates"),
            ({"method": "pin", "lat": "NaN", "lng": LNG}, "invalid_coordinates"),
            ({"method": "pin"}, "invalid_coordinates"),
            ({"method": "device", "lat": LAT, "lng": LNG, "accuracy_m": -1}, "invalid_accuracy"),
            ({"method": "device", "lat": LAT, "lng": LNG, "accuracy_m": 100001}, "invalid_accuracy"),
            ({"method": "device", "lat": LAT, "lng": LNG, "accuracy_m": 6000}, "accuracy_too_low"),
            ({"method": "teleport", "lat": LAT, "lng": LNG}, "invalid_method"),
            ({"lat": LAT, "lng": LNG}, "invalid_method"),
        ]
        for body, code in cases:
            r = self.post_geo(self.agent, url, **body)
            self.assertEqual((r.status_code, r.data.get("code")), (400, code), body)
        self.assertFalse(AddressGeoEvent.objects.exists())

    def test_low_accuracy_warning(self):
        r = self.post_geo(self.agent, self.booking_url(self.b1), method="device", lat=LAT, lng=LNG, accuracy_m=300)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["warnings"][0]["code"], "low_accuracy")
        r2 = self.post_geo(self.agent, self.booking_url(self.b1), method="pin", lat=LAT, lng=LNG, accuracy_m=5, replace=True)
        self.assertIsNone(r2.data["geo"]["accuracy_m"])  # accuracy only kept for device fixes

    def test_generic_patch_and_post_cannot_write_coordinates(self):
        evil = {"latitude": "28.1", "longitude": "77.1", "geo_source": "phlebo_device", "geo_stale": True}
        r = self.as_user(self.admin).patch(f"/api/crm/addresses/{self.addr.pk}/", evil, format="json")
        self.assertEqual(r.status_code, 200)
        r = self.as_user(self.customer).patch(f"/api/client/addresses/{self.addr.pk}/", evil, format="json")
        self.assertEqual(r.status_code, 200)
        r = self.as_user(self.customer).post("/api/client/addresses/", {
            "line1": "New", "location_id": self.loc.pk, "user_id": self.customer.pk, **evil}, format="json")
        self.assertEqual(r.status_code, 201, r.data)
        for a in Address.objects.filter(user=self.customer):
            self.assertIsNone(a.latitude)
            self.assertEqual(a.geo_source, "")
            self.assertFalse(a.geo_stale)
        self.assertNotIn("latitude", r.data)

    def test_stale_on_edit_and_cleared_by_capture(self):
        self.post_geo(self.phlebo, self.booking_url(self.b1), **self.pin())
        # a non-address change: not stale
        self.as_user(self.customer).patch(f"/api/client/addresses/{self.addr.pk}/", {"is_default": True}, format="json")
        self.addr.refresh_from_db()
        self.assertFalse(self.addr.geo_stale)
        r = self.as_user(self.customer).patch(f"/api/client/addresses/{self.addr.pk}/", {"line1": "14 Green Park"}, format="json")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.data["geo"]["stale"])
        ev = AddressGeoEvent.objects.get(address=self.addr, action="stale")
        self.assertEqual(ev.by_id, self.customer.pk)
        loc2 = Location.objects.create(pincode="110017", city="New Delhi", state="Delhi")
        Address.objects.filter(pk=self.addr.pk).update(geo_stale=False)
        self.as_user(self.admin).patch(f"/api/crm/addresses/{self.addr.pk}/", {"location_id": loc2.pk}, format="json")
        self.addr.refresh_from_db()
        self.assertTrue(self.addr.geo_stale)
        r = self.post_geo(self.phlebo, self.booking_url(self.b1), **self.pin(replace=True))
        self.assertFalse(r.data["geo"]["stale"])

    def test_no_delete_on_booking_route(self):
        r = self.as_user(self.admin).delete(self.booking_url(self.b1))
        self.assertEqual(r.status_code, 405)

    def test_write_throttle(self):
        url = self.booking_url(self.b1)
        codes = [self.post_geo(self.agent, url, **self.pin(replace=True)).status_code for _ in range(31)]
        self.assertEqual(codes[:30], [200] * 30)
        self.assertEqual(codes[30], 429)


# ===========================================================================
# Clear (Admin only)
# ===========================================================================
class ClearTests(GeoAPIBase):
    def test_admin_clear(self):
        self.post_geo(self.phlebo, self.booking_url(self.b1), **self.pin())
        r = self.as_user(self.admin).delete(self.crm_addr_url(self.addr))
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual((r.data["action"], r.data["geo"], r.data["directions_kind"]), ("clear", None, "address"))
        self.addr.refresh_from_db()
        self.assertIsNone(self.addr.latitude)
        self.assertEqual((self.addr.geo_source, self.addr.geo_captured_by_id, self.addr.geo_stale), ("", None, False))
        ev = AddressGeoEvent.objects.get(address=self.addr, action="clear")
        self.assertEqual((str(ev.prev_latitude), str(ev.prev_longitude)), (LAT, LNG))
        self.assertIsNone(ev.latitude)
        self.assertEqual(ev.by_id, self.admin.pk)
        # list falls back to address directions
        r = self.as_user(self.admin).get("/api/bookings-list/")
        row = next(x for x in r.data["results"] if x["id"] == str(self.b1.pk))
        self.assertEqual(row["directions_kind"], "address")
        self.assertIsNone(row["geo"])
        # nothing left: 404
        r = self.as_user(self.admin).delete(self.crm_addr_url(self.addr))
        self.assertEqual((r.status_code, r.data["code"]), (404, "geo_missing"))

    def test_others_cannot_clear(self):
        self.post_geo(self.phlebo, self.booking_url(self.b1), **self.pin())
        for u in (self.phlebo, self.tl, self.agent2, self.verifier, self.sm):
            r = self.as_user(u).delete(self.crm_addr_url(self.addr))
            self.assertEqual((r.status_code, r.data["code"]), (403, "geo_not_allowed"), u.first_name)
        r = self.as_user(self.customer).delete(self.crm_addr_url(self.addr))
        self.assertEqual(r.status_code, 403)
        r = self.as_user(self.customer).delete(self.client_addr_url(self.addr))
        self.assertEqual(r.status_code, 405)
        r = self.as_user(self.admin).delete(self.client_addr_url(self.addr))
        self.assertEqual(r.status_code, 405)
        self.addr.refresh_from_db()
        self.assertIsNotNone(self.addr.latitude)

    def test_geo_can_clear_flag(self):
        r = self.as_user(self.admin).get(f"/api/crm/addresses/{self.addr.pk}/")
        self.assertTrue(r.data["geo_can_clear"])
        r = self.as_user(self.phlebo).get(f"/api/crm/addresses/{self.addr.pk}/")
        self.assertFalse(r.data["geo_can_clear"])
        r = self.as_user(self.admin).get("/api/client/addresses/")
        for row in r.data["results"]:
            self.assertFalse(row["geo_can_clear"])
        r = self.as_user(self.customer).get(f"/api/client/addresses/{self.addr.pk}/")
        self.assertFalse(r.data["geo_can_clear"])


# ===========================================================================
# Read payloads: geo_can_edit / reason, directions, query count, export
# ===========================================================================
class ReadTests(GeoAPIBase):
    def list_row(self, user, booking):
        r = self.as_user(user).get("/api/bookings-list/")
        self.assertEqual(r.status_code, 200)
        return next((x for x in r.data["results"] if x["id"] == str(booking.pk)), None)

    def test_list_fields(self):
        row = self.list_row(self.phlebo, self.b1)
        self.assertTrue(row["geo_can_edit"])
        self.assertIsNone(row["geo_edit_reason"])
        self.assertIsNone(row["geo"])
        self.assertEqual(row["directions_kind"], "address")
        self.assertEqual(
            row["directions_url"],
            "https://www.google.com/maps/dir/?api=1&destination="
            "12%20Green%20Park%2C%20Near%20Park%2C%20New%20Delhi%2C%20Delhi%20110016%2C%20India",
        )
        row = self.list_row(self.verifier, self.b1)
        self.assertFalse(row["geo_can_edit"])
        self.assertEqual(row["geo_edit_reason"], geo_service.REASON_NOT_IN_STACK)
        self.assertTrue(self.list_row(self.admin, self.b1)["geo_can_edit"])
        self.assertIsNone(self.list_row(self.phlebo, self.b2))  # not visible

        self.post_geo(self.phlebo, self.booking_url(self.b1), method="device", lat=LAT, lng=LNG, accuracy_m=5)
        row = self.list_row(self.agent, self.b1)
        self.assertEqual(row["directions_kind"], "pin")
        self.assertEqual(row["directions_url"], f"https://www.google.com/maps/dir/?api=1&destination={LAT},{LNG}")
        self.assertEqual(row["geo"]["lat"], 28.6139)
        self.assertIsInstance(row["geo"]["lat"], float)
        self.assertIsNone(row["geo"]["captured_by"])
        self.assertEqual(row["geo"]["source_label"], "Phlebo at the door")

    def test_no_address_directions_none(self):
        b = Booking.objects.create(user=self.customer, address=None)
        b.assigned_users.set([self.agent])
        row = self.list_row(self.agent, b)
        self.assertEqual((row["directions_url"], row["directions_kind"]), (None, "none"))
        self.assertFalse(row["geo_can_edit"])
        self.assertEqual(row["geo_edit_reason"], geo_service.REASON_NO_ADDRESS)
        r = self.post_geo(self.agent, self.booking_url(b), **self.pin())
        self.assertEqual((r.status_code, r.data["code"]), (400, "no_address"))

    def _count_list_queries(self, user):
        self.client.force_authenticate(user)
        with CaptureQueriesContext(connection) as ctx:
            r = self.client.get("/api/bookings-list/")
        self.assertEqual(r.status_code, 200)
        return len(ctx.captured_queries)

    def test_list_query_count_no_n_plus_one(self):
        for user in (self.agent, self.admin, self.verifier):
            before = self._count_list_queries(user)
            for i in range(3):
                a = Address.objects.create(user=self.customer, line1=f"Extra {i}", location=self.loc,
                                           latitude=Decimal(LAT), longitude=Decimal(LNG), geo_source="map_pin",
                                           geo_captured_by=self.phlebo)
                b = Booking.objects.create(user=self.customer, address=a)
                b.assigned_users.set([self.agent, self.phlebo])
            after = self._count_list_queries(user)
            self.assertEqual(before, after, user.first_name)

    def test_list_query_count_unchanged_for_team_user(self):
        # The geo stack reuses the list's own+team ids: no extra query at all.
        with mock.patch("users.services.geo.stack_ids", wraps=geo_service.stack_ids) as st, \
                mock.patch("bookings.utils.staff_scope.get_descendant_ids",
                           wraps=staff_scope.get_descendant_ids) as desc:
            self._count_list_queries(self.agent)
        self.assertTrue(st.called)
        desc.assert_not_called()

    def test_address_payloads(self):
        r = self.as_user(self.agent2).get(f"/api/crm/addresses/?customer={self.customer.pk}")
        rows = {x["id"]: x for x in r.data["results"]}
        self.assertFalse(rows[self.addr.pk]["geo_can_edit"])
        self.assertEqual(rows[self.addr.pk]["geo_edit_reason"], geo_service.REASON_NOT_IN_STACK)
        r = self.as_user(self.phlebo).get(f"/api/crm/addresses/?customer={self.customer.pk}")
        rows = {x["id"]: x for x in r.data["results"]}
        self.assertTrue(rows[self.addr.pk]["geo_can_edit"])
        self.assertTrue(rows[self.addr_old.pk]["geo_can_edit"])
        r = self.as_user(self.customer).get("/api/client/addresses/")
        for row in r.data["results"]:
            self.assertTrue(row["geo_can_edit"])
            self.assertIn("geo", row)

    def test_address_list_one_permission_query(self):
        for i in range(4):
            Address.objects.create(user=self.customer, line1=f"More {i}", location=self.loc)
        self.client.force_authenticate(self.agent)
        with CaptureQueriesContext(connection) as small:
            self.client.get(f"/api/crm/addresses/?customer={self.customer2.pk}")
        with CaptureQueriesContext(connection) as big:
            self.client.get(f"/api/crm/addresses/?customer={self.customer.pk}")
        self.assertEqual(len(small.captured_queries), len(big.captured_queries))

    def test_booking_detail_and_client_booking(self):
        self.post_geo(self.phlebo, self.booking_url(self.b1), method="device", lat=LAT, lng=LNG, accuracy_m=5)
        r = self.as_user(self.agent).get(f"/api/bookings/{self.b1.pk}/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["address_detail"]["geo"]["captured_by"], {"name": "Ravi Test", "role": "Phlebo"})
        self.assertTrue(r.data["geo_can_edit"])
        self.assertTrue(r.data["address_detail"]["geo_can_edit"])
        self.assertEqual(r.data["directions_kind"], "pin")
        r = self.as_user(self.verifier).get(f"/api/bookings/{self.b1.pk}/")
        self.assertFalse(r.data["address_detail"]["geo_can_edit"])
        self.assertEqual(r.data["address_detail"]["geo_edit_reason"], geo_service.REASON_NOT_IN_STACK)
        r = self.as_user(self.customer).get(f"/api/client/bookings/{self.b1.pk}/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["address_detail"]["geo"]["lat"], 28.6139)
        self.assertIsNone(r.data["address_detail"]["geo"]["captured_by"])
        self.assertTrue(r.data["address_detail"]["geo_can_edit"])
        self.assertFalse(r.data["address_detail"]["geo_can_clear"])

    def test_export_columns_unchanged(self):
        from bookings.utils.export import EXPORT_SPINE
        text = repr(EXPORT_SPINE).lower()
        for word in ("geo", "lat", "lng", "longitude", "directions"):
            self.assertNotIn(word, text)


# ===========================================================================
# Helpers: parse / search / autocomplete / place / reverse / center / config
# ===========================================================================
class HelperEndpointTests(GeoAPIBase):
    def test_parse(self):
        for prefix, user in (("crm", self.agent), ("client", self.customer)):
            r = self.as_user(user).post(f"/api/{prefix}/geo/parse/", {"text": "28.6139, 77.2090"}, format="json")
            self.assertEqual(r.data, {"kind": "coordinates", "lat": 28.6139, "lng": 77.209, "outside_india": False})
        r = self.as_user(self.agent).post("/api/crm/geo/parse/", {"text": "https://maps.google.com/?q=Green+Park"}, format="json")
        self.assertEqual(r.data, {"kind": "address", "query": "Green Park"})
        r = self.as_user(self.agent).post("/api/crm/geo/parse/", {"text": "https://bing.com/maps"}, format="json")
        self.assertEqual((r.status_code, r.data["code"]), (400, "not_google_link"))
        r = self.as_user(self.customer).post("/api/crm/geo/parse/", {"text": "28.6, 77.2"}, format="json")
        self.assertEqual(r.status_code, 403)
        self.client.force_authenticate(None)
        self.assertEqual(self.client.post("/api/client/geo/parse/", {"text": "1,2"}, format="json").status_code, 401)

    def test_parse_throttle(self):
        codes = [self.as_user(self.agent).post("/api/crm/geo/parse/", {"text": "28.6, 77.2"}, format="json").status_code
                 for _ in range(31)]
        self.assertEqual(codes.count(429), 1)

    def test_no_key_503_everywhere(self):
        for path in ("search/?q=green+park", "autocomplete/?q=green+park", "place/?place_id=ChIJplace0001",
                     "reverse/?lat=28.6&lng=77.2"):
            for prefix, user in (("crm", self.agent), ("client", self.customer)):
                r = self.lookup(user, f"/api/{prefix}/geo/{path}")
                self.assertEqual((r.status_code, r.data["code"]), (503, "geo_search_unavailable"), path)
                self.assertIn("paste a link", r.data["detail"])
        r = self.lookup(self.agent, f"/api/crm/geo/center/?near={self.addr.pk}")
        self.assertEqual((r.status_code, r.data["kind"]), (200, "country"))

    @override_settings(**KEYS)
    def test_search_ok_zero_quota(self):
        area = {"status": "OK", "results": [{"geometry": {
            "location": {"lat": 28.55, "lng": 77.2},
            "viewport": {"northeast": {"lat": 28.6, "lng": 77.25}, "southwest": {"lat": 28.5, "lng": 77.15}}}}]}
        ok = {"status": "OK", "results": [
            {"formatted_address": f"Place {i}", "place_id": f"ChIJplace000{i}",
             "geometry": {"location": {"lat": 28.6 + i / 100, "lng": 77.2}}} for i in range(7)]}
        with mock.patch("users.services.google_maps._get", side_effect=[resp(200, json_data=area), resp(200, json_data=ok)]) as get:
            r = self.lookup(self.agent, f"/api/crm/geo/search/?q=green+park&near={self.addr.pk}")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.data["results"]), 5)
        self.assertEqual(r.data["results"][0], {"label": "Place 0", "lat": 28.6, "lng": 77.2, "place_id": "ChIJplace0000"})
        params = get.call_args.kwargs["params"]
        self.assertEqual(params["components"], "country:IN")
        self.assertEqual(params["bounds"], "28.5,77.15|28.6,77.25")
        self.assertEqual(params["key"], "srv-test-key")
        # cached: no second call
        with mock.patch("users.services.google_maps._get") as get:
            r2 = self.lookup(self.agent, f"/api/crm/geo/search/?q=green+park&near={self.addr.pk}")
        get.assert_not_called()
        self.assertEqual(r2.data, r.data)
        # zero results
        with mock.patch("users.services.google_maps._get", return_value=resp(200, json_data={"status": "ZERO_RESULTS"})):
            r = self.lookup(self.customer, "/api/client/geo/search/?q=nowhere+at+all")
        self.assertEqual(r.data, {"results": []})
        # quota
        with mock.patch("users.services.google_maps._get", return_value=resp(200, json_data={"status": "OVER_QUERY_LIMIT"})):
            r = self.lookup(self.customer, "/api/client/geo/search/?q=quota+please")
        self.assertEqual((r.status_code, r.data["code"]), (503, "geo_search_unavailable"))
        # network error
        with mock.patch("users.services.google_maps._get", side_effect=requests.ConnectionError()):
            r = self.lookup(self.customer, "/api/client/geo/search/?q=network+down")
        self.assertEqual(r.status_code, 503)
        r = self.lookup(self.customer, "/api/client/geo/search/?q=ab")
        self.assertEqual((r.status_code, r.data["code"]), (400, "query_too_short"))

    @override_settings(**KEYS)
    def test_search_near_other_customers_address_ignored(self):
        ok = {"status": "OK", "results": []}
        with mock.patch("users.services.google_maps._get", return_value=resp(200, json_data=ok)) as get:
            self.lookup(self.customer, f"/api/client/geo/search/?q=green+park&near={self.addr2.pk}")
        self.assertEqual(get.call_count, 1)  # no area lookup for someone else's address
        self.assertNotIn("bounds", get.call_args.kwargs["params"])

    @override_settings(**KEYS)
    def test_autocomplete(self):
        data = {"suggestions": [{"placePrediction": {"placeId": "ChIJplace0001", "text": {"text": "Green Park, Delhi"}}}]}
        with mock.patch("users.services.google_maps._post", return_value=resp(200, json_data=data)) as post:
            r = self.lookup(self.customer, "/api/client/geo/autocomplete/?q=green+pa&session=abc-123")
        self.assertEqual(r.data, {"results": [{"label": "Green Park, Delhi", "main_text": "", "secondary_text": "",
                                               "place_id": "ChIJplace0001", "kind": "area"}]})
        payload = post.call_args.kwargs["payload"]
        self.assertEqual(payload["includedRegionCodes"], ["in"])
        self.assertEqual(payload["sessionToken"], "abc-123")
        self.assertEqual(post.call_args.kwargs["headers"]["X-Goog-Api-Key"], "srv-test-key")
        with mock.patch("users.services.google_maps._post") as post:
            r = self.lookup(self.customer, "/api/client/geo/autocomplete/?q=gr&session=abc")
        post.assert_not_called()
        self.assertEqual(r.data, {"results": []})
        r = self.lookup(self.customer, "/api/client/geo/autocomplete/?q=green&session=bad token!")
        self.assertEqual(r.status_code, 400)
        with mock.patch("users.services.google_maps._post", return_value=resp(429, json_data={})):
            r = self.lookup(self.customer, "/api/client/geo/autocomplete/?q=quota+test&session=abc")
        self.assertEqual((r.status_code, r.data["code"]), (503, "geo_search_unavailable"))

    @override_settings(**KEYS)
    def test_place_details(self):
        data = {"location": {"latitude": 28.61, "longitude": 77.21}, "formattedAddress": "Green Park"}
        with mock.patch("users.services.google_maps._get", return_value=resp(200, json_data=data)) as get:
            r = self.lookup(self.agent, "/api/crm/geo/place/?place_id=ChIJplace0001&session=s1")
        self.assertEqual({k: r.data[k] for k in ("label", "lat", "lng", "place_id")},
                         {"label": "Green Park", "lat": 28.61, "lng": 77.21, "place_id": "ChIJplace0001"})
        first = get.call_args_list[0]  # (then the pincode reverse fallback: no postal_code here)
        self.assertEqual(first.kwargs["headers"]["X-Goog-FieldMask"], "location,formattedAddress,addressComponents,types")
        self.assertEqual(first.kwargs["params"], {"sessionToken": "s1"})
        self.assertTrue(first.args[0].endswith("/places/ChIJplace0001"))
        # the save re-resolves from the cache (no place lookup; only the D1 postal_code reverse)
        with mock.patch("users.services.google_maps._get", return_value=resp(200, json_data={"status": "ZERO_RESULTS"})) as get:
            r = self.post_geo(self.agent, self.booking_url(self.b1), method="search", place_id="ChIJplace0001")
        self.assertEqual([c.kwargs["params"].get("latlng") is not None for c in get.call_args_list], [True])
        self.assertEqual((r.status_code, r.data["geo"]["lat"]), (200, 28.61))
        r = self.lookup(self.agent, "/api/crm/geo/place/?place_id=../../etc")
        self.assertEqual(r.status_code, 400)
        with mock.patch("users.services.google_maps._get", return_value=resp(404)):
            r = self.lookup(self.agent, "/api/crm/geo/place/?place_id=ChIJmissing01")
        self.assertEqual(r.status_code, 404)

    @override_settings(**KEYS)
    def test_reverse(self):
        data = {"status": "OK", "results": [{"formatted_address": "Near Green Park"}]}
        with mock.patch("users.services.google_maps._get", return_value=resp(200, json_data=data)) as get:
            r = self.lookup(self.agent, "/api/crm/geo/reverse/?lat=28.6139&lng=77.209")
        self.assertEqual(r.data["label"], "Near Green Park")
        self.assertEqual(get.call_args.kwargs["params"]["latlng"], "28.613900,77.209000")
        r = self.lookup(self.agent, "/api/crm/geo/reverse/?lat=0&lng=0")
        self.assertEqual(r.status_code, 400)
        with mock.patch("users.services.google_maps._get", return_value=resp(200, json_data={"status": "REQUEST_DENIED"})):
            r = self.lookup(self.agent, "/api/crm/geo/reverse/?lat=28.7&lng=77.3")
        self.assertEqual(r.status_code, 503)

    @override_settings(**KEYS)
    def test_center(self):
        area = {"status": "OK", "results": [{"geometry": {
            "location": {"lat": 28.55, "lng": 77.2},
            "viewport": {"northeast": {"lat": 28.6, "lng": 77.25}, "southwest": {"lat": 28.5, "lng": 77.15}}}}]}
        with mock.patch("users.services.google_maps._get", return_value=resp(200, json_data=area)):
            r = self.lookup(self.customer, f"/api/client/geo/center/?near={self.addr.pk}")
        self.assertEqual(r.data, {"lat": 28.55, "lng": 77.2, "zoom": 14, "kind": "area"})
        with mock.patch("users.services.google_maps._get", return_value=resp(200, json_data={"status": "ZERO_RESULTS"})):
            self.post_geo(self.customer, self.client_addr_url(self.addr), **self.pin())
        r = self.lookup(self.customer, f"/api/client/geo/center/?near={self.addr.pk}")
        self.assertEqual(r.data["kind"], "pin")

    @override_settings(**KEYS)
    def test_customer_search_throttle(self):
        ok = {"status": "ZERO_RESULTS"}
        with mock.patch("users.services.google_maps._get", return_value=resp(200, json_data=ok)):
            # customer: 40/min, one bucket shared by search / autocomplete / place / reverse
            codes = [self.lookup(self.customer, f"/api/client/geo/search/?q=place+{i}").status_code for i in range(30)]
            codes += [self.lookup(self.customer, f"/api/client/geo/reverse/?lat=28.6&lng=77.{i + 10}").status_code
                      for i in range(10)]
            self.assertEqual(codes, [200] * 40)
            r = self.lookup(self.customer, "/api/client/geo/autocomplete/?q=green&session=s")
            self.assertEqual(r.status_code, 429)
            # staff: 60/min
            codes = [self.lookup(self.agent, f"/api/crm/geo/search/?q=place+{i}").status_code for i in range(61)]
            self.assertEqual(codes.count(429), 1)
            self.assertEqual(codes[-1], 429)

    def test_customer_daily_search_throttle(self):
        from users.apis.geo import GeoSearchDayThrottle
        t = GeoSearchDayThrottle()
        req = mock.Mock(path="/api/client/geo/search/", user=self.customer)
        t.allow_request(req, mock.Mock(geo_endpoint="search"))
        self.assertEqual((t.num_requests, t.duration), (150, 86400))
        req.path = "/api/crm/geo/search/"
        t.allow_request(req, mock.Mock(geo_endpoint="search"))
        self.assertEqual((t.num_requests, t.duration), (600, 86400))

    def test_config(self):
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get("/api/geo/config/").status_code, 401)
        r = self.as_user(self.customer).get("/api/geo/config/")
        self.assertEqual(r.data, {"browser_key": None, "map_id": None})
        with self.settings(**KEYS):
            r = self.as_user(self.agent).get("/api/geo/config/")
        self.assertEqual(r.data, {"browser_key": "browser-test-key", "map_id": "map-test-id"})
        self.assertNotIn(b"srv-test-key", r.content)


# ===========================================================================
# Privacy: logs and the Claude connectors
# ===========================================================================
class PrivacyTests(GeoAPIBase):
    def test_write_logs_have_no_coordinates(self):
        with self.assertLogs("users.geo", level="INFO") as logs:
            self.post_geo(self.phlebo, self.booking_url(self.b1), **self.pin())
        text = "\n".join(logs.output)
        self.assertNotIn("28.6", text)
        self.assertNotIn("77.2", text)

    @override_settings(**KEYS)
    def test_google_logs_have_no_query_or_key(self):
        with self.assertLogs("users.geo", level="INFO") as logs, \
                mock.patch("users.services.google_maps._get", return_value=resp(200, json_data={"status": "ZERO_RESULTS"})):
            self.lookup(self.agent, "/api/crm/geo/search/?q=secret+street+name")
        text = "\n".join(logs.output)
        self.assertNotIn("secret", text)
        self.assertNotIn("srv-test-key", text)


GEO_WORDS = re.compile(r"latitude|longitude|geo_|addressgeoevent", re.IGNORECASE)


class ConnectorGuardTests(SimpleTestCase):
    """BE-10: neither Claude connector exposes a coordinate or geo column."""

    def assert_clean(self, label, sql):
        self.assertIsNone(GEO_WORDS.search(sql), f"{label} mentions geo data")

    def test_backend_claude_connector(self):
        from claude_connector import datasets
        self.assert_clean("views", datasets.create_views_sql())
        self.assert_clean("ctes all", datasets.dataset_ctes(None)[0])
        self.assert_clean("ctes scoped", datasets.dataset_ctes([1, 2])[0])
        self.assert_clean("description", datasets.DESCRIPTION)

    def test_standalone_mcp_connector(self):
        path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
            "drpathcare.mcp", "connector", "datasets.py",
        )
        if not os.path.exists(path):
            self.skipTest("drpathcare.mcp not checked out next to the backend")
        spec = importlib.util.spec_from_file_location("mcp_connector_datasets_geo_guard", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assert_clean("mcp views", mod.create_views_sql())
        with open(path, encoding="utf-8") as fh:
            self.assert_clean("mcp source", fh.read())


class DirectionsUnitTests(SimpleTestCase):
    def test_kinds(self):
        self.assertEqual(geo_service.directions(None), (None, "none"))
        a = Address(line1="", line2=None)
        self.assertEqual(geo_service.directions(a), (None, "none"))
        a = Address(line1="1 Road", latitude=Decimal("28.6139"), longitude=Decimal("77.209"))
        url, kind = geo_service.directions(a)
        self.assertEqual((url, kind), ("https://www.google.com/maps/dir/?api=1&destination=28.613900,77.209000", "pin"))
        self.assertNotIn("key=", url)

    def test_distance(self):
        self.assertEqual(geo_service.distance_m(28.6139, 77.209, 28.6139, 77.209), 0)
        self.assertTrue(1100 < geo_service.distance_m(28.6139, 77.209, 28.6239, 77.209) < 1120)


# ===========================================================================
# Address creator may pin before the first booking (FE deviation 6)
# ===========================================================================
class CreatorTests(GeoAPIBase):
    def create_address(self, user, prefix="crm", **extra):
        r = self.as_user(user).post(f"/api/{prefix}/addresses/", {
            "line1": "New flat", "location_id": self.loc.pk, "user_id": self.customer.pk, **extra,
        }, format="json")
        self.assertEqual(r.status_code, 201, r.data)
        self.assertNotIn("created_by", r.data)
        return Address.objects.get(pk=r.data["id"])

    def test_created_by_set_on_staff_route_only(self):
        a = self.create_address(self.agent2)
        self.assertEqual(a.created_by_id, self.agent2.pk)
        c = self.create_address(self.customer, prefix="client")
        self.assertIsNone(c.created_by_id)
        # never writable / readable through the generic API
        r = self.as_user(self.customer).patch(f"/api/client/addresses/{c.pk}/", {"created_by": self.agent2.pk}, format="json")
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("created_by", r.data)
        c.refresh_from_db()
        self.assertIsNone(c.created_by_id)

    def test_creator_can_pin_before_first_booking(self):
        a = self.create_address(self.agent2)
        r = self.as_user(self.agent2).get(f"/api/crm/addresses/{a.pk}/")
        self.assertTrue(r.data["geo_can_edit"])
        self.assertIsNone(r.data["geo_edit_reason"])
        self.assertFalse(r.data["geo_can_clear"])
        r = self.post_geo(self.agent2, self.crm_addr_url(a), **self.pin())
        self.assertEqual(r.status_code, 200, r.data)
        r = self.post_geo(self.agent2, self.crm_addr_url(a), **self.pin(replace=True))
        self.assertEqual((r.status_code, r.data["action"]), (200, "replace"))
        self.assertEqual(self.as_user(self.agent2).delete(self.crm_addr_url(a)).status_code, 403)

    def test_other_staff_refused(self):
        a = self.create_address(self.agent2)
        for u in (self.agent, self.tl, self.verifier, self.sm):
            r = self.post_geo(u, self.crm_addr_url(a), **self.pin())
            self.assertEqual((r.status_code, r.data["code"]), (403, "geo_not_allowed"), u.first_name)
        r = self.as_user(self.agent).get(f"/api/crm/addresses/{a.pk}/")
        self.assertFalse(r.data["geo_can_edit"])
        self.assertEqual(r.data["geo_edit_reason"], geo_service.REASON_NOT_IN_STACK)

    def test_creator_refused_once_a_booking_exists_unless_in_stack(self):
        a = self.create_address(self.agent2)
        b = Booking.objects.create(user=self.customer, address=a)
        b.assigned_users.set([self.agent])  # agent2 not in this stack
        r = self.post_geo(self.agent2, self.crm_addr_url(a), **self.pin())
        self.assertEqual((r.status_code, r.data["code"]), (403, "geo_not_allowed"))
        r = self.as_user(self.agent2).get(f"/api/crm/addresses/?customer={self.customer.pk}")
        row = next(x for x in r.data["results"] if x["id"] == a.pk)
        self.assertFalse(row["geo_can_edit"])
        # the booking's stack may
        self.assertEqual(self.post_geo(self.agent, self.crm_addr_url(a), **self.pin()).status_code, 200)
        # in the stack: the creator is allowed again
        b.assigned_users.add(self.agent2)
        r = self.post_geo(self.agent2, self.crm_addr_url(a), **self.pin(replace=True))
        self.assertEqual(r.status_code, 200)

    def test_inactive_booking_does_not_end_creator_window(self):
        a = self.create_address(self.agent2)
        b = Booking.objects.create(user=self.customer, address=a, is_active=False)
        b.assigned_users.set([self.agent])
        self.assertEqual(self.post_geo(self.agent2, self.crm_addr_url(a), **self.pin()).status_code, 200)

    def test_customer_addresses_unaffected(self):
        c = self.create_address(self.customer, prefix="client")
        self.assertEqual(self.post_geo(self.customer, self.client_addr_url(c), **self.pin()).status_code, 200)
        for u in (self.agent, self.agent2):
            r = self.post_geo(u, self.crm_addr_url(c), **self.pin(replace=True))
            self.assertEqual(r.status_code, 403, u.first_name)

    def test_query_count_unchanged_with_created_addresses(self):
        self.client.force_authenticate(self.agent2)
        with CaptureQueriesContext(connection) as before:
            self.client.get(f"/api/crm/addresses/?customer={self.customer.pk}")
        for i in range(3):
            self.create_address(self.agent2, line1=f"Flat {i}")
        a = self.create_address(self.agent2, line1="Booked flat")
        b = Booking.objects.create(user=self.customer, address=a)
        b.assigned_users.set([self.agent])
        self.client.force_authenticate(self.agent2)
        with CaptureQueriesContext(connection) as after:
            r = self.client.get(f"/api/crm/addresses/?customer={self.customer.pk}")
        self.assertEqual(len(before.captured_queries), len(after.captured_queries))
        rows = {x["line1"]: x["geo_can_edit"] for x in r.data["results"]}
        self.assertTrue(rows["Flat 0"])
        self.assertFalse(rows["Booked flat"])


@override_settings(**KEYS)
class SearchBroadResultTests(GeoAPIBase):
    def search(self, results, q):
        data = {"status": "OK", "results": results}
        with mock.patch("users.services.google_maps._get", return_value=resp(200, json_data=data)):
            r = self.lookup(self.agent, f"/api/crm/geo/search/?q={q}")
        self.assertEqual(r.status_code, 200)
        return r.data["results"]

    @staticmethod
    def result(label, types, pid):
        return {"formatted_address": label, "place_id": pid, "types": types,
                "geometry": {"location": {"lat": 22.5, "lng": 79.0}}}

    def test_country_only_dropped(self):
        self.assertEqual(self.search([self.result("India", ["country", "political"], "ChIJcountry01")], "eiffel+tower+paris"), [])

    def test_state_only_dropped(self):
        self.assertEqual(self.search([self.result("Delhi, India", ["administrative_area_level_1", "political"], "ChIJstate0001")], "delhi+state"), [])

    def test_street_and_premise_kept(self):
        rows = self.search([
            self.result("India", ["country", "political"], "ChIJcountry01"),
            self.result("12 Green Park, New Delhi", ["premise"], "ChIJpremise01"),
            self.result("Aurobindo Marg, New Delhi", ["route"], "ChIJroute0001"),
        ], "green+park")
        self.assertEqual([r["place_id"] for r in rows], ["ChIJpremise01", "ChIJroute0001"])



class LookupMethodTests(GeoAPIBase):
    """S8: lookups are POST with a JSON body; GET is gone; inputs never in a URL or our logs."""

    ENDPOINTS = ("search", "autocomplete", "place", "reverse", "center", "parse")

    def test_get_is_405(self):
        for ep in self.ENDPOINTS:
            for prefix, user in (("crm", self.agent), ("client", self.customer)):
                r = self.as_user(user).get(f"/api/{prefix}/geo/{ep}/?q=green+park&lat=28.6&lng=77.2&place_id=ChIJplace0001")
                self.assertEqual(r.status_code, 405, (prefix, ep))
        self.assertEqual(self.as_user(self.customer).get("/api/geo/config/").status_code, 200)

    def test_query_string_ignored(self):
        r = self.as_user(self.customer).post("/api/client/geo/search/?q=green+park", {}, format="json")
        self.assertEqual((r.status_code, r.data["code"]), (400, "query_too_short"))

    def test_numbers_and_junk_in_body(self):
        r = self.as_user(self.customer).post("/api/client/geo/center/", {"near": self.addr.pk}, format="json")
        self.assertEqual(r.status_code, 200)
        r = self.as_user(self.customer).post("/api/client/geo/reverse/", {"lat": {"x": 1}, "lng": [1]}, format="json")
        self.assertEqual((r.status_code, r.data["code"]), (400, "invalid_coordinates"))
        r = self.as_user(self.customer).post("/api/client/geo/search/", ["not", "a", "dict"], format="json")
        self.assertEqual((r.status_code, r.data["code"]), (400, "query_too_short"))

    @override_settings(**KEYS)
    def test_body_never_logged(self):
        data = {"status": "OK", "results": [{"formatted_address": "Secret Lane", "place_id": "ChIJsecret0001",
                                             "geometry": {"location": {"lat": 28.61, "lng": 77.21}}}]}
        with self.assertLogs("users.geo", level="INFO") as logs, \
                mock.patch("users.services.google_maps._get", return_value=resp(200, json_data=data)):
            self.lookup(self.customer, "/api/client/geo/search/?q=secret+lane+society")
            self.lookup(self.customer, "/api/client/geo/reverse/?lat=28.6139&lng=77.2090")
            self.lookup(self.customer, "/api/client/geo/place/?place_id=ChIJsecret0001&main_text=Secret")
        text = "\n".join(logs.output)
        for bad in ("secret", "Secret", "28.61", "77.20", "77.21", "ChIJ"):
            self.assertNotIn(bad, text)
