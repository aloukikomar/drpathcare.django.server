from django.db import models
from django.conf import settings
from django.db.models import Q

# -----------------------------
# Address Model
# -----------------------------

# Where a saved pin came from (PLAN_geo_location.md 2.5). Always decided by
# the server (users.services.geo.decide_source), never sent by a client.
GEO_SOURCE_CHOICES = [
    ("customer_device", "Customer's phone/computer"),
    ("phlebo_device", "Phlebo at the door"),
    ("staff_device", "Staff device"),
    ("map_pin", "Picked on map"),
    ("map_link", "Shared map link"),
    ("coordinates", "Typed coordinates"),
    ("address_search", "Found by address search"),
]


class Address(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="addresses")
    line1 = models.CharField(max_length=255)
    line2 = models.CharField(max_length=255, blank=True, null=True)
    location = models.ForeignKey('Location', on_delete=models.PROTECT, related_name="addresses",blank=True, null=True)
    is_default = models.BooleanField(default=False)

    # Geo pin (PLAN_geo_location.md 2.1). Every column is nullable or has a
    # DB default, so code without these fields can still insert rows. Written
    # only by users.services.geo (read-only in AddressSerializer).
    latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    geo_accuracy_m = models.PositiveIntegerField(null=True, blank=True)
    geo_source = models.CharField(max_length=20, blank=True, default="", db_default="", choices=GEO_SOURCE_CHOICES)
    geo_captured_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    geo_captured_at = models.DateTimeField(null=True, blank=True)
    # Address text / pincode changed after the pin was saved (Q-1).
    geo_stale = models.BooleanField(default=False, db_default=False)
    # Google place ID of a search pin (source address_search), kept so the
    # pin can be re-derived (Q5); "" for every other source. Never serialized.
    geo_place_id = models.CharField(max_length=255, blank=True, default="", db_default="")
    # Staff member who created the address on a CRM / app route (null for
    # customer-created and older addresses). Lets the creator pin it before
    # its first booking (users.services.geo). Never serialized.
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    # Ask-geolocation link (PLAN_ask_geolocation.md A2). Both have a DB
    # default / are nullable, so older code can still insert addresses.
    landmark = models.CharField(max_length=150, blank=True, default="", db_default="")
    # Last time the customer saved this address through a location link
    # (read-only; written by users.services.location_links).
    customer_link_updated_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(latitude__isnull=True, longitude__isnull=True)
                    | Q(
                        latitude__isnull=False, longitude__isnull=False,
                        latitude__gte=-90, latitude__lte=90,
                        longitude__gte=-180, longitude__lte=180,
                    )
                ),
                name="address_geo_pair_in_range",
            ),
        ]

    def __str__(self):
        return f"{self.line1}, {self.location}"

    @property
    def has_geo(self) -> bool:
        return self.latitude is not None and self.longitude is not None


class AddressGeoEvent(models.Model):
    """Audit trail of every pin change (PLAN_geo_location.md 2.2)."""

    ACTION_CHOICES = [
        ("set", "Set"),
        ("replace", "Replaced"),
        ("stale", "Address changed after the pin was saved"),
        ("clear", "Removed (Admin)"),
        # The customer kept the saved pin on the location-link page.
        ("confirm", "Confirmed by customer"),
    ]

    address = models.ForeignKey(Address, on_delete=models.CASCADE, related_name="geo_events")
    booking = models.ForeignKey(
        "bookings.Booking", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    action = models.CharField(max_length=10, choices=ACTION_CHOICES)
    latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    accuracy_m = models.PositiveIntegerField(null=True, blank=True)
    source = models.CharField(max_length=20, blank=True, default="", db_default="")
    prev_latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    prev_longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    distance_from_prev_m = models.PositiveIntegerField(null=True, blank=True)
    by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.action} on address {self.address_id}"


class Location(models.Model):
    pincode = models.CharField(max_length=10, unique=True)
    city = models.CharField(max_length=100)
    state = models.CharField(max_length=100)
    country = models.CharField(max_length=50, default="India")

    def __str__(self):
        return f"{self.city}, {self.state} - {self.pincode}"
