import csv
import hashlib
import logging
import re
import threading
from dataclasses import dataclass
from pathlib import Path

import requests
from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger(__name__)

US_STATE_CODES = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "DC", "FL",
    "GA", "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA", "ME",
    "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH",
    "NJ", "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI",
    "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI",
    "WY",
}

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

COUNTRY_TOKENS = {"us", "usa", "united states", "united states of america"}
ZIP_RE = re.compile(r"^\d{5}(?:-\d{4})?$")
TRAILING_ZIP_RE = re.compile(r"\s+\d{5}(?:-\d{4})?$")
GEOCODE_CACHE_TTL_SECONDS = 86_400  # 24 hours

_city_index_lock = threading.Lock()
_city_index_cache: dict[tuple[str, str], tuple[float, float]] | None = None
_http_session: requests.Session | None = None


class GeocodingError(Exception):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class GeocodedLocation:
    lat: float
    lon: float
    display_name: str
    source: str          # "local_city_index" | "nominatim_cache" | "nominatim"
    external_calls: int  # 0 for local/cache hit, 1 for live Nominatim request


def _clean_text(value: str) -> str:
    return " ".join(value.strip().split())


def _normalize_city(value: str) -> str:
    return _clean_text(value).lower().replace(".", "")


def _pick_column(field_map: dict[str, str], candidates: tuple[str, ...]) -> str | None:
    for name in candidates:
        if name in field_map:
            return field_map[name]
    return None


def _get_session() -> requests.Session:
    global _http_session
    if _http_session is None:
        _http_session = requests.Session()
        _http_session.headers.update({"User-Agent": settings.NOMINATIM_USER_AGENT})
    return _http_session


def load_city_index(path: Path) -> dict[tuple[str, str], tuple[float, float]]:
    """Load an offline US cities CSV/TSV into {(normalized_city, state): (lat, lon)}."""
    delimiter = "\t" if path.suffix.lower() in {".tsv", ".txt"} else ","
    index: dict[tuple[str, str], tuple[float, float]] = {}

    with path.open(mode="r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle, delimiter=delimiter)
        if not reader.fieldnames:
            raise ValueError(f"Cities file has no header row: {path}")

        field_map = {name.strip().lower(): name for name in reader.fieldnames}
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
            state = _clean_text(row.get(state_col, "")).upper()
            if state not in US_STATE_CODES:
                continue
            try:
                lat = float(_clean_text(row.get(lat_col, "")))
                lon = float(_clean_text(row.get(lon_col, "")))
            except ValueError:
                continue

            for city_col in city_cols:
                norm = _normalize_city(row.get(city_col, ""))
                if not norm:
                    continue
                index.setdefault((norm, state), (lat, lon))
                for suffix in CENSUS_SUFFIXES:
                    if norm.endswith(suffix):
                        trimmed = norm[: -len(suffix)].strip()
                        if trimmed:
                            index.setdefault((trimmed, state), (lat, lon))

    return index


def get_city_index() -> dict[tuple[str, str], tuple[float, float]]:
    """Lazily load and cache the offline US city index in memory (thread-safe)."""
    global _city_index_cache
    if _city_index_cache is not None:
        return _city_index_cache

    with _city_index_lock:
        if _city_index_cache is not None:
            return _city_index_cache

        path = Path(settings.US_CITIES_CSV)
        if not path.exists():
            logger.warning("Offline US cities CSV not found at %s; using fallback only.", path)
            return {}

        loaded = load_city_index(path)
        _city_index_cache = loaded
        logger.info("Loaded %s US city coordinates into memory from %s", f"{len(loaded):,}", path.name)
        return loaded


def reset_geocoder_cache() -> None:
    """Clear the in-memory city index cache (handy for unit tests)."""
    global _city_index_cache
    with _city_index_lock:
        _city_index_cache = None


def parse_city_state(raw_query: str) -> tuple[str, str] | None:
    """
    Parse clean US 'City, ST' or 'City, State' strings.
    Returns None for street addresses, bare city names, or non-US inputs so
    Nominatim fallback can handle them accurately.
    """
    parts = [_clean_text(part) for part in raw_query.split(",") if _clean_text(part)]

    # Strip trailing country tokens ("USA", "United States") or standalone ZIP codes
    while parts and (
        parts[-1].lower().replace(".", "") in COUNTRY_TOKENS
        or ZIP_RE.match(parts[-1])
    ):
        parts.pop()

    if len(parts) != 2:
        return None

    city_part, state_part = parts
    state_clean = TRAILING_ZIP_RE.sub("", state_part).strip()
    state_upper = state_clean.replace(".", "").upper()

    if state_upper in US_STATE_CODES:
        state_code = state_upper
    else:
        state_code = STATE_NAME_TO_CODE.get(state_clean.lower().replace(".", ""))

    # Reject non-US states and street-like fragments containing digits ("123 Main St, NY")
    if not state_code or not city_part or any(ch.isdigit() for ch in city_part):
        return None

    return (_normalize_city(city_part), state_code)


def _lookup_local_city(
    city_index: dict[tuple[str, str], tuple[float, float]],
    norm_city: str,
    state_code: str,
) -> tuple[float, float] | None:
    if (norm_city, state_code) in city_index:
        return city_index[(norm_city, state_code)]

    parts = norm_city.split(" ", 1)
    if len(parts) == 2 and parts[0] in PREFIX_ALIASES:
        alt_key = (f"{PREFIX_ALIASES[parts[0]]} {parts[1]}", state_code)
        if alt_key in city_index:
            return city_index[alt_key]

    return None


def _nominatim_cache_key(normalized_query: str) -> str:
    digest = hashlib.sha256(normalized_query.encode("utf-8")).hexdigest()[:24]
    return f"geocode:v1:{digest}"


def geocode_location(
    query: str,
    *,
    allow_fallback: bool = True,
    session: requests.Session | None = None,
) -> GeocodedLocation:
    cleaned = _clean_text(query)
    if not cleaned:
        raise GeocodingError("Location cannot be empty.", status_code=400)

    # 1. Zero-API-call path: offline US city-centroid table
    parsed = parse_city_state(cleaned)
    if parsed is not None:
        norm_city, state_code = parsed
        coords = _lookup_local_city(get_city_index(), norm_city, state_code)
        if coords is not None:
            lat, lon = coords
            return GeocodedLocation(
                lat=lat,
                lon=lon,
                display_name=f"{norm_city.title()}, {state_code}",
                source="local_city_index",
                external_calls=0,
            )

    if not allow_fallback:
        raise GeocodingError(
            f"Location '{cleaned}' was not found in the local US cities index.",
            status_code=400,
        )

    # 2. Cache check before hitting Nominatim
    cache_key = _nominatim_cache_key(cleaned.lower())
    cached = cache.get(cache_key)
    if cached is not None:
        return GeocodedLocation(
            lat=cached["lat"],
            lon=cached["lon"],
            display_name=cached["display_name"],
            source="nominatim_cache",
            external_calls=0,
        )

    # 3. Single fallback call to OpenStreetMap Nominatim (restricted to USA)
    client = session or _get_session()
    url = f"{settings.NOMINATIM_BASE_URL}/search"
    params = {
        "q": cleaned,
        "format": "jsonv2",
        "limit": 1,
        "countrycodes": "us",
    }

    try:
        response = client.get(
            url,
            params=params,
            timeout=(3.0, settings.OSRM_TIMEOUT_SECONDS),
        )
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError) as exc:
        logger.warning("Nominatim geocoding failed for '%s': %s", cleaned, exc)
        raise GeocodingError(
            "Unable to geocode address right now; try 'City, ST' format.",
            status_code=502,
        ) from exc

    if not payload:
        raise GeocodingError(
            f"Could not find a US location matching '{cleaned}'.",
            status_code=400,
        )

    top = payload[0]
    try:
        lat = float(top["lat"])
        lon = float(top["lon"])
    except (KeyError, TypeError, ValueError) as exc:
        raise GeocodingError(
            f"Geocoding service returned invalid coordinates for '{cleaned}'.",
            status_code=502,
        ) from exc

    display_name = str(top.get("display_name") or cleaned)
    cache.set(
        cache_key,
        {"lat": lat, "lon": lon, "display_name": display_name},
        timeout=GEOCODE_CACHE_TTL_SECONDS,
    )

    return GeocodedLocation(
        lat=lat,
        lon=lon,
        display_name=display_name,
        source="nominatim",
        external_calls=1,
    )