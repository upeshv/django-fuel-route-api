import csv
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from routing.models import FuelStation
from routing.services.city_data import (
    US_STATE_CODES,
    clean_text,
    load_city_index,
    lookup_city_coords,
)

PRICE_QUANTIZER = Decimal("0.000001")
MAX_PRICE = Decimal("9999.999999")
MAX_NAME_LEN = FuelStation._meta.get_field("name").max_length
MAX_ADDRESS_LEN = FuelStation._meta.get_field("address").max_length
MAX_CITY_LEN = FuelStation._meta.get_field("city").max_length
REQUIRED_COLUMNS = {
    "OPIS Truckstop ID",
    "Truckstop Name",
    "Address",
    "City",
    "State",
    "Rack ID",
    "Retail Price",
}


class Command(BaseCommand):
    help = "Clean, deduplicate, geocode (via local US cities CSV), and load fuel stations."

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--fuel-csv",
            type=Path,
            default=Path(settings.FUEL_PRICES_CSV),
            help="Path to the fuel prices CSV.",
        )
        parser.add_argument(
            "--cities-csv",
            type=Path,
            default=Path(settings.US_CITIES_CSV),
            help="Path to the offline US cities coordinates CSV/TSV.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Parse and print summary stats without writing to the database.",
        )
        parser.add_argument(
            "--allow-missing-coords",
            action="store_true",
            help="Load stations as unresolved when the cities file is missing.",
        )

    def handle(self, *args, **options) -> None:
        fuel_csv: Path = options["fuel_csv"]
        cities_csv: Path = options["cities_csv"]
        dry_run: bool = options["dry_run"]
        allow_missing_coords: bool = options["allow_missing_coords"]

        if not fuel_csv.exists():
            raise CommandError(f"Fuel CSV not found: {fuel_csv}")

        city_index: dict[tuple[str, str], tuple[float, float]] = {}
        if cities_csv.exists():
            try:
                city_index = load_city_index(cities_csv)
            except ValueError as exc:
                raise CommandError(str(exc)) from exc
            self.stdout.write(
                f"Loaded {len(city_index):,} city coordinate keys from {cities_csv.name}"
            )
        elif dry_run or allow_missing_coords:
            self.stdout.write(
                self.style.WARNING(
                    f"Cities file not found ({cities_csv}); continuing without coordinates."
                )
            )
        else:
            raise CommandError(
                f"Cities coordinates file not found: {cities_csv}\n"
                "Place an offline US cities CSV at data/us_cities_coords.csv "
                "(or pass --cities-csv / --dry-run)."
            )

        rows_read = 0
        skipped_non_us = 0
        invalid_rows = 0
        lower_price_replacements = 0
        higher_or_equal_ignored = 0
        stations: dict[int, dict] = {}

        with fuel_csv.open(mode="r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            if not reader.fieldnames or not REQUIRED_COLUMNS.issubset(set(reader.fieldnames)):
                raise CommandError(f"Unexpected CSV columns: {reader.fieldnames}")

            for row in reader:
                rows_read += 1
                state = clean_text(row.get("State") or "").upper()
                if state not in US_STATE_CODES:
                    skipped_non_us += 1
                    continue

                try:
                    opis_id = int(clean_text(row.get("OPIS Truckstop ID") or ""))
                    rack_id = int(clean_text(row.get("Rack ID") or ""))
                    raw_price = Decimal(clean_text(row.get("Retail Price") or ""))
                except (ValueError, InvalidOperation):
                    invalid_rows += 1
                    continue

                if not raw_price.is_finite():
                    invalid_rows += 1
                    continue

                price = raw_price.quantize(PRICE_QUANTIZER, rounding=ROUND_HALF_UP)
                name = clean_text(row.get("Truckstop Name") or "")
                address = clean_text(row.get("Address") or "")
                city = clean_text(row.get("City") or "")

                if (
                    opis_id <= 0
                    or rack_id < 0
                    or price <= 0
                    or price > MAX_PRICE
                    or not name
                    or not city
                    or len(name) > MAX_NAME_LEN
                    or len(address) > MAX_ADDRESS_LEN
                    or len(city) > MAX_CITY_LEN
                ):
                    invalid_rows += 1
                    continue

                existing_entry = stations.get(opis_id)
                if existing_entry is None:
                    stations[opis_id] = {
                        "opis_id": opis_id,
                        "name": name,
                        "address": address,
                        "city": city,
                        "state": state,
                        "rack_id": rack_id,
                        "retail_price": price,
                    }
                elif price < existing_entry["retail_price"]:
                    existing_entry["retail_price"] = price
                    existing_entry["name"] = name
                    existing_entry["address"] = address
                    lower_price_replacements += 1
                else:
                    higher_or_equal_ignored += 1

        matched = 0
        unresolved_cities: set[tuple[str, str]] = set()
        for data in stations.values():
            pair = (
                lookup_city_coords(city_index, data["city"], data["state"])
                if city_index
                else None
            )
            if pair is not None:
                data["latitude"], data["longitude"] = pair
                data["coord_precision"] = FuelStation.CoordPrecision.CITY_CENTROID
                matched += 1
            else:
                data["latitude"] = None
                data["longitude"] = None
                data["coord_precision"] = FuelStation.CoordPrecision.UNRESOLVED
                unresolved_cities.add((data["city"], data["state"]))

        self.stdout.write(
            "\n".join(
                [
                    "--- Import Summary ---",
                    f"Rows read:                 {rows_read:,}",
                    f"Skipped non-US rows:       {skipped_non_us:,}",
                    f"Invalid rows skipped:      {invalid_rows:,}",
                    f"Duplicate lower replaced:  {lower_price_replacements:,}",
                    f"Duplicate higher ignored:  {higher_or_equal_ignored:,}",
                    f"Unique US stations:        {len(stations):,}",
                    f"Matched coordinates:       {matched:,}",
                    f"Unresolved stations:       {len(stations) - matched:,}",
                    f"Unresolved unique cities:  {len(unresolved_cities):,}",
                ]
            )
        )

        if unresolved_cities and city_index:
            self.stdout.write(f"Sample unresolved (city, state): {sorted(unresolved_cities)[:10]}")

        if dry_run:
            self.stdout.write(self.style.SUCCESS("Dry run complete — database unchanged."))
            return

        existing_ids = dict(
            FuelStation.objects.filter(opis_id__in=stations.keys()).values_list("opis_id", "pk")
        )
        # bulk_update bypasses Model.save(), so updated_at must be populated explicitly.
        now = timezone.now()
        to_create: list[FuelStation] = []
        to_update: list[FuelStation] = []

        for opis_id, data in stations.items():
            if opis_id in existing_ids:
                to_update.append(FuelStation(id=existing_ids[opis_id], updated_at=now, **data))
            else:
                to_create.append(FuelStation(**data))

        with transaction.atomic():
            if to_create:
                FuelStation.objects.bulk_create(to_create, batch_size=500)
            if to_update:
                FuelStation.objects.bulk_update(
                    to_update,
                    fields=[
                        "name",
                        "address",
                        "city",
                        "state",
                        "rack_id",
                        "retail_price",
                        "latitude",
                        "longitude",
                        "coord_precision",
                        "updated_at",
                    ],
                    batch_size=500,
                )

        self.stdout.write(
            self.style.SUCCESS(
                f"Done — created {len(to_create):,}, updated {len(to_update):,} stations."
            )
        )