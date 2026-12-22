import csv
import math
import re
from pathlib import Path

US_STATE_CODES = frozenset({
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "DC", "FL",
    "GA", "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA", "ME",
    "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH",
    "NJ", "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI",
    "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI",
    "WY",
})

STATE_NAME_TO_CODE = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR",
    "california": "CA", "colorado": "CO", "connecticut": "CT", "delaware": "DE",
    "district of columbia": "DC", "florida": "FL", "georgia": "GA", "hawaii": "HI",
    "idaho": "ID", "illinois": "IL", "indiana": "IN", "iowa": "IA",
    "kansas": "KS", "kentucky": "KY", "louisiana": "LA", "maine": "ME",
    "maryland": "MD", "massachusetts": "MA", "michigan": "MI", "minnesota": "MN",
    "mississippi": "MS", "missouri": "MO", "montana": "MT", "nebraska": "NE",
    "nevada": "NV", "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM",
    "new york": "NY", "north carolina": "NC", "north dakota": "ND", "ohio": "OH",
    "oklahoma": "OK", "oregon": "OR", "pennsylvania": "PA", "rhode island": "RI",
    "south carolina": "SC", "south dakota": "SD", "tennessee": "TN", "texas": "TX",
    "utah": "UT", "vermont": "VT", "virginia": "VA", "washington": "WA",
    "west virginia": "WV", "wisconsin": "WI", "wyoming": "WY",
}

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

_WHITESPACE_RE = re.compile(r"\s+")


def clean_text(value: str) -> str:
    return _WHITESPACE_RE.sub(" ", value).strip()


def normalize_city(value: str) -> str:
    return clean_text(value).lower().replace(".", "")


def is_valid_coord(lat: float, lon: float) -> bool:
    return (
        math.isfinite(lat)
        and math.isfinite(lon)
        and -90.0 <= lat <= 90.0
        and -180.0 <= lon <= 180.0
    )


def _pick_column(field_map: dict[str, str], candidates: tuple[str, ...]) -> str | None:
    for name in candidates:
        if name in field_map:
            return field_map[name]
    return None


def load_city_index(path: Path) -> dict[tuple[str, str], tuple[float, float]]:
    """Load an offline US cities CSV/TSV into {(normalized_city, state): (lat, lon)}."""
    delimiter = "\t" if path.suffix.lower() in {".tsv", ".txt"} else ","
    index: dict[tuple[str, str], tuple[float, float]] = {}

    with path.open(mode="r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle, delimiter=delimiter)
        if not reader.fieldnames:
            raise ValueError(f"Cities file has no header row: {path}")

        field_map = {name.strip().lower(): name for name in reader.fieldnames if name}
        state_col = _pick_column(field_map, ("state_id", "state", "usps"))
        lat_col = _pick_column(field_map, ("lat", "latitude", "intptlat"))
        lon_col = _pick_column(field_map, ("lng", "lon", "longitude", "intptlong"))
        city_cols = [
            field_map[col] for col in ("city", "city_ascii", "name") if col in field_map
        ]

        if not city_cols or not state_col or not lat_col or not lon_col:
            raise ValueError(
                f"Unrecognized headers in {path}: {reader.fieldnames}. "
                "Expected city, state, lat, and lng/lon columns."
            )

        for row in reader:
            state = clean_text(row.get(state_col) or "").upper()
            if state not in US_STATE_CODES:
                continue
            try:
                lat = float(clean_text(row.get(lat_col) or ""))
                lon = float(clean_text(row.get(lon_col) or ""))
            except ValueError:
                continue
            if not is_valid_coord(lat, lon):
                continue

            for city_col in city_cols:
                norm = normalize_city(row.get(city_col) or "")
                if not norm:
                    continue
                index.setdefault((norm, state), (lat, lon))
                for suffix in CENSUS_SUFFIXES:
                    if norm.endswith(suffix):
                        trimmed = norm[: -len(suffix)].strip()
                        if trimmed:
                            index.setdefault((trimmed, state), (lat, lon))

    return index


def lookup_city_coords(
    city_index: dict[tuple[str, str], tuple[float, float]],
    city: str,
    state_code: str,
) -> tuple[float, float] | None:
    norm_city = normalize_city(city)
    if not norm_city:
        return None
    key = (norm_city, state_code)
    if key in city_index:
        return city_index[key]

    parts = norm_city.split(" ", 1)
    if len(parts) == 2 and parts[0] in PREFIX_ALIASES:
        return city_index.get((f"{PREFIX_ALIASES[parts[0]]} {parts[1]}", state_code))
    return None