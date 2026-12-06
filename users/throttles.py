from rest_framework.throttling import SimpleRateThrottle


class MobileRateThrottle(SimpleRateThrottle):
    """
    Rate-limits by the `mobile` field in the request body rather than by
    IP, since these are public, unauthenticated auth endpoints (OTP
    send/verify, MPIN) where the thing worth protecting is a given phone
    number, not a given network address.
    """

    def get_cache_key(self, request, view):
        mobile = request.data.get("mobile")
        if not mobile:
            return None
        return self.cache_format % {"scope": self.scope, "ident": mobile}


class OTPSendThrottle(MobileRateThrottle):
    scope = "otp_send"


class OTPVerifyThrottle(MobileRateThrottle):
    scope = "otp_verify"


class MPINVerifyThrottle(MobileRateThrottle):
    scope = "mpin_verify"
