"""
Tests for time slots, follow-up date and the dashboard date split
(PLAN_slots_followup_dashboard.md, BE-1..BE-5). Dates are relative to
today's IST date so the suite doesn't depend on when it runs.
"""
import itertools
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from unittest import mock

from django.core.exceptions import ValidationError as DjangoValidationError
from django.test import SimpleTestCase, TestCase
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient, APITestCase

from bookings.models import Booking, BookingActionTracker, TimeSlot
from bookings.utils.dates import IST, backfill_follow_up_dates, default_follow_up, today_ist
from bookings.utils.time_slots import LEGACY_HOURLY_LABELS, build_seed_slots, validate_time_slot
from users.models import Role, User

_mobiles = itertools.count(1)


def next_mobile():
    return f"97{next(_mobiles):08d}"


def ist(d, hour=10):
    return datetime.combine(d, time(hour, 0), tzinfo=IST)


# ==========================================================================
# Pure helpers
# ==========================================================================
class DefaultFollowUpTests(SimpleTestCase):
    def test_day_before_visit(self):
        self.assertEqual(default_follow_up(date(2026, 12, 18), date(2026, 12, 10)), date(2026, 12, 17))

    def test_clamped_to_set_on(self):
        # visit tomorrow -> today; visit today -> today
        self.assertEqual(default_follow_up(date(2026, 12, 18), date(2026, 12, 17)), date(2026, 12, 17))
        self.assertEqual(default_follow_up(date(2026, 12, 17), date(2026, 12, 17)), date(2026, 12, 17))

    def test_never_after_visit(self):
        # visit already in the past relative to set_on -> the visit day
        self.assertEqual(default_follow_up(date(2026, 12, 10), date(2026, 12, 17)), date(2026, 12, 10))

    def test_no_visit(self):
        self.assertIsNone(default_follow_up(None, date(2026, 12, 17)))


class SeedBuilderTests(SimpleTestCase):
    def test_sets_and_labels(self):
        rows = build_seed_slots()
        self.assertEqual(len(rows), 56)
        self.assertEqual(len({r["label"] for r in rows}), 56)
        by = {m: [r for r in rows if r["duration_minutes"] == m] for m in (15, 30, 60)}
        self.assertEqual([len(by[m]) for m in (15, 30, 60)], [32, 16, 8])
        self.assertEqual([r["label"] for r in by[60]], LEGACY_HOURLY_LABELS)
        self.assertEqual(by[30][1]["label"], "5:30 AM - 6:00 AM")
        self.assertEqual(by[30][-1]["label"], "12:30 PM - 1:00 PM")
        self.assertEqual(by[15][-1]["label"], "12:45 PM - 1:00 PM")
        orders = [r["sort_order"] for r in rows]
        self.assertEqual(orders, sorted(orders))


# ==========================================================================
# TimeSlot table (seeded by migration 0020) + public API + validation
# ==========================================================================
class TimeSlotTests(APITestCase):
    def test_seed_counts(self):
        self.assertEqual(TimeSlot.objects.count(), 56)
        self.assertEqual(TimeSlot.objects.filter(duration_minutes=30, is_active=True).count(), 16)
        self.assertEqual(TimeSlot.objects.filter(duration_minutes=60, is_active=False).count(), 8)
        self.assertEqual(TimeSlot.objects.filter(duration_minutes=15, is_active=False).count(), 32)
        self.assertEqual(TimeSlot.objects.filter(is_active=True).count(), 16)
        self.assertEqual(
            set(TimeSlot.objects.filter(duration_minutes=60).values_list("label", flat=True)),
            set(LEGACY_HOURLY_LABELS),
        )

    def test_clean_and_duration(self):
        s = TimeSlot(label="x", start_time=time(9), end_time=time(8))
        with self.assertRaises(DjangoValidationError):
            s.clean()
        s = TimeSlot.objects.create(label="1:00 PM - 1:45 PM", start_time=time(13), end_time=time(13, 45))
        self.assertEqual(s.duration_minutes, 45)

    def _check_list(self, client):
        r = client.get("/api/time-slots/")
        self.assertEqual(r.status_code, 200, r.content)
        data = r.json()
        self.assertIsInstance(data, list)
        self.assertEqual(len(data), 16)
        self.assertEqual(data[0]["label"], "5:00 AM - 5:30 AM")
        self.assertEqual(data[0]["start_time"], "05:00")
        self.assertEqual(data[0]["end_time"], "05:30")
        self.assertEqual(data[-1]["end_time"], "13:00")
        self.assertEqual(set(data[0]), {"id", "label", "start_time", "end_time"})

    def test_public_list_no_auth(self):
        self._check_list(APIClient())

    def test_public_list_bad_token(self):
        self._check_list(APIClient(HTTP_AUTHORIZATION="Bearer not-a-real-token"))

    def test_deactivate_hides(self):
        TimeSlot.objects.filter(label="5:00 AM - 5:30 AM").update(is_active=False)
        self.assertEqual(len(APIClient().get("/api/time-slots/").json()), 15)

    def test_validate_helper(self):
        self.assertEqual(validate_time_slot(" 5:30 AM - 6:00 AM "), "5:30 AM - 6:00 AM")  # new 30-min
        self.assertEqual(validate_time_slot("6:00 AM - 7:00 AM"), "6:00 AM - 7:00 AM")  # inactive legacy
        with self.assertRaises(ValidationError) as cm:
            validate_time_slot("9-10am")
        self.assertEqual(cm.exception.detail["scheduled_time_slot"], "Unknown time slot.")
        # unchanged custom value on an existing booking is accepted
        self.assertEqual(validate_time_slot("9-10am", current="9-10am"), "9-10am")
        with self.assertRaises(ValidationError):
            validate_time_slot("9-10am", current="6:00 AM - 7:00 AM")


# ==========================================================================
# API tests: shared fixtures
# ==========================================================================
class BookingAPITestBase(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.r_admin = Role.objects.create(name="Admin", view_all=True)
        cls.r_agent = Role.objects.create(name="Agent")
        cls.admin = User.objects.create(mobile=next_mobile(), first_name="Ad", role=cls.r_admin)
        cls.agent = User.objects.create(mobile=next_mobile(), first_name="Ag", role=cls.r_agent)
        cls.customer = User.objects.create(mobile=next_mobile(), first_name="Cu")

    def setUp(self):
        self.today = today_ist()
        p = mock.patch("notifications.signals.send_expo_push_notification")
        p.start()
        self.addCleanup(p.stop)

    def make_booking(self, visit=None, slot="6:00 AM - 7:00 AM", status="open", **kw):
        b = Booking.objects.create(
            user=self.customer, scheduled_date=visit, scheduled_time_slot=slot, status=status,
            final_amount=kw.pop("final_amount", Decimal("1000")), **kw,
        )
        b.assigned_users.add(self.agent)
        return b

    def as_user(self, user):
        self.client.force_authenticate(user)
        return self.client

    def patch_booking(self, b, data, user=None):
        return self.as_user(user or self.admin).patch(f"/api/bookings/{b.id}/", data, format="json")


# ==========================================================================
# Slot validation on every write path
# ==========================================================================
class SlotValidationPathTests(BookingAPITestBase):
    def setUp(self):
        super().setUp()
        self.visit = self.today + timedelta(days=3)
        self.b = self.make_booking(self.today + timedelta(days=1))

    def test_update_schedule(self):
        for slot, code in (("5:30 AM - 6:00 AM", 200), ("8:00 AM - 9:00 AM", 200), ("9-10am", 400)):
            r = self.patch_booking(self.b, {
                "action_type": "update_schedule", "scheduled_date": self.visit.isoformat(),
                "scheduled_time_slot": slot, "remarks": "x",
            })
            self.assertEqual(r.status_code, code, (slot, r.content))
        self.b.refresh_from_db()
        self.assertEqual(self.b.scheduled_time_slot, "8:00 AM - 9:00 AM")

    def test_bulk_update_schedule(self):
        url = f"/api/bookings-bulk-update/{self.b.id}/"
        r = self.as_user(self.admin).patch(url, {
            "actions": ["update_schedule"], "remarks": "x",
            "scheduled_date": self.visit.isoformat(), "scheduled_time_slot": "9-10am",
        }, format="json")
        self.assertEqual(r.status_code, 400, r.content)
        self.assertEqual(r.json(), {"scheduled_time_slot": "Unknown time slot."})
        r = self.as_user(self.admin).patch(url, {
            "actions": ["update_schedule"], "remarks": "x",
            "scheduled_date": self.visit.isoformat(), "scheduled_time_slot": "7:30 AM - 8:00 AM",
        }, format="json")
        self.assertEqual(r.status_code, 200, r.content)

    def test_client_reschedule(self):
        url = f"/api/client/bookings/{self.b.id}/"
        r = self.as_user(self.customer).patch(url, {
            "action": "reschedule", "scheduled_date": self.visit.isoformat(), "scheduled_time_slot": "9-10am",
        }, format="json")
        self.assertEqual(r.status_code, 400, r.content)
        r = self.as_user(self.customer).patch(url, {
            "action": "reschedule", "scheduled_date": self.visit.isoformat(),
            "scheduled_time_slot": "9:00 AM - 10:00 AM",  # old app build, inactive label
        }, format="json")
        self.assertEqual(r.status_code, 200, r.content)

    def test_serializer_unchanged_custom_value(self):
        Booking.objects.filter(pk=self.b.pk).update(scheduled_time_slot="custom text")
        r = self.patch_booking(self.b, {"scheduled_time_slot": "custom text", "remarks": "x"})
        self.assertEqual(r.status_code, 200, r.content)
        r = self.patch_booking(self.b, {"scheduled_time_slot": "other custom", "remarks": "x"})
        self.assertEqual(r.status_code, 400, r.content)
        self.assertEqual(r.json()["scheduled_time_slot"], ["Unknown time slot."])


# ==========================================================================
# Follow-up date: default, sync, backfill, manual action
# ==========================================================================
class FollowUpSyncTests(BookingAPITestBase):
    def test_default_on_create(self):
        b = self.make_booking(self.today + timedelta(days=4))
        self.assertEqual(b.follow_up_date, self.today + timedelta(days=3))
        b = self.make_booking(self.today + timedelta(days=1))
        self.assertEqual(b.follow_up_date, self.today)
        self.assertIsNone(self.make_booking(None).follow_up_date)
        # explicit value on create is kept
        b = self.make_booking(self.today + timedelta(days=5), follow_up_date=self.today)
        self.assertEqual(b.follow_up_date, self.today)

    def assertFollowUp(self, b, expected):
        b.refresh_from_db()
        self.assertEqual(b.follow_up_date, expected)

    def test_update_schedule_path(self):
        b = self.make_booking(self.today + timedelta(days=1))
        new = self.today + timedelta(days=6)
        r = self.patch_booking(b, {"action_type": "update_schedule", "scheduled_date": new.isoformat(),
                                   "scheduled_time_slot": "6:00 AM - 6:30 AM", "remarks": "x"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["follow_up_date"], (new - timedelta(days=1)).isoformat())
        self.assertFollowUp(b, new - timedelta(days=1))

    def test_bulk_update_path(self):
        b = self.make_booking(self.today + timedelta(days=1))
        new = self.today + timedelta(days=5)
        r = self.as_user(self.admin).patch(f"/api/bookings-bulk-update/{b.id}/", {
            "actions": ["update_schedule"], "remarks": "x",
            "scheduled_date": new.isoformat(), "scheduled_time_slot": "6:00 AM - 6:30 AM",
        }, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertFollowUp(b, new - timedelta(days=1))

    def test_client_reschedule_path(self):
        b = self.make_booking(self.today + timedelta(days=1))
        new = self.today + timedelta(days=7)
        r = self.as_user(self.customer).patch(f"/api/client/bookings/{b.id}/", {
            "action": "reschedule", "scheduled_date": new.isoformat(),
            "scheduled_time_slot": "6:00 AM - 6:30 AM",
        }, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertFollowUp(b, new - timedelta(days=1))
        self.assertNotIn("follow_up_date", self.as_user(self.customer).get(f"/api/client/bookings/{b.id}/").json())

    def test_generic_fallback_path(self):
        b = self.make_booking(self.today + timedelta(days=1))
        new = self.today + timedelta(days=9)
        r = self.patch_booking(b, {"scheduled_date": new.isoformat(), "remarks": "x"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertFollowUp(b, new - timedelta(days=1))

    def test_follow_up_is_read_only_in_serializer(self):
        b = self.make_booking(self.today + timedelta(days=4))
        r = self.patch_booking(b, {"follow_up_date": self.today.isoformat(), "remarks": "x"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertFollowUp(b, self.today + timedelta(days=3))

    def test_manual_override_then_reschedule_resets(self):
        b = self.make_booking(self.today + timedelta(days=4))
        r = self.patch_booking(b, {"action_type": "update_follow_up",
                                   "follow_up_date": self.today.isoformat(), "remarks": "call early"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertFollowUp(b, self.today)
        # unrelated save keeps the hand-set value
        b = Booking.objects.get(pk=b.pk)
        b.remarks = "note"
        b.save()
        self.assertFollowUp(b, self.today)
        # reschedule -> recomputed
        new = self.today + timedelta(days=8)
        r = self.patch_booking(b, {"action_type": "update_schedule", "scheduled_date": new.isoformat(),
                                   "scheduled_time_slot": "6:00 AM - 7:00 AM", "remarks": "x"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertFollowUp(b, new - timedelta(days=1))

    def test_same_save_sets_both(self):
        b = Booking.objects.get(pk=self.make_booking(self.today + timedelta(days=4)).pk)
        b.scheduled_date = self.today + timedelta(days=10)
        b.follow_up_date = self.today + timedelta(days=2)
        b.save()
        self.assertFollowUp(b, self.today + timedelta(days=2))

    def test_backfill(self):
        created = date(2026, 12, 10)
        b1 = self.make_booking(date(2026, 12, 15))   # day before visit
        b2 = self.make_booking(date(2026, 12, 10))   # visit on creation day -> visit day
        b3 = self.make_booking(date(2026, 12, 5))    # visit before creation -> visit day
        b4 = self.make_booking(None)
        keep = self.make_booking(date(2026, 12, 20))
        Booking.objects.filter(pk__in=[b1.pk, b2.pk, b3.pk, b4.pk]).update(
            follow_up_date=None, created_at=ist(created, hour=23))  # 23:00 IST = 17:30 UTC same day
        Booking.objects.filter(pk=keep.pk).update(follow_up_date=date(2026, 12, 18))
        self.assertEqual(backfill_follow_up_dates(Booking, batch_size=2), 3)
        self.assertFollowUp(b1, date(2026, 12, 14))
        self.assertFollowUp(b2, date(2026, 12, 10))
        self.assertFollowUp(b3, date(2026, 12, 5))
        self.assertFollowUp(b4, None)
        self.assertFollowUp(keep, date(2026, 12, 18))


class UpdateFollowUpActionTests(BookingAPITestBase):
    def setUp(self):
        super().setUp()
        self.visit = self.today + timedelta(days=5)
        self.b = self.make_booking(self.visit)

    def act(self, value, remarks="ok", b=None, user=None):
        data = {"action_type": "update_follow_up", "remarks": remarks}
        if value is not None:
            data["follow_up_date"] = value
        return self.patch_booking(b or self.b, data, user=user)

    def test_errors(self):
        r = self.act(None)
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json(), {"follow_up_date": "Valid date required."})
        self.assertEqual(self.act("19/12/2026").json(), {"follow_up_date": "Valid date required."})
        self.assertEqual(self.act((self.today - timedelta(days=1)).isoformat()).json(),
                         {"follow_up_date": "Can't be in the past."})
        after = self.visit + timedelta(days=1)
        r = self.act(after.isoformat())
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json(), {"follow_up_date":
                         f"Must be on or before the visit date ({self.visit.day} {self.visit.strftime('%b')})."})
        past = self.make_booking(self.today - timedelta(days=2))
        self.assertEqual(self.act(self.today.isoformat(), b=past).json(),
                         {"follow_up_date": "Visit date has passed — reschedule the booking instead."})
        self.assertEqual(self.act(self.today.isoformat(), remarks="").status_code, 400)

    def test_success_and_log(self):
        old = self.b.follow_up_date
        target = self.today + timedelta(days=2)
        r = self.act(target.isoformat(), remarks="customer asked", user=self.agent)
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["follow_up_date"], target.isoformat())
        self.assertIn("scheduled_time_slot", r.json())  # normal booking payload
        log = BookingActionTracker.objects.filter(booking=self.b, action="update_follow_up").get()
        self.assertEqual(
            log.notes,
            f"Follow-up date {old.day} {old.strftime('%b')} → {target.day} {target.strftime('%b')}. customer asked",
        )
        # visit day itself is allowed
        self.assertEqual(self.act(self.visit.isoformat()).status_code, 200)


# ==========================================================================
# Follow-up filter on /api/bookings-list/
# ==========================================================================
class FollowUpFilterTests(BookingAPITestBase):
    def setUp(self):
        super().setUp()
        t = self.today
        self.due_today = self.make_booking(t + timedelta(days=1))
        self.due_tomorrow = self.make_booking(t + timedelta(days=2))
        self.overdue = self.make_booking(t + timedelta(days=1))
        Booking.objects.filter(pk=self.overdue.pk).update(follow_up_date=t - timedelta(days=3))
        self.too_old = self.make_booking(t + timedelta(days=1))
        Booking.objects.filter(pk=self.too_old.pk).update(follow_up_date=t - timedelta(days=8))
        self.collected = self.make_booking(t + timedelta(days=1), status="sample_collected")
        # created long ago: outside any date range given below
        Booking.objects.all().update(created_at=ist(date(2025, 1, 1)))

    def ids(self, params):
        r = self.as_user(self.admin).get("/api/bookings-list/", params)
        self.assertEqual(r.status_code, 200, r.content)
        return {x["id"] for x in r.json()["results"]}

    def test_buckets(self):
        self.assertEqual(self.ids({"follow_up": "today"}), {str(self.due_today.id)})
        self.assertEqual(self.ids({"follow_up": "tomorrow"}), {str(self.due_tomorrow.id)})
        self.assertEqual(self.ids({"follow_up": "overdue"}), {str(self.overdue.id)})

    def test_ignores_date_range(self):
        params = {"follow_up": "today", "date_from": "2020-01-01", "date_to": "2020-01-02"}
        self.assertEqual(self.ids(params), {str(self.due_today.id)})

    def test_invalid(self):
        r = self.as_user(self.admin).get("/api/bookings-list/", {"follow_up": "soon"})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json(), {"follow_up": "Use today, tomorrow or overdue."})

    def test_list_field_and_ordering(self):
        r = self.as_user(self.admin).get("/api/bookings-list/", {"ordering": "follow_up_date"})
        self.assertEqual(r.status_code, 200)
        vals = [x["follow_up_date"] for x in r.json()["results"]]
        self.assertEqual(vals, sorted(vals))


# ==========================================================================
# Dashboard split
# ==========================================================================
class DashboardSplitTests(BookingAPITestBase):
    LEGACY_KEYS = {"total_bookings", "booking_status_pie", "revenue", "pending_enquiries",
                   "total_incentive", "filter"}

    def setUp(self):
        super().setUp()
        d15, d16, d17 = date(2026, 12, 15), date(2026, 12, 16), date(2026, 12, 17)
        a = self.make_booking(d17, status="payment_collected", final_amount=Decimal("700"))
        b = self.make_booking(d16, status="phlebo", final_amount=Decimal("300"))
        Booking.objects.filter(pk=a.pk).update(created_at=ist(d16))
        # 00:30 IST on the 15th is still 15 Dec (19:00 UTC on the 14th)
        Booking.objects.filter(pk=b.pk).update(created_at=ist(d15, hour=0) + timedelta(minutes=30))
        self.params = {"date_from": "2026-12-16", "date_to": "2026-12-16"}

    def test_by_date(self):
        r = self.as_user(self.admin).get("/api/crm/dashboard/", self.params)
        self.assertEqual(r.status_code, 200, r.content)
        d = r.json()
        self.assertTrue(self.LEGACY_KEYS <= set(d))
        self.assertEqual(d["total_bookings"], 2)
        self.assertEqual(d["revenue"], {"completed": 700.0, "potential": 300.0})
        self.assertEqual(d["by_date"]["created"]["total_bookings"], 1)
        self.assertEqual(d["by_date"]["created"]["revenue"], {"completed": 700.0, "potential": 0.0})
        self.assertEqual(d["by_date"]["scheduled"]["total_bookings"], 1)
        self.assertEqual(d["by_date"]["scheduled"]["revenue"], {"completed": 0.0, "potential": 300.0})
        self.assertEqual(d["by_date"]["scheduled"]["booking_status_pie"],
                         [{"status": "phlebo", "count": 1, "amount": 300.0}])

    def test_no_dates(self):
        d = self.as_user(self.admin).get("/api/crm/dashboard/").json()
        self.assertEqual(d["total_bookings"], 2)
        self.assertEqual(d["by_date"]["created"]["total_bookings"], 2)
        self.assertEqual(d["by_date"]["scheduled"]["total_bookings"], 2)

    def charts(self, **extra):
        return self.as_user(self.admin).get("/api/crm/dashboard/charts/", {**self.params, **extra})

    def test_charts_basis(self):
        mixed = self.charts().json()
        self.assertEqual(mixed["date_basis"], "mixed")
        self.assertEqual(sum(x["total"] for x in mixed["by_agent"]), 2)
        self.assertEqual(mixed["trend"]["scheduled_only"], 1)

        created = self.charts(date_basis="created").json()
        self.assertEqual(created["date_basis"], "created")
        self.assertEqual(sum(x["total"] for x in created["by_agent"]), 1)
        self.assertEqual(sum(p["total"] for p in created["trend"]["points"]), 1)
        self.assertEqual(created["trend"]["granularity"], "hour")
        self.assertEqual(created["trend"]["scheduled_only"], 0)

        sched = self.charts(date_basis="scheduled").json()
        self.assertEqual(sched["date_basis"], "scheduled")
        self.assertEqual(sum(x["total"] for x in sched["by_agent"]), 1)
        self.assertEqual(sched["trend"]["granularity"], "day")
        self.assertEqual(sched["trend"]["points"][0]["bucket"], "2026-12-16")
        self.assertEqual(sched["trend"]["points"][0]["total"], 1)
        self.assertEqual(sched["trend"]["scheduled_only"], 0)

        wk = self.charts(date_basis="scheduled", date_from="2026-12-01", date_to="2026-12-31").json()
        self.assertEqual(sum(p["total"] for p in wk["trend"]["points"]), 2)

    def test_charts_invalid_basis(self):
        r = self.charts(date_basis="visit")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json(), {"date_basis": "Use created or scheduled."})
