"""
"Ask geolocation" link endpoints (PLAN_ask_geolocation.md A4; contract in
the plan's "BE contract notes (ask geolocation)").

Staff (JWT):
  POST /api/crm/location-links/                  create (revokes the previous link)
  GET  /api/crm/location-links/status/?context=&context_id=
  GET  /api/crm/location-links/updates/?since=<iso>
Public (no auth; the token travels in the JSON body, never in the URL):
  POST /api/public/location-link/view/
  POST /api/public/location-link/submit/
  POST /api/public/location-link/geo/<op>/       autocomplete | place | reverse | parse | center
  POST /api/public/location-link/pincode/
"""
from __future__ import annotations

import logging

from django.utils.dateparse import parse_datetime
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.settings import api_settings
from rest_framework.throttling import SimpleRateThrottle
from rest_framework.views import APIView

from drpathcare.throttles import has_real_client_ip
from users.apis import geo as geo_api
from users.permissions import IsStaffUser
from users.services import google_maps
from users.services import location_links as svc
from users.services.geo import GeoError

log = logging.getLogger("users.location_links")

DEFAULT_THROTTLES = list(api_settings.DEFAULT_THROTTLE_CLASSES)


# ---------------------------------------------------------------------------
# Throttles
# ---------------------------------------------------------------------------
class LinkCreateThrottle(geo_api._PerUser):
    scope = "loclink_create"


class _PerIP(SimpleRateThrottle):
    def get_cache_key(self, request, view):
        if not has_real_client_ip(request):
            return None
        return self.cache_format % {"scope": self.scope, "ident": self.get_ident(request)}


class _PerToken(SimpleRateThrottle):
    """Counted per link token (its hash: the raw token never reaches the cache)."""

    def get_cache_key(self, request, view):
        token = geo_api.param(request, "token").strip()
        if not token:
            return None
        return self.cache_format % {"scope": self.scope, "ident": svc.token_hash(token)}


class ViewIPThrottle(_PerIP):
    scope = "loclink_view_ip"


class SubmitTokenThrottle(_PerToken):
    scope = "loclink_submit_token"


class SubmitIPThrottle(_PerIP):
    scope = "loclink_submit_ip"


class ProxyTokenThrottle(_PerToken):
    scope = "loclink_proxy_token"


class ProxyTokenDayThrottle(_PerToken):
    scope = "loclink_proxy_token_day"


class ProxyIPThrottle(_PerIP):
    scope = "loclink_proxy_ip"


def client_ip(request) -> str:
    if not has_real_client_ip(request):
        return ""
    xff = request.META.get("HTTP_X_FORWARDED_FOR", "")
    return (xff.split(",")[0].strip() if xff else request.META.get("REMOTE_ADDR", "")) or ""


def _error(exc: svc.LinkError):
    return Response(exc.payload(), status=exc.status)


# ---------------------------------------------------------------------------
# Staff
# ---------------------------------------------------------------------------
class LocationLinkCreateView(APIView):
    """POST {context, context_id, address_id?} -> 201 {url, link_id, address, has_pin, valid_text, email, status}"""

    permission_classes = [IsStaffUser]
    throttle_classes = DEFAULT_THROTTLES + [LinkCreateThrottle]

    def post(self, request):
        data = request.data if hasattr(request.data, "get") else {}
        try:
            target = svc.get_target(data.get("context"), data.get("context_id"), request.user)
            if not svc.can_manage(request.user, target, request):
                return Response({"code": "geo_not_allowed", "detail": svc.REASON_NOT_ALLOWED}, status=403)
            address = svc.pick_address(target, data.get("address_id"))
            if target.context == "customer" and not svc.can_manage(request.user, target, request, address=address):
                return Response({"code": "geo_not_allowed", "detail": svc.REASON_NOT_ALLOWED}, status=403)
            if target.context == "booking":
                reason = svc.booking_lock_reason(target.booking)
                if reason:
                    raise svc.LinkError(400, "booking_locked", reason)
        except svc.LinkError as exc:
            return _error(exc)
        link, url = svc.create_link(
            address=address, context=target.context, context_id=target.context_id,
            booking=target.booking, user=request.user, origin="manual",
        )
        return Response({
            "url": url,
            "link_id": link.pk,
            "address": {"id": address.id, "label": svc.address_label(address)},
            "has_pin": address.has_geo,
            "valid_text": svc.valid_text(link),
            "email": {"status": link.email_status or None, "to_masked": link.email_to_masked or None},
            "status": svc.link_status(link),
        }, status=201)


class LocationLinkStatusView(APIView):
    """GET ?context=&context_id= -> {can_create, reason, addresses, links}"""

    permission_classes = [IsStaffUser]

    def get(self, request):
        try:
            target = svc.get_target(request.query_params.get("context"), request.query_params.get("context_id"),
                                    request.user)
        except svc.LinkError as exc:
            return _error(exc)
        return Response(svc.status_for(request.user, target, request))


class LocationLinkUpdatesView(APIView):
    """GET ?since=<iso> -> {results: [...], server_time} (the caller's notices; max 20)"""

    permission_classes = [IsStaffUser]

    def get(self, request):
        from datetime import timedelta, timezone as dt_timezone

        from django.utils import timezone
        raw = (request.query_params.get("since") or "").strip().replace(" ", "+")
        since = parse_datetime(raw) if raw else None
        if raw and since is None:
            return Response({"code": "invalid_since", "detail": "since must be an ISO date-time."}, status=400)
        if since is not None and timezone.is_naive(since):
            since = timezone.make_aware(since, dt_timezone.utc)
        now = timezone.now()
        if since is None:
            since = now - timedelta(minutes=svc.NOTICE_COMBINE_MINUTES)
        return Response({"results": svc.updates_for(request.user, since), "server_time": svc._iso(now)})


# ---------------------------------------------------------------------------
# Public
# ---------------------------------------------------------------------------
class _Public(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def token(self, request) -> str:
        return geo_api.param(request, "token").strip()


class PublicLinkView(_Public):
    """POST {token} -> 200 {first_name, visit, address, pin, browser_key, map_id} | 410"""

    throttle_classes = DEFAULT_THROTTLES + [ViewIPThrottle]

    def post(self, request):
        try:
            link = svc.resolve_token(self.token(request))
        except svc.LinkError as exc:
            log.info("location link view rejected code=%s", exc.code)
            return _error(exc)
        svc.record_open(link)
        return Response(svc.public_view(link))


class PublicLinkSubmitView(_Public):
    """POST {token, line1, line2, landmark, pincode, pin: {choice, method?, ...}} -> 200 {ok, changed}"""

    throttle_classes = DEFAULT_THROTTLES + [SubmitTokenThrottle, SubmitIPThrottle]

    def post(self, request):
        data = request.data if hasattr(request.data, "get") else {}
        try:
            out = svc.submit(self.token(request), data, request=request, ip=client_ip(request))
        except svc.LinkError as exc:
            log.info("location link submit rejected code=%s", exc.code)
            return _error(exc)
        except google_maps.GeoUnavailable:
            return geo_api.unavailable()
        return Response(out)


class PublicLinkPincodeView(_Public):
    """POST {token, pincode} -> {id, pincode, city, state} | 404 unknown_pincode | 410"""

    throttle_classes = DEFAULT_THROTTLES + [ProxyTokenThrottle, ProxyTokenDayThrottle, ProxyIPThrottle]

    def post(self, request):
        try:
            svc.resolve_token(self.token(request))
            return Response(svc.lookup_pincode(geo_api.param(request, "pincode")))
        except svc.LinkError as exc:
            return _error(exc)


class _PublicGeoMixin:
    """
    The client/geo/* helpers behind a link token: `near` is always the link's
    address (whatever the body says), the caller is anonymous.
    """

    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = DEFAULT_THROTTLES + [ProxyTokenThrottle, ProxyTokenDayThrottle, ProxyIPThrottle]
    client = True

    def get_permissions(self):
        return [AllowAny()]

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        self.link = svc.resolve_token(geo_api.param(request, "token").strip())

    def handle_exception(self, exc):
        if isinstance(exc, svc.LinkError):
            return _error(exc)
        return super().handle_exception(exc)

    def near_address(self, request):
        return self.link.address


def _public_geo(base):
    return type(f"PublicLink{base.__name__}", (_PublicGeoMixin, base), {})


PUBLIC_GEO_VIEWS = {
    "autocomplete": _public_geo(geo_api.GeoAutocompleteView),
    "place": _public_geo(geo_api.GeoPlaceView),
    "reverse": _public_geo(geo_api.GeoReverseView),
    "parse": _public_geo(geo_api.GeoParseView),
    "center": _public_geo(geo_api.GeoCenterView),
}

__all__ = [
    "LocationLinkCreateView", "LocationLinkStatusView", "LocationLinkUpdatesView",
    "PublicLinkView", "PublicLinkSubmitView", "PublicLinkPincodeView", "PUBLIC_GEO_VIEWS", "GeoError",
]
