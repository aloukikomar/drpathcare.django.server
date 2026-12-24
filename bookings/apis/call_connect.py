# notifications/apis/call_connect.py

import requests
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from rest_framework.exceptions import ValidationError

from django.conf import settings

from users.models import User
from bookings.models import Booking
from notifications.models import Enquiry
from notifications.utils.whatsapp_utils import send_whatsapp_template
from users.permissions import IsStaffUser
from users.utils import can_see_full_mobiles, mask_for


class CallConnectAPIView(APIView):
    permission_classes = [IsStaffUser]

    def post(self, request):
        call_type = request.data.get("call_type")

        if not call_type:
            raise ValidationError({"call_type": "This field is required"})

        from_number = request.user.mobile
        to_number = None
        to_owner = None  # whose number may be shown in full besides Admins (lead creator)

        # -------------------------
        # Resolve TO number
        # -------------------------
        if call_type == "booking":
            booking_id = request.data.get("booking_id")
            booking = Booking.objects.filter(id=booking_id).first()
            if not booking:
                raise ValidationError({"booking_id": "Invalid booking"})
            if not booking.is_active:
                raise ValidationError({"booking_id": "Booking is deactivated"})
            to_number = booking.user.mobile

        elif call_type == "enquiry":
            enquiry_id = request.data.get("enquiry_id")
            enquiry = Enquiry.objects.filter(id=enquiry_id).first()
            if not enquiry:
                raise ValidationError({"enquiry_id": "Invalid enquiry"})
            to_number = enquiry.mobile

        elif call_type == "lead":
            from leads.services import visible_leads_for
            lead_id = request.data.get("lead_id")
            lead = None
            if str(lead_id or "").isdigit():
                lead = visible_leads_for(request.user).filter(id=lead_id).first()
            if not lead:
                raise ValidationError({"lead_id": "Invalid lead"})
            to_number = lead.mobile
            to_owner = lead.created_by_id

        elif call_type == "customer":
            user_id = request.data.get("user_id")
            user = User.objects.filter(id=user_id).first()
            if not user:
                raise ValidationError({"user_id": "Invalid user"})
            to_number = user.mobile

        elif call_type == "old_data":
            # CRM OldLeads: the server looks up the legacy row's number.
            from users.models import OldData
            old_data_id = request.data.get("old_data_id")
            old = None
            if str(old_data_id or "").isdigit():
                old = OldData.objects.filter(id=old_data_id).first()
            if not old:
                raise ValidationError({"old_data_id": "Invalid old data"})
            to_number = old.mobile

        elif call_type == "customer-booking":
            booking_id = request.data.get("booking_id")
            booking = Booking.objects.filter(id=booking_id).first()
            if not booking:
                raise ValidationError({"booking_id": "Invalid booking"})
            if not booking.is_active:
                raise ValidationError({"booking_id": "Booking is deactivated"})
            to_number = booking.user.mobile
        elif call_type == "whatsapp":
            booking_id = request.data.get("booking_id")
            booking = Booking.objects.filter(id=booking_id).first()
            if not booking:
                raise ValidationError({"booking_id": "Invalid booking"})
            if not booking.is_active:
                raise ValidationError({"booking_id": "Booking is deactivated"})
            booking_user = booking.user
            send_whatsapp_template(user=booking_user,template_name="welcome")
            return Response(
                {
                    "success": True,
                    "call_type": call_type,
                    "from": from_number,
                    "to": mask_for(request, to_number),
                }
            )


        else:
            raise ValidationError({"call_type": "Invalid call_type"})

        if not from_number or not to_number:
            raise ValidationError("Mobile number missing")
        # -------------------------
        # Exotel API Call
        # -------------------------
        url = (
            f"https://{settings.EXOTEL_API_KEY}:{settings.EXOTEL_API_TOKEN}"
            f"@api.exotel.com/v1/Accounts/{settings.EXOTEL_ACCOUNT_SID}/Calls/connect"
        )

        payload = {
            "From": from_number,
            "To": to_number,
            "CallerId": settings.EXOTEL_CALLER_ID,
        }

        response = requests.post(url, data=payload, timeout=10)

        if response.status_code not in (200, 201):
            body = {"success": False, "message": "Call initiation failed"}
            # Raw Exotel text echoes both numbers: Admins only.
            if can_see_full_mobiles(request.user):
                body["exotel_response"] = response.text
            return Response(body, status=400)

        return Response(
            {
                "success": True,
                "call_type": call_type,
                "from": from_number,
                "to": mask_for(request, to_number, owner=to_owner),
            }
        )
