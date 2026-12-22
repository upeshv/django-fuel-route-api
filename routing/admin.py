from django.contrib import admin

from routing.models import FuelStation


@admin.register(FuelStation)
class FuelStationAdmin(admin.ModelAdmin):
    list_display = ("opis_id", "name", "city", "state", "retail_price", "coord_precision")
    list_filter = ("coord_precision", "state")
    search_fields = ("opis_id", "name", "city", "state", "address")
    readonly_fields = ("created_at", "updated_at")
    ordering = ("retail_price", "opis_id")