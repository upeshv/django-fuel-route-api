import math
from decimal import Decimal

import pytest

from routing.services.spatial_index import (
    IndexedStation,
    StationSpatialIndex,
    haversine_miles,
    project_point_to_segment_miles,
)


def _station(opis_id: int, lat: float, lon: float, price: str = "3.000") -> IndexedStation:
    return IndexedStation(
        opis_id=opis_id,
        name=f"STOP {opis_id}",
        address="I-80",
        city="Testville",
        state="NE",
        retail_price=Decimal(price),
        lat=lat,
        lon=lon,
    )


def test_haversine_known_distances():
    assert haversine_miles(40.7128, -74.0060, 40.7128, -74.0060) == pytest.approx(0.0)
    ny_la = haversine_miles(40.7128, -74.0060, 34.0522, -118.2437)
    assert 2440.0 < ny_la < 2460.0


def test_project_point_to_segment_clamps_endpoints():
    dist_mid, t_mid = project_point_to_segment_miles(40.1, -74.5, 40.0, -75.0, 40.0, -74.0)
    assert dist_mid == pytest.approx(6.9, abs=0.1)
    assert t_mid == pytest.approx(0.5, abs=0.01)

    _, t_before = project_point_to_segment_miles(40.0, -75.2, 40.0, -75.0, 40.0, -74.0)
    assert t_before == 0.0

    _, t_after = project_point_to_segment_miles(40.0, -73.8, 40.0, -75.0, 40.0, -74.0)
    assert t_after == 1.0

    dist_zero, t_zero = project_point_to_segment_miles(40.1, -74.0, 40.0, -74.0, 40.0, -74.0)
    assert dist_zero == pytest.approx(6.9, abs=0.1)
    assert t_zero == 0.0


def test_corridor_filters_radius_and_deduplicates_stations():
    near = _station(1, 40.1, -99.0)  # ~6.9 mi north of route
    far = _station(2, 40.6, -99.0)   # ~41.4 mi north -> outside 25 mi radius
    index = StationSpatialIndex([near, far])

    route = [(-100.0, 40.0), (-99.0, 40.0), (-98.0, 40.0)]
    results = index.find_stations_along_route(route, max_distance_miles=25.0, sample_interval_miles=15.0)

    assert [c.station.opis_id for c in results] == [1]
    assert results[0].distance_from_route_miles == pytest.approx(6.9, abs=0.2)


def test_high_latitude_east_west_lookup_does_not_clip_cells():
    lat = 48.9
    lon = -97.0
    station = _station(99, lat, lon)
    index = StationSpatialIndex([station])

    d_lon = 24.5 / (69.0 * math.cos(math.radians(lat)))
    route = [(lon - d_lon, 48.7), (lon - d_lon, 49.1)]
    results = index.find_stations_along_route(route, max_distance_miles=25.0)

    assert len(results) == 1
    assert results[0].station.opis_id == 99


def test_long_single_segment_still_matches_mid_corridor_station():
    mid = _station(50, 40.05, -98.0)
    index = StationSpatialIndex([mid])

    route = [(-100.0, 40.0), (-96.0, 40.0)]  # ~211 mi straight segment
    results = index.find_stations_along_route(route, max_distance_miles=25.0, sample_interval_miles=15.0)

    assert len(results) == 1
    assert 95.0 < results[0].mile_marker < 115.0