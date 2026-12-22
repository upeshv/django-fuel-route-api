from decimal import Decimal

import pytest

from routing.services.fuel_optimizer import FuelOptimizationError, optimize_fuel_stops
from routing.services.spatial_index import IndexedStation, RouteCandidate


def _cand(opis_id: int, mile: float, price: str) -> RouteCandidate:
    return RouteCandidate(
        station=IndexedStation(
            opis_id=opis_id,
            name=f"STOP #{opis_id}",
            address="I-80",
            city="City",
            state="NE",
            retail_price=Decimal(price),
            lat=40.0,
            lon=-97.0,
        ),
        mile_marker=mile,
        distance_from_route_miles=2.0,
    )


@pytest.mark.parametrize("distance", [0.0, 250.0, 500.0])
def test_trip_within_full_tank_requires_zero_stops(distance):
    plan = optimize_fuel_stops(distance, [], max_range_miles=500.0, mpg=10.0, start_full=True)
    assert plan.stops == []
    assert plan.total_cost_usd == Decimal("0.00")
    assert plan.total_gallons_purchased == pytest.approx(0.0)
    assert plan.remaining_fuel_gallons == pytest.approx((500.0 - distance) / 10.0)


def test_skips_expensive_station_and_fills_at_cheaper_one():
    # Arrive A(200) with 30 gal -> cheaper B(350) needs only 15 gal, skip A.
    # At B(350, $3.00): fill to 50 gal (buy 35 gal = $105.00).
    # At C(650, $3.50): arrive with 20 gal, finish 250 mi away -> buy 5 gal = $17.50.
    candidates = [_cand(1, 200.0, "4.000"), _cand(2, 350.0, "3.000"), _cand(3, 650.0, "3.500")]
    plan = optimize_fuel_stops(900.0, candidates, max_range_miles=500.0, mpg=10.0)

    assert [s.station.opis_id for s in plan.stops] == [2, 3]
    assert plan.stops[0].gallons_purchased == pytest.approx(35.0)
    assert plan.stops[1].gallons_purchased == pytest.approx(5.0)
    assert plan.total_gallons_purchased == pytest.approx(40.0)
    assert plan.remaining_fuel_gallons == pytest.approx(0.0)
    assert plan.total_cost_usd == Decimal("122.50")


def test_partial_fill_buys_exact_fuel_to_reach_cheaper_station():
    # At A(400, $4.00): arrive with 10 gal; cheaper B(600, $2.50) is 200 mi away -> buy 10 gal ($40).
    # At B(600, $2.50): arrive with 0 gal; finish is 200 mi away -> buy 20 gal ($50).
    candidates = [_cand(1, 400.0, "4.000"), _cand(2, 600.0, "2.500")]
    plan = optimize_fuel_stops(800.0, candidates, max_range_miles=500.0, mpg=10.0)

    assert len(plan.stops) == 2
    assert plan.stops[0].gallons_purchased == pytest.approx(10.0)
    assert plan.stops[1].gallons_purchased == pytest.approx(20.0)
    assert plan.total_cost_usd == Decimal("90.00")


def test_duplicate_mile_markers_pick_cheapest_station():
    candidates = [_cand(1, 400.0, "4.500"), _cand(2, 400.0, "2.900")]
    plan = optimize_fuel_stops(700.0, candidates, max_range_miles=500.0, mpg=10.0)

    assert len(plan.stops) == 1
    assert plan.stops[0].station.opis_id == 2
    assert plan.total_cost_usd == Decimal("58.00")


def test_start_empty_buys_at_mile_zero():
    candidates = [_cand(1, 0.0, "3.200")]
    plan = optimize_fuel_stops(300.0, candidates, max_range_miles=500.0, mpg=10.0, start_full=False)

    assert len(plan.stops) == 1
    assert plan.stops[0].gallons_purchased == pytest.approx(30.0)
    assert plan.total_cost_usd == Decimal("96.00")


def test_unreachable_gaps_raise_422():
    with pytest.raises(FuelOptimizationError) as empty_exc:
        optimize_fuel_stops(600.0, [])
    assert empty_exc.value.status_code == 422

    with pytest.raises(FuelOptimizationError) as start_exc:
        optimize_fuel_stops(900.0, [_cand(1, 550.0, "3.000")])
    assert start_exc.value.status_code == 422

    with pytest.raises(FuelOptimizationError) as mid_exc:
        optimize_fuel_stops(1200.0, [_cand(1, 300.0, "3.000"), _cand(2, 900.0, "3.000")])
    assert mid_exc.value.status_code == 422