import csv
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from routing.models import FuelStation

US_STATE_CODES = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "DC", "FL",
    "GA", "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA", "ME",
    "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH",
    "NJ", "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI",
    "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI",
    "WY",
}

PRICE_QUANTIZER = Decimal("0.000001")

PREFIX_ALIASES = {
    "st": "saint",
    "saint": "st",
    "mt": "mount",
    "mount": "mt",
    "ft": "fort",
    "fort": "ft",
}

CENSUS_SUFFIXES = (
    " city",
    " town",
    " village",
    " borough",
    " cdp",
    " municipality",
)


def clean_text(value: str) -> str:
    return " ".join(value.strip().split())


def normalize_city(value: str) -> str:
    return clean_text(value).lower().replace(".", "")


def pick_column(field_map: dict[str, str], candidates: tuple[str, ...]) -> str | None:
    for name in candidates:
        if name in field_map:
            return field_map[name]
    return None


def load_city_coords(path: Path) -> dict[tuple[str, str], tuple[float, float]]:
    """
    Loads an offline US cities dataset into {(normalized_city, state): (lat, lon)}.
    Supports SimpleMaps Basic CSV (city/city_ascii, state_id, lat, lng),
    US Census Gazetteer TSV (NAME, USPS, INTPTLAT, INTPTLONG),
    and generic CSVs (city, state, lat/latitude, lon/lng/longitude).
    """
    delimiter = "\t" if path.suffix.lower() in {".tsv", ".txt"} else ","
    coords: dict[tuple[str, str], tuple[float, float]] = {}

    with path.open(mode="r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle, delimiter=delimiter)
        if not reader.fieldnames:
            raise CommandError(f"Cities file has no header row: {path}")

        field_map = {name.strip().lower(): name for name in reader.fieldnames}
        state_col = pick_column(field_map, ("state_id", "state", "usps"))
        lat_col = pick_column(field_map, ("lat", "latitude", "intptlat"))
        lon_col = pick_column(field_map, ("lng", "lon", "longitude", "intptlong"))
        city_cols = [
            field_map[col]
            for col in ("city", "city_ascii", "name")
            if col in field_map
        ]

        if not city_cols or not state_col or not lat_col or not lon_col:
            raise CommandError(
                f"Unrecognized headers in {path}: {reader.fieldnames}. "
                "Expected city, state, lat, and lng/lon columns."
            )

        for row in reader:
            state = clean_text(row.get(state_col, "")).upper()
            if state not in US_STATE_CODES:
                continue
            try:
                lat = float(clean_text(row.get(lat_col, "")))
                lon = float(clean_text(row.get(lon_col, "")))
            except ValueError:
                continue

            for city_col in city_cols:
                raw_city = row.get(city_col, "")
                norm = normalize_city(raw_city)
                if not norm:
                    continue
                coords.setdefault((norm, state), (lat, lon))
                for suffix in CENSUS_SUFFIXES:
                    if norm.endswith(suffix):
                        trimmed = norm[: -len(suffix)].strip()
                        if trimmed:
                            coords.setdefault((trimmed, state), (lat, lon))

    return coords


def resolve_coords(
    city_index: dict[tuple[str, str], tuple[float, float]],
    city: str,
    state: str,
) -> tuple[float, float] | None:
    norm_city = normalize_city(city)
    if (norm_city, state) in city_index:
        return city_index[(norm_city, state)]

    parts = norm_city.split(" ", 1)
    if len(parts) == 2 and parts[0] in PREFIX_ALIASES:
        alt_key = (f"{PREFIX_ALIASES[parts[0]]} {parts[1]}", state)
        if alt_key in city_index:
            return city_index[alt_key]

    return None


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
            help="Path to offline US cities coordinates CSV/TSV.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Parse and report stats without writing to the database.",
        )
        parser.add_argument(
            "--allow-missing-coords",
            action="store_true",
            help="Allow loading stations as unresolved if the cities file is missing.",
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
            city_index = load_city_coords(cities_csv)
            self.stdout.write(f"Loaded {len(city_index):,} city coordinate keys from {cities_csv.name}")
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
            required = {
                "OPIS Truckstop ID",
                "Truckstop Name",
                "Address",
                "City",
                "State",
                "Rack ID",
                "Retail Price",
            }
            if not reader.fieldnames or not required.issubset(set(reader.fieldnames)):
                raise CommandError(f"Unexpected CSV columns: {reader.fieldnames}")

            for row in reader:
                rows_read += 1
                state = clean_text(row["State"]).upper()
                if state not in US_STATE_CODES:
                    skipped_non_us += 1
                    continue

                try:
                    opis_id = int(clean_text(row["OPIS Truckstop ID"]))
                    rack_id = int(clean_text(row["Rack ID"]))
                    raw_price = Decimal(clean_text(row["Retail Price"]))
                    price = raw_price.quantize(PRICE_QUANTIZER, rounding=ROUND_HALF_UP)
                except (ValueError, InvalidOperation):
                    invalid_rows += 1
                    continue

                if opis_id <= 0 or rack_id < 0 or price <= 0:
                    invalid_rows += 1
                    continue

                name = clean_text(row["Truckstop Name"])
                address = clean_text(row["Address"])
                city = clean_text(row["City"])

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
            pair = resolve_coords(city_index, data["city"], data["state"]) if city_index else None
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
            sample = sorted(unresolved_cities)[:10]
            self.stdout.write(f"Sample unresolved (city, state): {sample}")

        if dry_run:
            self.stdout.write(self.style.SUCCESS("Dry run complete — database unchanged."))
            return

        existing_ids = dict(
            FuelStation.objects.filter(opis_id__in=stations.keys()).values_list("opis_id", "pk")
        )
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