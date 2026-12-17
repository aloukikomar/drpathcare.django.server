"""
GET /api/app/version/?platform=android|ios&env=prod|dev  (public)

Lets the mobile CRM app know a newer build exists. Both params are optional and
default to android + prod (builds up to versionCode 21 send neither).
Values live in Django admin -> Content_Management -> Mobile app versions,
one row per platform + environment. No row / 0 = no prompt.
"""
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from content_management.models import MobileAppVersion as M


class MobileAppVersionAPIView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        platform = (request.query_params.get("platform") or M.PLATFORM_ANDROID).strip().lower()
        env = (request.query_params.get("env") or M.ENV_PROD).strip().lower()
        if platform not in dict(M.PLATFORMS) or env not in dict(M.ENVIRONMENTS):
            return Response(
                {"detail": f"platform must be one of {list(dict(M.PLATFORMS))}, "
                           f"env one of {list(dict(M.ENVIRONMENTS))}."},
                status=400,
            )

        row = M.objects.filter(platform=platform, environment=env).first()
        latest = row.latest_version_code if row else 0
        minimum = min(row.min_version_code, latest) if row else 0
        update_url = row.effective_update_url if row else M.DEFAULT_UPDATE_URLS.get(platform, "")
        return Response({
            "platform": platform,
            "env": env,
            "latest_version_code": latest,
            "min_version_code": minimum,
            "update_url": update_url,
        })
