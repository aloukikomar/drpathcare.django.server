"""
GET /api/public/google-reviews/  (public, no login)

Google reviews for the website home page ("What our patients say").

Sources (settings.GOOGLE_REVIEWS_SOURCE):
- "static" (default, zero cost): content_management/data/google_reviews.json,
  a one-time export of the business's own reviews (Google Takeout, Business
  Profile) plus the rating / count badge. No Google call at all.
- "places": Places API (New) Place Details. Billed per call (Enterprise +
  Atmosphere) and Google's terms allow caching place IDs only, so it is off
  unless chosen. Kept for reference; guarded by GOOGLE_REVIEWS_DAILY_CAP.
- Planned: Google Business Profile API daily sync (free) into the DB, same
  response shape.

Only reviews rated >= GOOGLE_REVIEWS_MIN_RATING with text are returned. The
badge rating and count are Google's figures, never recomputed from the
filtered set.

Logs carry Google's status only: never review text, names or the key.
"""
from __future__ import annotations

import json
import logging
from datetime import date, timedelta
from pathlib import Path
from typing import Optional

import requests
from django.conf import settings
from django.core.cache import cache
from django.utils import timezone
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import SimpleRateThrottle
from rest_framework.views import APIView

from drpathcare.throttles import has_real_client_ip

logger = logging.getLogger("content_management.google_reviews")

PLACE_URL = "https://places.googleapis.com/v1/places/"
FIELD_MASK = "rating,userRatingCount,googleMapsUri,googleMapsLinks,reviews"
TIMEOUT_S = 5
MAX_TEXT = 1200
IST = timedelta(hours=5, minutes=30)


class ReviewsUnavailable(Exception):
    pass


def _setting(name, default):
    return getattr(settings, name, default)


def _cache_key() -> str:
    return f"greviews:v1:{_setting('GOOGLE_REVIEWS_PLACE_ID', '')}"


def _day_key(now=None) -> str:
    now = now or timezone.now()
    return "greviews:calls:" + (now + IST).strftime("%Y%m%d")


def _take_call_slot() -> bool:
    """Count one Google call for today; False once the daily cap is reached."""
    cap = int(_setting("GOOGLE_REVIEWS_DAILY_CAP", 0) or 0)
    if cap <= 0:
        return False
    key = _day_key()
    cache.add(key, 0, timeout=2 * 24 * 3600)
    try:
        used = cache.incr(key)
    except ValueError:
        cache.set(key, 1, timeout=2 * 24 * 3600)
        used = 1
    return used <= cap


def _get(url, params=None, headers=None):
    return requests.get(url, params=params, headers=headers, timeout=TIMEOUT_S)


def _fetch_places(place_id: str, key: str) -> dict:
    try:
        resp = _get(
            PLACE_URL + place_id,
            params={"languageCode": "en", "regionCode": "IN"},
            headers={"X-Goog-Api-Key": key, "X-Goog-FieldMask": FIELD_MASK},
        )
    except requests.RequestException:
        logger.warning("google reviews: network error")
        raise ReviewsUnavailable("network")
    if resp.status_code != 200:
        logger.warning("google reviews: places status=%s", resp.status_code)
        raise ReviewsUnavailable(f"http_{resp.status_code}")
    try:
        return resp.json()
    except ValueError:
        raise ReviewsUnavailable("bad_json")


def _https(url) -> Optional[str]:
    url = (url or "").strip()
    return url if url.startswith("https://") else None


def normalize(data: dict, min_rating: int) -> dict:
    links = data.get("googleMapsLinks") or {}
    reviews = []
    for r in data.get("reviews") or []:
        try:
            rating = int(r.get("rating") or 0)
        except (TypeError, ValueError):
            continue
        text = ((r.get("text") or {}).get("text") or "").strip()
        if rating < min_rating or not text:
            continue
        author = r.get("authorAttribution") or {}
        name = (author.get("displayName") or "").strip()
        if not name:
            continue
        reviews.append({
            "id": r.get("name") or "",
            "rating": rating,
            "text": text[:MAX_TEXT],
            "author": name,
            "author_url": _https(author.get("uri")),
            "author_photo": _https(author.get("photoUri")),
            "time": (r.get("relativePublishTimeDescription") or "").strip(),
            "url": _https(r.get("googleMapsUri")),
        })
    rating = data.get("rating")
    count = data.get("userRatingCount")
    return {
        "available": bool(reviews),
        "rating": round(float(rating), 1) if isinstance(rating, (int, float)) else None,
        "count": int(count) if isinstance(count, int) else None,
        "reviews_url": _https(links.get("reviewsUri")) or _https(data.get("googleMapsUri")),
        "write_review_url": _https(links.get("writeAReviewUri")),
        "reviews": reviews,
        "source": "google_maps",
    }


UNAVAILABLE = {"available": False, "reviews": []}

STATIC_FILE = Path(__file__).resolve().parent / "data" / "google_reviews.json"


def relative_time(d: Optional[date], today: Optional[date] = None) -> str:
    """'3 weeks ago' style text from a stored date, so it never goes stale."""
    if not d:
        return ""
    today = today or (timezone.now() + IST).date()
    days = (today - d).days
    if days < 1:
        return "today"
    if days < 7:
        return "a day ago" if days == 1 else f"{days} days ago"
    if days < 30:
        w = days // 7
        return "a week ago" if w == 1 else f"{w} weeks ago"
    if days < 365:
        m = days // 30
        return "a month ago" if m == 1 else f"{m} months ago"
    y = days // 365
    return "a year ago" if y == 1 else f"{y} years ago"


def _parse_date(v) -> Optional[date]:
    try:
        return date.fromisoformat(str(v)[:10]) if v else None
    except ValueError:
        return None


def load_static(path: Optional[Path] = None, min_rating: int = 4) -> dict:
    path = path or STATIC_FILE
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logger.warning("google reviews: static file missing or invalid")
        return UNAVAILABLE
    reviews = []
    for i, r in enumerate(data.get("reviews") or []):
        try:
            rating = int(r.get("rating") or 0)
        except (TypeError, ValueError):
            continue
        text = (r.get("text") or "").strip()
        author = (r.get("author") or "").strip()
        if rating < min_rating or not text or not author:
            continue
        reviews.append({
            "id": str(r.get("id") or f"s{i}"),
            "rating": rating,
            "text": text[:MAX_TEXT],
            "author": author,
            "author_url": _https(r.get("author_url")),
            "author_photo": _https(r.get("author_photo")),
            "time": relative_time(_parse_date(r.get("date"))) or (r.get("time") or "").strip(),
            "url": _https(r.get("url")),
        })
    rating = data.get("rating")
    count = data.get("count")
    return {
        "available": bool(reviews),
        "rating": round(float(rating), 1) if isinstance(rating, (int, float)) else None,
        "count": int(count) if isinstance(count, int) else None,
        "reviews_url": _https(data.get("reviews_url")),
        "write_review_url": _https(data.get("write_review_url")),
        "reviews": reviews,
        "source": "google_export",
    }


def get_reviews() -> dict:
    min_rating = int(_setting("GOOGLE_REVIEWS_MIN_RATING", 4) or 4)
    source = (_setting("GOOGLE_REVIEWS_SOURCE", "static") or "static").strip().lower()
    if source != "places":
        return load_static(min_rating=min_rating)
    return _places_reviews(min_rating)


def _places_reviews(min_rating: int) -> dict:
    place_id = (_setting("GOOGLE_REVIEWS_PLACE_ID", "") or "").strip()
    key = _setting("GOOGLE_MAPS_SERVER_KEY", None)
    if not place_id or not key:
        return UNAVAILABLE
    ttl = int(_setting("GOOGLE_REVIEWS_CACHE_SECONDS", 0) or 0)
    if ttl > 0:
        hit = cache.get(_cache_key())
        if hit is not None:
            return hit
    if not _take_call_slot():
        return UNAVAILABLE
    try:
        out = normalize(_fetch_places(place_id, key), min_rating)
    except ReviewsUnavailable:
        return UNAVAILABLE
    if ttl > 0:
        cache.set(_cache_key(), out, timeout=ttl)
    return out


class ReviewsIPThrottle(SimpleRateThrottle):
    scope = "google_reviews_ip"

    def get_cache_key(self, request, view):
        if not has_real_client_ip(request):
            return None
        return self.cache_format % {"scope": self.scope, "ident": self.get_ident(request)}


class GoogleReviewsAPIView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [ReviewsIPThrottle]

    def get(self, request):
        resp = Response(get_reviews())
        resp["Cache-Control"] = "no-store"
        return resp
