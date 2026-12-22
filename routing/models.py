from decimal import Decimal

from django.db import models
from django.db.models import Q


class FuelStation(models.Model):
    class CoordPrecision(models.TextChoices):
        CITY_CENTROID = "city_centroid", "City centroid"
        ADDRESS_GEOCODED = "address_geocoded", "Address geocoded"
        UNRESOLVED = "unresolved", "Unresolved"

    opis_id = models.PositiveIntegerField(unique=True)
    name = models.CharField(max_length=255)
    address = models.CharField(max_length=255)
    city = models.CharField(max_length=120)
    state = models.CharField(max_length=2, db_index=True)
    rack_id = models.PositiveIntegerField()
    retail_price = models.DecimalField(max_digits=10, decimal_places=6, db_index=True)

    latitude = models.FloatField(null=True, blank=True)
    longitude = models.FloatField(null=True, blank=True)
    coord_precision = models.CharField(
        max_length=32,
        choices=CoordPrecision.choices,
        default=CoordPrecision.UNRESOLVED,
        db_index=True,
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "fuel_stations"
        ordering = ["retail_price", "opis_id"]
        indexes = [
            models.Index(fields=["city", "state"], name="idx_station_city_state"),
            models.Index(fields=["latitude", "longitude"], name="idx_station_lat_lon"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(retail_price__gt=Decimal("0")),
                name="chk_station_price_positive",
            ),
            models.CheckConstraint(
                condition=(
                    Q(latitude__isnull=True, longitude__isnull=True)
                    | Q(
                        latitude__isnull=False,
                        longitude__isnull=False,
                        latitude__gte=-90.0,
                        latitude__lte=90.0,
                        longitude__gte=-180.0,
                        longitude__lte=180.0,
                    )
                ),
                name="chk_station_coords_valid_pair",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.name} ({self.city}, {self.state}) - ${self.retail_price}/gal"