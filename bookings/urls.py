# bookings/urls.py
from rest_framework.routers import DefaultRouter
from django.urls import path, include
from .views import BookingPublicDetailView
from bookings.apis.time_slots import TimeSlotListAPIView
from bookings.apis import phlebo_tracking as tracker
from bookings.apis import (
    BookingViewSet,
    BookingItemViewSet,
    BookingDocumentViewSet,
    BookingFastListViewSet,
    CartViewSet,
    CouponViewSet,
    CouponRedemptionViewSet,
    ClientBookingViewSet,
    ClientBookingDocumentViewSet,
    BookingActionTrackerCRMViewSet,
    DashboardAPIView,
    DashboardStaffOptionsAPIView,
    DashboardChartsAPIView,
    BookingBulkUpdateViewSet,
    CallConnectAPIView,
)
from bookings.apis.call_connect import CallConnectOptionsAPIView

# -----------------------------------------------------
# 🔹 Router registration for all API endpoints
# -----------------------------------------------------
router = DefaultRouter()

# Booking-related routes
router.register(r'bookings', BookingViewSet, basename='booking')
router.register(r'bookings-list', BookingFastListViewSet, basename='booking-list')
router.register(r'client/bookings', ClientBookingViewSet, basename='client-booking')
router.register(r'booking-items', BookingItemViewSet, basename='booking-item')
router.register(r'booking-documents', BookingDocumentViewSet, basename='booking-document')
router.register(r'client/booking-documents', ClientBookingDocumentViewSet, basename='client-booking-document')
router.register(
    r"booking-actions",
    BookingActionTrackerCRMViewSet,
    basename="crm-booking-actions"
)
router.register(
    r"bookings-bulk-update",
    BookingBulkUpdateViewSet,
    basename="booking-bulk-update",
)

# Cart & Coupon routes
router.register(r'carts', CartViewSet, basename='cart')
router.register(r'coupons', CouponViewSet, basename='coupon')
router.register(r'coupon-redemptions', CouponRedemptionViewSet, basename='coupon-redemption')


# -----------------------------------------------------
# 🔹 URL patterns
# -----------------------------------------------------
urlpatterns = [
    # Phlebo live tracker (PLAN_geo_phase2_phlebo_tracker.md). Before the router.
    path("crm/phlebo/tracking-status/", tracker.TrackingStatusView.as_view(), name="phlebo-tracking-status"),
    path("crm/phlebo/tracking-state/", tracker.TrackingStateView.as_view(), name="phlebo-tracking-state"),
    path("crm/phlebo/consent/", tracker.ConsentView.as_view(), name="phlebo-consent"),
    path("crm/phlebo/locations/", tracker.LocationUploadView.as_view(), name="phlebo-locations"),
    path("crm/phlebo/<int:phlebo_id>/trail/", tracker.TrailView.as_view(), name="phlebo-trail"),
    path("crm/phlebo/<int:phlebo_id>/stop-today/", tracker.StopTodayView.as_view(), name="phlebo-stop-today"),
    path("crm/phlebo-tracker/access/", tracker.TrackerAccessView.as_view(), name="phlebo-tracker-access"),
    path("crm/phlebo-tracker/", tracker.TrackerView.as_view(), name="phlebo-tracker"),
    path("crm/bookings/<uuid:pk>/map/", tracker.BookingMapView.as_view(), name="crm-booking-map"),
    path("crm/bookings/<uuid:pk>/address/", tracker.BookingAddressView.as_view(), name="crm-booking-address"),
    path('', include(router.urls)),
    path("calls/connect/", CallConnectAPIView.as_view()),
    path("calls/connect/options/", CallConnectOptionsAPIView.as_view()),
    # Public: active visit time slots for the CRM / website dropdowns
    path("time-slots/", TimeSlotListAPIView.as_view(), name="time-slots"),
    path(
        'crm/dashboard/',
        DashboardAPIView.as_view(),
        name='crm-dashboard'
    ),
    path(
        'crm/dashboard/charts/',
        DashboardChartsAPIView.as_view(),
        name='crm-dashboard-charts'
    ),
    path(
        'crm/dashboard/staff-options/',
        DashboardStaffOptionsAPIView.as_view(),
        name='crm-dashboard-staff-options'
    ),

    # Public booking details (no auth required)
    path(
        "booking-details/<uuid:booking_id>/",
        BookingPublicDetailView.as_view(),
        name="booking-public-view"
    ),
]
