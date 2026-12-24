# bookings/apis.py
from django.db import transaction
from django.utils import timezone
from rest_framework import status, viewsets, permissions
from rest_framework.decorators import action
from rest_framework.exceptions import ParseError, UnsupportedMediaType, ValidationError
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response
from bookings.models import BookingActionTracker, BookingDocument
from bookings.serializers import BookingDocumentSerializer, PatientBookingDocumentSerializer
from bookings.utils.s3_utils import upload_to_s3
from users.permissions import IsAdminRole, IsStaffUser, is_admin_user

TRUTHY = ("1", "true", "yes")


def _doc_label(doc):
    return f"{doc.name} ({doc.doc_type or 'document'})"

class BookingDocumentViewSet(viewsets.ModelViewSet):
    queryset = BookingDocument.objects.all().select_related("booking", "uploaded_by", "deactivated_by").order_by("-created_at")
    serializer_class = BookingDocumentSerializer
    parser_classes = (MultiPartParser, FormParser)
    # Staff only (customers use /api/client/booking-documents/, scoped to
    # their own bookings). DELETE is an Admin-only SOFT delete (the row and
    # the S3 object stay); POST <id>/restore/ undoes it.
    permission_classes = [IsStaffUser]

    def get_permissions(self):
        if self.action in ("destroy", "restore"):
            return [IsAdminRole()]
        return super().get_permissions()

    def get_queryset(self):
        qs = super().get_queryset()
        admin = is_admin_user(self.request.user)
        if not admin:
            # Documents of Admin-deactivated bookings are hidden like the booking.
            qs = qs.filter(booking__is_active=True)
        # Removed (soft-deleted) documents: Admins see them with
        # ?include_inactive=1, and can always load one to restore it.
        include_inactive = (self.request.query_params.get("include_inactive") or "").lower() in TRUTHY
        if not (admin and (include_inactive or self.action in ("retrieve", "destroy", "restore"))):
            qs = qs.filter(is_active=True)
        booking_id = self.request.query_params.get("booking")
        if booking_id:
            qs = qs.filter(booking_id=booking_id)
            # ⛔ Hide invoice if payment not successful
            qs = qs.exclude(
                    booking__payment_status__in=["pending", "initiated", "failed", "refunded", "not_required"],
                    doc_type="invoice"
                )

        return qs

    def perform_create(self, serializer):
        booking = serializer.validated_data.get("booking")
        if booking is not None and not booking.is_active:
            raise ValidationError({"detail": "Booking is deactivated; restore it first."})
        file_obj = self.request.FILES.get("file")
        if not file_obj:
            raise ValidationError({"file": "File is required."})

        file_url = upload_to_s3(file_obj, prefix="booking_docs/")
        serializer.save(file_url=file_url, uploaded_by=self.request.user)

    def perform_update(self, serializer):
        if not serializer.instance.booking.is_active:
            raise ValidationError({"detail": "Booking is deactivated; restore it first."})
        serializer.save()

    def _reason(self, request):
        reason = request.query_params.get("reason")
        if reason is None:
            try:
                reason = request.data.get("reason")
            except (ParseError, UnsupportedMediaType, AttributeError):
                reason = None
        return str(reason or "").strip()

    def destroy(self, request, *args, **kwargs):
        """Soft delete (Admin): ?reason= optional. Never touches S3. 204."""
        doc = self.get_object()
        reason = self._reason(request)
        if doc.is_active:
            with transaction.atomic():
                BookingDocument.objects.filter(pk=doc.pk).update(
                    is_active=False,
                    deactivated_at=timezone.now(),
                    deactivated_by=request.user,
                    deactivation_reason=reason,
                )
                note = _doc_label(doc) + (f": {reason}" if reason else "")
                BookingActionTracker.objects.create(
                    booking_id=doc.booking_id, user=request.user,
                    action="document_deactivate", notes=note,
                )
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=["post"], url_path="restore",
            parser_classes=[JSONParser, FormParser, MultiPartParser])
    def restore(self, request, pk=None):
        """POST {reason} (optional). Admin only. Returns the document."""
        doc = self.get_object()
        if doc.is_active:
            raise ValidationError({"detail": "Document is already active."})
        reason = self._reason(request)
        with transaction.atomic():
            BookingDocument.objects.filter(pk=doc.pk).update(
                is_active=True, deactivated_at=None, deactivated_by=None, deactivation_reason="",
            )
            BookingActionTracker.objects.create(
                booking_id=doc.booking_id, user=request.user, action="document_restore",
                notes=_doc_label(doc) + (f": {reason}" if reason else ""),
            )
        doc = BookingDocument.objects.select_related("booking", "uploaded_by").get(pk=doc.pk)
        return Response(self.get_serializer(doc).data)


class ClientBookingDocumentViewSet(viewsets.ReadOnlyModelViewSet):
    """
    CLIENT API (read-only — POST/PUT/PATCH/DELETE get a 405 from
    ReadOnlyModelViewSet; staff upload via BookingDocumentViewSet):
    - GET /api/client/booking-documents/          → list user's documents
    - GET /api/client/booking-documents/<id>/     → retrieve single document
    """

    # Patient-facing: hides which staff member uploaded each file.
    serializer_class = PatientBookingDocumentSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        user = self.request.user
        booking_id = self.request.query_params.get("booking")

        qs = BookingDocument.objects.filter(
            booking__user=user,
            is_active=True,
            booking__is_active=True,
        ).select_related("booking").order_by("-created_at")

        # ⛔ Hide invoice if payment not successful
        qs = qs.exclude(
                booking__payment_status__in=["pending", "initiated", "failed", "refunded", "not_required"],
                doc_type="invoice"
            )

        if booking_id:
            qs = qs.filter(booking_id=booking_id)

        return qs
