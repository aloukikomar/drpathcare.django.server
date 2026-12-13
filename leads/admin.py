from django.contrib import admin

from .models import Lead, LeadActivity, LeadItem


class LeadItemInline(admin.TabularInline):
    model = LeadItem
    extra = 0
    raw_id_fields = ("lab_test", "package")


class LeadActivityInline(admin.TabularInline):
    model = LeadActivity
    extra = 0
    can_delete = False
    fields = ("created_at", "kind", "call_outcome", "notes", "from_status", "to_status",
              "follow_up_at", "user", "meta")
    readonly_fields = fields
    ordering = ("-created_at",)

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(Lead)
class LeadAdmin(admin.ModelAdmin):
    list_display = ("ref_id", "name", "mobile", "status", "assigned_to", "next_follow_up_at")
    list_filter = ("status", "source")
    search_fields = ("ref_id", "name", "mobile")
    raw_id_fields = ("customer", "enquiry", "assigned_to", "created_by", "location", "booking", "converted_by")
    readonly_fields = ("ref_id", "created_at", "updated_at", "last_activity_at")
    inlines = [LeadItemInline, LeadActivityInline]
