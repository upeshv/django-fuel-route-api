import hashlib
import logging
import time
from decimal import Decimal

from django.conf import settings
from django.core.cache import cache

from routing.services.fuel_optimizer import FuelOptimizationError, optimize_fuel_stops
from routing.services.geocoder import GeocodingError, geocode_location
from routing.services.osrm_client import OSRMRoutingError, fetch_route
from routing.services.spatial_index import get_spatial_index

logger = logging.getLogger(__name__)

DEFAULT_MAP_MAX_POINTS = 1200


class RouteServiceError(Exception):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


def _build_cache_key(
    start: str,
    finish: str,
    *,
    start_full: bool,
    full_geometry: bool,
    max_range_miles: float,
    mpg: float,
    radius_miles: float,
) -> str:
    raw = (
        f"{start.strip().lower()}|{finish.strip().lower()}|"
        f"full={int(start_full)}|geom={int(full_geometry)}|"
        f"range={max_range_miles}|mpg={mpg}|radius={radius_miles}"
    )
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    return f"route:v1:{digest}"


def _thin_coordinates(
    coords_lon_lat: list[tuple[float, float]],
    max_points: int = DEFAULT_MAP_MAX_POINTS,
) -> list[list[float]]:
    """
    Uniformly thin dense OSRM geometries for compact GeoJSON map payloads
    (keeping exact start and finish points). Full resolution is always used
    during corridor matching and mile-marker calculations.
    """
    n = len(coords_lon_lat)
    if n <= max_points:
        return [[round(lon, 5), round(lat, 5)] for lon, lat in coords_lon_lat]

    step = (n - 1) / (max_points - 1)
    indices = [round(i * step) for i in range(max_points)]
    indices[0] = 0
    indices[-1] = n - 1

    seen: set[int] = set()
    out: list[list[float]] = []
    for idx in indices:
        if idx not in seen:
            seen.add(idx)
            lon, lat = coords_lon_lat[idx]
            out.append([round(lon, 5), round(lat, 5)])
    return out


def _build_geojson_map(
    start_name: str,
    start_lat: float,
    start_lon: float,
    finish_name: str,
    finish_lat: float,
    finish_lon: float,
    route_coords_lon_lat: list[tuple[float, float]],
    stops_payload: list[dict],
    *,
    full_geometry: bool,
) -> dict:
    line_coords = (
        [[round(lon, 5), round(lat, 5)] for lon, lat in route_coords_lon_lat]
        if full_geometry
        else _thin_coordinates(route_coords_lon_lat, DEFAULT_MAP_MAX_POINTS)
    )

    features: list[dict] = [
        {
            "type": "Feature",
            "geometry": {"type": "LineString", "coordinates": line_coords},
            "properties": {
                "kind": "route",
                "original_vertex_count": len(route_coords_lon_lat),
                "returned_vertex_count": len(line_coords),
            },
        },
        {
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [round(start_lon, 5), round(start_lat, 5)]},
            "properties": {"kind": "start", "label": start_name},
        },
        {
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [round(finish_lon, 5), round(finish_lat, 5)]},
            "properties": {"kind": "finish", "label": finish_name},
        },
    ]

    for stop in stops_payload:
        features.append(
            {
                "type": "Feature",
                "geometry": {
                    "type": "Point",
                    "coordinates": [round(stop["longitude"], 5), round(stop["latitude"], 5)],
                },
                "properties": {
                    "kind": "fuel_stop",
                    "stop_number": stop["stop_number"],
                    "name": stop["name"],
                    "city": stop["city"],
                    "state": stop["state"],
                    "mile_marker": stop["mile_marker"],
                    "price_per_gallon": stop["price_per_gallon"],
                    "gallons_purchased": stop["gallons_purchased"],
                    "cost_usd": stop["cost_usd"],
                },
            }
        )

    return {"type": "FeatureCollection", "features": features}


def build_optimal_fuel_route(
    start: str,
    finish: str,
    *,
    start_full: bool = True,
    full_geometry: bool = False,
) -> dict:
    started = time.perf_counter()
    max_range_miles = float(settings.VEHICLE_MAX_RANGE_MILES)
    mpg = float(settings.VEHICLE_MPG)
    radius_miles = float(settings.FUEL_SEARCH_RADIUS_MILES)
    sample_interval_miles = float(settings.ROUTE_SAMPLE_INTERVAL_MILES)

    cache_key = _build_cache_key(
        start,
        finish,
        start_full=start_full,
        full_geometry=full_geometry,
        max_range_miles=max_range_miles,
        mpg=mpg,
        radius_miles=radius_miles,
    )
    cached = cache.get(cache_key)
    if cached is not None:
        elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
        result = dict(cached)
        result["meta"] = {
            **cached["meta"],
            "cache_hit": True,
            "external_api_calls": 0,
            "elapsed_ms": elapsed_ms,
        }
        logger.info("Route cache HIT: '%s' -> '%s' | %.2f ms | calls=0", start, finish, elapsed_ms)
        return result

    try:
        origin = geocode_location(start)
        destination = geocode_location(finish)
    except GeocodingError as exc:
        raise RouteServiceError(str(exc), status_code=exc.status_code) from exc

    external_calls = origin.external_calls + destination.external_calls

    same_coords = (
        abs(origin.lat - destination.lat) < 1e-6
        and abs(origin.lon - destination.lon) < 1e-6
    )

    if same_coords:
        distance_miles = 0.0
        duration_seconds = 0.0
        route_coords = [(origin.lon, origin.lat), (destination.lon, destination.lat)]
        candidates = []
    else:
        try:
            route = fetch_route(origin.lat, origin.lon, destination.lat, destination.lon)
        except OSRMRoutingError as exc:
            raise RouteServiceError(str(exc), status_code=exc.status_code) from exc
        external_calls += route.external_calls
        distance_miles = route.distance_miles
        duration_seconds = route.duration_seconds
        route_coords = route.coordinates_lon_lat

        spatial_index = get_spatial_index()
        if spatial_index.station_count == 0 and distance_miles > (max_range_miles if start_full else 0.0):
            raise RouteServiceError(
                "Fuel station database is empty. Run 'python manage.py load_fuel_stations' first.",
                status_code=503,
            )

        candidates = spatial_index.find_stations_along_route(
            route_coords,
            max_distance_miles=radius_miles,
            sample_interval_miles=sample_interval_miles,
        )

    try:
        plan = optimize_fuel_stops(
            distance_miles,
            candidates,
            max_range_miles=max_range_miles,
            mpg=mpg,
            start_full=start_full,
        )
    except FuelOptimizationError as exc:
        raise RouteServiceError(str(exc), status_code=exc.status_code) from exc

    stops_payload: list[dict] = []
    for idx, stop in enumerate(plan.stops, start=1):
        st = stop.station
        stops_payload.append(
            {
                "stop_number": idx,
                "opis_id": st.opis_id,
                "name": st.name,
                "address": st.address,
                "city": st.city,
                "state": st.state,
                "latitude": round(st.lat, 6),
                "longitude": round(st.lon, 6),
                "mile_marker": round(stop.mile_marker, 2),
                "distance_from_route_miles": round(stop.distance_from_route_miles, 2),
                "price_per_gallon": float(stop.price_per_gallon),
                "gallons_purchased": round(stop.gallons_purchased, 2),
                "cost_usd": float(stop.cost_usd),
                "fuel_before_gallons": round(stop.fuel_before_gallons, 2),
                "fuel_after_gallons": round(stop.fuel_after_gallons, 2),
            }
        )

    avg_price = (
        float((plan.total_cost_usd / Decimal(str(plan.total_gallons_purchased))).quantize(Decimal("0.0001")))
        if plan.total_gallons_purchased > 0
        else 0.0
    )

    elapsed_ms = round((time.perf_counter() - started) * 1000, 2)

    payload = {
        "route": {
            "start": {
                "query": start,
                "resolved_name": origin.display_name,
                "latitude": round(origin.lat, 6),
                "longitude": round(origin.lon, 6),
                "geocoding_source": origin.source,
            },
            "finish": {
                "query": finish,
                "resolved_name": destination.display_name,
                "latitude": round(destination.lat, 6),
                "longitude": round(destination.lon, 6),
                "geocoding_source": destination.source,
            },
            "total_distance_miles": round(plan.total_distance_miles, 2),
            "estimated_duration_hours": round(duration_seconds / 3600.0, 2),
        },
        "fuel_summary": {
            "total_fuel_cost_usd": float(plan.total_cost_usd),
            "total_gallons_consumed": round(plan.total_fuel_consumed_gallons, 2),
            "starting_fuel_gallons": round(plan.starting_fuel_gallons, 2),
            "total_gallons_purchased": round(plan.total_gallons_purchased, 2),
            "remaining_fuel_gallons": round(plan.remaining_fuel_gallons, 2),
            "weighted_avg_price_per_gallon": avg_price,
            "stop_count": len(stops_payload),
            "assumptions": {
                "vehicle_max_range_miles": max_range_miles,
                "vehicle_mpg": mpg,
                "tank_capacity_gallons": round(max_range_miles / mpg, 2),
                "search_radius_miles": radius_miles,
                "start_full": start_full,
                "pricing_model": "Exact continuous partial-fill minimum cost (zero stop penalty)",
            },
        },
        "fuel_stops": stops_payload,
        "map": _build_geojson_map(
            origin.display_name,
            origin.lat,
            origin.lon,
            destination.display_name,
            destination.lat,
            destination.lon,
            route_coords,
            stops_payload,
            full_geometry=full_geometry,
        ),
        "meta": {
            "cache_hit": False,
            "external_api_calls": external_calls,
            "corridor_candidates_evaluated": len(candidates),
            "elapsed_ms": elapsed_ms,
        },
    }

    cache.set(cache_key, payload)
    logger.info(
        "Route cache MISS: '%s' -> '%s' | %.1f mi | %d stops | $%.2f | %.1f ms | calls=%d",
        start,
        finish,
        plan.total_distance_miles,
        len(stops_payload),
        float(plan.total_cost_usd),
        elapsed_ms,
        external_calls,
    )
    return payload