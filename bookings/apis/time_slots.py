from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from bookings.models import TimeSlot


class TimeSlotListAPIView(APIView):
    """
    GET /api/time-slots/  (public)

    Active slots in display order, as a plain array:
    [{"id", "label", "start_time": "HH:MM", "end_time": "HH:MM"}].
    No authentication classes, so an expired/invalid bearer token can't 401.
    """
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        return Response([
            {
                "id": s.id,
                "label": s.label,
                "start_time": s.start_time.strftime("%H:%M"),
                "end_time": s.end_time.strftime("%H:%M"),
            }
            for s in TimeSlot.objects.filter(is_active=True).order_by("sort_order", "start_time")
        ])
