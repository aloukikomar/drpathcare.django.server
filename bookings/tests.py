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


# ==========================================================================
# Direct-report crediting + "Self = not passed down"
# (PLAN_direct_report_view.md, BE-1..BE-4)
# ==========================================================================
class DirectReportTests(BookingAPITestBase):
    """
    Tree:  admin ─┬─ rm (Root Manager) ─┬─ p1 (Phlebo)
                  │                     ├─ p2 (Phlebo, inactive)
                  │                     └─ kam (Phlebo) ── p3 (Phlebo)
                  └─ out (Phlebo)
    self.agent (no parent) is on every booking via make_booking: outside
    rm's branch, so always ignored for rm.
    """

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        r_rm = Role.objects.create(name="Root Manager")
        r_ph = Role.objects.create(name="Phlebo")
        mk = lambda name, role, parent, **kw: User.objects.create(
            mobile=next_mobile(), first_name=name, role=role, parent=parent, **kw)
        cls.rm = mk("Nishant", r_rm, cls.admin)
        cls.p1 = mk("Mani", r_ph, cls.rm)
        cls.p2 = mk("Old", r_ph, cls.rm, is_active=False)
        cls.kam = mk("Kamlesh", r_ph, cls.rm)
        cls.p3 = mk("Sub", r_ph, cls.kam)
        cls.out = mk("Outer", r_ph, cls.admin)

    def setUp(self):
        super().setUp()
        p = mock.patch("rest_framework.throttling.SimpleRateThrottle.allow_request", return_value=True)
        p.start()
        self.addCleanup(p.stop)
        rm, p1, p2, kam, p3, out = self.rm, self.p1, self.p2, self.kam, self.p3, self.out
        self.b = {}
        for key, people, status, amt in [
            ("rm_only", [rm], "payment_collected", "100"),
            ("p1", [rm, p1], "phlebo", "200"),
            ("deep", [rm, kam, p3], "payment_collected", "300"),   # p3 deepest -> kam's bucket
            ("inactive", [rm, p2], "open", "400"),
            ("tie", [p1, kam], "phlebo", "500"),                   # same depth -> last assigned (kam)
            ("out_only", [out], "open", "600"),                    # not in rm's team
            ("rm_out", [rm, out], "cancelled", "700"),            # out ignored -> rm's own
        ]:
            bk = self.make_booking(self.today, status=status, final_amount=Decimal(amt))
            for u in people:
                bk.assigned_users.add(u)   # one add per user: assignment-row ids in this order
            self.b[key] = bk
        self.day = {"date_from": self.today.isoformat(), "date_to": self.today.isoformat()}

    def get(self, path, viewer=None, **params):
        r = self.as_user(viewer or self.admin).get(path, params)
        return r

    def dash(self, **params):
        r = self.get("/api/crm/dashboard/", **params)
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()

    def charts(self, **params):
        r = self.get("/api/crm/dashboard/charts/", **params)
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()

    # ---------------- BE-2 helpers ----------------
    def test_attribution_helpers(self):
        from bookings.utils.branch_attribution import (
            branch_depths, deepest_assignees, load_staff_tree, self_label, top_report_map,
        )
        tree = load_staff_tree()
        rm, kam = self.rm.id, self.kam.id
        depths = branch_depths(tree, rm)
        self.assertEqual(depths, {rm: 0, self.p1.id: 1, self.p2.id: 1, kam: 1, self.p3.id: 2})
        self.assertEqual(top_report_map(tree, rm)[self.p3.id], kam)  # second level rolls up
        got = deepest_assignees(Booking.objects.all(), rm, tree)
        self.assertEqual(got[self.b["deep"].id], self.p3.id)         # deepest wins
        self.assertEqual(got[self.b["tie"].id], kam)                 # tie -> most recently assigned
        self.assertEqual(got[self.b["rm_out"].id], rm)               # outsider ignored
        self.assertEqual(got[self.b["rm_only"].id], rm)              # X alone -> self
        self.assertEqual(got[self.b["inactive"].id], self.p2.id)     # inactive still credited
        self.assertNotIn(self.b["out_only"].id, got)
        self.assertEqual(self_label(tree, rm), "Nishant — no phlebo assigned")
        self.assertEqual(self_label(tree, self.admin.id), "Ad — not passed down")  # mixed roles

    # ---------------- BE-1 Self rule ----------------
    def test_self_rule_dashboard(self):
        team = self.dash(staff_id=self.rm.id, scope="team", **self.day)
        own = self.dash(staff_id=self.rm.id, scope="self", **self.day)
        self.assertEqual(team["by_date"]["created"]["total_bookings"], 6)
        self.assertEqual(team["filter"]["label"], "Nishant's team")
        self.assertEqual(own["by_date"]["created"]["total_bookings"], 2)  # rm_only + rm_out
        self.assertEqual(own["total_bookings"], 2)
        self.assertEqual(own["by_date"]["created"]["revenue"]["completed"], 100.0)
        self.assertEqual(own["filter"], {"staff_id": self.rm.id, "scope": "self",
                                         "label": "Nishant (not passed down)"})

    def test_self_rule_list_and_date_counts(self):
        q = {"staff_id": self.rm.id, "scope": "self", "date_field": "created", **self.day}
        r = self.get("/api/bookings-list/", **q)
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual({x["id"] for x in r.json()["results"]},
                         {str(self.b["rm_only"].id), str(self.b["rm_out"].id)})
        dc = self.get("/api/bookings-list/date-counts/", **q).json()
        self.assertEqual(dc["created"], 2)
        self.assertEqual(self.get("/api/bookings-list/", **{**q, "scope": "team"}).json()["count"], 6)

    def test_export_uses_same_filter(self):
        with mock.patch("bookings.apis.fast_booking.generate_booking_excel_and_email") as gen:
            r = self.get("/api/bookings-list/export/", staff_id=self.rm.id, scope="self", **self.day)
        self.assertLess(r.status_code, 400, r.content)
        qs = gen.call_args[0][0]
        self.assertEqual({b.id for b in qs}, {self.b["rm_only"].id, self.b["rm_out"].id})

    def test_self_without_staff_below_unchanged(self):
        # A phlebo with nobody under them: self = every booking they're on;
        # team collapses to self with the plain name as label.
        for scope in ("self", "team"):
            d = self.dash(staff_id=self.p1.id, scope=scope)
            self.assertEqual(d["total_bookings"], 2)
            self.assertEqual(d["filter"], {"staff_id": self.p1.id, "scope": "self", "label": "Mani"})
            self.assertIsNone(self.charts(staff_id=self.p1.id, scope=scope)["by_report"])

    def test_admin_all_staff_unchanged(self):
        d = self.dash(**self.day)
        self.assertEqual(d["total_bookings"], 7)
        self.assertEqual(d["filter"]["label"], "All staff")
        c = self.charts(**self.day)
        self.assertIsNone(c["by_report"])
        self.assertIsNone(c["by_member"])
        self.assertEqual(sum(x["total"] for x in c["by_agent"]), 7)
        self.assertEqual(self.get("/api/bookings-list/", **self.day).json()["count"], 7)

    def test_no_params_non_admin_is_team(self):
        # The mobile app's request: no staff params -> viewer's team, unchanged.
        d = self.as_user(self.rm).get("/api/crm/dashboard/").json()
        self.assertEqual(d["total_bookings"], 6)
        self.assertEqual(d["filter"]["scope"], "team")

    def test_outside_tree_forbidden(self):
        for path in ("/api/crm/dashboard/", "/api/crm/dashboard/charts/", "/api/bookings-list/"):
            r = self.get(path, viewer=self.p1, staff_id=self.rm.id, scope="team")
            self.assertEqual(r.status_code, 403, path)

    # ---------------- BE-3 by_report / by_member ----------------
    def test_by_report(self):
        for basis in ("created", "scheduled", None):
            extra = {"date_basis": basis} if basis else {}
            c = self.charts(staff_id=self.rm.id, scope="team", **self.day, **extra)
            br = c["by_report"]
            self.assertEqual(br["root"], {"id": self.rm.id, "name": "Nishant", "role": "Root Manager"})
            self.assertTrue(br["member_view"])
            rows = {r["id"]: r for r in br["rows"]}
            self.assertEqual(sum(r["total"] for r in br["rows"]), 6)
            self.assertEqual({k: r["total"] for k, r in rows.items()},
                             {self.rm.id: 2, self.kam.id: 2, self.p1.id: 1, self.p2.id: 1})
            me = rows[self.rm.id]
            self.assertTrue(me["is_self"])
            self.assertEqual(me["name"], "Nishant — no phlebo assigned")
            self.assertNotIn("team_size", me)
            self.assertEqual(me["amount"], 800.0)
            self.assertEqual(me["statuses"], {"payment_collected": {"count": 1, "amount": 100.0},
                                              "cancelled": {"count": 1, "amount": 700.0}})
            self.assertEqual(rows[self.kam.id]["team_size"], 1)
            self.assertEqual(rows[self.p1.id]["team_size"], 0)
            self.assertFalse(rows[self.p2.id]["is_active"])
            self.assertFalse(rows[self.kam.id]["is_self"])
            # sorted by total desc, then name
            self.assertEqual([r["id"] for r in br["rows"]],
                             [self.kam.id, self.rm.id, self.p1.id, self.p2.id])
            members = {r["id"]: r["total"] for r in c["by_member"]}
            self.assertEqual(members, {self.rm.id: 2, self.kam.id: 1, self.p3.id: 1,
                                       self.p1.id: 1, self.p2.id: 1})
            # self row = dashboard Self; sum = dashboard Team for that basis
            key = {"created": "created", "scheduled": "scheduled"}.get(basis)
            for scope, expected in (("self", me["total"]), ("team", 6)):
                d = self.dash(staff_id=self.rm.id, scope=scope, **self.day)
                n = d["by_date"][key]["total_bookings"] if key else d["total_bookings"]
                self.assertEqual(n, expected)

    def test_by_member_only_with_member_view(self):
        # kam's only direct report (p3) has nobody under them -> no member view
        c = self.charts(staff_id=self.kam.id, scope="team")
        self.assertFalse(c["by_report"]["member_view"])
        self.assertIsNone(c["by_member"])
        self.assertEqual({r["id"]: r["total"] for r in c["by_report"]["rows"]},
                         {self.kam.id: 1, self.p3.id: 1})
        # scope=self never gets a breakdown
        self.assertIsNone(self.charts(staff_id=self.rm.id, scope="self")["by_report"])


# ==========================================================================
# Status history: from -> to on BookingActionTracker (status journal)
# ==========================================================================
class StatusHistoryTests(BookingAPITestBase):
    """One test per path that changes status / payment_status (P1-P10 in
    PLAN_status_history.md): each writes exactly one tracker row with the
    right from/to (plus the P8 row after an online payment success).

    on_commit callbacks run for real (captureOnCommitCallbacks) and the
    signal's background work runs synchronously, so a missed claim would
    show up as an extra "System" row."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        r_rm = Role.objects.create(name="Root Manager")
        r_ph = Role.objects.create(name="Phlebo")
        r_ru = Role.objects.create(name="Report Uploader")
        cls.rm = User.objects.create(mobile=next_mobile(), first_name="Rm", role=r_rm)
        cls.phlebo = User.objects.create(mobile=next_mobile(), first_name="Ph", role=r_ph)
        cls.uploader = User.objects.create(mobile=next_mobile(), first_name="Ru", role=r_ru)

    def setUp(self):
        super().setUp()
        patches = [
            # nothing leaves the laptop: no push / SMS / WhatsApp / email / S3 / Razorpay
            mock.patch("bookings.services.booking_actions.send_expo_push_notification"),
            mock.patch("bookings.services.booking_actions.generate_invoice_pdf"),
            mock.patch("bookings.signals.send_booking_notifications"),
            mock.patch("bookings.apis.bookings.upload_to_s3", return_value=None),
            mock.patch("payments.utils.client"),
            # run the signal's post-commit work inline instead of in a thread
            mock.patch("bookings.signals._dispatch_after_commit", side_effect=lambda fn: fn()),
        ]
        for p in patches:
            m = p.start()
            self.addCleanup(p.stop)
        import payments.utils
        payments.utils.client.payment_link.create.return_value = {"short_url": "https://rzp.io/x", "id": "plink_t"}

    # --- helpers ---------------------------------------------------------
    def booking(self, status="open", payment_status="pending", **kw):
        b = self.make_booking(self.today + timedelta(days=2), status=status, **kw)
        Booking.objects.filter(pk=b.pk).update(payment_status=payment_status)
        return Booking.objects.get(pk=b.pk)  # fresh instance, no journal state

    def run_committed(self, fn):
        """Run fn, then its on_commit callbacks; return the new tracker rows (oldest first)."""
        before = set(BookingActionTracker.objects.values_list("id", flat=True))
        with self.captureOnCommitCallbacks(execute=True):
            result = fn()
        if hasattr(result, "status_code"):
            self.assertLess(result.status_code, 300, getattr(result, "content", b""))
        return list(BookingActionTracker.objects.exclude(id__in=before).order_by("created_at"))

    def one_row(self, fn):
        rows = self.run_committed(fn)
        self.assertEqual(len(rows), 1, [(r.action, r.notes) for r in rows])
        return rows[0]

    def assertChange(self, row, status=("", ""), payment=("", "")):
        self.assertEqual((row.from_status, row.to_status), status)
        self.assertEqual((row.from_payment_status, row.to_payment_status), payment)

    def patch(self, b, data, user=None):
        return self.patch_booking(b, {"remarks": "r", **data}, user=user)

    # --- P1 PATCH /api/bookings/<id>/ ------------------------------------
    def test_p1_update_status(self):
        b = self.booking("phlebo")
        row = self.one_row(lambda: self.patch(b, {"action_type": "update_status", "status": "sample_collected"}))
        self.assertEqual((row.action, row.user_id, row.notes), ("status_change", self.admin.id, "r"))
        self.assertChange(row, status=("phlebo", "sample_collected"))

    def test_p1_update_status_verified_snapshot_row_stays_blank(self):
        b = self.booking("open", initial_amount=Decimal("1000"))
        rows = self.run_committed(lambda: self.patch(b, {"action_type": "update_status", "status": "verified"}))
        self.assertEqual([r.action for r in rows], ["add_remark", "status_change"])
        self.assertChange(rows[0])
        self.assertChange(rows[1], status=("open", "verified"))

    def test_p1_assign_phlebo(self):
        b = self.booking("root_manager")
        row = self.one_row(lambda: self.patch(b, {"action_type": "update_agent", "assigned_users": [self.phlebo.id]}))
        self.assertChange(row, status=("root_manager", "phlebo"))

    def test_p1_assign_two_status_setting_agents_merges(self):
        b = self.booking("verified")
        row = self.one_row(lambda: self.patch(
            b, {"action_type": "update_agent", "assigned_users": [self.rm.id, self.phlebo.id]}))
        b.refresh_from_db()
        self.assertIn(b.status, ("root_manager", "phlebo"))
        self.assertChange(row, status=("verified", b.status))

    def test_p1_cash_payment(self):
        b = self.booking("sample_collected")
        row = self.one_row(lambda: self.patch(b, {"action_type": "update_payment", "payment_method": "cash"}))
        self.assertEqual(row.action, "status_change")
        self.assertChange(row, status=("sample_collected", "payment_collected"), payment=("pending", "success"))

    def test_p1_online_payment_link(self):
        b = self.booking("sample_collected")
        row = self.one_row(lambda: self.patch(b, {"action_type": "update_payment", "payment_method": "online"}))
        self.assertEqual(row.action, "payment_update")
        self.assertChange(row, payment=("pending", "initiated"))

    def test_p1_update_schedule(self):
        b = self.booking("verified")
        row = self.one_row(lambda: self.patch(b, {
            "action_type": "update_schedule", "scheduled_date": (self.today + timedelta(days=4)).isoformat(),
            "scheduled_time_slot": "6:00 AM - 7:00 AM"}))
        self.assertChange(row, status=("verified", "open"))

    def test_p1_update_items_non_phlebo(self):
        b = self.booking("verified")
        calc = {"items": [], "base_total": Decimal("1000"), "offer_total": Decimal("900"),
                "coupon_discount": Decimal("0"), "admin_discount": Decimal("0"),
                "total_discount": Decimal("100"), "final_amount": Decimal("900")}
        with mock.patch("bookings.apis.bookings.get_booking_calculations", return_value=(True, calc)):
            row = self.one_row(lambda: self.patch(b, {
                "action_type": "update_items", "items": [{"product_type": "lab_test", "product_id": 1}]}))
        self.assertChange(row, status=("verified", "open"))

    # --- P2 bulk action --------------------------------------------------
    def test_p2_bulk_update_status_one_row_per_booking(self):
        b1, b2 = self.booking("phlebo"), self.booking("phlebo")
        rows = self.run_committed(lambda: self.as_user(self.admin).post("/api/bookings/bulk-action/", {
            "booking_ids": [str(b1.id), str(b2.id)], "action": "update_status",
            "status": "sample_collected", "remarks": "bulk", "preview": False}, format="json"))
        self.assertEqual(sorted(r.booking_id for r in rows), sorted([b1.id, b2.id]))
        for r in rows:
            self.assertChange(r, status=("phlebo", "sample_collected"))

    # --- P3 edit page bulk-update ----------------------------------------
    def test_p3_bulk_update_reschedule(self):
        b = self.booking("verified")
        row = self.one_row(lambda: self.as_user(self.admin).patch(f"/api/bookings-bulk-update/{b.id}/", {
            "actions": ["update_schedule"], "remarks": "x",
            "scheduled_date": (self.today + timedelta(days=5)).isoformat(),
            "scheduled_time_slot": "6:00 AM - 7:00 AM"}, format="json"))
        self.assertEqual(row.action, "bulk_update")
        self.assertChange(row, status=("verified", "rescheduled"))

    # --- P4 client app ---------------------------------------------------
    def test_p4_client_reschedule_and_cancel(self):
        b = self.booking("verified")
        url = f"/api/client/bookings/{b.id}/"
        row = self.one_row(lambda: self.as_user(self.customer).patch(url, {
            "action": "reschedule", "scheduled_date": (self.today + timedelta(days=6)).isoformat(),
            "scheduled_time_slot": "6:00 AM - 7:00 AM"}, format="json"))
        self.assertEqual(row.action, "reschedule")
        self.assertChange(row, status=("verified", "open"))
        row = self.one_row(lambda: self.as_user(self.customer).patch(url, {"action": "cancel"}, format="json"))
        self.assertEqual(row.action, "cancel")
        self.assertChange(row, status=("open", "cancelled"))

    # --- P5 no status change ---------------------------------------------
    def test_p5_follow_up_and_remark_blank(self):
        b = self.booking("verified")
        row = self.one_row(lambda: self.patch(b, {
            "action_type": "update_follow_up", "follow_up_date": self.today.isoformat()}))
        self.assertChange(row)
        row = self.one_row(lambda: self.patch(b, {"action_type": "add_remark"}))
        self.assertChange(row)

    # --- P6 create -------------------------------------------------------
    def test_p6_create_row_has_to_status(self):
        calc = {"items": [], "base_total": Decimal("1000"), "offer_total": Decimal("900"),
                "coupon_discount": Decimal("0"), "admin_discount": Decimal("0"),
                "total_discount": Decimal("100"), "final_amount": Decimal("900")}
        with mock.patch("bookings.apis.bookings.get_booking_calculations", return_value=(True, calc)):
            row = self.one_row(lambda: self.as_user(self.admin).post("/api/bookings/", {
                "user": self.customer.id, "scheduled_date": (self.today + timedelta(days=3)).isoformat(),
                "scheduled_time_slot": "6:00 AM - 7:00 AM",
                "items": [{"product_type": "lab_test", "product_id": 1}]}, format="json"))
        self.assertEqual(row.action, "create")
        self.assertChange(row, status=("", "open"), payment=("", "pending"))

    def test_creation_without_log_writes_no_row(self):
        rows = self.run_committed(lambda: Booking.objects.create(user=self.customer, status="open"))
        self.assertEqual(rows, [])

    # --- P7 / P8 payment record ------------------------------------------
    def test_p7_p8_online_payment_success(self):
        from payments.models import BookingPayment
        b = self.booking("sample_collected", payment_status="initiated")
        pay = BookingPayment.objects.create(booking=b, amount=b.final_amount, status="initiated", method="online")

        def webhook():
            pay.status = "success"
            pay.save()

        rows = self.run_committed(webhook)
        self.assertEqual(len(rows), 2, [(r.action, r.notes) for r in rows])
        auto, p8 = rows
        self.assertEqual((auto.action, auto.user_id, auto.notes), ("payment_update", None, "Updated automatically"))
        self.assertChange(auto, payment=("initiated", "success"))
        self.assertEqual((p8.action, p8.user_id, p8.notes),
                         ("status_change", None, "Moved to Payment collected after payment"))
        self.assertChange(p8, status=("sample_collected", "payment_collected"))
        b.refresh_from_db()
        self.assertEqual((b.status, b.payment_status), ("payment_collected", "success"))

    def test_p7_failed_payment(self):
        from payments.models import BookingPayment
        b = self.booking("phlebo", payment_status="initiated")
        pay = BookingPayment.objects.create(booking=b, amount=b.final_amount, status="initiated", method="online")

        def webhook():
            pay.status = "failed"
            pay.save()

        row = self.one_row(webhook)
        self.assertEqual((row.action, row.user_id), ("payment_update", None))
        self.assertChange(row, payment=("initiated", "failed"))

    # --- P10 plain save (admin) ------------------------------------------
    def test_p10_plain_save_writes_one_system_row(self):
        b = self.booking("verified")

        def admin_save():
            b.status = "phlebo"
            b.save()

        row = self.one_row(admin_save)
        self.assertEqual((row.action, row.user_id, row.notes), ("status_change", None, "Updated automatically"))
        self.assertChange(row, status=("verified", "phlebo"))

    def test_unchanged_status_saved_again_no_row(self):
        b = self.booking("verified")

        def resave():
            b.remarks = "note"
            b.save()

        self.assertEqual(self.run_committed(resave), [])

    def test_status_not_in_update_fields_is_ignored(self):
        b = self.booking("verified")

        def partial():
            b.status = "phlebo"          # set in memory but not written (P9 pattern)
            b.payment_method = "upi"
            b.save(update_fields=["payment_method"])

        self.assertEqual(self.run_committed(partial), [])

    # --- API -------------------------------------------------------------
    def test_api_exposes_fields(self):
        b = self.booking("phlebo")
        self.run_committed(lambda: self.patch(b, {"action_type": "update_status", "status": "sample_collected"}))
        keys = ("from_status", "to_status", "from_payment_status", "to_payment_status")
        r = self.as_user(self.admin).get("/api/booking-actions/", {"booking": str(b.id)})
        self.assertEqual(r.status_code, 200, r.content)
        data = r.json()
        entry = (data.get("results") if isinstance(data, dict) else data)[0]
        self.assertEqual([entry[k] for k in keys], ["phlebo", "sample_collected", "", ""])
        r = self.as_user(self.admin).get(f"/api/bookings/{b.id}/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual([r.json()["actions"][0][k] for k in keys], ["phlebo", "sample_collected", "", ""])
