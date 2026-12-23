import math
from decimal import Decimal
from io import StringIO
from unittest.mock import Mock

import pytest
from django.core.cache import cache
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.test import override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from routing.models import FuelStation
from routing.services.fuel_optimizer import FuelOptimizationError, optimize_fuel_stops
from routing.services.geocoder import (
    GeocodedLocation,
    GeocodingError,
    geocode_location,
    reset_geocoder_cache,
)
from routing.services.osrm_client import OSRMRoutingError, RouteResult, fetch_route
from routing.services.spatial_index import (
    IndexedStation,
    RouteCandidate,
    StationSpatialIndex,
    reset_spatial_index,
)
from routing.views import RouteRateThrottle


@pytest.fixture(autouse=True)
def _clean_state():
    cache.clear()
    reset_spatial_index()
    reset_geocoder_cache()
    yield
    cache.clear()
    reset_spatial_index()
    reset_geocoder_cache()


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("start", "finish"),
    [
        ("New York\nINFO forged", "Los Angeles, CA"),
        ("\nNew York, NY", "Los Angeles, CA"),
        ("New York, NY", "Dallas\r\nTX"),
        ("Austin\x00TX", "Dallas, TX"),
        ("   ", "Dallas, TX"),
    ],
)
def test_route_rejects_control_characters_and_blank_inputs(start, finish):
    client = APIClient()
    res = client.post(reverse("routing:route"), {"start": start, "finish": finish}, format="json")
    assert res.status_code == 400
    assert "error" in res.json()


@pytest.mark.django_db
def test_cache_key_normalizes_repeated_whitespace(monkeypatch):
    calls = {"osrm": 0}

    def _fake_geocode(query):
        if "new york" in query.lower():
            return GeocodedLocation(40.6943, -73.9249, "New York, NY", "local_city_index", 0)
        return GeocodedLocation(34.0522, -118.2437, "Los Angeles, CA", "local_city_index", 0)

    def _fake_route(*args, **kwargs):
        calls["osrm"] += 1
        return RouteResult(
            distance_miles=200.0,
            duration_seconds=10800.0,
            coordinates_lon_lat=[(-73.9249, 40.6943), (-118.2437, 34.0522)],
            external_calls=1,
            osrm_code="Ok",
        )

    monkeypatch.setattr("routing.services.route_service.geocode_location", _fake_geocode)
    monkeypatch.setattr("routing.services.route_service.fetch_route", _fake_route)

    client = APIClient()
    url = reverse("routing:route")

    r1 = client.post(url, {"start": "New York, NY", "finish": "Los Angeles, CA"}, format="json")
    assert r1.status_code == 200
    assert r1.json()["meta"]["cache_hit"] is False

    r2 = client.post(url, {"start": "  New   York,  NY ", "finish": "Los   Angeles, CA"}, format="json")
    assert r2.status_code == 200
    assert r2.json()["meta"]["cache_hit"] is True
    assert r2.json()["meta"]["external_api_calls"] == 0
    assert calls["osrm"] == 1


def test_optimizer_and_spatial_index_reject_non_finite_values():
    valid_station = IndexedStation(1, "S1", "I-80", "Waco", "NE", Decimal("3.000"), 40.0, -97.0)
    bad_price_station = IndexedStation(2, "S2", "I-80", "Waco", "NE", Decimal("NaN"), 40.0, -97.0)
    neg_price_station = IndexedStation(3, "S3", "I-80", "Waco", "NE", Decimal("-2.00"), 40.0, -97.0)

    with pytest.raises(FuelOptimizationError):
        optimize_fuel_stops(math.nan, [])
    with pytest.raises(FuelOptimizationError):
        optimize_fuel_stops(100.0, [], max_range_miles=math.inf)
    with pytest.raises(FuelOptimizationError):
        optimize_fuel_stops(100.0, [], mpg=math.nan)
    with pytest.raises(FuelOptimizationError):
        optimize_fuel_stops(100.0, [RouteCandidate(valid_station, math.nan, 1.0)])
    with pytest.raises(FuelOptimizationError):
        optimize_fuel_stops(100.0, [RouteCandidate(bad_price_station, 50.0, 1.0)])
    with pytest.raises(FuelOptimizationError):
        optimize_fuel_stops(100.0, [RouteCandidate(neg_price_station, 50.0, 1.0)])

    with pytest.raises(ValueError):
        StationSpatialIndex([valid_station], cell_size_deg=0.0)
    with pytest.raises(ValueError):
        StationSpatialIndex([valid_station], cell_size_deg=math.nan)
    index = StationSpatialIndex([valid_station])
    with pytest.raises(ValueError):
        index.find_stations_along_route([(-98.0, 40.0), (-96.0, 40.0)], max_distance_miles=-1.0)
    with pytest.raises(ValueError):
        index.find_stations_along_route([(-98.0, 40.0), (-96.0, 40.0)], sample_interval_miles=0.0)


def test_osrm_client_validates_input_and_response_bounds():
    with pytest.raises(OSRMRoutingError) as bad_in:
        fetch_route(95.0, -74.0, 34.0, -118.0)
    assert bad_in.value.status_code == 400

    bad_resp = Mock()
    bad_resp.raise_for_status.return_value = None
    bad_resp.json.return_value = {
        "code": "Ok",
        "routes": [
            {
                "distance": 1000.0,
                "duration": 60.0,
                "geometry": {"coordinates": [[-74.0, 40.0], [-74.0, 99.0]]},
            }
        ],
    }
    session = Mock()
    session.get.return_value = bad_resp

    with pytest.raises(OSRMRoutingError) as bad_out:
        fetch_route(40.0, -74.0, 34.0, -118.0, session=session)
    assert bad_out.value.status_code == 502


def test_nominatim_negative_cache_and_bounds_check(settings, tmp_path):
    empty_cities = tmp_path / "empty_cities.csv"
    empty_cities.write_text("city,state_id,lat,lng\n", encoding="utf-8")
    settings.US_CITIES_CSV = empty_cities

    miss_resp = Mock()
    miss_resp.raise_for_status.return_value = None
    miss_resp.json.return_value = []
    session = Mock()
    session.get.return_value = miss_resp

    with pytest.raises(GeocodingError) as first:
        geocode_location("NoSuchAddress 999, TX", session=session)
    assert first.value.status_code == 400
    with pytest.raises(GeocodingError) as second:
        geocode_location("NoSuchAddress 999, TX", session=session)
    assert second.value.status_code == 400
    assert session.get.call_count == 1

    oob_resp = Mock()
    oob_resp.raise_for_status.return_value = None
    oob_resp.json.return_value = [{"lat": "123.0", "lon": "-90.0", "display_name": "Bad"}]
    session.get.return_value = oob_resp

    with pytest.raises(GeocodingError) as oob:
        geocode_location("Other Bad Address, TX", session=session)
    assert oob.value.status_code == 502


@pytest.mark.django_db
def test_fuel_station_check_constraints():
    base = dict(
        name="TEST STOP",
        address="I-80",
        city="Waco",
        state="NE",
        rack_id=1,
        coord_precision=FuelStation.CoordPrecision.CITY_CENTROID,
    )

    with pytest.raises(IntegrityError):
        with transaction.atomic():
            FuelStation.objects.create(opis_id=1, retail_price=Decimal("0.00"), **base)

    with pytest.raises(IntegrityError):
        with transaction.atomic():
            FuelStation.objects.create(
                opis_id=2, retail_price=Decimal("3.00"), latitude=40.0, longitude=None, **base
            )

    with pytest.raises(IntegrityError):
        with transaction.atomic():
            FuelStation.objects.create(
                opis_id=3, retail_price=Decimal("3.00"), latitude=95.0, longitude=-97.0, **base
            )


@pytest.mark.django_db
def test_load_fuel_stations_skips_nan_overflow_and_oversized_fields(tmp_path):
    fuel_csv = tmp_path / "fuel.csv"
    long_name = "X" * 300
    fuel_csv.write_text(
        "OPIS Truckstop ID,Truckstop Name,Address,City,State,Rack ID,Retail Price\n"
        "1,GOOD STOP,I-80,Dallas,TX,10,3.199\n"
        "2,NAN STOP,I-80,Dallas,TX,10,NaN\n"
        "3,HUGE STOP,I-80,Dallas,TX,10,10000.00\n"
        f"4,{long_name},I-80,Dallas,TX,10,3.299\n",
        encoding="utf-8",
    )
    cities_csv = tmp_path / "cities.csv"
    cities_csv.write_text("city,state_id,lat,lng\nDallas,TX,32.7935,-96.7667\n", encoding="utf-8")

    out = StringIO()
    call_command("load_fuel_stations", fuel_csv=fuel_csv, cities_csv=cities_csv, stdout=out)
    assert list(FuelStation.objects.values_list("opis_id", flat=True)) == [1]
    assert "Invalid rows skipped:      3" in out.getvalue()


@pytest.mark.django_db
def test_route_endpoint_throttles_with_json_429_while_health_is_exempt(monkeypatch):
    monkeypatch.setattr(RouteRateThrottle, "get_rate", lambda self: "2/min")
    monkeypatch.setattr(
        "routing.services.route_service.geocode_location",
        lambda q: GeocodedLocation(40.6943, -73.9249, "New York, NY", "local_city_index", 0),
    )

    client = APIClient()
    url = reverse("routing:route")

    assert client.post(url, {"start": "New York, NY", "finish": "New York, NY"}, format="json").status_code == 200
    assert client.post(url, {"start": "New York, NY", "finish": "New York, NY"}, format="json").status_code == 200

    throttled = client.post(url, {"start": "New York, NY", "finish": "New York, NY"}, format="json")
    assert throttled.status_code == 429
    assert "error" in throttled.json()

    assert client.get(reverse("routing:health")).status_code == 200


@pytest.mark.django_db
def test_unknown_api_route_returns_json_404():
    client = APIClient()
    with override_settings(DEBUG=False, ALLOWED_HOSTS=["testserver"]):
        res = client.get("/api/v1/does-not-exist/")
    assert res.status_code == 404
    assert res.json() == {"error": "Endpoint not found."}