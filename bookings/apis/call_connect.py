# notifications/apis/call_connect.py

import requests
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from rest_framework.exceptions import ValidationError

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError

from users.models import User
from bookings.models import Booking
from notifications.models import Enquiry
from notifications.utils.whatsapp_utils import send_whatsapp_template
from users.permissions import IsStaffUser
from users.utils import can_see_full_mobiles, mask_for


VIA_TL_ROLE = "Team Lead"
VIA_TL_ERROR = "No team lead with a phone is set for you"


def team_lead_for(user):
    """
    "Call via TL" (PLAN_call_via_tl.md): the caller's direct parent, only when
    it is active, has role exactly "Team Lead" and has a mobile. Never another
    role, never further up the tree.
    """
    parent_id = getattr(user, "parent_id", None)
    if not parent_id:
        return None
    tl = User.objects.select_related("role").filter(pk=parent_id).first()
    if tl is None or not tl.is_active or not tl.role or tl.role.name != VIA_TL_ROLE:
        return None
    if not (tl.mobile or "").strip():
        return None
    return tl


# ---------------------------------------------------------------------------
# Who may be called: the same visibility as each record's own CRM list
# (PLAN_call_via_tl.md "Access"). A record outside it answers exactly like a
# nonexistent id, so ids aren't confirmed.
# ---------------------------------------------------------------------------
def callable_bookings(user):
    """Bookings list / app scope: own + team (assigned_users), view_all roles all.
    Active and inactive (an inactive one still answers "deactivated")."""
    qs = Booking.objects.select_related("user")
    ids = user.get_assigned_users
    if ids is None:
        return qs
    Through = Booking.assigned_users.through
    return qs.filter(id__in=Through.objects.filter(user_id__in=ids).values("booking_id"))


def callable_customers(user):
    """Customers list: any staff sees every active customer. Only an Admin may
    call any user (staff included) through call_type "customer"."""
    from users.permissions import is_admin_user
    if is_admin_user(user):
        return User.objects.all()
    return User.objects.filter(role__isnull=True, is_active=True)


def callable_enquiries(user):
    """Enquiry list: Admin all, everyone else the enquiries assigned to them."""
    qs = Enquiry.objects.all()
    if not user.role or user.role.name != "Admin":
        qs = qs.filter(agent=user)
    return qs


def callable_old_data(user):
    """OldLeads list: any staff (unrestricted at list level today)."""
    from users.models import OldData
    return OldData.objects.all()


def _booking_for(request):
    booking_id = request.data.get("booking_id")
    booking = None
    try:
        booking = callable_bookings(request.user).filter(id=booking_id).first()
    except (ValueError, DjangoValidationError):
        booking = None
    if not booking:
        raise ValidationError({"booking_id": "Invalid booking"})
    if not booking.is_active:
        raise ValidationError({"booking_id": "Booking is deactivated"})
    return booking


class CallConnectOptionsAPIView(APIView):
    """GET /api/calls/connect/options/ -> {via_tl: {available, name, role}}"""

    permission_classes = [IsStaffUser]

    def get(self, request):
        tl = team_lead_for(request.user)
        resp = Response({"via_tl": {
            "available": tl is not None,
            "name": (tl.full_name or "").strip() if tl else None,
            "role": VIA_TL_ROLE if tl else None,
        }})
        # Per-user answer: never cached (a user switch in one browser).
        resp["Cache-Control"] = "no-store"
        resp["Vary"] = "Authorization"
        return resp


class CallConnectAPIView(APIView):
    permission_classes = [IsStaffUser]

    def post(self, request):
        call_type = request.data.get("call_type")

        if not call_type:
            raise ValidationError({"call_type": "This field is required"})

        from_number = request.user.mobile
        via = str(request.data.get("via") or "").strip().lower()
        if via and via != "tl":
            raise ValidationError({"via": "Unknown option"})
        via_tl = None
        if via == "tl" and call_type != "whatsapp":  # no effect on WhatsApp
            via_tl = team_lead_for(request.user)
            if via_tl is None:
                raise ValidationError({"via": VIA_TL_ERROR})
            from_number = via_tl.mobile
        to_number = None
        to_owner = None  # whose number may be shown in full besides Admins (lead creator)

        # -------------------------
        # Resolve TO number
        # -------------------------
        if call_type == "booking":
            booking = _booking_for(request)
            to_number = booking.user.mobile

        elif call_type == "enquiry":
            enquiry_id = request.data.get("enquiry_id")
            enquiry = None
            if str(enquiry_id or "").isdigit():
                enquiry = callable_enquiries(request.user).filter(id=enquiry_id).first()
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
            user = None
            if str(user_id or "").isdigit():
                user = callable_customers(request.user).filter(id=user_id).first()
            if not user:
                raise ValidationError({"user_id": "Invalid user"})
            to_number = user.mobile

        elif call_type == "old_data":
            # CRM OldLeads: the server looks up the legacy row's number.
            old_data_id = request.data.get("old_data_id")
            old = None
            if str(old_data_id or "").isdigit():
                old = callable_old_data(request.user).filter(id=old_data_id).first()
            if not old:
                raise ValidationError({"old_data_id": "Invalid old data"})
            to_number = old.mobile

        elif call_type == "customer-booking":
            booking = _booking_for(request)
            to_number = booking.user.mobile
        elif call_type == "whatsapp":
            booking = _booking_for(request)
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

        try:
            response = requests.post(url, data=payload, timeout=10)
        except requests.RequestException:
            # Connection error / timeout: JSON, not a 500 HTML page.
            return Response({"success": False, "message": "Call service unavailable"}, status=502)

        if response.status_code not in (200, 201):
            body = {"success": False, "message": "Call initiation failed"}
            # Raw Exotel text echoes both numbers: Admins only.
            if can_see_full_mobiles(request.user):
                body["exotel_response"] = response.text
            return Response(body, status=400)

        body = {
            "success": True,
            "call_type": call_type,
            "from": from_number,
            "to": mask_for(request, to_number, owner=to_owner),
        }
        if via_tl is not None:
            # The TL's number follows the masking rules (full for Admins only).
            body["from"] = mask_for(request, via_tl.mobile)
            body["via"] = "tl"
            body["via_name"] = (via_tl.full_name or "").strip()
        return Response(body)
