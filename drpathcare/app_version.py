"""
GET /api/app/version/  (public) - lets the mobile CRM app know a newer build exists.

Set on the server in .env (restart gunicorn/runserver after changing):
  MOBILE_LATEST_VERSION_CODE  newest Android versionCode released (app shows "Update available")
  MOBILE_MIN_VERSION_CODE     oldest versionCode still allowed (older builds must update)
  MOBILE_UPDATE_URL           where the Update button goes (Play Store page or APK link)
Unset/0 = no prompt.
"""
import os

from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

DEFAULT_UPDATE_URL = "https://play.google.com/store/apps/details?id=app.rork.drpathcare_crm"


def _int_env(name: str) -> int:
    try:
        return max(0, int(os.getenv(name, "0").strip() or 0))
    except ValueError:
        return 0


class MobileAppVersionAPIView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        latest = _int_env("MOBILE_LATEST_VERSION_CODE")
        minimum = min(_int_env("MOBILE_MIN_VERSION_CODE"), latest) if latest else 0
        return Response({
            "latest_version_code": latest,
            "min_version_code": minimum,
            "update_url": os.getenv("MOBILE_UPDATE_URL", "").strip() or DEFAULT_UPDATE_URL,
        })
