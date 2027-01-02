from unittest import mock

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings
from rest_framework.test import APIClient

from content_management import google_reviews as gr

PLACE = {
    "rating": 4.6,
    "userRatingCount": 1033,
    "googleMapsUri": "https://maps.google.com/?cid=1",
    "googleMapsLinks": {
        "reviewsUri": "https://www.google.com/maps/place//data=reviews",
        "writeAReviewUri": "https://www.google.com/maps/place//data=write",
    },
    "reviews": [
        {"name": "places/x/reviews/1", "rating": 5, "text": {"text": " Great service "},
         "authorAttribution": {"displayName": "Asha K", "uri": "https://www.google.com/maps/contrib/1",
                               "photoUri": "https://lh3.googleusercontent.com/a/1"},
         "relativePublishTimeDescription": "a month ago", "googleMapsUri": "https://www.google.com/maps/r/1"},
        {"name": "places/x/reviews/2", "rating": 1, "text": {"text": "Bad"},
         "authorAttribution": {"displayName": "Low Star"}},
        {"name": "places/x/reviews/3", "rating": 4, "text": {"text": ""},
         "authorAttribution": {"displayName": "No Text"}},
        {"name": "places/x/reviews/4", "rating": 4, "text": {"text": "Good"},
         "authorAttribution": {"displayName": "Ravi", "uri": "javascript:alert(1)",
                               "photoUri": "http://insecure/p.jpg"}},
        {"name": "places/x/reviews/5", "rating": 3, "text": {"text": "Okay"},
         "authorAttribution": {"displayName": "Three"}},
    ],
}

BASE = dict(
    GOOGLE_REVIEWS_SOURCE="places", GOOGLE_MAPS_SERVER_KEY="k", GOOGLE_REVIEWS_PLACE_ID="pid", GOOGLE_REVIEWS_MIN_RATING=4,
    GOOGLE_REVIEWS_CACHE_SECONDS=0, GOOGLE_REVIEWS_DAILY_CAP=300,
)


class _Base(SimpleTestCase):
    def setUp(self):
        cache.clear()

    def tearDown(self):
        cache.clear()


@override_settings(**BASE)
class NormalizeTests(_Base):
    def test_filters_below_min_and_empty_text(self):
        out = gr.normalize(PLACE, 4)
        self.assertEqual([r["author"] for r in out["reviews"]], ["Asha K", "Ravi"])
        self.assertTrue(all(r["rating"] >= 4 for r in out["reviews"]))

    def test_rating_and_count_passed_through_not_recomputed(self):
        out = gr.normalize(PLACE, 4)
        self.assertEqual(out["rating"], 4.6)
        self.assertEqual(out["count"], 1033)

    def test_text_trimmed_and_links_https_only(self):
        r = gr.normalize(PLACE, 4)["reviews"]
        self.assertEqual(r[0]["text"], "Great service")
        self.assertEqual(r[0]["author_photo"], "https://lh3.googleusercontent.com/a/1")
        self.assertIsNone(r[1]["author_url"])
        self.assertIsNone(r[1]["author_photo"])

    def test_google_links(self):
        out = gr.normalize(PLACE, 4)
        self.assertIn("reviews", out["reviews_url"])
        self.assertIn("write", out["write_review_url"])

    def test_all_filtered_is_unavailable(self):
        out = gr.normalize({"rating": 2.0, "reviews": [PLACE["reviews"][1]]}, 4)
        self.assertFalse(out["available"])
        self.assertEqual(out["reviews"], [])


@override_settings(**BASE)
class GetReviewsTests(_Base):
    def test_no_key_or_place_no_call(self):
        with mock.patch.object(gr, "_fetch_places") as f:
            with override_settings(GOOGLE_MAPS_SERVER_KEY=None):
                self.assertFalse(gr.get_reviews()["available"])
            with override_settings(GOOGLE_REVIEWS_PLACE_ID=""):
                self.assertFalse(gr.get_reviews()["available"])
        f.assert_not_called()

    def test_no_cache_by_default_fetches_each_time(self):
        with mock.patch.object(gr, "_fetch_places", return_value=PLACE) as f:
            gr.get_reviews()
            gr.get_reviews()
        self.assertEqual(f.call_count, 2)

    @override_settings(GOOGLE_REVIEWS_CACHE_SECONDS=600)
    def test_cache_when_enabled(self):
        with mock.patch.object(gr, "_fetch_places", return_value=PLACE) as f:
            a = gr.get_reviews()
            b = gr.get_reviews()
        self.assertEqual(f.call_count, 1)
        self.assertEqual(a, b)

    @override_settings(GOOGLE_REVIEWS_DAILY_CAP=2)
    def test_daily_cap(self):
        with mock.patch.object(gr, "_fetch_places", return_value=PLACE) as f:
            self.assertTrue(gr.get_reviews()["available"])
            self.assertTrue(gr.get_reviews()["available"])
            self.assertFalse(gr.get_reviews()["available"])
        self.assertEqual(f.call_count, 2)

    @override_settings(GOOGLE_REVIEWS_DAILY_CAP=0)
    def test_cap_zero_disables(self):
        with mock.patch.object(gr, "_fetch_places") as f:
            self.assertFalse(gr.get_reviews()["available"])
        f.assert_not_called()

    def test_google_error_is_unavailable(self):
        with mock.patch.object(gr, "_fetch_places", side_effect=gr.ReviewsUnavailable("http_403")):
            self.assertEqual(gr.get_reviews(), gr.UNAVAILABLE)

    def test_http_error_and_field_mask(self):
        resp = mock.Mock(status_code=403)
        with mock.patch.object(gr, "_get", return_value=resp) as g:
            self.assertFalse(gr.get_reviews()["available"])
        headers = g.call_args.kwargs["headers"]
        self.assertEqual(headers["X-Goog-FieldMask"], gr.FIELD_MASK)
        self.assertTrue(g.call_args.args[0].endswith("/pid"))

    def test_network_error(self):
        import requests
        with mock.patch.object(gr, "_get", side_effect=requests.ConnectionError()):
            self.assertFalse(gr.get_reviews()["available"])


@override_settings(**BASE)
class EndpointTests(_Base):
    def test_public_no_auth(self):
        with mock.patch.object(gr, "_fetch_places", return_value=PLACE):
            r = APIClient().get("/api/public/google-reviews/")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["available"])
        self.assertEqual(len(r.json()["reviews"]), 2)
        self.assertEqual(r["Cache-Control"], "no-store")

    def test_unavailable_is_200(self):
        with override_settings(GOOGLE_MAPS_SERVER_KEY=None):
            r = APIClient().get("/api/public/google-reviews/")
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.json()["available"])


STATIC = {
    "rating": 4.6, "count": 1033,
    "reviews_url": "https://search.google.com/local/reviews?placeid=x",
    "write_review_url": "https://g.page/r/x/review",
    "reviews": [
        {"id": "a", "rating": 5, "text": " Very good ", "author": "Asha", "date": "2026-12-01",
         "author_photo": "https://lh3.googleusercontent.com/a/1", "url": "javascript:x"},
        {"id": "b", "rating": 3, "text": "Okay", "author": "Three", "date": "2026-12-01"},
        {"id": "c", "rating": 4, "text": "", "author": "Empty", "date": "2026-12-01"},
        {"id": "d", "rating": 4, "text": "Nice", "author": "", "date": "2026-12-01"},
        {"id": "e", "rating": 4, "text": "Good staff", "author": "Ravi", "date": "bad-date", "time": "a year ago"},
    ],
}


class StaticSourceTests(_Base):
    def _file(self, data):
        import json, tempfile, os
        fd, path = tempfile.mkstemp(suffix=".json")
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        self.addCleanup(os.remove, path)
        return path

    def test_default_source_is_static_and_never_calls_google(self):
        with override_settings(GOOGLE_REVIEWS_SOURCE="static", GOOGLE_MAPS_SERVER_KEY="k"):
            with mock.patch.object(gr, "_get") as g, mock.patch.object(gr, "_fetch_places") as f:
                out = gr.get_reviews()
        g.assert_not_called()
        f.assert_not_called()
        self.assertEqual(out.get("source") or "google_export", "google_export")

    def test_filters_and_shape(self):
        out = gr.load_static(self._file(STATIC), 4)
        self.assertTrue(out["available"])
        self.assertEqual([r["author"] for r in out["reviews"]], ["Asha", "Ravi"])
        self.assertEqual(out["reviews"][0]["text"], "Very good")
        self.assertIsNone(out["reviews"][0]["url"])
        self.assertEqual(out["reviews"][1]["time"], "a year ago")
        self.assertEqual((out["rating"], out["count"]), (4.6, 1033))
        self.assertEqual(out["source"], "google_export")

    def test_missing_or_bad_file(self):
        self.assertEqual(gr.load_static("/nonexistent/x.json"), gr.UNAVAILABLE)
        import os, tempfile
        fd, path = tempfile.mkstemp(suffix=".json")
        os.write(fd, b"{not json"); os.close(fd)
        self.addCleanup(os.remove, path)
        self.assertEqual(gr.load_static(path), gr.UNAVAILABLE)

    def test_empty_reviews_is_unavailable(self):
        out = gr.load_static(self._file({**STATIC, "reviews": []}), 4)
        self.assertFalse(out["available"])

    def test_shipped_file_is_valid_json(self):
        import json
        data = json.loads(gr.STATIC_FILE.read_text(encoding="utf-8"))
        self.assertIn("reviews", data)
        self.assertTrue(all(int(r["rating"]) >= 4 for r in data["reviews"]))

    def test_relative_time(self):
        from datetime import date
        t = date(2027, 1, 2)
        cases = {date(2027, 1, 2): "today", date(2027, 1, 1): "a day ago", date(2026, 12, 29): "4 days ago",
                 date(2026, 12, 20): "a week ago", date(2026, 12, 16): "2 weeks ago", date(2026, 12, 12): "3 weeks ago",
                 date(2026, 11, 25): "a month ago", date(2026, 7, 1): "6 months ago",
                 date(2025, 12, 1): "a year ago", date(2024, 1, 1): "3 years ago"}
        for d, want in cases.items():
            self.assertEqual(gr.relative_time(d, today=t), want, d)
