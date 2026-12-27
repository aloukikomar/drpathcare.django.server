from rest_framework import viewsets, permissions,status
from rest_framework.decorators import action
from rest_framework.exceptions import MethodNotAllowed
from rest_framework.response import Response
from users.models import Address,Location
from users.serializers import AddressSerializer,LocationSerializer
from drpathcare.pagination import StandardResultsSetPagination
from users.permissions import IsStaffOnCRMRoute, IsStaffOrReadOnly
import csv
from io import TextIOWrapper
from rest_framework import filters 
from users.permissions import is_admin_user

class AddressViewSet(viewsets.ModelViewSet):
    # serializer reads location.* and user.* on every row
    queryset = Address.objects.select_related("user__role", "location", "geo_captured_by__role")
    serializer_class = AddressSerializer
    # /api/crm/addresses/ = staff only; /api/client/addresses/ = any login
    # (scoped to the caller's own addresses in get_queryset).
    permission_classes = [IsStaffOnCRMRoute]
    pagination_class = StandardResultsSetPagination
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ["user__first_name","line1","user__mobile"]
    ordering_fields = ["id","user__email", "user__mobile", "first_name","last_name","date_of_birth", "created_at"]


    def get_queryset(self):
        user = self.request.user
        customer_id = self.request.query_params.get("customer")
        qs = self.queryset

        # Detect whether the request came from CRM or CLIENT router
        is_crm_request = self.request.path.startswith("/api/crm/")

        # ------------------------------
        # CRM MODE — staff with full access
        # ------------------------------
        if is_crm_request:
            if customer_id:
                return qs.filter(user_id=customer_id)
            return qs

        # ------------------------------
        # CLIENT MODE — staff behaves like customer
        # ------------------------------
        return qs.filter(user=user)

    # /api/client/...: the record always belongs to the caller, whatever
    # user / user_id the request carries (the website sends its own id).
    def _client_owner(self):
        if self.request.path.startswith("/api/crm/"):
            return {}
        return {"user": self.request.user}

    def perform_create(self, serializer):
        extra = self._client_owner()
        if self.request.path.startswith("/api/crm/"):
            # Staff route (CRM / app): remember who created it, so they can pin
            # it before its first booking (PLAN_geo_location.md 3.2).
            extra["created_by"] = self.request.user
        serializer.save(**extra)

    def perform_update(self, serializer):
        serializer.save(**self._client_owner())

    # ------------------------------
    # Geo pin (PLAN_geo_location.md 3.2)
    #   POST   .../geo/  set / replace (customer own, stack staff, Admin)
    #   DELETE .../geo/  clear: Admin on /api/crm/ only; others 403; the
    #                    client route has no DELETE (405).
    # ------------------------------
    @action(detail=True, methods=["post", "delete"], url_path="geo")
    def geo(self, request, pk=None):
        from users.apis.geo import MSG_NOT_ALLOWED_CLEAR, handle_geo_clear, handle_geo_write, not_allowed
        is_crm = request.path.startswith("/api/crm/")
        if request.method == "DELETE":
            if not is_crm:
                raise MethodNotAllowed("DELETE")
            # Checked before the lookup: every non-Admin gets 403.
            if not is_admin_user(request.user):
                return not_allowed(MSG_NOT_ALLOWED_CLEAR)
            return handle_geo_clear(request, self.get_object())
        return handle_geo_write(request, self.get_object(), client_route=not is_crm)

    def get_throttles(self):
        if self.action == "geo":
            from users.apis.geo import WRITE_THROTTLES
            return [t() for t in WRITE_THROTTLES]
        return super().get_throttles()

    

class LocationViewSet(viewsets.ModelViewSet):
    queryset = Location.objects.all()
    serializer_class = LocationSerializer
    # Pincode master data. Reading /api/client/location/ (website, mobile and
    # CRM address forms): any login. /api/crm/location/ and every write
    # (incl. bulk-upload): staff only.
    permission_classes = [IsStaffOnCRMRoute, IsStaffOrReadOnly]
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ["pincode","city","state"]
    ordering_fields = ["pincode","city","state"]




    @action(detail=False, methods=["post"], url_path="bulk-upload")
    def bulk_upload(self, request):
        """
        Upload CSV with columns: pincode,district,statename
        Deduplicates by pincode before DB hit
        """
        file = request.FILES.get("file")
        if not file:
            return Response(
                {"error": "No file provided"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        decoded_file = TextIOWrapper(file.file, encoding="utf-8")
        reader = csv.DictReader(decoded_file)

        # -----------------------------
        # STEP 1: Deduplicate CSV rows
        # -----------------------------
        csv_map = {}  # pincode -> {city, state}

        for row in reader:
            pincode = (row.get("pincode") or "").strip()
            city = (row.get("district") or "").strip()
            state = (row.get("statename") or "").strip()

            if not pincode or not city or not state:
                continue  # skip invalid rows

            # last occurrence wins (fine for master data)
            csv_map[pincode] = {
                "city": city,
                "state": state,
            }

        if not csv_map:
            return Response(
                {"created": 0, "skipped_duplicates": 0},
                status=status.HTTP_200_OK,
            )

        # ----------------------------------
        # STEP 2: Fetch existing pincodes
        # ----------------------------------
        existing_pincodes = set(
            Location.objects.filter(
                pincode__in=csv_map.keys()
            ).values_list("pincode", flat=True)
        )

        # ----------------------------------
        # STEP 3: Prepare bulk create list
        # ----------------------------------
        to_create = []
        skipped = 0

        for pincode, data in csv_map.items():
            if pincode in existing_pincodes:
                skipped += 1
                continue

            to_create.append(
                Location(
                    pincode=pincode,
                    city=data["city"],
                    state=data["state"],
                    country="India",
                )
            )

        # ----------------------------------
        # STEP 4: Bulk insert
        # ----------------------------------
        Location.objects.bulk_create(to_create, batch_size=1000)

        return Response(
            {
                "created": len(to_create),
                "skipped_duplicates": skipped,
                "total_rows_processed": len(csv_map),
            },
            status=status.HTTP_201_CREATED,
        )