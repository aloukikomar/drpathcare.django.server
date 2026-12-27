from django.contrib import admin
from django.utils import timezone

from claude_connector.models import McpAuditLog, McpClient, McpToken


@admin.register(McpAuditLog)
class McpAuditLogAdmin(admin.ModelAdmin):
    list_display = ("created_at", "user", "tool", "status", "row_count", "duration_ms", "short_sql")
    list_filter = ("status", "tool", "created_at")
    search_fields = ("sql", "user__first_name", "user__last_name", "user__mobile")
    readonly_fields = [f.name for f in McpAuditLog._meta.fields]
    date_hierarchy = "created_at"

    @admin.display(description="SQL")
    def short_sql(self, obj):
        return (obj.sql or "")[:120]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(McpToken)
class McpTokenAdmin(admin.ModelAdmin):
    list_display = ("user", "client", "created_at", "last_used_at", "access_expires_at", "refresh_expires_at", "revoked_at")
    list_filter = ("revoked_at",)
    search_fields = ("user__first_name", "user__last_name", "user__mobile")
    readonly_fields = [f.name for f in McpToken._meta.fields]
    actions = ["revoke"]

    @admin.action(description="Revoke Claude access (disconnects immediately)")
    def revoke(self, request, queryset):
        n = queryset.filter(revoked_at__isnull=True).update(revoked_at=timezone.now())
        self.message_user(request, f"Revoked {n} connection(s).")

    def has_add_permission(self, request):
        return False


@admin.register(McpClient)
class McpClientAdmin(admin.ModelAdmin):
    list_display = ("client_name", "client_id", "created_at")
    readonly_fields = ("client_id", "client_name", "info", "created_at")

    def has_add_permission(self, request):
        return False
