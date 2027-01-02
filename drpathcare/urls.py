from django.contrib import admin
from django.urls import path, include

from drpathcare.app_version import MobileAppVersionAPIView
from content_management.google_reviews import GoogleReviewsAPIView

urlpatterns = [
    path('admin/', admin.site.urls),
    path('api/app/version/', MobileAppVersionAPIView.as_view(), name='mobile-app-version'),
    path('api/public/google-reviews/', GoogleReviewsAPIView.as_view(), name='google-reviews'),

    # Users app
    path('api/', include('users.urls')),  # includes users, roles, patients, addresses, OTP login
    path("api/", include("content_management.urls")), #s3 content
    path("api/", include("lab.urls")),
    path("api/", include("notifications.urls")),
    path('api/', include('bookings.urls')),
    path("api/", include("payments.urls")),
    path("api/", include("leads.urls")),
]