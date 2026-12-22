import logging
import math
import threading
from dataclasses import dataclass
from decimal import Decimal
from typing import Iterable

logger = logging.getLogger(__name__)

EARTH_RADIUS_MILES = 3958.7613
MILES_PER_DEG_LAT = 69.0

_index_lock = threading.Lock()
_index_cache: "StationSpatialIndex | None" = None


@dataclass(frozen=True)
class IndexedStation:
    """Lightweight read-only station record stored in the in-memory grid."""
    opis_id: int
    name: str
    address: str
    city: str
    state: str
    retail_price: Decimal
    lat: float
    lon: float


@dataclass(frozen=True)
class RouteCandidate:
    """A station within the route corridor, placed at its closest mile marker."""
    station: IndexedStation
    mile_marker: float
    distance_from_route_miles: float


def haversine_miles(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance between two (lat, lon) points in miles."""
    lat1_r, lat2_r = math.radians(lat1), math.radians(lat2)
    d_lat = lat2_r - lat1_r
    d_lon = math.radians(lon2 - lon1)
    a = (
        math.sin(d_lat / 2.0) ** 2
        + math.cos(lat1_r) * math.cos(lat2_r) * math.sin(d_lon / 2.0) ** 2
    )
    return 2.0 * EARTH_RADIUS_MILES * math.asin(min(1.0, math.sqrt(a)))


def project_point_to_segment_miles(
    p_lat: float,
    p_lon: float,
    a_lat: float,
    a_lon: float,
    b_lat: float,
    b_lon: float,
) -> tuple[float, float]:
    """
    Project point P onto segment A->B using local tangent-plane coordinates.
    Returns (distance_miles, t) where t in [0, 1] is the fraction along A->B.
    """
    ref_lat_r = math.radians((a_lat + b_lat) * 0.5)
    miles_per_deg_lon = MILES_PER_DEG_LAT * math.cos(ref_lat_r)

    bx = (b_lon - a_lon) * miles_per_deg_lon
    by = (b_lat - a_lat) * MILES_PER_DEG_LAT
    px = (p_lon - a_lon) * miles_per_deg_lon
    py = (p_lat - a_lat) * MILES_PER_DEG_LAT

    seg_len_sq = bx * bx + by * by
    if seg_len_sq == 0.0:
        return math.hypot(px, py), 0.0

    t = max(0.0, min(1.0, (px * bx + py * by) / seg_len_sq))
    return math.hypot(px - t * bx, py - t * by), t


class StationSpatialIndex:
    """
    Pure-Python 0.5° lat/lon grid-bucket index for fast corridor lookups.
    Avoids PostGIS/GDAL setup overhead while querying ~6k stations in milliseconds.
    """

    def __init__(self, stations: Iterable[IndexedStation], cell_size_deg: float = 0.5) -> None:
        self.cell_size_deg = cell_size_deg
        self._grid: dict[tuple[int, int], list[IndexedStation]] = {}
        self.station_count = 0

        for station in stations:
            cell = self._cell_for(station.lat, station.lon)
            self._grid.setdefault(cell, []).append(station)
            self.station_count += 1

    def _cell_for(self, lat: float, lon: float) -> tuple[int, int]:
        return (
            math.floor(lat / self.cell_size_deg),
            math.floor(lon / self.cell_size_deg),
        )

    def _neighbor_cells(
        self,
        lat: float,
        lon: float,
        radius_miles: float,
        *,
        poleward_abs_lat: float | None = None,
    ) -> list[tuple[int, int]]:
        cell_lat_miles = MILES_PER_DEG_LAT * self.cell_size_deg
        lat_span = max(1, math.ceil(radius_miles / cell_lat_miles))

        # Use the highest |lat| on the segment so east-west longitude span stays
        # conservative even near the northern US border (~49°N).
        ref_abs_lat = abs(lat) if poleward_abs_lat is None else poleward_abs_lat
        cos_lat = max(0.1, abs(math.cos(math.radians(ref_abs_lat))))
        cell_lon_miles = MILES_PER_DEG_LAT * cos_lat * self.cell_size_deg
        lon_span = max(1, math.ceil(radius_miles / cell_lon_miles))

        base_lat, base_lon = self._cell_for(lat, lon)
        return [
            (base_lat + d_lat, base_lon + d_lon)
            for d_lat in range(-lat_span, lat_span + 1)
            for d_lon in range(-lon_span, lon_span + 1)
        ]

    def find_stations_along_route(
        self,
        coordinates_lon_lat: list[tuple[float, float]],
        max_distance_miles: float = 25.0,
        sample_interval_miles: float = 15.0,
    ) -> list[RouteCandidate]:
        """
        Return stations within max_distance_miles of a GeoJSON (lon, lat) route,
        deduplicated by OPIS ID (keeping closest approach) and sorted by mile marker.
        """
        if len(coordinates_lon_lat) < 2 or self.station_count == 0:
            return []

        # 1. Simplify dense OSRM polyline into ~sample_interval_miles waypoints
        sampled: list[tuple[float, float, float]] = []  # (lat, lon, cumulative_miles)
        prev_lon, prev_lat = coordinates_lon_lat[0]
        cum_miles = 0.0
        last_sampled_mile = 0.0
        sampled.append((prev_lat, prev_lon, 0.0))

        for lon, lat in coordinates_lon_lat[1:]:
            cum_miles += haversine_miles(prev_lat, prev_lon, lat, lon)
            if cum_miles - last_sampled_mile >= sample_interval_miles:
                sampled.append((lat, lon, cum_miles))
                last_sampled_mile = cum_miles
            prev_lat, prev_lon = lat, lon

        final_lon, final_lat = coordinates_lon_lat[-1]
        if sampled[-1][0] != final_lat or sampled[-1][1] != final_lon:
            sampled.append((final_lat, final_lon, cum_miles))

        # 2. Query nearby grid buckets for each macro segment and project stations
        best_by_opis: dict[int, RouteCandidate] = {}

        for idx in range(len(sampled) - 1):
            a_lat, a_lon, a_mile = sampled[idx]
            b_lat, b_lon, b_mile = sampled[idx + 1]
            seg_miles = b_mile - a_mile
            mid_lat = (a_lat + b_lat) * 0.5
            mid_lon = (a_lon + b_lon) * 0.5
            search_radius = max_distance_miles + (seg_miles * 0.5)
            poleward_abs_lat = max(abs(a_lat), abs(b_lat))

            for cell in self._neighbor_cells(
                mid_lat,
                mid_lon,
                search_radius,
                poleward_abs_lat=poleward_abs_lat,
            ):
                bucket = self._grid.get(cell)
                if not bucket:
                    continue

                for station in bucket:
                    dist, t = project_point_to_segment_miles(
                        station.lat, station.lon, a_lat, a_lon, b_lat, b_lon
                    )
                    if dist > max_distance_miles:
                        continue

                    mile_marker = a_mile + t * seg_miles
                    prev = best_by_opis.get(station.opis_id)
                    if prev is None or dist < prev.distance_from_route_miles:
                        best_by_opis[station.opis_id] = RouteCandidate(
                            station=station,
                            mile_marker=mile_marker,
                            distance_from_route_miles=dist,
                        )

        return sorted(
            best_by_opis.values(),
            key=lambda c: (c.mile_marker, c.station.retail_price, c.station.opis_id),
        )


def get_spatial_index() -> StationSpatialIndex:
    """Lazily build and cache the spatial index from geocoded DB rows (thread-safe)."""
    global _index_cache
    if _index_cache is not None:
        return _index_cache

    with _index_lock:
        if _index_cache is not None:
            return _index_cache

        from routing.models import FuelStation

        rows = FuelStation.objects.filter(
            latitude__isnull=False,
            longitude__isnull=False,
        ).values_list(
            "opis_id",
            "name",
            "address",
            "city",
            "state",
            "retail_price",
            "latitude",
            "longitude",
        )
        stations = [IndexedStation(*row) for row in rows]
        index = StationSpatialIndex(stations)

        if index.station_count == 0:
            logger.warning("No geocoded fuel stations found in DB; spatial index not cached.")
            return index

        _index_cache = index
        logger.info("Built in-memory spatial index with %s stations", f"{index.station_count:,}")
        return index


def reset_spatial_index() -> None:
    """Clear the cached spatial index (used in unit tests or after re-seeding)."""
    global _index_cache
    with _index_lock:
        _index_cache = None