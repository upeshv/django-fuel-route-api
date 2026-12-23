import hashlib
import logging
import re
import threading
from dataclasses import dataclass
from pathlib import Path

import requests
from django.conf import settings
from django.core.cache import cache
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from routing.services.city_data import (
    STATE_NAME_TO_CODE,
    US_STATE_CODES,
    clean_text,
    is_valid_coord,
    load_city_index,
    lookup_city_coords,
    normalize_city,
)

logger = logging.getLogger(__name__)

COUNTRY_TOKENS = {"us", "usa", "united states", "united states of america"}
ZIP_RE = re.compile(r"^\d{5}(?:-\d{4})?$")
TRAILING_ZIP_RE = re.compile(r"\s+\d{5}(?:-\d{4})?$")

_city_index_lock = threading.Lock()
_city_index_cache: dict[tuple[str, str], tuple[float, float]] | None = None
_session_lock = threading.Lock()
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
    source: str
    external_calls: int


def _build_session() -> requests.Session:
    retry = Retry(
        total=1,
        backoff_factor=0.3,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=("GET",),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=4, pool_maxsize=4)
    session = requests.Session()
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update({"User-Agent": settings.NOMINATIM_USER_AGENT})
    return session


def _get_session() -> requests.Session:
    global _http_session
    if _http_session is not None:
        return _http_session
    with _session_lock:
        if _http_session is None:
            _http_session = _build_session()
        return _http_session


def get_city_index() -> dict[tuple[str, str], tuple[float, float]]:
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
        logger.info("Loaded %s US city coordinates from %s", f"{len(loaded):,}", path.name)
        return loaded


def reset_geocoder_cache() -> None:
    global _city_index_cache
    with _city_index_lock:
        _city_index_cache = None


def parse_city_state(raw_query: str) -> tuple[str, str] | None:
    """Parse US 'City, ST' or 'City, State' strings; return None for addresses or non-US input."""
    parts = [clean_text(part) for part in raw_query.split(",") if clean_text(part)]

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

    # Reject digits in the city slot so inputs like '123 Main St, NY' route to Nominatim.
    if not state_code or not city_part or any(ch.isdigit() for ch in city_part):
        return None

    return (normalize_city(city_part), state_code)


def _nominatim_cache_key(normalized_query: str) -> str:
    # Hash cache keys so long or spaced addresses stay safe across cache backends.
    digest = hashlib.sha256(normalized_query.encode("utf-8")).hexdigest()[:24]
    return f"geocode:v1:{digest}"


def geocode_location(
    query: str,
    *,
    allow_fallback: bool = True,
    session: requests.Session | None = None,
) -> GeocodedLocation:
    cleaned = clean_text(query)
    if not cleaned:
        raise GeocodingError("Location cannot be empty.", status_code=400)

    parsed = parse_city_state(cleaned)
    if parsed is not None:
        norm_city, state_code = parsed
        coords = lookup_city_coords(get_city_index(), norm_city, state_code)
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

    cache_key = _nominatim_cache_key(cleaned.lower())
    cached = cache.get(cache_key)
    if cached is not None:
        if cached.get("not_found"):
            raise GeocodingError(
                f"Could not find a US location matching '{cleaned}'.",
                status_code=400,
            )
        return GeocodedLocation(
            lat=cached["lat"],
            lon=cached["lon"],
            display_name=cached["display_name"],
            source="nominatim_cache",
            external_calls=0,
        )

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
        logger.warning("Nominatim geocoding failed for %r: %s", cleaned, exc)
        raise GeocodingError(
            "Unable to geocode address right now; try 'City, ST' format.",
            status_code=502,
        ) from exc

    if not isinstance(payload, list):
        raise GeocodingError("Geocoding service returned an unexpected response.", status_code=502)

    if not payload:
        # Cache misses briefly to avoid repeating upstream lookups for invalid addresses.
        cache.set(
            cache_key,
            {"not_found": True},
            timeout=settings.GEOCODE_NEGATIVE_CACHE_TTL_SECONDS,
        )
        raise GeocodingError(
            f"Could not find a US location matching '{cleaned}'.",
            status_code=400,
        )

    top = payload[0]
    try:
        if not isinstance(top, dict):
            raise TypeError("Expected object entry")
        lat = float(top["lat"])
        lon = float(top["lon"])
    except (KeyError, TypeError, ValueError) as exc:
        raise GeocodingError(
            f"Geocoding service returned invalid coordinates for '{cleaned}'.",
            status_code=502,
        ) from exc

    if not is_valid_coord(lat, lon):
        raise GeocodingError(
            f"Geocoding service returned out-of-range coordinates for '{cleaned}'.",
            status_code=502,
        )

    display_name = str(top.get("display_name") or cleaned)
    cache.set(
        cache_key,
        {"lat": lat, "lon": lon, "display_name": display_name},
        timeout=settings.GEOCODE_CACHE_TTL_SECONDS,
    )

    return GeocodedLocation(
        lat=lat,
        lon=lon,
        display_name=display_name,
        source="nominatim",
        external_calls=1,
    )