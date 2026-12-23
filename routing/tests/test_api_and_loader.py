from decimal import Decimal
from io import StringIO

import pytest
from django.core.cache import cache
from django.core.management import call_command
from django.urls import reverse
from rest_framework.test import APIClient

from routing.models import FuelStation
from routing.services.geocoder import GeocodedLocation
from routing.services.osrm_client import OSRMRoutingError, RouteResult
from routing.services.spatial_index import reset_spatial_index


@pytest.fixture(autouse=True)
def _clean_cache_and_index():
    cache.clear()
    reset_spatial_index()
    yield
    cache.clear()
    reset_spatial_index()


@pytest.mark.django_db
def test_load_fuel_stations_cleans_dedups_and_is_idempotent(tmp_path):
    fuel_csv = tmp_path / "fuel.csv"
    fuel_csv.write_text(
        "OPIS Truckstop ID,Truckstop Name,Address,City,State,Rack ID,Retail Price\n"
        "101,  ALPHA   STOP ,I-80 EXIT 1,  Dallas ,TX,10,3.499\n"
        "101,ALPHA STOP,I-80 EXIT 1,Dallas,TX,10,2.999\n"
        "102,CANADA STOP,HWY 1,Toronto,ON,20,4.500\n"
        "103,UNMATCHED STOP,HWY 2,NoSuchTown,ME,30,3.899\n",
        encoding="utf-8",
    )
    cities_csv = tmp_path / "cities.csv"
    cities_csv.write_text(
        "city,city_ascii,state_id,lat,lng\n"
        "Dallas,Dallas,TX,32.7935,-96.7667\n",
        encoding="utf-8",
    )

    out1 = StringIO()
    call_command("load_fuel_stations", fuel_csv=fuel_csv, cities_csv=cities_csv, stdout=out1)
    assert FuelStation.objects.count() == 2

    dallas = FuelStation.objects.get(opis_id=101)
    assert dallas.name == "ALPHA STOP"
    assert dallas.city == "Dallas"
    assert dallas.retail_price == Decimal("2.999000")
    assert dallas.coord_precision == FuelStation.CoordPrecision.CITY_CENTROID

    missing = FuelStation.objects.get(opis_id=103)
    assert missing.coord_precision == FuelStation.CoordPrecision.UNRESOLVED
    assert missing.latitude is None

    out2 = StringIO()
    call_command("load_fuel_stations", fuel_csv=fuel_csv, cities_csv=cities_csv, stdout=out2)
    assert FuelStation.objects.count() == 2
    assert "created 0, updated 2" in out2.getvalue()


@pytest.mark.django_db
def test_health_endpoint_reports_degraded_and_ok():
    client = APIClient()
    url = reverse("routing:health")

    res_empty = client.get(url)
    assert res_empty.status_code == 200
    assert res_empty.json()["status"] == "degraded"

    FuelStation.objects.create(
        opis_id=1,
        name="TEST STOP",
        address="I-80",
        city="Waco",
        state="NE",
        rack_id=1,
        retail_price=Decimal("2.799000"),
        latitude=40.897,
        longitude=-97.4619,
        coord_precision=FuelStation.CoordPrecision.CITY_CENTROID,
    )
    res_ok = client.get(url)
    assert res_ok.status_code == 200
    assert res_ok.json() == {"status": "ok", "stations_total": 1, "stations_geocoded": 1}


@pytest.mark.django_db
def test_route_validation_and_same_city_shortcut(monkeypatch):
    client = APIClient()
    url = reverse("routing:route")

    assert client.post(url, {"start": "New York, NY"}, format="json").status_code == 400
    assert client.post(url, {"start": "   ", "finish": "Dallas, TX"}, format="json").status_code == 400

    called = {"osrm": 0}

    def _fake_geocode(query):
        return GeocodedLocation(40.6943, -73.9249, "New York, NY", "local_city_index", 0)

    def _fake_route(*args, **kwargs):
        called["osrm"] += 1
        raise AssertionError("OSRM should not be called for identical coordinates")

    monkeypatch.setattr("routing.services.route_service.geocode_location", _fake_geocode)
    monkeypatch.setattr("routing.services.route_service.fetch_route", _fake_route)

    res = client.post(url, {"start": "New York, NY", "finish": "New York, NY"}, format="json")
    assert res.status_code == 200
    body = res.json()
    assert body["route"]["total_distance_miles"] == 0.0
    assert body["fuel_summary"]["stop_count"] == 0
    assert body["meta"]["external_api_calls"] == 0
    assert called["osrm"] == 0


@pytest.mark.django_db
def test_route_endpoint_caches_and_thins_geojson(monkeypatch):
    FuelStation.objects.create(
        opis_id=501,
        name="MIDWAY FUEL",
        address="I-80",
        city="Midway",
        state="NE",
        rack_id=1,
        retail_price=Decimal("3.000000"),
        latitude=40.0,
        longitude=-95.0,
        coord_precision=FuelStation.CoordPrecision.CITY_CENTROID,
    )

    calls = {"osrm": 0}
    dense_coords = [(-100.0 + (10.0 * i / 1999), 40.0) for i in range(2000)]

    def _fake_geocode(query):
        if "start" in query.lower():
            return GeocodedLocation(40.0, -100.0, "Start City, NE", "local_city_index", 0)
        return GeocodedLocation(40.0, -90.0, "End City, IL", "local_city_index", 0)

    def _fake_route(*args, **kwargs):
        calls["osrm"] += 1
        return RouteResult(
            distance_miles=700.0,
            duration_seconds=36000.0,
            coordinates_lon_lat=dense_coords,
            external_calls=1,
            osrm_code="Ok",
        )

    monkeypatch.setattr("routing.services.route_service.geocode_location", _fake_geocode)
    monkeypatch.setattr("routing.services.route_service.fetch_route", _fake_route)

    client = APIClient()
    url = reverse("routing:route")

    first = client.post(url, {"start": "Start City, NE", "finish": "End City, IL"}, format="json")
    assert first.status_code == 200
    d1 = first.json()
    assert d1["meta"]["cache_hit"] is False
    assert d1["meta"]["external_api_calls"] == 1
    assert d1["fuel_summary"]["stop_count"] == 1
    assert d1["fuel_summary"]["total_fuel_cost_usd"] == 60.0
    line_feature = d1["map"]["features"][0]
    assert line_feature["properties"]["original_vertex_count"] == 2000
    assert line_feature["properties"]["returned_vertex_count"] == 1200

    # Second call hits cache -> zero extra OSRM calls
    second = client.get(url, {"start": "Start City, NE", "finish": "End City, IL"})
    assert second.status_code == 200
    d2 = second.json()
    assert d2["meta"]["cache_hit"] is True
    assert d2["meta"]["external_api_calls"] == 0
    assert calls["osrm"] == 1


@pytest.mark.django_db
def test_route_map_preview_headers_and_upstream_error_mapping(monkeypatch):
    client = APIClient()

    def _fake_geocode(query):
        return GeocodedLocation(40.6943, -73.9249, f"<script>{query}</script>", "local_city_index", 0)

    monkeypatch.setattr("routing.services.route_service.geocode_location", _fake_geocode)

    map_res = client.get(reverse("routing:route-map"), {"start": "A", "finish": "B"})
    assert map_res.status_code == 200
    assert map_res["Referrer-Policy"] == "strict-origin-when-cross-origin"
    html = map_res.content.decode("utf-8")
    assert "tile.openstreetmap.org" in html
    assert "<script>A</script>" not in html
    assert 'id="route-data"' in html
    assert "\\u003cscript\\u003e" in html.lower()

    def _distinct_geocode(query):
        if query == "A":
            return GeocodedLocation(40.0, -74.0, "A", "local_city_index", 0)
        return GeocodedLocation(34.0, -118.0, "B", "local_city_index", 0)

    def _failing_osrm(*args, **kwargs):
        raise OSRMRoutingError("Routing service down", status_code=502)

    monkeypatch.setattr("routing.services.route_service.geocode_location", _distinct_geocode)
    monkeypatch.setattr("routing.services.route_service.fetch_route", _failing_osrm)

    cache.clear()
    err_res = client.post(reverse("routing:route"), {"start": "A", "finish": "B"}, format="json")
    assert err_res.status_code == 502
    assert "error" in err_res.json()