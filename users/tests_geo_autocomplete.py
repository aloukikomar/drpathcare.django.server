"""
Address autocomplete + prefill (PLAN_geo_address_autocomplete.md 3.1 - 3.5).

Google is always mocked (users.services.google_maps._get / _post); real HTTP
fails the test. The four fixtures are the plan's public places (1.4), in the
Places API (New) / Geocoding response shapes.
"""
from unittest import mock

from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, override_settings

from users.models import Address, Location
from users.services import geo_prefill
from users.tests_geo import KEYS, LAT, LNG, LOCMEM, GeoAPIBase, resp


def comp(text, *types):
    return {"longText": text, "shortText": text, "types": list(types) + ["political"], "languageCode": "en"}


def details(lat, lng, formatted, components, types):
    return {"location": {"latitude": lat, "longitude": lng}, "formattedAddress": formatted,
            "addressComponents": components, "types": types}


PRESTIGE = details(
    12.990215, 77.728134,
    "Thigalarapalya, Krishnarajapuram, Bengaluru, Karnataka 560048, India",
    [comp("Thigalarapalya", "sublocality_level_2", "sublocality"),
     comp("Krishnarajapuram", "sublocality_level_1", "sublocality"),
     comp("Bengaluru", "locality"),
     comp("Bangalore Division", "administrative_area_level_3"),
     comp("Karnataka", "administrative_area_level_1"),
     comp("India", "country"),
     {"longText": "560048", "shortText": "560048", "types": ["postal_code"]}],
    ["establishment", "point_of_interest"],
)
PHOENIX = details(
    19.086432, 72.889236,
    "Lal Bahadur Shastri Marg, Patelwadi.Kurla, Kurla West, Kurla, Mumbai, Maharashtra 400070, India",
    [{"longText": "Lal Bahadur Shastri Marg", "shortText": "LBS Marg", "types": ["route"]},
     comp("Patelwadi.Kurla", "sublocality_level_3", "sublocality"),
     comp("Kurla West", "sublocality_level_2", "sublocality"),
     comp("Kurla", "sublocality_level_1", "sublocality"),
     comp("Mumbai", "locality"),
     comp("Maharashtra", "administrative_area_level_1"),
     comp("India", "country"),
     {"longText": "400070", "shortText": "400070", "types": ["postal_code"]}],
    ["shopping_mall", "establishment", "point_of_interest"],
)
HIRANANDANI = details(
    19.117871, 72.909822,
    "Hiranandani Gardens, Powai, Mumbai, Maharashtra 400076, India",
    [comp("Hiranandani Gardens", "sublocality_level_3", "sublocality"),
     comp("Powai", "sublocality_level_1", "sublocality"),
     comp("Mumbai", "locality"),
     comp("Maharashtra", "administrative_area_level_1"),
     comp("India", "country"),
     {"longText": "400076", "shortText": "400076", "types": ["postal_code"]}],
    ["sublocality_level_3", "sublocality", "political"],
)
DLF = details(
    28.495048, 77.089377,
    "DLF Cyber City, DLF Phase 2, Sector 24, Gurugram, Haryana, India",
    [comp("DLF Cyber City", "neighborhood"),
     comp("DLF Phase 2", "sublocality_level_1", "sublocality"),
     comp("Sector 24", "sublocality_level_2", "sublocality"),
     comp("Gurugram", "locality"),
     comp("Haryana", "administrative_area_level_1"),
     comp("India", "country")],
    ["neighborhood", "political"],
)
DLF_REVERSE_PIN = {"status": "OK", "results": [{
    "formatted_address": "Gurugram, Haryana 122002, India",
    "address_components": [{"long_name": "122002", "short_name": "122002", "types": ["postal_code"]}],
    "types": ["postal_code"]}]}

FIXTURES = [
    # (name, details, main_text, line1, line2, pincode, match, kind)
    ("prestige", PRESTIGE, "Prestige Shantiniketan Whitefield", "Prestige Shantiniketan Whitefield",
     "Thigalarapalya, Krishnarajapuram", "560048", "exact", "place"),
    ("phoenix", PHOENIX, "Phoenix Marketcity", "Phoenix Marketcity, Lal Bahadur Shastri Marg",
     "Patelwadi.Kurla, Kurla West", "400070", "exact", "place"),
    ("hiranandani", HIRANANDANI, "Hiranandani Gardens, Powai", "Hiranandani Gardens, Powai",
     "", "400076", "exact", "area"),
    ("dlf", DLF, "DLF Cyber City, DLF Phase 2, Sector 24", "DLF Cyber City, DLF Phase 2, Sector 24",
     "", "122002", "reverse", "area"),
]


def make_locations():
    rows = [("560048", "BENGALURU URBAN", "KARNATAKA"), ("400070", "MUMBAI SUBURBAN", "MAHARASHTRA"),
            ("400076", "MUMBAI SUBURBAN", "MAHARASHTRA"), ("122002", "GURUGRAM", "HARYANA")]
    return {p: Location.objects.get_or_create(pincode=p, defaults={"city": c, "state": s})[0] for p, c, s in rows}


# ---------------------------------------------------------------------------
# Mapping (geo_prefill), unit level
# ---------------------------------------------------------------------------
class PrefillMappingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.locs = make_locations()

    def test_four_fixtures(self):
        for name, d, main, line1, line2, pin, match, kind in FIXTURES:
            reverse = (lambda: "122002") if name == "dlf" else (lambda: self.fail("no reverse expected"))
            p = geo_prefill.build_prefill(main, d["addressComponents"], reverse_pincode=reverse)
            self.assertEqual((p["line1"], p["line2"]), (line1, line2), name)
            self.assertEqual((p["pincode"], p["location_match"], p["needs_pincode"]), (pin, match, False), name)
            self.assertEqual(p["location"]["id"], self.locs[pin].id, name)
            self.assertEqual(p["location"]["city"], self.locs[pin].city, name)  # our master, not Google
            self.assertEqual(geo_prefill.place_kind(d["types"]), kind, name)

    def test_reverse_fallback_not_in_master(self):
        p = geo_prefill.build_prefill("DLF Cyber City", DLF["addressComponents"], reverse_pincode=lambda: "999999")
        self.assertEqual((p["pincode"], p["location"], p["location_match"], p["needs_pincode"]), ("", None, "none", True))
        # Gurugram is kept when there's no Location to drop it against
        self.assertIn("Gurugram", p["line2"])

    def test_reverse_fallback_finds_nothing(self):
        p = geo_prefill.build_prefill("DLF", DLF["addressComponents"], reverse_pincode=lambda: None)
        self.assertEqual((p["location_match"], p["needs_pincode"]), ("none", True))

    def test_pincode_not_in_master_no_reverse(self):
        comps = PRESTIGE["addressComponents"][:-1] + [{"longText": "560999", "types": ["postal_code"]}]
        p = geo_prefill.build_prefill("X", comps, reverse_pincode=lambda: self.fail("no reverse when Google has a pincode"))
        self.assertEqual((p["pincode"], p["location_match"], p["needs_pincode"]), ("", "none", True))
        self.assertEqual(Location.objects.filter(pincode="560999").count(), 0)  # never auto-created

    def test_missing_main_text(self):
        p = geo_prefill.build_prefill("", PHOENIX["addressComponents"])
        self.assertEqual(p["line1"], "Lal Bahadur Shastri Marg")
        p = geo_prefill.build_prefill("", PRESTIGE["addressComponents"])
        self.assertEqual(p["line1"], "")
        self.assertEqual(p["line2"], "Thigalarapalya, Krishnarajapuram")

    def test_trim_to_255_at_comma(self):
        long_parts = [comp(f"Area number {i:03d} " + "x" * 40, "neighborhood") for i in range(1)]
        comps = long_parts + [comp("S3 " + "y" * 120, "sublocality_level_3"), comp("S2 " + "z" * 120, "sublocality_level_2"),
                              comp("S1 " + "w" * 120, "sublocality_level_1")]
        p = geo_prefill.build_prefill("M" * 300, comps)
        self.assertEqual(len(p["line1"]), 120)  # main_text capped at 120
        self.assertLessEqual(len(p["line2"]), 255)
        self.assertFalse(p["line2"].endswith(","))
        self.assertEqual(p["line2"].count(", "), 1)  # cut at a comma boundary, whole parts only

    def test_street_number_and_premise(self):
        comps = [{"longText": "12", "types": ["street_number"]}, {"longText": "MG Road", "types": ["route"]},
                 {"longText": "Tower B", "types": ["premise"]}]
        p = geo_prefill.build_prefill("Sunrise Apartments", comps)
        self.assertEqual(p["line1"], "Sunrise Apartments, Tower B, 12 MG Road")


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------
@override_settings(CACHES=LOCMEM, **KEYS)
class AutocompleteEndpointTests(GeoAPIBase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.locs = make_locations()

    def place(self, user, prefix, place_id, d, main_text=None, reverse_json=None, session="sess-1"):
        calls = [resp(200, json_data=d)]
        if reverse_json is not None:
            calls.append(resp(200, json_data=reverse_json))
        q = f"place_id={place_id}&session={session}"
        if main_text is not None:
            q += "&main_text=" + main_text.replace(" ", "+").replace(",", "%2C")
        with mock.patch("users.services.google_maps._get", side_effect=calls) as get:
            r = self.lookup(user, f"/api/{prefix}/geo/place/?{q}")
        return r, get

    def test_place_prefill_four_fixtures(self):
        for i, (name, d, main, line1, line2, pin, match, kind) in enumerate(FIXTURES):
            r, get = self.place(self.agent, "crm", f"ChIJfixture{i:03d}", d, main,
                                reverse_json=DLF_REVERSE_PIN if name == "dlf" else None)
            self.assertEqual(r.status_code, 200, (name, r.data))
            pre = r.data["prefill"]
            self.assertEqual((pre["line1"], pre["line2"], pre["pincode"], pre["location_match"]), (line1, line2, pin, match), name)
            self.assertEqual(pre["location"], {"id": self.locs[pin].id, "pincode": pin,
                                               "city": self.locs[pin].city, "state": self.locs[pin].state}, name)
            self.assertEqual((r.data["kind"], r.data["approximate"]), (kind, kind == "area"), name)
            self.assertEqual(r.data["place_id"], f"ChIJfixture{i:03d}")
            self.assertTrue(r.data["label"].lower().startswith(main.split(",")[0].lower()), name)
            # Essentials-only field mask, session token passed
            first = get.call_args_list[0]
            self.assertEqual(first.kwargs["headers"]["X-Goog-FieldMask"], "location,formattedAddress,addressComponents,types")
            self.assertEqual(first.kwargs["params"], {"sessionToken": "sess-1"})
            if name == "dlf":
                rev = get.call_args_list[1].kwargs["params"]
                self.assertEqual(rev["result_type"], "postal_code")
                self.assertEqual(rev["latlng"], "28.495048,77.089377")
            else:
                self.assertEqual(get.call_count, 1, name)

    def test_field_mask_has_no_pro_fields(self):
        from users.services.google_maps import PLACE_FIELD_MASK
        self.assertEqual(PLACE_FIELD_MASK, "location,formattedAddress,addressComponents,types")
        for pro in ("displayName", "rating", "photos", "nationalPhoneNumber", "websiteUri", "openingHours",
                    "priceLevel", "reviews", "userRatingCount", "businessStatus", "*"):
            self.assertNotIn(pro, PLACE_FIELD_MASK)

    def test_label_keeps_name(self):
        r, _ = self.place(self.customer, "client", "ChIJprestige01", PRESTIGE, "Prestige Shantiniketan Whitefield")
        self.assertEqual(r.data["label"], "Prestige Shantiniketan Whitefield, " + PRESTIGE["formattedAddress"])
        cache.clear()
        r, _ = self.place(self.customer, "client", "ChIJhiranand1", HIRANANDANI, "Hiranandani Gardens")
        self.assertEqual(r.data["label"], HIRANANDANI["formattedAddress"])  # already part of it

    def test_place_without_main_text(self):
        r, _ = self.place(self.customer, "client", "ChIJphoenix01", PHOENIX)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["prefill"]["line1"], "Lal Bahadur Shastri Marg")
        self.assertEqual(r.data["label"], PHOENIX["formattedAddress"])

    def test_main_text_capped(self):
        r, _ = self.place(self.customer, "client", "ChIJphoenix01", PHOENIX, "A" * 500)
        self.assertEqual(r.data["prefill"]["line1"].split(", ")[0], "A" * 120)

    def test_reverse_fallback_failure_is_none(self):
        r, _ = self.place(self.agent, "crm", "ChIJdlf000001", DLF, "DLF Cyber City",
                          reverse_json={"status": "OVER_QUERY_LIMIT"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual((r.data["prefill"]["location_match"], r.data["prefill"]["needs_pincode"]), ("none", True))

    def test_place_details_cached_with_components(self):
        self.place(self.agent, "crm", "ChIJprestige01", PRESTIGE, "Prestige Shantiniketan Whitefield")
        with mock.patch("users.services.google_maps._get") as get:
            r = self.lookup(self.agent, "/api/crm/geo/place/?place_id=ChIJprestige01&session=s2&main_text=Prestige")
        get.assert_not_called()
        self.assertEqual(r.data["prefill"]["pincode"], "560048")

    def test_autocomplete_fields_and_min_length(self):
        data = {"suggestions": [
            {"placePrediction": {
                "placeId": "ChIJprestige01", "text": {"text": "Prestige Shantiniketan Whitefield, Thigalarapalya, Bengaluru"},
                "structuredFormat": {"mainText": {"text": "Prestige Shantiniketan Whitefield"},
                                     "secondaryText": {"text": "Thigalarapalya, Bengaluru"}},
                "types": ["establishment", "point_of_interest"]}},
            {"placePrediction": {
                "placeId": "ChIJhiranand1", "text": {"text": "Hiranandani Gardens, Powai, Mumbai"},
                "structuredFormat": {"mainText": {"text": "Hiranandani Gardens, Powai"}, "secondaryText": {"text": "Mumbai"}},
                "types": ["sublocality_level_3", "sublocality", "political"]}},
        ]}
        with mock.patch("users.services.google_maps._post", return_value=resp(200, json_data=data)) as post:
            r = self.lookup(self.customer, "/api/client/geo/autocomplete/?q=pre&session=sess-1")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["results"][0], {
            "label": "Prestige Shantiniketan Whitefield, Thigalarapalya, Bengaluru",
            "main_text": "Prestige Shantiniketan Whitefield", "secondary_text": "Thigalarapalya, Bengaluru",
            "place_id": "ChIJprestige01", "kind": "place"})
        self.assertEqual(r.data["results"][1]["kind"], "area")
        payload = post.call_args.kwargs["payload"]
        self.assertEqual((payload["input"], payload["sessionToken"], payload["includedRegionCodes"]), ("pre", "sess-1", ["in"]))
        self.assertNotIn("locationBias", payload)  # Q4: no city bias
        with mock.patch("users.services.google_maps._post") as post:
            r = self.lookup(self.customer, "/api/client/geo/autocomplete/?q=pr&session=sess-1")
        post.assert_not_called()
        self.assertEqual(r.data, {"results": []})

    def test_reverse_postal_code_and_prefill(self):
        data = {"status": "OK", "results": [{
            "formatted_address": "Powai, Mumbai, Maharashtra 400076, India",
            "address_components": [
                {"long_name": "Powai", "types": ["sublocality_level_1", "sublocality", "political"]},
                {"long_name": "Mumbai", "types": ["locality", "political"]},
                {"long_name": "400076", "types": ["postal_code"]}],
            "types": ["sublocality"]}]}
        with mock.patch("users.services.google_maps._get", return_value=resp(200, json_data=data)):
            r = self.lookup(self.customer, "/api/client/geo/reverse/?lat=19.1176&lng=72.906")
        self.assertEqual(r.data["label"], "Powai, Mumbai, Maharashtra 400076, India")
        self.assertEqual(r.data["postal_code"], "400076")
        self.assertEqual(r.data["prefill"]["line1"], "")
        self.assertEqual(r.data["prefill"]["line2"], "Powai")
        self.assertEqual((r.data["prefill"]["pincode"], r.data["prefill"]["location_match"]), ("400076", "exact"))
        # with near: no prefill (cached; no new call)
        with mock.patch("users.services.google_maps._get") as get:
            r = self.lookup(self.customer, f"/api/client/geo/reverse/?lat=19.1176&lng=72.906&near={self.addr.pk}")
        get.assert_not_called()
        self.assertEqual(r.data, {"label": "Powai, Mumbai, Maharashtra 400076, India", "postal_code": "400076"})

    def test_reverse_postal_code_in_any_result(self):
        data = {"status": "OK", "results": [
            {"formatted_address": "Road", "address_components": [{"long_name": "X Road", "types": ["route"]}]},
            {"formatted_address": "Area", "address_components": [{"long_name": "560048", "types": ["postal_code"]}]}]}
        with mock.patch("users.services.google_maps._get", return_value=resp(200, json_data=data)):
            r = self.lookup(self.agent, "/api/crm/geo/reverse/?lat=12.99&lng=77.72")
        self.assertEqual(r.data["postal_code"], "560048")
        self.assertEqual(r.data["prefill"]["pincode"], "560048")

    def test_parse_still_works(self):
        r = self.as_user(self.customer).post("/api/client/geo/parse/", {"text": "https://maps.google.com/?q=19.1176,72.906"}, format="json")
        self.assertEqual((r.status_code, r.data["kind"]), (200, "link"))

    def test_no_key_still_503(self):
        with self.settings(GOOGLE_MAPS_SERVER_KEY=None):
            for path in ("place/?place_id=ChIJprestige01&main_text=X", "autocomplete/?q=pre", "reverse/?lat=19.1&lng=72.9"):
                r = self.lookup(self.customer, f"/api/client/geo/{path}")
                self.assertEqual((r.status_code, r.data["code"]), (503, "geo_search_unavailable"), path)

    def test_logs_have_no_address_or_coordinates(self):
        with self.assertLogs("users.geo", level="INFO") as logs:
            self.place(self.agent, "crm", "ChIJdlf000001", DLF, "DLF Cyber City", reverse_json=DLF_REVERSE_PIN)
        text = "\n".join(logs.output)
        for bad in ("DLF", "Gurugram", "122002", "28.49", "77.08", "srv-test-key"):
            self.assertNotIn(bad, text)


# ---------------------------------------------------------------------------
# geo_place_id (Q5)
# ---------------------------------------------------------------------------
@override_settings(CACHES=LOCMEM, **KEYS)
class PlaceIdStorageTests(GeoAPIBase):
    REVERSE_PIN = {"status": "OK", "results": [{"formatted_address": "X",
                                                  "address_components": [{"long_name": "560048", "types": ["postal_code"]}]}]}

    def serve(self, place_id="ChIJprestige01"):
        with mock.patch("users.services.google_maps._get", return_value=resp(200, json_data=PRESTIGE)):
            r = self.lookup(self.agent, f"/api/crm/geo/place/?place_id={place_id}&main_text=Prestige")
        self.assertEqual(r.status_code, 200)

    def save(self, user, url, **body):
        with mock.patch("users.services.google_maps._get", return_value=resp(200, json_data=self.REVERSE_PIN)):
            return self.post_geo(user, url, **body)

    def test_set_for_verified_search_pin(self):
        self.serve()
        r = self.save(self.agent, self.booking_url(self.b1), method="search", place_id="ChIJprestige01")
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data["geo"]["source"], "address_search")
        self.assertEqual(r.data["postal_code"], "560048")  # D1
        self.addr.refresh_from_db()
        self.assertEqual(self.addr.geo_place_id, "ChIJprestige01")
        # same point echoed back: still a search pin
        r = self.save(self.agent, self.booking_url(self.b1), method="search", place_id="ChIJprestige01",
                      lat="12.990215", lng="77.728134", replace=True)
        self.assertEqual(r.data["geo"]["source"], "address_search")
        self.addr.refresh_from_db()
        self.assertEqual(self.addr.geo_place_id, "ChIJprestige01")

    def test_dropped_when_point_does_not_match(self):
        self.serve()
        r = self.save(self.agent, self.booking_url(self.b1), method="search", place_id="ChIJprestige01",
                      lat="12.995", lng="77.728134")  # ~530 m away: the user moved it
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual((r.data["geo"]["source"], r.data["geo"]["lat"]), ("map_pin", 12.995))
        self.addr.refresh_from_db()
        self.assertEqual(self.addr.geo_place_id, "")

    def test_cleared_by_other_method_and_by_clear(self):
        self.serve()
        self.save(self.agent, self.booking_url(self.b1), method="search", place_id="ChIJprestige01")
        self.save(self.agent, self.booking_url(self.b1), method="pin", lat=LAT, lng=LNG, replace=True,
                  place_id="ChIJprestige01")
        self.addr.refresh_from_db()
        self.assertEqual((self.addr.geo_source, self.addr.geo_place_id), ("map_pin", ""))
        self.save(self.agent, self.booking_url(self.b1), method="search", place_id="ChIJprestige01", replace=True)
        self.addr.refresh_from_db()
        self.assertEqual(self.addr.geo_place_id, "ChIJprestige01")
        r = self.as_user(self.admin).delete(self.crm_addr_url(self.addr))
        self.assertEqual(r.status_code, 200)
        self.addr.refresh_from_db()
        self.assertEqual(self.addr.geo_place_id, "")

    def test_never_in_a_response(self):
        self.serve()
        self.save(self.customer, self.client_addr_url(self.addr), method="search", place_id="ChIJprestige01")
        self.addr.refresh_from_db()
        self.assertEqual(self.addr.geo_place_id, "ChIJprestige01")
        urls = [(self.customer, f"/api/client/addresses/{self.addr.pk}/"), (self.customer, "/api/client/addresses/"),
                (self.customer, f"/api/client/bookings/{self.b1.pk}/"), (self.admin, f"/api/crm/addresses/{self.addr.pk}/"),
                (self.admin, f"/api/bookings/{self.b1.pk}/"), (self.admin, "/api/bookings-list/")]
        for user, url in urls:
            r = self.as_user(user).get(url)
            self.assertEqual(r.status_code, 200, url)
            self.assertNotIn(b"geo_place_id", r.content, url)
            self.assertNotIn(b"ChIJprestige01", r.content, url)
        r = self.as_user(self.admin).patch(f"/api/crm/addresses/{self.addr.pk}/", {"geo_place_id": "ChIJevil0000"}, format="json")
        self.assertEqual(r.status_code, 200)
        self.addr.refresh_from_db()
        self.assertEqual(self.addr.geo_place_id, "ChIJprestige01")

    def test_unknown_place_id_resolved_but_not_kept(self):
        geocode = {"status": "OK", "results": [{"formatted_address": "Somewhere", "place_id": "ChIJnotserved1",
                                                 "geometry": {"location": {"lat": 28.6, "lng": 77.2}}}]}
        with mock.patch("users.services.google_maps._get", return_value=resp(200, json_data=geocode)):
            r = self.post_geo(self.agent, self.booking_url(self.b1), method="search", place_id="ChIJnotserved1")
        self.assertEqual((r.status_code, r.data["geo"]["source"]), (200, "address_search"))
        self.addr.refresh_from_db()
        self.assertEqual(self.addr.geo_place_id, "")


class MigrationDefaultTests(TestCase):
    def test_raw_insert_keeps_working(self):
        from django.db import connection
        from users.models import User
        u = User.objects.create(mobile="9555500001", first_name="Raw")
        with connection.cursor() as cur:
            cur.execute("INSERT INTO users_address (user_id, line1, is_default) VALUES (%s, 'x', false) RETURNING id", [u.id])
            new_id = cur.fetchone()[0]
        self.assertEqual(Address.objects.get(pk=new_id).geo_place_id, "")


class ThrottleRateTests(SimpleTestCase):
    def test_rates(self):
        from django.conf import settings
        rates = settings.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"]
        self.assertEqual((rates["geo_search_client"], rates["geo_search_client_day"]), ("40/min", "150/day"))
        self.assertEqual((rates["geo_search"], rates["geo_search_day"]), ("60/min", "600/day"))


@override_settings(CACHES=LOCMEM, **KEYS)
class ReverseNeverFillsLine1Tests(GeoAPIBase):
    def test_reverse_line1_always_empty(self):
        data = {"status": "OK", "results": [{
            "formatted_address": "E 1303, E1303 Ridge Road, Powai, Mumbai, Maharashtra 400076, India",
            "address_components": [
                {"long_name": "E 1303", "types": ["subpremise"]},
                {"long_name": "E1303", "types": ["premise"]},
                {"long_name": "1303", "types": ["street_number"]},
                {"long_name": "Ridge Road", "types": ["route"]},
                {"long_name": "Powai", "types": ["sublocality_level_1", "sublocality", "political"]},
                {"long_name": "Mumbai", "types": ["locality", "political"]},
                {"long_name": "400076", "types": ["postal_code"]}],
            "types": ["street_address", "premise"]}]}
        make_locations()
        with mock.patch("users.services.google_maps._get", return_value=resp(200, json_data=data)):
            r = self.lookup(self.agent, "/api/crm/geo/reverse/?lat=19.1176&lng=72.906")
        pre = r.data["prefill"]
        self.assertEqual(pre["line1"], "")
        self.assertNotIn("1303", pre["line2"])
        self.assertNotIn("Ridge", pre["line2"])
        self.assertEqual((pre["line2"], pre["pincode"], pre["location_match"]), ("Powai", "400076", "exact"))

    def test_mapping_flag(self):
        comps = [{"long_name": "E1303", "types": ["premise"]}, {"long_name": "Ridge Road", "types": ["route"]}]
        self.assertEqual(geo_prefill.build_prefill("", comps, with_line1=False)["line1"], "")


class ClientAddressOwnerTests(GeoAPIBase):
    def create(self, **extra):
        r = self.as_user(self.customer).post("/api/client/addresses/", {
            "line1": "Owner test", "location_id": self.loc.pk, **extra}, format="json")
        return r

    def test_no_user_id(self):
        r = self.create()
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(Address.objects.get(pk=r.data["id"]).user_id, self.customer.pk)

    def test_other_or_missing_user_id_ignored_without_leak(self):
        for uid in (self.customer2.pk, 99999999, "abc"):
            r = self.create(user_id=uid)
            self.assertEqual(r.status_code, 201, (uid, r.data))
            self.assertNotIn(b"Invalid pk", r.content)
            self.assertEqual(Address.objects.get(pk=r.data["id"]).user_id, self.customer.pk)
        r = self.as_user(self.customer).patch(f"/api/client/addresses/{self.addr.pk}/", {"user_id": 99999999}, format="json")
        self.assertEqual(r.status_code, 200)
        self.addr.refresh_from_db()
        self.assertEqual(self.addr.user_id, self.customer.pk)

    def test_staff_route_unchanged(self):
        r = self.as_user(self.agent).post("/api/crm/addresses/", {"line1": "Staff", "location_id": self.loc.pk}, format="json")
        self.assertEqual(r.status_code, 400)
        self.assertIn("user_id", r.data)
        r = self.as_user(self.agent).post("/api/crm/addresses/", {
            "line1": "Staff", "location_id": self.loc.pk, "user_id": self.customer2.pk}, format="json")
        self.assertEqual(r.status_code, 201)
        self.assertEqual(Address.objects.get(pk=r.data["id"]).user_id, self.customer2.pk)
