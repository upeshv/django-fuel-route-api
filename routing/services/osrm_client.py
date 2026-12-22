import logging
import time
from dataclasses import dataclass

import requests
from django.conf import settings
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

logger = logging.getLogger(__name__)

METERS_PER_MILE = 1609.344
_USER_ERROR_CODES = {"NoRoute", "NoSegment", "InvalidQuery", "InvalidValue", "InvalidUrl"}

_osrm_session: requests.Session | None = None


class OSRMRoutingError(Exception):
    def __init__(self, message: str, status_code: int = 502) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class RouteResult:
    distance_miles: float
    duration_seconds: float
    coordinates_lon_lat: list[tuple[float, float]]  # GeoJSON order: (lon, lat)
    external_calls: int
    osrm_code: str


def _build_session() -> requests.Session:
    """
    Reuse TCP/TLS connections across requests (keep-alive pooling) and allow
    at most 1 retry on transient 429/5xx blips to stay well within call limits.
    """
    retry = Retry(
        total=1,
        backoff_factor=0.3,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=("GET",),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=10, pool_maxsize=10)
    session = requests.Session()
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update({"User-Agent": settings.NOMINATIM_USER_AGENT})
    return session


def _get_session() -> requests.Session:
    global _osrm_session
    if _osrm_session is None:
        _osrm_session = _build_session()
    return _osrm_session


def fetch_route(
    start_lat: float,
    start_lon: float,
    end_lat: float,
    end_lon: float,
    *,
    session: requests.Session | None = None,
) -> RouteResult:
    """
    Fetch a single driving route from OSRM.
    NOTE: OSRM URLs and GeoJSON geometries both use (longitude, latitude) order.
    """
    url = (
        f"{settings.OSRM_BASE_URL}/route/v1/driving/"
        f"{start_lon},{start_lat};{end_lon},{end_lat}"
    )
    params = {
        "overview": "full",      # Complete road geometry so corridor search stays accurate
        "geometries": "geojson", # Returns [[lon, lat], ...] ready for map rendering
        "steps": "false",        # Omit turn-by-turn text to keep payload fast & lean
    }

    client = session or _get_session()
    started = time.perf_counter()

    try:
        response = client.get(
            url,
            params=params,
            timeout=(3.0, settings.OSRM_TIMEOUT_SECONDS),
        )
        elapsed_ms = (time.perf_counter() - started) * 1000
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError) as exc:
        logger.warning("OSRM routing request failed: %s", exc)
        raise OSRMRoutingError(
            "Routing service is temporarily unavailable. Please try again.",
            status_code=502,
        ) from exc

    code = str(payload.get("code", ""))
    if code != "Ok":
        status_code = 400 if code in _USER_ERROR_CODES else 502
        message = payload.get("message") or f"Could not compute driving route ({code or 'unknown'})."
        raise OSRMRoutingError(message, status_code=status_code)

    routes = payload.get("routes") or []
    if not routes:
        raise OSRMRoutingError("No drivable route found between those locations.", status_code=400)

    primary = routes[0]
    raw_coords = (primary.get("geometry") or {}).get("coordinates") or []
    if len(raw_coords) < 2:
        raise OSRMRoutingError("Routing service returned incomplete geometry.", status_code=502)

    distance_meters = float(primary.get("distance", 0.0))
    duration_seconds = float(primary.get("duration", 0.0))
    coords = [(float(lon), float(lat)) for lon, lat in raw_coords]

    logger.info(
        "OSRM route fetched: %.1f mi | %d coords | %.0f ms | calls=1",
        distance_meters / METERS_PER_MILE,
        len(coords),
        elapsed_ms,
    )

    return RouteResult(
        distance_miles=distance_meters / METERS_PER_MILE,
        duration_seconds=duration_seconds,
        coordinates_lon_lat=coords,
        external_calls=1,
        osrm_code=code,
    )