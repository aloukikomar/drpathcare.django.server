from django.contrib import admin
from .models import Booking, BookingItem, BookingActionTracker, Cart, CartItem, Coupon, CouponRedemption, TimeSlot

class BookingItemInline(admin.TabularInline):
    model = BookingItem
    extra = 0
    readonly_fields = ("base_price", "offer_price", "created_at", "updated_at")
    fields = ("patient", "lab_test", "profile", "package", "base_price", "offer_price", "created_at")

class BookingActionInline(admin.TabularInline):
    model = BookingActionTracker
    extra = 0
    readonly_fields = (
        "user", "action", "notes",
        "from_status", "to_status", "from_payment_status", "to_payment_status",
        "created_at",
    )

@admin.register(Booking)
class BookingAdmin(admin.ModelAdmin):
    list_display = ("id", "user", "status", "payment_status", "final_amount", "created_at")
    search_fields = ("id", "user__email")
    list_filter = ("status", "payment_status", "created_at")
    inlines = [BookingItemInline, BookingActionInline]

@admin.register(BookingItem)
class BookingItemAdmin(admin.ModelAdmin):
    list_display = ("id", "booking", "patient", "lab_test", "profile", "package", "base_price", "offer_price")
    search_fields = ("booking__id", "patient__first_name", "lab_test__name")

@admin.register(BookingActionTracker)
class BookingActionAdmin(admin.ModelAdmin):
    list_display = (
        "id", "booking", "user", "action",
        "from_status", "to_status", "from_payment_status", "to_payment_status",
        "created_at",
    )
    search_fields = ("booking__id", "user__email", "action")
    list_filter = ("action",)


@admin.register(Cart)
class CartAdmin(admin.ModelAdmin):
    list_display = ("id", "user", "total_items_display", "total_price_display", "created_at", "updated_at")
    search_fields = ("user__email", "user__mobile")
    readonly_fields = ("created_at", "updated_at")

    def total_items_display(self, obj):
        return obj.items.count()
    total_items_display.short_description = "Items"

    def total_price_display(self, obj):
        return f"₹{obj.total_price:.2f}"
    total_price_display.short_description = "Total Price"


@admin.register(CartItem)
class CartItemAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "cart",
        "product_name",
        "product_type",
        "base_price",
        "offer_price",
        "created_at",
    )
    list_filter = ("product_type",)
    search_fields = ("cart__user__mobile", "product_name", "product_type")
    readonly_fields = ("created_at",)

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        return qs.select_related("cart", "cart__user")

@admin.register(Coupon)
class CouponAdmin(admin.ModelAdmin):
    list_display = ("code", "discount_type", "discount_value", "active", "valid_from", "valid_to")
    search_fields = ("code",)
    list_filter = ("discount_type", "active")

@admin.register(CouponRedemption)
class CouponRedemptionAdmin(admin.ModelAdmin):
    list_display = ("coupon", "user", "booking", "used_at")
    search_fields = ("coupon__code", "user__email", "booking__id")


@admin.register(TimeSlot)
class TimeSlotAdmin(admin.ModelAdmin):
    """
    Bookings store the slot label as text, so a slot is never edited or
    deleted once created. To change a slot, add a new one and deactivate the
    old one. Switch a whole set (filter by duration) with the actions.
    """
    list_display = ("label", "start_time", "end_time", "duration_minutes", "is_active", "sort_order")
    list_editable = ("is_active", "sort_order")
    list_filter = ("duration_minutes", "is_active")
    search_fields = ("label",)
    actions = ("activate_selected", "deactivate_selected")
    fieldsets = (
        (None, {
            "fields": ("label", "start_time", "end_time", "duration_minutes", "is_active", "sort_order"),
            "description": "To change a slot, add a new one and deactivate the old one.",
        }),
    )

    def get_readonly_fields(self, request, obj=None):
        if obj is not None and obj.pk:
            return ("label", "start_time", "end_time", "duration_minutes")
        return ("duration_minutes",)

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.action(description="Activate selected")
    def activate_selected(self, request, queryset):
        n = queryset.update(is_active=True)
        self.message_user(request, f"{n} slot(s) activated.")

    @admin.action(description="Deactivate selected")
    def deactivate_selected(self, request, queryset):
        n = queryset.update(is_active=False)
        self.message_user(request, f"{n} slot(s) deactivated.")


# Phlebo live tracker: emergency off switch without a deploy (plan section 9)
# and read-only audit / attendance records. No coordinates are listed here.
from .models import PhleboTrackingSwitch, PhleboTrackingSession, PhleboViewLog, PhleboTrackingOverride  # noqa: E402


@admin.register(PhleboTrackingSwitch)
class PhleboTrackingSwitchAdmin(admin.ModelAdmin):
    list_display = ("__str__", "force_off", "note", "updated_at")


@admin.register(PhleboTrackingSession)
class PhleboTrackingSessionAdmin(admin.ModelAdmin):
    list_display = ("phlebo", "started_at", "ended_at", "start_trigger", "end_reason", "app_version")
    list_filter = ("end_reason", "start_trigger")
    readonly_fields = [f.name for f in PhleboTrackingSession._meta.fields]


@admin.register(PhleboViewLog)
class PhleboViewLogAdmin(admin.ModelAdmin):
    list_display = ("at", "viewer", "kind", "phlebo", "booking")
    list_filter = ("kind",)
    readonly_fields = [f.name for f in PhleboViewLog._meta.fields]


@admin.register(PhleboTrackingOverride)
class PhleboTrackingOverrideAdmin(admin.ModelAdmin):
    list_display = ("phlebo", "date", "stopped_by", "at", "cleared_at", "cleared_by")
