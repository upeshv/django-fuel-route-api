from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from typing import Sequence

from routing.services.spatial_index import IndexedStation, RouteCandidate

EPS = 1e-9
MONEY_QUANTIZER = Decimal("0.01")


class FuelOptimizationError(Exception):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class FuelStop:
    station: IndexedStation
    mile_marker: float
    distance_from_route_miles: float
    gallons_purchased: float
    price_per_gallon: Decimal
    cost_usd: Decimal
    fuel_before_gallons: float
    fuel_after_gallons: float


@dataclass(frozen=True)
class FuelPlan:
    stops: list[FuelStop]
    total_distance_miles: float
    total_fuel_consumed_gallons: float
    starting_fuel_gallons: float
    total_gallons_purchased: float
    remaining_fuel_gallons: float
    total_cost_usd: Decimal
    start_full: bool


def optimize_fuel_stops(
    total_distance_miles: float,
    candidates: Sequence[RouteCandidate],
    *,
    max_range_miles: float = 500.0,
    mpg: float = 10.0,
    start_full: bool = True,
) -> FuelPlan:
    """
    Exact minimum-cost refueling plan under the continuous partial-fill model.

    Uses an O(n) monotonic stack to find the next strictly cheaper station ahead.
    - If a cheaper station is reachable within max_range_miles, buy only enough
      fuel to arrive there empty (buying 0 skips the stop automatically).
    - Else if the finish is within max_range_miles, buy only enough to finish.
    - Else fill the tank completely to capacity.

    Note: Individual stop costs are rounded to $0.01 for display, while
    total_cost_usd rounds the sum of exact unrounded line costs (so stop sums
    may occasionally differ from total_cost_usd by $0.01 due to rounding).
    """
    if total_distance_miles < 0:
        raise FuelOptimizationError("Route distance cannot be negative.")
    if max_range_miles <= 0 or mpg <= 0:
        raise FuelOptimizationError("Vehicle range and MPG must be positive.")

    tank_capacity = max_range_miles / mpg
    starting_fuel = tank_capacity if start_full else 0.0
    total_consumed = total_distance_miles / mpg

    # Keep candidates within [0, total_distance_miles] and sort along route
    filtered = sorted(
        (c for c in candidates if -EPS <= c.mile_marker <= total_distance_miles + EPS),
        key=lambda c: (
            max(0.0, min(total_distance_miles, c.mile_marker)),
            c.station.retail_price,
            c.station.opis_id,
        ),
    )

    # Collapse stations sitting at the exact same mile marker to the cheapest one
    stations: list[RouteCandidate] = []
    for cand in filtered:
        clamped_mile = max(0.0, min(total_distance_miles, cand.mile_marker))
        norm = (
            cand
            if clamped_mile == cand.mile_marker
            else RouteCandidate(
                station=cand.station,
                mile_marker=clamped_mile,
                distance_from_route_miles=cand.distance_from_route_miles,
            )
        )
        if stations and abs(norm.mile_marker - stations[-1].mile_marker) <= EPS:
            if norm.station.retail_price < stations[-1].station.retail_price:
                stations[-1] = norm
        else:
            stations.append(norm)

    # Fast path: starting tank already reaches the destination with 0 stops
    if total_distance_miles <= starting_fuel * mpg + EPS:
        return FuelPlan(
            stops=[],
            total_distance_miles=total_distance_miles,
            total_fuel_consumed_gallons=total_consumed,
            starting_fuel_gallons=starting_fuel,
            total_gallons_purchased=0.0,
            remaining_fuel_gallons=max(0.0, starting_fuel - total_consumed),
            total_cost_usd=Decimal("0.00"),
            start_full=start_full,
        )

    n = len(stations)
    if n == 0:
        raise FuelOptimizationError(
            f"No fuel stations found along this {total_distance_miles:.1f}-mile route "
            f"(vehicle range: {max_range_miles:.0f} miles).",
            status_code=422,
        )

    if stations[0].mile_marker > starting_fuel * mpg + EPS:
        raise FuelOptimizationError(
            f"First reachable fuel station is at mile {stations[0].mile_marker:.1f}, "
            f"beyond starting range of {starting_fuel * mpg:.1f} miles.",
            status_code=422,
        )

    # O(n) monotonic stack: index of next strictly cheaper station for every i
    next_cheaper: list[int | None] = [None] * n
    stack: list[int] = []
    for idx in range(n - 1, -1, -1):
        price_i = stations[idx].station.retail_price
        while stack and stations[stack[-1]].station.retail_price >= price_i:
            stack.pop()
        if stack:
            next_cheaper[idx] = stack[-1]
        stack.append(idx)

    # Walk stations strictly in route order; record only stops where we buy fuel
    fuel = starting_fuel
    pos = 0.0
    stops: list[FuelStop] = []
    total_purchased = 0.0
    total_cost_exact = Decimal("0")

    for i, cand in enumerate(stations):
        fuel -= (cand.mile_marker - pos) / mpg
        pos = cand.mile_marker

        if fuel < -EPS:
            raise FuelOptimizationError(
                f"Route gap exceeds {max_range_miles:.0f}-mile range before "
                f"{cand.station.city}, {cand.station.state} (mile {pos:.1f}).",
                status_code=422,
            )
        if fuel < 0.0:
            fuel = 0.0

        dist_to_finish = total_distance_miles - pos
        next_pos = stations[i + 1].mile_marker if i + 1 < n else total_distance_miles
        dist_to_next = next_pos - pos

        if dist_to_next > max_range_miles + EPS:
            raise FuelOptimizationError(
                f"No fuel station found within {max_range_miles:.0f} miles after "
                f"{cand.station.city}, {cand.station.state} (mile {pos:.1f}). "
                f"Next point is {dist_to_next:.1f} miles away.",
                status_code=422,
            )

        cheaper_idx = next_cheaper[i]
        if cheaper_idx is not None and (stations[cheaper_idx].mile_marker - pos) <= max_range_miles + EPS:
            target_fuel = (stations[cheaper_idx].mile_marker - pos) / mpg
        elif dist_to_finish <= max_range_miles + EPS:
            target_fuel = dist_to_finish / mpg
        else:
            target_fuel = tank_capacity

        buy = max(0.0, target_fuel - fuel)
        if buy > EPS:
            fuel_before = fuel
            fuel_after = fuel + buy
            exact_cost = Decimal(str(buy)) * cand.station.retail_price

            stops.append(
                FuelStop(
                    station=cand.station,
                    mile_marker=pos,
                    distance_from_route_miles=cand.distance_from_route_miles,
                    gallons_purchased=buy,
                    price_per_gallon=cand.station.retail_price,
                    cost_usd=exact_cost.quantize(MONEY_QUANTIZER, rounding=ROUND_HALF_UP),
                    fuel_before_gallons=fuel_before,
                    fuel_after_gallons=fuel_after,
                )
            )
            fuel = fuel_after
            total_purchased += buy
            total_cost_exact += exact_cost

    # Final leg to finish
    fuel -= (total_distance_miles - pos) / mpg
    if fuel < -EPS:
        raise FuelOptimizationError(
            f"Final leg exceeds {max_range_miles:.0f}-mile range.",
            status_code=422,
        )

    return FuelPlan(
        stops=stops,
        total_distance_miles=total_distance_miles,
        total_fuel_consumed_gallons=total_consumed,
        starting_fuel_gallons=starting_fuel,
        total_gallons_purchased=total_purchased,
        remaining_fuel_gallons=max(0.0, fuel),
        total_cost_usd=total_cost_exact.quantize(MONEY_QUANTIZER, rounding=ROUND_HALF_UP),
        start_full=start_full,
    )