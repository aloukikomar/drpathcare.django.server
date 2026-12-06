from django.db import models
from django.conf import settings
import uuid
from datetime import timedelta
from django.utils import timezone

class OTP(models.Model):
    MAX_ATTEMPTS = 5

    mobile = models.CharField(max_length=15, db_index=True,null=True,blank=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="otps",null=True,blank=True)
    code = models.CharField(max_length=6)
    attempts = models.PositiveSmallIntegerField(db_default=0)
    is_used = models.BooleanField(db_default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()

    def is_expired(self):
        return timezone.now() > self.expires_at

    def save(self, *args, **kwargs):
        if not self.expires_at:
            self.expires_at = timezone.now() + timedelta(minutes=5)  # OTP valid 5 min
        super().save(*args, **kwargs)

    @classmethod
    def verify(cls, mobile, code):
        """
        Checks `code` against the latest unused OTP for `mobile`, capping
        attempts at MAX_ATTEMPTS to stop brute-forcing the 4-digit code.
        Returns (otp, error_message) — otp is the matched, now-consumed
        OTP on success, or None with error_message set on failure.
        """
        otp = (
            cls.objects.filter(mobile=mobile, is_used=False)
            .order_by("-created_at")
            .first()
        )

        if not otp or otp.is_expired():
            return None, "Invalid or expired OTP"

        if otp.attempts >= cls.MAX_ATTEMPTS:
            return None, "Too many incorrect attempts. Please request a new OTP."

        if otp.code != code:
            otp.attempts += 1
            otp.save(update_fields=["attempts"])
            return None, "Invalid or expired OTP"

        otp.is_used = True
        otp.save(update_fields=["is_used"])
        return otp, None