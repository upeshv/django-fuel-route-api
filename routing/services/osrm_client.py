import logging
import math
import threading
import time
from dataclasses import dataclass

import requests
from django.conf import settings
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from routing.services.city_data import is_valid_coord

logger = logging.getLogger(__name__)

METERS_PER_MILE = 1609.344
_USER_ERROR_CODES = {"NoRoute", "NoSegment", "InvalidQuery", "InvalidValue", "InvalidUrl"}

_session_lock = threading.Lock()
_osrm_session: requests.Session | None = None


class OSRMRoutingError(Exception):
    def __init__(self, message: str, status_code: int = 502) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class RouteResult:
    distance_miles: float
    duration_seconds: float
    coordinates_lon_lat: list[tuple[float, float]]
    external_calls: int
    osrm_code: str


def _build_session() -> requests.Session:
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
    if _osrm_session is not None:
        return _osrm_session
    with _session_lock:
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
    """Fetch a single driving route from OSRM; coordinates use GeoJSON (lon, lat) order."""
    if not is_valid_coord(start_lat, start_lon) or not is_valid_coord(end_lat, end_lon):
        raise OSRMRoutingError("Route coordinates are invalid.", status_code=400)

    url = (
        f"{settings.OSRM_BASE_URL}/route/v1/driving/"
        f"{start_lon},{start_lat};{end_lon},{end_lat}"
    )
    params = {
        "overview": "full",
        "geometries": "geojson",
        "steps": "false",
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

    if not isinstance(payload, dict):
        raise OSRMRoutingError("Routing service returned an unexpected response.", status_code=502)

    code = str(payload.get("code", ""))
    if code != "Ok":
        status_code = 400 if code in _USER_ERROR_CODES else 502
        message = payload.get("message") or f"Could not compute driving route ({code or 'unknown'})."
        raise OSRMRoutingError(message, status_code=status_code)

    routes = payload.get("routes") or []
    if not isinstance(routes, list) or not routes or not isinstance(routes[0], dict):
        raise OSRMRoutingError("No drivable route found between those locations.", status_code=400)

    primary = routes[0]
    raw_coords = (primary.get("geometry") or {}).get("coordinates") or []
    if not isinstance(raw_coords, list) or len(raw_coords) < 2:
        raise OSRMRoutingError("Routing service returned incomplete geometry.", status_code=502)

    try:
        distance_meters = float(primary["distance"])
        duration_seconds = float(primary["duration"])
        coords = [(float(lon), float(lat)) for lon, lat in raw_coords]
    except (KeyError, TypeError, ValueError) as exc:
        raise OSRMRoutingError("Routing service returned malformed route data.", status_code=502) from exc

    if (
        not math.isfinite(distance_meters)
        or distance_meters < 0.0
        or not math.isfinite(duration_seconds)
        or duration_seconds < 0.0
        or not all(is_valid_coord(lat, lon) for lon, lat in coords)
    ):
        raise OSRMRoutingError("Routing service returned out-of-range route values.", status_code=502)

    logger.info(
        "OSRM route fetched: %.1f mi | %d coords | %.0f ms",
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