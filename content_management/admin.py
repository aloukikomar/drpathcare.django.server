from django.contrib import admin
from .models import ContentManager, MobileAppVersion


@admin.register(ContentManager)
class ContentManagerAdmin(admin.ModelAdmin):
    list_display = ("id", "title", "media_type", "created_at")
    search_fields = ("title", "description")
    list_filter = ("media_type", "created_at")

@admin.register(MobileAppVersion)
class MobileAppVersionAdmin(admin.ModelAdmin):
    list_display = ("platform", "environment", "latest_version_code", "min_version_code",
                    "update_url", "updated_at")
    list_editable = ("latest_version_code", "min_version_code")
    list_filter = ("platform", "environment")
    readonly_fields = ("updated_at",)
