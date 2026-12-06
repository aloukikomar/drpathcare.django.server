"""
API rate limiting (applied to every DRF endpoint via REST_FRAMEWORK
DEFAULT_THROTTLE_CLASSES; rates live in DEFAULT_THROTTLE_RATES).

Who is counted separately:
- Logged-in users  -> per user account (user id), never shared between users.
- Anonymous callers -> per client IP (public website, enquiry form, etc.).
- Login endpoints  -> per mobile number (users/throttles.py) AND per IP
  (LoginIPThrottle), so many different people logging in is fine, but one
  number or one device hammering login is not.

Plain Django views (Razorpay webhook, payment confirmation page) are not DRF
views and are not throttled here.

Counters live in Django's default cache (see CACHES in settings: a file-based
cache shared by all worker processes on the server).
"""
import ipaddress

from rest_framework.throttling import AnonRateThrottle, SimpleRateThrottle, UserRateThrottle


def has_real_client_ip(request) -> bool:
    """
    False when the request reached Django straight from the local reverse proxy
    (nginx) without an X-Forwarded-For header. In that case every visitor would
    appear as the proxy's own IP, so per-IP limits would be shared by the whole
    website — we skip them instead of throttling everyone together.
    (Production nginx currently doesn't send X-Forwarded-Proto, so it likely
    doesn't send X-Forwarded-For either; once it does, per-IP limits apply.)
    """
    if request.META.get("HTTP_X_FORWARDED_FOR"):
        return True
    try:
        addr = ipaddress.ip_address(request.META.get("REMOTE_ADDR", ""))
    except ValueError:
        return False
    return not (addr.is_loopback or addr.is_private)


class _AuthenticatedOnly(UserRateThrottle):
    """Per-user throttle that ignores anonymous requests (they get the anon throttles)."""

    def get_cache_key(self, request, view):
        if not (request.user and request.user.is_authenticated):
            return None
        return self.cache_format % {"scope": self.scope, "ident": request.user.pk}


class UserBurstThrottle(_AuthenticatedOnly):
    scope = "user_burst"


class UserSustainedThrottle(_AuthenticatedOnly):
    scope = "user_sustained"


class _AnonPerIP(AnonRateThrottle):
    def get_cache_key(self, request, view):
        if not has_real_client_ip(request):
            return None
        return super().get_cache_key(request, view)


class AnonBurstThrottle(_AnonPerIP):
    scope = "anon_burst"


class AnonSustainedThrottle(_AnonPerIP):
    scope = "anon_sustained"


class LoginIPThrottle(SimpleRateThrottle):
    """Per-IP cap on login endpoints (on top of the per-mobile limits)."""

    scope = "login_ip"

    def get_cache_key(self, request, view):
        if not has_real_client_ip(request):
            return None  # per-mobile limits still apply
        return self.cache_format % {"scope": self.scope, "ident": self.get_ident(request)}
