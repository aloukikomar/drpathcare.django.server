"""
Phlebo live tracker, geo phase 2 (PLAN_geo_phase2_phlebo_tracker.md).

The clock is fixed (django.utils.timezone.now patched) at 2026-12-31 IST.
No real network: requests is patched to fail and every Expo push is mocked.
Fake coordinates only.
"""
import itertools
import json
from datetime import date, datetime, timedelta
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.core.cache import cache
from django.core.management import call_command
from django.test import SimpleTestCase, override_settings
from rest_framework.test import APITestCase

from bookings.models import (
    Booking, BookingActionTracker, PhleboConsent, PhleboLatest, PhleboLocationPoint, PhleboNudge,
    PhleboTrackingOverride, PhleboTrackingSession, PhleboTrackingSwitch, PhleboViewLog, PhleboVisit,
)
from bookings.services import phlebo_nudges
from bookings.services import phlebo_tracking as pt
from bookings.utils.dates import IST
from users.models import Address, Location, Role, User

_mobiles = itertools.count(1)
LOCMEM = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "phlebo-tests"}}
ON = dict(CACHES=LOCMEM, PHLEBO_TRACKING_ENABLED=True, PHLEBO_TRACKING_PILOT_IDS=[],
          PHLEBO_NUDGES_ENABLED=False, PHLEBO_CONSENT_VERSION="test-v1", PHLEBO_MIN_APP_VERSION=26)
DAY = date(2026, 12, 31)
PIN = (Decimal("28.613900"), Decimal("77.209000"))
PIN2 = (Decimal("28.650000"), Decimal("77.250000"))   # another customer, ~5 km away
FAR = (28.6239, 77.2090)                              # ~1.1 km north of PIN


def next_mobile():
    return f"95{next(_mobiles):08d}"


def ist(h, m=0, sec=0, day=DAY):
    return datetime(day.year, day.month, day.day, h, m, sec, tzinfo=IST)


def point(ts, lat=None, lng=None, **kw):
    return {"ts": ts.isoformat(), "lat": float(lat if lat is not None else PIN[0]),
            "lng": float(lng if lng is not None else PIN[1]), "accuracy": kw.pop("accuracy", 10), **kw}


# ===========================================================================
# Pure helpers
# ===========================================================================
class SlotParseTests(SimpleTestCase):
    def test_labels(self):
        from datetime import time as t
        cases = {
            "7:00 AM - 8:00 AM": (t(7), t(8)),
            "6-8 AM": (t(6), t(8)),
            "10-12 AM": (t(10), t(12)),
            "11-1 PM": (t(11), t(13)),
            "6-8 PM": (t(18), t(20)),
            "10 AM - 12 PM": (t(10), t(12)),
            "07:00-09:00": (t(7), t(9)),
            "7.30 am to 8.30 am": (t(7, 30), t(8, 30)),
        }
        for label, want in cases.items():
            self.assertEqual(pt.parse_slot(label), want, label)
        for bad in ("", None, "morning", "9-7 AM", "25-26"):
            self.assertEqual(pt.parse_slot(bad), (None, None), bad)

    def test_hard_stop(self):
        def stop(label):
            s, e = pt.parse_slot(label)
            return pt.Stop(booking=None, slot_start=s, slot_end=e, status="phlebo")
        self.assertEqual(pt.compute_hard_stop(DAY, [stop("7-9 AM")]), ist(13))
        self.assertEqual(pt.compute_hard_stop(DAY, [stop("7-9 AM"), stop("10-12 AM")]), ist(16))
        self.assertEqual(pt.compute_hard_stop(DAY, [stop("6-8 PM")]), ist(21))
        self.assertEqual(pt.compute_hard_stop(DAY, [stop("whenever")]), ist(21))

    def test_eta(self):
        self.assertEqual(pt.eta_text(50), "At the address")
        self.assertEqual(pt.eta_text(4200), "≈ 4.2 km · about 15–20 min (approx.)")
        self.assertEqual(pt.eta_text(800), "≈ 800 m · under 5 min (approx.)")
        self.assertIsNone(pt.eta_text(None))


# ===========================================================================
# Fixture
# ===========================================================================
@override_settings(**ON)
class TrackerBase(APITestCase):
    @classmethod
    def setUpTestData(cls):
        def role(name, view_all=False):
            return Role.objects.get_or_create(name=name, defaults={"view_all": view_all})[0]

        def user(first, r=None, parent=None):
            return User.objects.create(mobile=next_mobile(), first_name=first, last_name="Test", role=r, parent=parent)

        r_admin, r_mgr, r_tl = role("Admin", True), role("Manager"), role("Team Lead")
        r_agent, r_phlebo = role("Agent"), role("Phlebo")
        cls.admin = user("Adam", r_admin)
        cls.manager = user("Mona", r_mgr)
        cls.tl = user("Tina", r_tl, cls.manager)
        cls.phlebo = user("Ravi", r_phlebo, cls.tl)
        cls.agent = user("Asha", r_agent, cls.tl)
        cls.tl2 = user("Tom", r_tl)
        cls.phlebo2 = user("Pia", r_phlebo, cls.tl2)
        cls.agent2 = user("Zed", r_agent, cls.tl2)
        cls.customer = user("Cara")
        cls.customer2 = user("Cody")
        loc = Location.objects.create(pincode="110016", city="New Delhi", state="Delhi")
        cls.addr = Address.objects.create(user=cls.customer, line1="12 Green Park", location=loc,
                                          latitude=PIN[0], longitude=PIN[1])
        cls.addr2 = Address.objects.create(user=cls.customer2, line1="5 Secret Lane", location=loc,
                                           latitude=PIN2[0], longitude=PIN2[1])
        from notifications.models import PushDevice
        PhleboConsent.objects.create(phlebo=cls.phlebo, text_version="test-v1")
        cls.device = PushDevice.objects.create(user=cls.phlebo, expo_push_token="ExponentPushToken[test-ravi]",
                                               platform="android")

    def setUp(self):
        super().setUp()
        cache.clear()
        self.clock = mock.patch("django.utils.timezone.now", return_value=ist(9))
        self.clock.start()
        self.addCleanup(self.clock.stop)
        self.push = mock.MagicMock()
        for target in (
            "bookings.signals.send_booking_notifications",
            "notifications.signals.send_expo_push_notification",
            "notifications.utils.booking_notifications.send_sms_from_template",
            # Never reach S3 (sample_collected generates the invoice PDF).
            "bookings.services.booking_actions.generate_invoice_pdf",
            "bookings.utils.s3_utils.upload_to_s3",
        ):
            p = mock.patch(target)
            p.start()
            self.addCleanup(p.stop)
        for target in (
            "notifications.utils.push_service.send_expo_push_notification",
            "bookings.services.booking_actions.send_expo_push_notification",
        ):
            p = mock.patch(target, self.push)
            p.start()
            self.addCleanup(p.stop)
        guard = mock.patch("requests.sessions.Session.request",
                           side_effect=AssertionError("real HTTP attempted in a test"))
        guard.start()
        self.addCleanup(guard.stop)
        # Today's visits: b1 (Ravi, 10-12 AM, Cara) is the main one.
        self.b1 = self.booking(self.customer, self.addr, [self.agent, self.phlebo], slot="10-12 AM")

    # helpers ---------------------------------------------------------------
    def at(self, h, m=0, day=DAY):
        self.clock.stop()
        self.clock = mock.patch("django.utils.timezone.now", return_value=ist(h, m, day=day))
        self.clock.start()

    def at_exact(self, when):
        self.clock.stop()
        self.clock = mock.patch("django.utils.timezone.now", return_value=when)
        self.clock.start()

    def booking(self, cust, address, users, status="phlebo", day=DAY, slot="10-12 AM", **kw):
        b = Booking.objects.create(user=cust, address=address, status=status, scheduled_date=day,
                                   scheduled_time_slot=slot, **kw)
        b.assigned_users.set(users)
        return b

    def journal(self, booking, to_status, at, user=None):
        row = BookingActionTracker.objects.create(booking=booking, action="status_change", to_status=to_status, user=user)
        BookingActionTracker.objects.filter(pk=row.pk).update(created_at=at)

    def as_user(self, u):
        self.client.force_authenticate(u)
        return self.client

    def status(self, u=None):
        return self.as_user(u or self.phlebo).get("/api/crm/phlebo/tracking-status/")

    def state(self, state, **kw):
        return self.as_user(self.phlebo).post("/api/crm/phlebo/tracking-state/",
                                              {"state": state, "trigger": "app_open", "app_version": 26, **kw},
                                              format="json")

    def upload(self, points, u=None, **kw):
        u = u or self.phlebo
        cache.delete_many([f"throttle_{scope}_{u.pk}" for scope in ("phlebo_upload_burst", "phlebo_upload")])
        return self.as_user(u).post("/api/crm/phlebo/locations/", {"points": points, **kw}, format="json")

    def start(self):
        r = self.state("started")
        self.assertTrue(r.data["should_track"], r.data)
        return r


# ===========================================================================
# Should-track rules (2.1 / 2.4 / 9)
# ===========================================================================
class ShouldTrackTests(TrackerBase):
    def test_status_payload(self):
        r = self.status()
        self.assertEqual(r.status_code, 200)
        d = r.data
        self.assertTrue(d["tracking_enabled"])
        self.assertTrue(d["should_track"])
        self.assertFalse(d["stop"])
        self.assertEqual(d["stage_bookings_left"], 1)
        sb = d["stage_bookings"][0]
        self.assertEqual(sb["id"], str(self.b1.id))
        self.assertEqual(sb["slot"], "10-12 AM")
        self.assertFalse(sb["prepaid_live"])
        self.assertIsNone(sb["arrived_at"])
        self.assertEqual(d["hard_stop_at"], ist(16).isoformat())
        self.assertEqual(d["first_slot_at"], ist(10).isoformat())
        self.assertEqual(d["consent_version_required"], "test-v1")
        self.assertTrue(d["consent_accepted"])
        self.assertIsNone(d["stop_reason"])
        self.assertEqual(d["min_app_version"], 26)

    def test_only_phlebos(self):
        for u in (self.admin, self.agent, self.customer):
            self.assertEqual(self.status(u).status_code, 403)
            self.assertEqual(self.upload([], u).status_code, 403)

    @override_settings(PHLEBO_TRACKING_ENABLED=False)
    def test_disabled(self):
        d = self.status().data
        self.assertFalse(d["tracking_enabled"])
        self.assertFalse(d["should_track"])
        self.assertEqual(d["reason"], "disabled")
        self.assertEqual(d["stage_bookings"], [])

    def test_kill_switch(self):
        PhleboTrackingSwitch.objects.create(force_off=True)
        self.assertEqual(self.status().data["reason"], "disabled")

    def test_no_pilot_list_master_switch_only(self):
        with self.settings(PHLEBO_TRACKING_PILOT_IDS=[self.phlebo2.id]):  # ignored now
            self.assertTrue(self.status().data["should_track"])
        with self.settings(PHLEBO_TRACKING_ENABLED=False):
            self.assertEqual(self.status().data["reason"], "disabled")

    def test_window(self):
        self.at(3, 59)
        self.assertEqual(self.status().data["reason"], "before_start")
        self.at(15, 59)
        self.assertTrue(self.status().data["should_track"])
        self.at(16, 0)
        d = self.status().data
        self.assertEqual(d["reason"], "hard_stop")
        self.assertIn("4 PM", d["reason_text"])

    def test_not_stage(self):
        for b_kw in ({"day": DAY + timedelta(days=1)}, {"status": "cancelled"}, {"status": "root_manager"},
                     {"is_active": False}):
            self.b1.delete()
            self.b1 = self.booking(self.customer, self.addr, [self.phlebo], **b_kw)
            self.assertEqual(self.status().data["reason"], "no_stage_bookings", b_kw)
        # Someone else's visit doesn't count.
        self.booking(self.customer2, self.addr2, [self.phlebo2])
        self.assertEqual(self.status().data["reason"], "no_stage_bookings")

    def test_sample_collected_time_cap(self):
        Booking.objects.filter(pk=self.b1.pk).update(status="sample_collected")
        self.journal(self.b1, "sample_collected", ist(8, 30), self.phlebo)
        self.assertTrue(self.status().data["should_track"])
        self.at(9, 31)
        self.assertEqual(self.status().data["reason"], "no_stage_bookings")

    def test_payment_collected_ends_stage(self):
        Booking.objects.filter(pk=self.b1.pk).update(status="payment_collected")
        self.journal(self.b1, "sample_collected", ist(8, 30), self.phlebo)
        self.journal(self.b1, "payment_collected", ist(8, 31), self.phlebo)
        self.assertEqual(self.status().data["reason"], "no_stage_bookings")

    def test_prepaid_is_live(self):
        Booking.objects.filter(pk=self.b1.pk).update(status="payment_collected", payment_status="success")
        self.journal(self.b1, "payment_collected", ist(7))
        d = self.status().data
        self.assertTrue(d["should_track"])
        self.assertTrue(d["stage_bookings"][0]["prepaid_live"])
        PhleboVisit.objects.create(booking=self.b1, phlebo=self.phlebo, date=DAY, arrived_at=ist(8, 50), done_at=ist(8, 55))
        d = self.status().data
        self.assertTrue(d["stop"])
        self.assertEqual(d["stop_reason"], "all_done")

    def test_prepaid_arrival_cap(self):
        Booking.objects.filter(pk=self.b1.pk).update(status="payment_collected")
        PhleboVisit.objects.create(booking=self.b1, phlebo=self.phlebo, date=DAY, arrived_at=ist(8, 30))
        self.assertTrue(self.status().data["should_track"])
        self.at(9, 30)
        self.assertFalse(self.status().data["should_track"])

    def test_payment_marked_by_phlebo_is_not_prepaid(self):
        Booking.objects.filter(pk=self.b1.pk).update(status="payment_collected")
        self.journal(self.b1, "payment_collected", ist(8), self.phlebo)
        self.assertEqual(self.status().data["reason"], "no_stage_bookings")

    def test_manual_buttons_removed(self):
        for path in ("/api/crm/phlebo/arrived/", "/api/crm/phlebo/visit-done/"):
            r = self.as_user(self.phlebo).post(path, {"booking_id": str(self.b1.id)}, format="json")
            self.assertEqual(r.status_code, 404, path)

    def test_admin_stop_today(self):
        self.start()
        self.assertEqual(self.as_user(self.manager).post(f"/api/crm/phlebo/{self.phlebo.id}/stop-today/").status_code, 403)
        r = self.as_user(self.admin).post(f"/api/crm/phlebo/{self.phlebo.id}/stop-today/")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.data["admin_stopped"])
        s = PhleboTrackingSession.objects.get(phlebo=self.phlebo)
        self.assertEqual(s.end_reason, "admin")
        d = self.status().data
        self.assertEqual(d["reason"], "admin_stopped")
        r = self.upload([point(ist(9))])
        self.assertEqual(r.status_code, 409)
        self.assertTrue(r.data["stop"])
        self.as_user(self.admin).delete(f"/api/crm/phlebo/{self.phlebo.id}/stop-today/")
        self.assertTrue(self.status().data["should_track"])
        # Next day the override is gone by itself.
        self.as_user(self.admin).post(f"/api/crm/phlebo/{self.phlebo.id}/stop-today/")
        self.assertTrue(PhleboTrackingOverride.objects.filter(date=DAY, cleared_at__isnull=True).exists())

    def test_consent(self):
        r = self.as_user(self.phlebo).post("/api/crm/phlebo/consent/", {"text_version": "old"}, format="json")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.data["code"], "consent_version_mismatch")
        r = self.as_user(self.phlebo).post("/api/crm/phlebo/consent/", {"text_version": "test-v1"}, format="json")
        self.assertTrue(r.data["consent_accepted"])
        self.assertEqual(PhleboConsent.objects.filter(phlebo=self.phlebo).count(), 1)
        with self.settings(PHLEBO_CONSENT_VERSION="test-v2"):
            self.assertFalse(self.status().data["consent_accepted"])


# ===========================================================================
# Sessions + uploads (3.3)
# ===========================================================================
class UploadTests(TrackerBase):
    def test_state_opens_and_closes_session(self):
        r = self.start()
        self.assertIsNotNone(r.data["session_id"])
        s = PhleboTrackingSession.objects.get(phlebo=self.phlebo)
        self.assertEqual(s.start_trigger, "app_open")
        self.assertEqual(s.app_version, 26)
        self.start()  # same session
        self.assertEqual(PhleboTrackingSession.objects.count(), 1)
        self.state("stopped")
        s.refresh_from_db()
        self.assertEqual(s.end_reason, "stopped_on_phone")
        self.assertEqual(self.state("bogus").status_code, 400)
        self.assertEqual(self.state("started", trigger="nope").status_code, 400)

    def test_upload_accepts_and_updates_latest(self):
        self.start()
        pts = [point(ist(8, 59, 0) + timedelta(seconds=20 * i), battery=80) for i in range(3)]
        r = self.upload(pts, device={"gps": True, "battery": 80, "power_saver": False, "app_version": 26,
                                     "permission": "granted", "junk": "x" * 500})
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data["accepted"], 3)
        self.assertFalse(r.data["stop"])
        self.assertEqual(r.data["stage_bookings_left"], 1)
        self.assertNotIn("lat", json.dumps(r.data))
        lt = PhleboLatest.objects.get(phlebo=self.phlebo)
        self.assertEqual(lt.ts, ist(8, 59, 0) + timedelta(seconds=40))
        self.assertNotIn("battery", lt.status)   # no longer kept
        self.assertNotIn("power_saver", lt.status)
        self.assertNotIn("junk", lt.status)
        self.assertEqual(PhleboLocationPoint.objects.filter(phlebo=self.phlebo).count(), 3)
        # An older backlog point doesn't move "latest" back.
        self.upload([point(ist(8, 58), lat=28.6140)])
        lt.refresh_from_db()
        self.assertEqual(lt.ts, ist(8, 59, 40))

    def test_first_upload_opens_session(self):
        r = self.upload([point(ist(8, 58)), point(ist(8, 59))])
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["accepted"], 2)
        s = PhleboTrackingSession.objects.get(phlebo=self.phlebo)
        self.assertEqual(s.started_at, ist(8, 58))
        self.assertEqual(s.start_trigger, "upload")

    def test_rejections_and_flags(self):
        self.start()
        pts = [
            point(ist(9) - timedelta(hours=13)),             # too old
            point(ist(9) + timedelta(minutes=5)),            # future
            point(ist(8, 59), lat=51.5, lng=-0.12),          # outside India
            point(ist(8, 59), accuracy=1500),                # inaccurate
            {"ts": "2026-12-31T08:59:00", "lat": 28.6, "lng": 77.2},  # naive ts
            {"ts": ist(8, 59).isoformat(), "lat": "NaN", "lng": 77.2},
            "garbage",
            point(ist(8, 59, 10), mocked=True),
            point(ist(8, 59, 20), accuracy=250),
            point(ist(8, 59, 30), lat=29.6139),              # 110 km in 10 s
        ]
        r = self.upload(pts)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["accepted"], 3)
        self.assertEqual(r.data["rejected"], 7)
        self.assertEqual(r.data["rejected_by_reason"]["outside_india"], 1)
        flags = {str(p.ts.astimezone(IST).time()): p.flags for p in PhleboLocationPoint.objects.all()}
        self.assertEqual(flags["08:59:10"], ["mocked"])
        self.assertEqual(flags["08:59:20"], ["low_accuracy"])
        self.assertIn("jump", flags["08:59:30"])
        self.assertEqual(self.upload([point(ist(8, 59))] * 101).status_code, 400)
        self.assertEqual(self.upload("nope").status_code, 400)

    def test_rejected_without_stage_booking(self):
        Booking.objects.filter(pk=self.b1.pk).update(scheduled_date=DAY + timedelta(days=1))
        r = self.upload([point(ist(8, 59))])
        self.assertEqual(r.status_code, 409)
        self.assertTrue(r.data["stop"])
        self.assertEqual(r.data["reason"], "no_stage_bookings")
        self.assertEqual(r.data["accepted"], 0)
        self.assertFalse(PhleboLocationPoint.objects.exists())
        self.assertFalse(PhleboTrackingSession.objects.exists())

    def test_late_backlog_of_closed_session_kept(self):
        self.start()                                     # 09:00
        self.at(9, 20)
        Booking.objects.filter(pk=self.b1.pk).update(status="cancelled")
        self.status()                                    # closes the session
        s = PhleboTrackingSession.objects.get()
        self.assertEqual(s.end_reason, "no_stage_bookings")
        self.at(9, 21)
        r = self.upload([point(ist(9, 5)), point(ist(9, 20, 30))])
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.data["accepted"], 1)          # 09:05 was inside the session
        self.assertEqual(r.data["rejected_by_reason"], {"no_session": 1})

    def test_hard_stop_rejects(self):
        self.start()
        self.at(16, 5)
        r = self.upload([point(ist(16, 1))])
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.data["reason"], "hard_stop")
        self.assertEqual(r.data["accepted"], 0)

    def test_throttle(self):
        self.start()
        self.client.force_authenticate(self.phlebo)
        codes = [self.client.post("/api/crm/phlebo/locations/", {"points": []}, format="json").status_code
                 for _ in range(4)]
        self.assertEqual(codes[:3], [200, 200, 200])
        self.assertEqual(codes[3], 429)

    def test_booking_action_response_tells_app_to_stop(self):
        self.start()
        r = self.as_user(self.phlebo).patch(f"/api/bookings/{self.b1.id}/",
                                            {"action_type": "add_remark", "remarks": "on the way"}, format="json")
        self.assertEqual(r.status_code, 200, r.data)
        self.assertFalse(r.data["phlebo_tracking"]["stop"])
        r = self.as_user(self.phlebo).patch(f"/api/bookings/{self.b1.id}/",
                                            {"action_type": "update_status", "status": "cancelled",
                                             "remarks": "customer not home"}, format="json")
        self.assertEqual(r.status_code, 200, r.data)
        self.assertTrue(r.data["phlebo_tracking"]["stop"])
        self.assertEqual(r.data["phlebo_tracking"]["reason"], "no_stage_bookings")
        self.assertEqual(PhleboTrackingSession.objects.get().end_reason, "no_stage_bookings")
        r = self.as_user(self.admin).patch(f"/api/bookings/{self.b1.id}/",
                                           {"action_type": "add_remark", "remarks": "x"}, format="json")
        self.assertNotIn("phlebo_tracking", r.data)


# ===========================================================================
# Geofence (S3) and the sample_collected "left" cap
# ===========================================================================
class GeofenceTests(TrackerBase):
    def test_arrival_needs_two_fixes(self):
        self.start()
        self.upload([point(ist(8, 59))])
        self.assertIsNone(PhleboVisit.objects.get().arrived_at)
        self.upload([point(ist(8, 59, 20))])
        v = PhleboVisit.objects.get()
        self.assertEqual(v.arrived_at, ist(8, 59, 20))
        self.assertEqual(v.arrived_source, "geofence")
        row = BookingActionTracker.objects.get(booking=self.b1, action="phlebo_arrived")
        self.assertNotIn("28.", row.notes)
        self.assertEqual(self.status().data["stage_bookings"][0]["arrived_at"], ist(8, 59, 20).isoformat())

    def test_far_fixes_create_no_visit(self):
        self.start()
        self.upload([point(ist(8, 59), *FAR), point(ist(8, 59, 20), *FAR)])
        self.assertFalse(PhleboVisit.objects.exists())

    def test_sample_collected_left_cap(self):
        Booking.objects.filter(pk=self.b1.pk).update(status="sample_collected")
        self.journal(self.b1, "sample_collected", ist(8, 50), self.phlebo)
        self.start()
        r = self.upload([point(ist(8, 58), *FAR)])
        self.assertFalse(r.data["stop"])
        r = self.upload([point(ist(8, 58, 20), *FAR)])
        self.assertTrue(r.data["stop"])
        self.assertEqual(r.data["reason"], "no_stage_bookings")
        self.assertEqual(PhleboTrackingSession.objects.get().end_reason, "no_stage_bookings")

    def test_prepaid_left_after_arrival(self):
        Booking.objects.filter(pk=self.b1.pk).update(status="payment_collected")
        self.start()
        self.upload([point(ist(8, 50)), point(ist(8, 50, 20))])
        r = self.upload([point(ist(8, 58), *FAR), point(ist(8, 58, 20), *FAR)])
        self.assertTrue(r.data["stop"])
        self.assertTrue(BookingActionTracker.objects.filter(booking=self.b1, action="phlebo_left").exists())



# ===========================================================================
# CRM tracker page (6.1, 2.5, 8.2)
# ===========================================================================
class TrackerPageTests(TrackerBase):
    def tracker(self, u, **params):
        return self.as_user(u).get("/api/crm/phlebo-tracker/", params)

    def row(self, u=None, pid=None):
        rows = self.tracker(u or self.admin).data["phlebos"]
        return next(r for r in rows if r["id"] == (pid or self.phlebo.id))

    def test_visibility(self):
        ids = {r["id"] for r in self.tracker(self.admin).data["phlebos"]}
        self.assertEqual(ids, {self.phlebo.id, self.phlebo2.id})
        ids = {r["id"] for r in self.tracker(self.manager).data["phlebos"]}
        self.assertEqual(ids, {self.phlebo.id})
        d = self.tracker(self.agent).data
        self.assertFalse(d["can_view"])
        self.assertEqual(d["phlebos"], [])
        self.assertEqual(self.tracker(self.phlebo).data["phlebos"], [])
        self.agent.custome_permissions = ["phlebo_tracker"]
        self.agent.save()
        self.assertEqual(len(self.tracker(self.agent).data["phlebos"]), 2)
        a = self.as_user(self.manager).get("/api/crm/phlebo-tracker/access/").data
        self.assertTrue(a["can_view"])
        self.assertFalse(a["can_stop"])
        self.assertTrue(self.as_user(self.admin).get("/api/crm/phlebo-tracker/access/").data["can_stop"])
        self.assertEqual(self.tracker(self.manager, phlebo=self.phlebo2.id).status_code, 404)

    @override_settings(PHLEBO_TRACKING_ENABLED=False)
    def test_disabled_hides(self):
        d = self.tracker(self.admin).data
        self.assertFalse(d["tracking_enabled"])
        self.assertFalse(d["can_view"])
        self.assertEqual(d["phlebos"], [])

    def test_live_stale_not_sharing(self):
        self.start()
        # An old app still sending battery: ignored, not a 400.
        r = self.upload([point(ist(8, 59), battery=55)], device={"battery": 55, "charging": True, "gps": True})
        self.assertEqual(r.status_code, 200)
        r = self.row()
        self.assertEqual(r["state"], "live")
        self.assertAlmostEqual(r["lat"], float(PIN[0]))
        self.assertNotIn("battery", r)
        self.assertNotIn("charging", r)
        self.assertNotIn("next", r)
        self.assertNotIn("current", r)
        self.assertEqual((r["stops_done"], r["stops_total"]), (0, 1))
        self.assertNotIn("x", r["mobile"])  # Admin: full number
        self.assertIn("x", self.row(self.manager)["mobile"])  # others: masked
        self.at(9, 5)
        self.assertEqual(self.row()["state"], "stale")
        self.at(9, 15)
        r = self.row()
        self.assertEqual(r["state"], "not_sharing")
        self.assertEqual(r["reason"], "stopped_on_phone")
        self.assertIn("08:59", r["reason_text"])
        self.assertIsNotNone(r["lat"])  # grey marker at today's last point
        # Phlebo with no visits: never a position.
        r2 = self.row(pid=self.phlebo2.id)
        self.assertEqual(r2["state"], "no_visits")
        self.assertIsNone(r2["lat"])

    def test_reasons(self):
        r = self.row()
        self.assertEqual(r["state"], "not_sharing")
        self.assertEqual(r["reason"], "not_opened_today")
        self.assertIn("10-12 AM", r["reason_text"])
        self.journal(self.b1, "phlebo", ist(8, 20))
        self.assertEqual(self.row()["reason"], "not_opened_since_assignment")
        self.assertIn("08:20", self.row()["reason_text"])
        for state, code in (("consent_declined", "consent_declined"), ("permission_denied", "permission_denied"),
                            ("gps_off", "gps_off"), ("start_failed", "start_failed")):
            self.state(state)
            self.assertEqual(self.row()["reason"], code, state)
        self.state("started", app_version=20)
        self.assertEqual(self.row()["reason"], "app_outdated")
        self.as_user(self.admin).post(f"/api/crm/phlebo/{self.phlebo.id}/stop-today/")
        r = self.row()
        self.assertEqual(r["reason"], "admin_stopped")
        self.assertTrue(r["admin_stopped"])

    def test_warnings_and_focus(self):
        self.start()
        self.upload([point(ist(8, 59), mocked=True)], device={"gps": True, "power_saver": True, "notifications": False})
        r = self.row()
        self.assertNotIn("battery_saver", r["warnings"])   # battery data removed
        self.assertIn("notifications_off", r["warnings"])
        self.assertIn("mock_location", r["warnings"])
        self.assertNotIn("stops", r)
        d = self.tracker(self.manager, phlebo=self.phlebo.id).data
        stops = d["phlebos"][0]["stops"]
        self.assertEqual(stops[0]["booking_id"], str(self.b1.id))
        self.assertFalse(stops[0]["closed"])
        self.assertNotIn("order", stops[0])

    def test_etag_and_view_log(self):
        r = self.tracker(self.manager)
        tag = r["ETag"]
        r2 = self.as_user(self.manager).get("/api/crm/phlebo-tracker/", HTTP_IF_NONE_MATCH=tag)
        self.assertEqual(r2.status_code, 304)
        self.assertEqual(PhleboViewLog.objects.filter(viewer=self.manager, kind="tracker").count(), 1)
        self.start()
        self.upload([point(ist(8, 59))])
        r3 = self.as_user(self.manager).get("/api/crm/phlebo-tracker/", HTTP_IF_NONE_MATCH=tag)
        self.assertEqual(r3.status_code, 200)


# ===========================================================================
# Booking Map drawer (2.2, 6.2, 8.1)
# ===========================================================================
class BookingMapTests(TrackerBase):
    def map(self, u, b=None):
        return self.as_user(u).get(f"/api/crm/bookings/{(b or self.b1).id}/map/")

    def test_visibility(self):
        self.assertEqual(self.map(self.agent2).status_code, 404)
        for u in (self.agent, self.manager, self.admin):
            self.assertEqual(self.map(u).status_code, 200, u.first_name)
        self.assertEqual(self.map(self.customer).status_code, 403)

    def test_live(self):
        self.start()
        self.upload([point(ist(8, 59), *FAR)])
        d = self.map(self.agent).data
        self.assertIsNone(d["reason"])
        live = d["live"]
        self.assertEqual(live["state"], "live")
        self.assertEqual(live["phlebo_name"], "Ravi Test")
        self.assertTrue(1000 < live["distance_m"] < 1200)
        self.assertIn("approx.", live["eta_text"])
        self.assertEqual(d["pin"]["lat"], float(PIN[0]))
        self.assertIn("x", d["phlebo"]["mobile"])  # agent: masked
        self.assertNotIn("x", self.map(self.admin).data["phlebo"]["mobile"])
        self.assertEqual(PhleboViewLog.objects.filter(kind="booking_live", viewer=self.agent).count(), 1)

    def test_other_booking_reveals_nothing(self):
        other = self.booking(self.customer2, self.addr2, [self.phlebo], slot="7-9 AM")
        self.start()
        self.upload([point(ist(8, 59), *PIN2)])
        d = self.map(self.agent).data
        self.assertNotIn("other_visit_first", d)
        self.assertNotIn("other_visit_text", d)
        self.assertIsNotNone(d["live"]["eta_text"])
        body = json.dumps(d)
        self.assertNotIn("Secret Lane", body)
        self.assertNotIn(str(other.id), body)
        self.assertNotIn(other.ref_id or "zz-none", body)
        self.assertNotIn("Cody", body)

    def test_reason_lines(self):
        d = self.map(self.agent).data
        self.assertIsNone(d["live"])
        self.assertEqual(d["reason"], "not_opened_today")
        self.assertTrue(d["reason_text"].startswith("Ravi Test hasn't opened the app today"))
        Booking.objects.filter(pk=self.b1.pk).update(scheduled_date=date(2027, 1, 3))
        self.assertEqual(self.map(self.agent).data["reason_text"], "Phlebo assigned, visit on 3 Jan")
        b = self.booking(self.customer, self.addr, [self.agent], status="verified")
        self.assertEqual(self.map(self.agent, b).data["reason_text"], "Phlebo not assigned yet")

    def test_sample_lines(self):
        Booking.objects.filter(pk=self.b1.pk).update(status="sample_collected")
        self.journal(self.b1, "sample_collected", ist(8, 40), self.phlebo)
        self.start()
        self.upload([point(ist(8, 59))])
        d = self.map(self.agent).data
        self.assertEqual(d["status_line"], "Sample collected 08:40 · collecting payment")
        self.assertIsNotNone(d["live"])
        self.at(9, 41)
        d = self.map(self.agent).data
        self.assertEqual(d["status_line"], "Sample collected 08:40 · payment pending · phlebo has left")
        self.assertIsNone(d["live"])
        Booking.objects.filter(pk=self.b1.pk).update(status="payment_collected")
        self.journal(self.b1, "payment_collected", ist(8, 42), self.phlebo)
        d = self.map(self.agent).data
        self.assertEqual(d["status_line"], "Sample 08:40 · payment 08:42")
        self.assertIsNone(d["live"])

    @override_settings(PHLEBO_TRACKING_ENABLED=False)
    def test_disabled_pin_only(self):
        d = self.map(self.agent).data
        self.assertFalse(d["tracking_enabled"])
        self.assertIsNone(d["live"])
        self.assertEqual(d["directions_kind"], "pin")


# ===========================================================================
# Trails (S4)
# ===========================================================================
class TrailTests(TrackerBase):
    def test_trail(self):
        self.start()
        self.upload([point(ist(8, 58)), point(ist(8, 59))])
        r = self.as_user(self.manager).get(f"/api/crm/phlebo/{self.phlebo.id}/trail/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.data["points"]), 2)
        self.assertEqual(r.data["date"], "2026-12-31")
        self.assertEqual(self.as_user(self.agent2).get(f"/api/crm/phlebo/{self.phlebo.id}/trail/").status_code, 404)
        old = (DAY - timedelta(days=31)).isoformat()
        self.assertEqual(self.as_user(self.admin).get(f"/api/crm/phlebo/{self.phlebo.id}/trail/", {"date": old}).status_code, 400)
        self.assertEqual(PhleboViewLog.objects.filter(kind="trail").count(), 1)

    def test_visit_trail_admin_only(self):
        self.start()
        self.upload([point(ist(8, 58)), point(ist(8, 59))])
        url = f"/api/crm/phlebo/{self.phlebo.id}/trail/"
        self.assertEqual(self.as_user(self.manager).get(url, {"booking": str(self.b1.id)}).status_code, 403)
        r = self.as_user(self.admin).get(url, {"booking": str(self.b1.id)})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.data["points"]), 2)
        self.assertEqual(r.data["markers"]["arrived_at"], ist(8, 59).isoformat())

    def test_thin(self):
        from bookings.apis.phlebo_tracking import thin
        out, truncated = thin(list(range(5000)), 2000)
        self.assertEqual(len(out), 2000)
        self.assertTrue(truncated)
        self.assertEqual(out[-1], 4999)


# ===========================================================================
# Nudges (2.6) and retention (4)
# ===========================================================================
class NudgeTests(TrackerBase):
    def assign(self, booking):
        from bookings.services.booking_actions import apply_update_agent
        apply_update_agent(booking, [self.phlebo.id])

    def test_assignment_push_text(self):
        b = self.booking(self.customer2, self.addr2, [self.agent], status="root_manager")
        self.assign(b)
        kw = self.push.call_args.kwargs
        self.assertTrue(kw["body"].endswith("Open the app to start sharing your location for this visit."))
        self.assertEqual(kw["extra_data"], {"booking_id": str(b.id), "kind": "assignment_today"})
        self.assertTrue(PhleboNudge.objects.filter(kind="assignment_today", booking=b).exists())
        future = self.booking(self.customer2, self.addr2, [self.agent], status="root_manager", day=DAY + timedelta(days=2))
        self.assign(future)
        self.assertTrue(self.push.call_args.kwargs["body"].endswith("Assigned."))
        with self.settings(PHLEBO_TRACKING_ENABLED=False):
            b3 = self.booking(self.customer2, self.addr2, [self.agent], status="root_manager")
            self.assign(b3)
            self.assertTrue(self.push.call_args.kwargs["body"].endswith("Assigned."))

    def test_became_today(self):
        b = self.booking(self.customer2, self.addr2, [self.phlebo], day=DAY + timedelta(days=1))
        b = Booking.objects.get(pk=b.pk)
        b.scheduled_date = DAY
        with self.captureOnCommitCallbacks(execute=True):
            b.save()
        self.push.assert_not_called()  # PHLEBO_NUDGES_ENABLED is off
        with self.settings(PHLEBO_NUDGES_ENABLED=True):
            b = Booking.objects.get(pk=b.pk)
            b.scheduled_date = DAY + timedelta(days=1)
            b.save()
            b = Booking.objects.get(pk=b.pk)
            b.scheduled_date = DAY
            with self.captureOnCommitCallbacks(execute=True):
                b.save()
            self.assertEqual(self.push.call_count, 1)
            self.assertIn("is now today", self.push.call_args.kwargs["body"])
            self.assertEqual(self.push.call_args.kwargs["extra_data"]["kind"], "became_today")
            # Second time the same day: no repeat.
            b = Booking.objects.get(pk=b.pk)
            b.scheduled_date = DAY + timedelta(days=1)
            b.save()
            b = Booking.objects.get(pk=b.pk)
            b.scheduled_date = DAY
            with self.captureOnCommitCallbacks(execute=True):
                b.save()
            self.assertEqual(self.push.call_count, 1)

    def test_assignment_and_became_today_not_doubled(self):
        b = self.booking(self.customer2, self.addr2, [self.agent], status="root_manager")
        with self.settings(PHLEBO_NUDGES_ENABLED=True):
            with self.captureOnCommitCallbacks(execute=True):
                self.assign(b)
        self.assertEqual(self.push.call_count, 1)

    def test_command_off_by_default(self):
        out = StringIO()
        call_command("send_phlebo_nudges", stdout=out)
        self.assertIn("switched off", out.getvalue())
        self.push.assert_not_called()

    @override_settings(PHLEBO_NUDGES_ENABLED=True)
    def test_morning_and_stale(self):
        self.at(9, 0)       # first slot 10:00 -> morning push from 09:15
        self.assertEqual(phlebo_nudges.run_nudges()["morning"], 0)
        self.at(9, 15)
        self.assertEqual(phlebo_nudges.run_nudges(dry_run=True)["morning"], 1)
        self.push.assert_not_called()
        self.assertEqual(phlebo_nudges.run_nudges()["morning"], 1)
        self.assertIn("first visit is at 10 AM", self.push.call_args.kwargs["body"])
        self.assertEqual(phlebo_nudges.run_nudges()["morning"], 0)  # once
        self.at(10, 0)      # slot started, still not opened: stale reminder
        self.assertEqual(phlebo_nudges.run_nudges()["stale"], 0)  # < 1 h since the morning push
        self.at(10, 16)
        self.assertEqual(phlebo_nudges.run_nudges()["stale"], 1)
        self.at(10, 30)
        self.assertEqual(phlebo_nudges.run_nudges()["stale"], 0)
        for h in (11, 12, 13):
            self.at(h, 30)
            phlebo_nudges.run_nudges()
        self.assertEqual(PhleboNudge.objects.filter(kind="stale").count(), 3)  # max 3 a day
        # Sharing phlebos get nothing.
        PhleboNudge.objects.all().delete()
        self.at(10, 0)
        self.start()
        self.upload([point(ist(9, 59))])
        self.assertEqual(phlebo_nudges.run_nudges(), {"morning": 0, "stale": 0, "skipped": 0, "no_device": 0})


class PurgeTests(TrackerBase):
    def test_purge(self):
        s = PhleboTrackingSession.objects.create(phlebo=self.phlebo, started_at=ist(8, day=DAY - timedelta(days=40)),
                                                 ended_at=ist(9, day=DAY - timedelta(days=40)))
        for days in (40, 31, 29, 0):
            PhleboLocationPoint.objects.create(phlebo=self.phlebo, session=s, ts=ist(8, day=DAY - timedelta(days=days)),
                                               latitude=PIN[0], longitude=PIN[1])
        open_s = PhleboTrackingSession.objects.create(phlebo=self.phlebo, started_at=ist(9) - timedelta(hours=14))
        out = StringIO()
        call_command("purge_phlebo_locations", stdout=out)
        self.assertIn("points: 2", out.getvalue())
        self.assertEqual(PhleboLocationPoint.objects.count(), 2)
        self.assertTrue(PhleboTrackingSession.objects.filter(pk=s.pk).exists())  # sessions: 1 year
        open_s.refresh_from_db()
        self.assertEqual(open_s.end_reason, "stale_12h")

    def test_lazy_purge_once_a_day(self):
        with mock.patch.object(pt, "purge_old") as purge:
            self.upload([point(ist(8, 59))])
            self.upload([point(ist(8, 59, 30))])
            self.assertEqual(purge.call_count, 1)


# ===========================================================================
# Change booking address (Map drawer + bulk "update_address")
# ===========================================================================
class ChangeAddressTests(TrackerBase):
    def setUp(self):
        super().setUp()
        loc2 = Location.objects.create(pincode="110017", city="New Delhi", state="Delhi")
        self.addr_b = Address.objects.create(user=self.customer, line1="99 New Street", location=loc2)
        self.url = f"/api/crm/bookings/{self.b1.id}/address/"

    def change(self, u, address_id, **kw):
        return self.as_user(u).post(self.url, {"address_id": address_id, **kw}, format="json")

    def test_map_fields(self):
        d = self.as_user(self.agent).get(f"/api/crm/bookings/{self.b1.id}/map/").data
        self.assertEqual(d["customer_id"], self.customer.id)
        a = d["address"]
        self.assertEqual(a["id"], self.addr.id)
        self.assertEqual(a["pincode"], "110016")
        self.assertTrue(a["geo_can_edit"])
        self.assertFalse(a["geo_can_clear"])
        self.assertTrue(d["can_change_address"])
        self.assertIsNone(d["change_address_reason"])
        self.assertTrue(self.as_user(self.admin).get(f"/api/crm/bookings/{self.b1.id}/map/").data["address"]["geo_can_clear"])
        Booking.objects.filter(pk=self.b1.pk).update(status="sample_collected")
        d = self.as_user(self.agent).get(f"/api/crm/bookings/{self.b1.id}/map/").data
        self.assertFalse(d["can_change_address"])
        self.assertIn("after the sample", d["change_address_reason"])

    def test_change(self):
        PhleboVisit.objects.create(booking=self.b1, phlebo=self.phlebo, date=DAY, arrived_at=ist(8, 50))
        with self.captureOnCommitCallbacks(execute=True):
            r = self.change(self.agent, self.addr_b.id, remarks="customer moved")
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data["address"]["id"], self.addr_b.id)
        self.assertIsNone(r.data["pin"])  # new address has no pin yet
        self.b1.refresh_from_db()
        self.assertEqual(self.b1.address_id, self.addr_b.id)
        self.assertEqual(self.b1.status, "phlebo")
        self.assertIn(self.phlebo, self.b1.assigned_users.all())
        self.assertFalse(PhleboVisit.objects.filter(booking=self.b1).exists())
        row = BookingActionTracker.objects.get(booking=self.b1, action="address_change")
        self.assertEqual(row.notes, "Visit address changed (pincode 110016 → 110017): customer moved")
        self.assertNotIn("Street", row.notes)
        self.assertEqual(row.user, self.agent)
        kw = self.push.call_args.kwargs
        self.assertEqual(kw["user_ids"], [self.phlebo.id])
        self.assertEqual(kw["title"], "Address updated")
        self.assertEqual(kw["extra_data"], {"booking_id": str(self.b1.id), "kind": "address_change"})
        # Same address again: no-op.
        self.push.reset_mock()
        with self.captureOnCommitCallbacks(execute=True):
            r = self.change(self.agent, self.addr_b.id)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(BookingActionTracker.objects.filter(booking=self.b1, action="address_change").count(), 1)
        self.push.assert_not_called()

    def test_no_push_unless_today_phlebo_stage(self):
        Booking.objects.filter(pk=self.b1.pk).update(scheduled_date=DAY + timedelta(days=1))
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.change(self.agent, self.addr_b.id).status_code, 200)
        self.push.assert_not_called()
        b = self.booking(self.customer, self.addr, [self.agent], status="verified")
        with self.captureOnCommitCallbacks(execute=True):
            r = self.as_user(self.agent).post(f"/api/crm/bookings/{b.id}/address/", {"address_id": self.addr_b.id}, format="json")
        self.assertEqual(r.status_code, 200)
        self.push.assert_not_called()
        self.assertEqual(BookingActionTracker.objects.get(booking=b, action="address_change").notes,
                         "Visit address changed (pincode 110016 → 110017)")

    def test_rules(self):
        self.assertEqual(self.change(self.agent, self.addr2.id).data["code"], "address_not_customer")
        self.assertEqual(self.change(self.agent, "abc").data["code"], "address_required")
        self.assertEqual(self.change(self.agent2, self.addr_b.id).status_code, 404)  # not visible
        self.assertEqual(self.change(self.customer, self.addr_b.id).status_code, 403)
        for status in ("sample_collected", "payment_collected", "completed", "cancelled"):
            Booking.objects.filter(pk=self.b1.pk).update(status=status)
            r = self.change(self.agent, self.addr_b.id)
            self.assertEqual(r.status_code, 409, status)
            self.assertEqual(r.data["code"], "status_locked")
        for status in ("open", "verified", "root_manager", "rescheduled"):
            Booking.objects.filter(pk=self.b1.pk).update(status=status, address=self.addr)
            self.assertEqual(self.change(self.agent, self.addr_b.id).status_code, 200, status)
        Booking.objects.filter(pk=self.b1.pk).update(is_active=False, address=self.addr)
        self.assertEqual(self.change(self.admin, self.addr_b.id).status_code, 404)
        self.b1.refresh_from_db()
        self.assertEqual(self.b1.address_id, self.addr.id)

    def test_tracker_follows_new_pin(self):
        self.addr_b.latitude, self.addr_b.longitude = PIN2
        self.addr_b.save()
        self.change(self.agent, self.addr_b.id)
        self.start()
        self.upload([point(ist(8, 59), *PIN2), point(ist(8, 59, 20), *PIN2)])
        self.assertIsNotNone(PhleboVisit.objects.get(booking=self.b1).arrived_at)

    # bulk-update "update_address" ---------------------------------------
    def bulk(self, u, address_id, actions=("update_address",)):
        return self.as_user(u).patch(f"/api/bookings-bulk-update/{self.b1.id}/",
                                     {"actions": list(actions), "address": str(address_id), "remarks": "fix"},
                                     format="json")

    def test_bulk_keeps_status_and_checks(self):
        r = self.bulk(self.agent, self.addr_b.id)
        self.assertEqual(r.status_code, 200, r.data)
        self.assertIn("id", r.data)  # BookingSerializer body, as before
        self.b1.refresh_from_db()
        self.assertEqual(self.b1.address_id, self.addr_b.id)
        self.assertEqual(self.b1.status, "phlebo")
        self.assertTrue(BookingActionTracker.objects.filter(booking=self.b1, action="address_change").exists())
        self.assertEqual(self.bulk(self.agent, self.addr2.id).status_code, 400)
        self.assertEqual(self.bulk(self.agent2, self.addr.id).status_code, 404)
        Booking.objects.filter(pk=self.b1.pk).update(status="sample_collected")
        r = self.bulk(self.agent, self.addr.id)
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.data["code"], "status_locked")
        self.b1.refresh_from_db()
        self.assertEqual(self.b1.address_id, self.addr_b.id)


# ===========================================================================
# Booking-context pin lock once the visit is paid / done / cancelled
# ===========================================================================
@override_settings(GOOGLE_MAPS_SERVER_KEY=None, GOOGLE_MAPS_BROWSER_KEY=None, GOOGLE_MAPS_MAP_ID=None)
class BookingGeoLockTests(TrackerBase):
    LOCKED = ("payment_collected", "report_uploaded", "health_manager", "dietitian", "completed", "cancelled")
    REASON = "Visit is complete. Update the pin from the customer's addresses."
    CANCELLED = "Booking is cancelled. Update the pin from the customer's addresses."
    PAID = "Booking is paid. Update the pin from the customer's addresses."

    def want(self, status):
        return {"cancelled": self.CANCELLED, "payment_collected": self.PAID}.get(status, self.REASON)

    def set_status(self, status):
        Booking.objects.filter(pk=self.b1.pk).update(status=status)

    def test_map_and_booking_detail(self):
        for status in ("phlebo", "sample_collected"):
            self.set_status(status)
            a = self.as_user(self.admin).get(f"/api/crm/bookings/{self.b1.id}/map/").data["address"]
            self.assertTrue(a["geo_can_edit"], status)
            self.assertTrue(a["geo_can_clear"], status)
        for status in self.LOCKED:
            self.set_status(status)
            for u in (self.admin, self.agent):
                a = self.as_user(u).get(f"/api/crm/bookings/{self.b1.id}/map/").data["address"]
                self.assertFalse(a["geo_can_edit"], status)
                self.assertFalse(a["geo_can_clear"], status)
                self.assertEqual(a["geo_edit_reason"], self.want(status))
            d = self.as_user(self.admin).get(f"/api/bookings/{self.b1.id}/").data
            self.assertFalse(d["geo_can_edit"], status)
            want = self.want(status)
            self.assertEqual(d["geo_edit_reason"], want)
            self.assertFalse(d["address_detail"]["geo_can_edit"])
            self.assertFalse(d["address_detail"]["geo_can_clear"])
            self.assertEqual(d["address_detail"]["geo_edit_reason"], want)

    def test_booking_list(self):
        self.set_status("completed")
        rows = self.as_user(self.admin).get("/api/bookings-list/", {"search": self.b1.ref_id or ""}).data
        rows = rows.get("results", rows) if isinstance(rows, dict) else rows
        row = next(r for r in rows if str(r["id"]) == str(self.b1.id))
        self.assertFalse(row["geo_can_edit"])
        self.assertEqual(row["geo_edit_reason"], self.REASON)

    def test_booking_route_write_rejected_address_route_unchanged(self):
        body = {"method": "pin", "lat": "28.614000", "lng": "77.209100", "replace": True}
        self.set_status("payment_collected")
        r = self.as_user(self.admin).post(f"/api/crm/bookings/{self.b1.id}/geo/", body, format="json")
        self.assertEqual(r.status_code, 403)
        self.assertEqual(r.data["detail"], self.PAID)
        self.set_status("completed")
        r = self.as_user(self.admin).post(f"/api/crm/bookings/{self.b1.id}/geo/", body, format="json")
        self.assertEqual(r.status_code, 403)
        self.assertEqual(r.data["detail"], self.REASON)
        self.set_status("payment_collected")
        self.addr.refresh_from_db()
        self.assertEqual(self.addr.latitude, PIN[0])
        # Customers -> Addresses keeps the phase-1 rules.
        r = self.as_user(self.admin).post(f"/api/crm/addresses/{self.addr.id}/geo/", body, format="json")
        self.assertEqual(r.status_code, 200, r.data)
        r = self.as_user(self.admin).get(f"/api/crm/addresses/{self.addr.id}/")
        self.assertTrue(r.data["geo_can_edit"])
        self.assertTrue(r.data["geo_can_clear"])
        # sample_collected still allows the booking route.
        self.set_status("sample_collected")
        r = self.as_user(self.admin).post(f"/api/crm/bookings/{self.b1.id}/geo/", body, format="json")
        self.assertEqual(r.status_code, 200, r.data)



# ===========================================================================
# PM acceptance fixes (M1 + should-fixes)
# ===========================================================================
class AcceptanceFixTests(TrackerBase):
    def row(self, u=None):
        rows = self.as_user(u or self.admin).get("/api/crm/phlebo-tracker/").data["phlebos"]
        return next(r for r in rows if r["id"] == self.phlebo.id)

    def test_m1_live_threshold_3_min(self):
        self.start()
        self.upload([point(ist(9))])
        self.at_exact(ist(9, 2, 50))   # a 60-90 s heartbeat never flips to stale
        self.assertEqual(self.row()["state"], "live")
        self.at_exact(ist(9, 3, 10))
        self.assertEqual(self.row()["state"], "stale")

    def test_s1_hard_stop_from_live_window_only(self):
        Booking.objects.filter(pk=self.b1.pk).update(status="payment_collected")  # prepaid, 10-12 AM
        self.booking(self.customer2, self.addr2, [self.phlebo], slot="7-9 AM")
        self.assertEqual(self.status().data["hard_stop_at"], ist(16).isoformat())
        PhleboVisit.objects.create(booking=self.b1, phlebo=self.phlebo, date=DAY, arrived_at=ist(8, 30), done_at=ist(8, 50))
        self.assertEqual(self.status().data["hard_stop_at"], ist(13).isoformat())

    def test_s2_outdated_but_sharing_is_live_with_warning(self):
        self.state("started", app_version=20)
        self.upload([point(ist(8, 59))], device={"app_version": 20, "gps": True})
        r = self.row()
        self.assertEqual(r["state"], "live")
        self.assertIn("app_outdated", r["warnings"])
        self.at(9, 30)
        self.assertEqual(self.row()["reason"], "stopped_on_phone")

    def test_s5_stop_reasons(self):
        self.assertIsNone(self.status().data["stop_reason"])
        # Cancelled -> all_done
        Booking.objects.filter(pk=self.b1.pk).update(status="cancelled")
        d = self.status().data
        self.assertEqual(d["stop_reason"], "all_done")
        self.assertEqual(d["stop_text"], "All visits done. Location sharing is off.")
        # Moved to another phlebo -> reassigned
        Booking.objects.filter(pk=self.b1.pk).update(status="phlebo")
        from bookings.services.booking_actions import apply_update_agent
        self.at(9, 5)
        apply_update_agent(Booking.objects.get(pk=self.b1.pk), [self.phlebo2.id])
        d = self.status().data
        self.assertEqual(d["stop_reason"], "reassigned")
        self.assertIn("moved to another phlebo", d["stop_text"])
        r = self.upload([point(ist(9, 4))])
        self.assertEqual(r.data["stop_reason"], "reassigned")
        # Nothing today at all
        self.as_user(self.phlebo2)
        self.client.force_authenticate(self.phlebo2)
        self.assertIsNone(self.client.get("/api/crm/phlebo/tracking-status/").data["stop_reason"])
        other = User.objects.create(mobile=next_mobile(), first_name="New", role=self.phlebo.role)
        self.client.force_authenticate(other)
        self.assertEqual(self.client.get("/api/crm/phlebo/tracking-status/").data["stop_reason"], "no_visits_today")

    def test_s5_other_stop_reasons(self):
        self.at(16, 0)
        d = self.status().data
        self.assertEqual(d["stop_reason"], "safety_limit")
        self.assertIn("4 PM (safety limit)", d["stop_text"])
        self.at(9, 0)
        self.as_user(self.admin).post(f"/api/crm/phlebo/{self.phlebo.id}/stop-today/")
        self.assertEqual(self.status().data["stop_reason"], "admin_stopped")
        with self.settings(PHLEBO_TRACKING_ENABLED=False):
            self.assertEqual(self.status().data["stop_reason"], "tracking_off")
        r = self.as_user(self.phlebo).patch(f"/api/bookings/{self.b1.id}/", {"action_type": "add_remark", "remarks": "x"},
                                            format="json")
        self.assertEqual(r.data["phlebo_tracking"]["stop_reason"], "admin_stopped")

    def test_s7_upload_needs_consent(self):
        PhleboConsent.objects.all().delete()
        r = self.upload([point(ist(8, 59))])
        self.assertEqual(r.status_code, 403)
        self.assertEqual(r.data["code"], "consent_required")
        self.assertTrue(r.data["stop"])
        self.assertFalse(PhleboLocationPoint.objects.exists())
        with self.settings(PHLEBO_CONSENT_VERSION="test-v2"):
            PhleboConsent.objects.create(phlebo=self.phlebo, text_version="test-v1")
            self.assertEqual(self.upload([point(ist(8, 59))]).status_code, 403)

    def test_s9_never_opened_after_hard_stop(self):
        self.at(16, 30)
        r = self.row()
        self.assertEqual(r["reason"], "not_opened_today")
        # With a session today it really was the safety limit.
        PhleboTrackingSession.objects.create(phlebo=self.phlebo, started_at=ist(9), ended_at=ist(16),
                                             end_reason="hard_stop")
        self.assertEqual(self.row()["reason"], "hard_stop")

    def test_s11_nudges_need_a_device(self):
        self.assertTrue(self.row()["has_push_device"])
        self.device.is_active = False
        self.device.save()
        self.assertFalse(self.row()["has_push_device"])
        from bookings.services.booking_actions import apply_update_agent
        b = self.booking(self.customer2, self.addr2, [self.agent], status="root_manager")
        apply_update_agent(b, [self.phlebo.id])
        self.assertFalse(PhleboNudge.objects.exists())
        with self.settings(PHLEBO_NUDGES_ENABLED=True):
            self.at(9, 15)
            out = phlebo_nudges.run_nudges()
        self.assertEqual(out["morning"], 0)
        self.assertEqual(out["no_device"], 1)
        self.assertFalse(PhleboNudge.objects.exists())

    def test_s14_phlebo_cannot_change_address(self):
        loc = Location.objects.create(pincode="110018", city="New Delhi", state="Delhi")
        a2 = Address.objects.create(user=self.customer, line1="Other", location=loc)
        d = self.as_user(self.phlebo).get(f"/api/crm/bookings/{self.b1.id}/map/").data
        self.assertFalse(d["can_change_address"])
        self.assertEqual(d["change_address_reason"], "Only office staff can change the visit address.")
        self.assertTrue(d["address"]["geo_can_edit"])  # pin updates unchanged
        r = self.as_user(self.phlebo).post(f"/api/crm/bookings/{self.b1.id}/address/", {"address_id": a2.id}, format="json")
        self.assertEqual(r.status_code, 403)
        self.assertEqual(r.data["code"], "not_allowed")
        r = self.as_user(self.phlebo).patch(f"/api/bookings-bulk-update/{self.b1.id}/",
                                            {"actions": ["update_address"], "address": str(a2.id), "remarks": "x"},
                                            format="json")
        self.assertEqual(r.status_code, 403)
        self.b1.refresh_from_db()
        self.assertEqual(self.b1.address_id, self.addr.id)
        self.assertEqual(self.as_user(self.agent).post(f"/api/crm/bookings/{self.b1.id}/address/",
                                                       {"address_id": a2.id}, format="json").status_code, 200)

    def test_s17_purge_dry_run(self):
        PhleboLocationPoint.objects.create(phlebo=self.phlebo, ts=ist(8, day=DAY - timedelta(days=40)),
                                           latitude=PIN[0], longitude=PIN[1])
        out = StringIO()
        call_command("purge_phlebo_locations", "--dry-run", stdout=out)
        self.assertIn("points: 1", out.getvalue())
        self.assertIn("nothing deleted", out.getvalue())
        self.assertEqual(PhleboLocationPoint.objects.count(), 1)

    def test_poll_hint(self):
        url = f"/api/crm/bookings/{self.b1.id}/map/"
        self.assertTrue(self.as_user(self.agent).get(url).data["poll"])
        for status in ("completed", "cancelled"):
            Booking.objects.filter(pk=self.b1.pk).update(status=status)
            self.assertFalse(self.as_user(self.agent).get(url).data["poll"], status)
        Booking.objects.filter(pk=self.b1.pk).update(status="phlebo", scheduled_date=DAY - timedelta(days=1))
        self.assertFalse(self.as_user(self.agent).get(url).data["poll"])
        with self.settings(PHLEBO_TRACKING_ENABLED=False):
            Booking.objects.filter(pk=self.b1.pk).update(scheduled_date=DAY)
            self.assertFalse(self.as_user(self.agent).get(url).data["poll"])



# ===========================================================================
# Automatic arrival / end (no "I'm here" / "Visit done" buttons)
# ===========================================================================
NEAR_180 = (28.615500, 77.209000)   # ~178 m north of PIN


class AutoArrivalTests(TrackerBase):
    def visit(self, b=None):
        return PhleboVisit.objects.filter(booking=b or self.b1, phlebo=self.phlebo).first()

    def test_geofence_widens_for_weak_gps(self):
        self.start()
        self.upload([point(ist(8, 59), *NEAR_180, accuracy=200, speed=3),
                     point(ist(8, 59, 20), *NEAR_180, accuracy=200, speed=3)])
        v = self.visit()
        self.assertEqual(v.arrived_at, ist(8, 59, 20))
        self.assertEqual(v.arrived_source, "geofence")

    def test_precise_fix_at_180_m_is_not_arrival(self):
        self.start()
        self.upload([point(ist(8, 58), *NEAR_180, accuracy=20, speed=3),
                     point(ist(8, 58, 20), *NEAR_180, accuracy=20, speed=3)])
        self.assertIsNone(self.visit().arrived_at)

    def test_dwell(self):
        self.start()
        pts = [point(ist(8, 55) + timedelta(seconds=30 * i), *NEAR_180, accuracy=20) for i in range(6)]
        self.upload(pts[:5])                      # 2 min still: not yet
        self.assertIsNone(self.visit().arrived_at)
        self.upload([point(ist(8, 58, 10), *NEAR_180, accuracy=20)])   # 3 min 10 s
        v = self.visit()
        self.assertEqual(v.arrived_at, ist(8, 55))
        self.assertEqual(v.arrived_source, "dwell")
        self.assertIn("stopped near the address",
                      BookingActionTracker.objects.get(booking=self.b1, action="phlebo_arrived").notes)

    def test_moving_is_not_dwell(self):
        self.start()
        lats = [28.6155, 28.6152, 28.6149, 28.6152, 28.6155, 28.6158, 28.6155]  # ~33 m steps
        self.upload([point(ist(8, 55) + timedelta(seconds=30 * i), lat, 77.2090, accuracy=20, speed=1.5)
                     for i, lat in enumerate(lats)])
        self.assertIsNone(self.visit().arrived_at)

    def test_booking_action_marks_arrival(self):
        self.start()
        r = self.as_user(self.phlebo).patch(f"/api/bookings/{self.b1.id}/",
                                            {"action_type": "update_status", "status": "sample_collected",
                                             "remarks": "collected"}, format="json")
        self.assertEqual(r.status_code, 200, r.data)
        v = self.visit()
        self.assertEqual(v.arrived_at, ist(9))
        self.assertEqual(v.arrived_source, "action")

    def test_action_arrival_without_pin_and_remark_does_not_count(self):
        Address.objects.filter(pk=self.addr.pk).update(latitude=None, longitude=None)
        r = self.as_user(self.phlebo).patch(f"/api/bookings/{self.b1.id}/",
                                            {"action_type": "add_remark", "remarks": "running late"}, format="json")
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(self.visit())
        self.as_user(self.phlebo).patch(f"/api/bookings/{self.b1.id}/",
                                        {"action_type": "update_status", "status": "sample_collected",
                                         "remarks": "ok"}, format="json")
        self.assertEqual(self.visit().arrived_source, "action")

    def test_prepaid_ends_at_next_stop(self):
        Booking.objects.filter(pk=self.b1.pk).update(status="payment_collected")   # prepaid 10-12 AM at PIN
        next_door = Address.objects.create(user=self.customer2, line1="Next door", latitude=Decimal("28.615700"),
                                           longitude=Decimal("77.209000"))               # ~200 m away
        b2 = self.booking(self.customer2, next_door, [self.phlebo], slot="11-1 PM")
        self.start()
        self.upload([point(ist(8, 50), speed=3), point(ist(8, 50, 20), speed=3)])   # arrive at b1
        self.assertIsNotNone(self.visit().arrived_at)
        nd = (28.6157, 77.2090)
        r = self.upload([point(ist(8, 58), *nd, speed=3), point(ist(8, 58, 20), *nd, speed=3)])
        self.assertFalse(r.data["stop"])                                            # b2 still live
        v1 = self.visit()
        self.assertEqual(v1.done_at, ist(8, 58, 20))
        self.assertIsNotNone(self.visit(b2).arrived_at)
        notes = list(BookingActionTracker.objects.filter(booking=self.b1, action="phlebo_left").values_list("notes", flat=True))
        self.assertTrue(any("moved on to the next visit" in n for n in notes))
        d = self.as_user(self.agent).get(f"/api/crm/bookings/{self.b1.id}/map/").data
        self.assertEqual(d["status_line"], "Paid · arrived 08:50 · left 08:58")
        self.assertFalse(d["poll"])

    def test_prepaid_leave_and_cap(self):
        Booking.objects.filter(pk=self.b1.pk).update(status="payment_collected")
        self.start()
        self.upload([point(ist(8, 0), speed=3), point(ist(8, 0, 20), speed=3)])
        d = self.as_user(self.agent).get(f"/api/crm/bookings/{self.b1.id}/map/").data
        self.assertEqual(d["status_line"], "Paid · arrived 08:00")
        self.at(9, 1)                                   # 60 min after arrival
        self.assertTrue(self.status().data["stop"])

    def test_arrival_line_on_phlebo_stage(self):
        self.start()
        self.upload([point(ist(8, 59), speed=3), point(ist(8, 59, 20), speed=3)])
        d = self.as_user(self.agent).get(f"/api/crm/bookings/{self.b1.id}/map/").data
        self.assertEqual(d["status_line"], "Arrived 08:59")


# ===========================================================================
# Free-flow stops counter: closed by status, no order (user decision)
# ===========================================================================
class StopCounterTests(TrackerBase):
    def row(self):
        rows = self.as_user(self.manager).get("/api/crm/phlebo-tracker/", {"phlebo": self.phlebo.id}).data["phlebos"]
        return rows[0]

    def test_counter_by_status_only(self):
        b2 = self.booking(self.customer2, self.addr2, [self.phlebo], slot="11-1 PM")
        b3 = self.booking(self.customer2, self.addr2, [self.phlebo], slot="2-4 PM")
        self.booking(self.customer2, self.addr2, [self.phlebo], status="cancelled")      # excluded
        self.booking(self.customer2, self.addr2, [self.phlebo], status="rescheduled")    # excluded
        self.booking(self.customer2, self.addr2, [self.phlebo], status="verified")       # not yet phlebo stage
        r = self.row()
        self.assertEqual((r["stops_done"], r["stops_total"]), (0, 3))
        # Close them in any order: b3 first, then b1.
        Booking.objects.filter(pk=b3.pk).update(status="sample_collected")
        self.assertEqual(self.row()["stops_done"], 1)
        Booking.objects.filter(pk=self.b1.pk).update(status="payment_collected")
        r = self.row()
        self.assertEqual((r["stops_done"], r["stops_total"]), (2, 3))
        closed = {x["booking_id"]: x["closed"] for x in r["stops"]}
        self.assertEqual(closed, {str(self.b1.id): True, str(b2.id): False, str(b3.id): True})
        Booking.objects.filter(pk=b2.pk).update(status="completed")
        self.assertEqual(self.row()["stops_done"], 3)

    def test_visits_dont_affect_counter(self):
        PhleboVisit.objects.create(booking=self.b1, phlebo=self.phlebo, date=DAY, arrived_at=ist(8), left_at=ist(8, 30))
        self.assertEqual(self.row()["stops_done"], 0)

    def test_app_closed_flag(self):
        b2 = self.booking(self.customer2, self.addr2, [self.phlebo], status="sample_collected")
        self.journal(b2, "sample_collected", ist(8, 50), self.phlebo)
        items = {x["id"]: x for x in self.status().data["stage_bookings"]}
        self.assertFalse(items[str(self.b1.id)]["closed"])
        self.assertTrue(items[str(b2.id)]["closed"])
        self.assertNotIn("ended", items[str(self.b1.id)])

    def test_arrival_and_left_still_power_map_lines(self):
        self.start()
        self.upload([point(ist(8, 30), speed=3), point(ist(8, 30, 20), speed=3)])
        self.upload([point(ist(8, 45), *FAR, speed=3), point(ist(8, 45, 20), *FAR, speed=3)])
        d = self.as_user(self.agent).get(f"/api/crm/bookings/{self.b1.id}/map/").data
        self.assertEqual(d["status_line"], "Arrived 08:30 · left 08:45")
        self.assertEqual(self.row()["stops_done"], 0)   # still `phlebo` by status


class IdempotentUploadTests(TrackerBase):
    def test_resent_batch_is_not_stored_twice(self):
        self.start()
        batch = [point(ist(8, 59)), point(ist(8, 59, 20)), point(ist(8, 59, 20))]   # dup inside the batch
        r = self.upload(batch)
        self.assertEqual(r.status_code, 200)
        self.assertEqual((r.data["accepted"], r.data["skipped"]), (2, 1))
        r = self.upload(batch + [point(ist(8, 59, 40))])                              # re-sent + 1 new
        self.assertEqual(r.status_code, 200)
        self.assertEqual((r.data["accepted"], r.data["skipped"]), (1, 3))
        self.assertEqual(PhleboLocationPoint.objects.filter(phlebo=self.phlebo).count(), 3)

    def test_db_constraint(self):
        from django.db import IntegrityError, transaction
        PhleboLocationPoint.objects.create(phlebo=self.phlebo, ts=ist(8), latitude=PIN[0], longitude=PIN[1])
        with self.assertRaises(IntegrityError), transaction.atomic():
            PhleboLocationPoint.objects.create(phlebo=self.phlebo, ts=ist(8), latitude=PIN[0], longitude=PIN[1])
