# urls.py
from django.urls import path, include
from rest_framework.routers import DefaultRouter
from rest_framework_simplejwt.views import TokenRefreshView
from users.apis.geo import (
    BookingGeoView,
    GeoAutocompleteView,
    GeoCenterView,
    GeoConfigView,
    GeoParseView,
    GeoPlaceView,
    GeoReverseView,
    GeoSearchView,
)
from users.apis.location_links import (
    PUBLIC_GEO_VIEWS,
    LocationLinkCreateView,
    LocationLinkStatusView,
    LocationLinkUpdatesView,
    PublicLinkPincodeView,
    PublicLinkSubmitView,
    PublicLinkView,
)
from users.apis import (
    UserViewSet,
    RoleViewSet,
    PatientViewSet,
    AddressViewSet,
    SendOTPView,
    VerifyOTPView,
    LocationViewSet,
    VerifyCustomerOTPView,
    ClientMeAPIView,
    VerifyMPINView,
    OldDataViewSet,
)

# -----------------------------
# CRM Router
# -----------------------------
crm_router = DefaultRouter()
crm_router.register(r"users", UserViewSet, basename="crm-user")
crm_router.register(r"roles", RoleViewSet, basename="crm-role")
crm_router.register(r"patients", PatientViewSet, basename="crm-patient")
crm_router.register(r"addresses", AddressViewSet, basename="crm-address")
crm_router.register(r"location", LocationViewSet, basename="crm-location")
crm_router.register(r"old-data", OldDataViewSet, basename="crm-old-data")

# -----------------------------
# Client Router
# -----------------------------
client_router = DefaultRouter()
client_router.register(r"patients", PatientViewSet, basename="client-patient")
client_router.register(r"addresses", AddressViewSet, basename="client-address")
client_router.register(r"location", LocationViewSet, basename="location")

# Geo helpers, mounted twice: crm/geo/... (staff) and client/geo/... (any login).
def _geo_helper_urls(prefix, client):
    name = "client" if client else "crm"
    return [
        path(f"{prefix}geo/parse/", GeoParseView.as_view(client=client), name=f"{name}-geo-parse"),
        path(f"{prefix}geo/search/", GeoSearchView.as_view(client=client), name=f"{name}-geo-search"),
        path(f"{prefix}geo/autocomplete/", GeoAutocompleteView.as_view(client=client), name=f"{name}-geo-autocomplete"),
        path(f"{prefix}geo/place/", GeoPlaceView.as_view(client=client), name=f"{name}-geo-place"),
        path(f"{prefix}geo/reverse/", GeoReverseView.as_view(client=client), name=f"{name}-geo-reverse"),
        path(f"{prefix}geo/center/", GeoCenterView.as_view(client=client), name=f"{name}-geo-center"),
    ]


urlpatterns = [
    # Geo (PLAN_geo_location.md 3.2 - 3.6). Before the routers so crm/bookings/
    # never reaches the CRM router.
    path("geo/config/", GeoConfigView.as_view(), name="geo-config"),
    path("crm/bookings/<uuid:pk>/geo/", BookingGeoView.as_view(), name="crm-booking-geo"),
    *_geo_helper_urls("crm/", client=False),
    *_geo_helper_urls("client/", client=True),

    # "Ask geolocation" links (PLAN_ask_geolocation.md A4). Before the CRM
    # router. Public routes take the token in the JSON body, never the URL.
    path("crm/location-links/", LocationLinkCreateView.as_view(), name="crm-location-link-create"),
    path("crm/location-links/status/", LocationLinkStatusView.as_view(), name="crm-location-link-status"),
    path("crm/location-links/updates/", LocationLinkUpdatesView.as_view(), name="crm-location-link-updates"),
    path("public/location-link/view/", PublicLinkView.as_view(), name="public-location-link-view"),
    path("public/location-link/submit/", PublicLinkSubmitView.as_view(), name="public-location-link-submit"),
    path("public/location-link/pincode/", PublicLinkPincodeView.as_view(), name="public-location-link-pincode"),
    *[
        path(f"public/location-link/geo/{op}/", view.as_view(), name=f"public-location-link-geo-{op}")
        for op, view in PUBLIC_GEO_VIEWS.items()
    ],

    # CRM endpoints
    path("crm/", include(crm_router.urls)),

    # Client viewset endpoints
    path("client/", include(client_router.urls)),

    # Client me endpoint (APIView — cannot go in router)
    path("client/me/", ClientMeAPIView.as_view(), name="client-me"),

    # Auth endpoints
    path("auth/send-otp/", SendOTPView.as_view(), name="send-otp"),
    path("auth/verify-otp/", VerifyOTPView.as_view(), name="verify-otp"),
    path("auth/verify-mpin/", VerifyMPINView.as_view(), name="verify-mpin"),
    path("auth/verify-customer-otp/", VerifyCustomerOTPView.as_view(), name="verify-customer-otp"),
    path("auth/token/refresh/", TokenRefreshView.as_view(), name="token-refresh"),
]
