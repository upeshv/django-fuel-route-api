from unittest.mock import Mock

import pytest
from django.core.cache import cache

from routing.services.geocoder import (
    GeocodingError,
    geocode_location,
    parse_city_state,
    reset_geocoder_cache,
)


@pytest.fixture(autouse=True)
def _clean_geocoder_state(settings, tmp_path):
    cache.clear()
    reset_geocoder_cache()
    cities_csv = tmp_path / "cities.csv"
    cities_csv.write_text(
        "city,city_ascii,state_id,lat,lng\n"
        "New York,New York,NY,40.6943,-73.9249\n"
        "Saint Louis,Saint Louis,MO,38.6358,-90.2451\n"
        "Washington,Washington,DC,38.9047,-77.0163\n",
        encoding="utf-8",
    )
    settings.US_CITIES_CSV = cities_csv
    yield
    cache.clear()
    reset_geocoder_cache()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("New York, NY", ("new york", "NY")),
        ("Los Angeles, California", ("los angeles", "CA")),
        ("Dallas, TX, USA", ("dallas", "TX")),
        ("Austin, TX 78701", ("austin", "TX")),
        ("Washington, D.C.", ("washington", "DC")),
        ("St. Louis, MO", ("st louis", "MO")),
        ("1600 Amphitheatre Pkwy, Mountain View, CA", None),
        ("Chicago", None),
        ("Toronto, ON", None),
    ],
)
def test_parse_city_state(raw, expected):
    assert parse_city_state(raw) == expected


def test_local_lookup_and_prefix_alias_make_zero_external_calls():
    nyc = geocode_location("New York, NY")
    assert nyc.source == "local_city_index"
    assert nyc.external_calls == 0
    assert nyc.lat == pytest.approx(40.6943)

    stl = geocode_location("St. Louis, MO")
    assert stl.source == "local_city_index"
    assert stl.external_calls == 0
    assert stl.lon == pytest.approx(-90.2451)


def test_empty_and_disallowed_fallback_raise_400():
    with pytest.raises(GeocodingError) as exc_info:
        geocode_location("   ")
    assert exc_info.value.status_code == 400

    with pytest.raises(GeocodingError) as exc_info:
        geocode_location("Smallville, KS", allow_fallback=False)
    assert exc_info.value.status_code == 400


def test_nominatim_fallback_is_cached():
    fake_response = Mock()
    fake_response.raise_for_status.return_value = None
    fake_response.json.return_value = [
        {"lat": "34.0522", "lon": "-118.2437", "display_name": "Los Angeles, CA, USA"}
    ]
    fake_session = Mock()
    fake_session.get.return_value = fake_response

    first = geocode_location("123 Main St, Los Angeles, CA", session=fake_session)
    assert first.source == "nominatim"
    assert first.external_calls == 1
    assert fake_session.get.call_count == 1

    second = geocode_location("123 Main St, Los Angeles, CA", session=fake_session)
    assert second.source == "nominatim_cache"
    assert second.external_calls == 0
    assert fake_session.get.call_count == 1