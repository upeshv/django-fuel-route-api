# Fuel Route API

A Django REST Framework backend that computes a US driving route between two locations and returns the minimum-cost refueling plan under a 500-mile range and 10 MPG vehicle model.

## Architecture Highlights

- **1 external call for typical US city pairs:** `City, ST` inputs resolve offline against `data/us_cities_coords.csv` (0 external calls). Routing uses a single pooled OSRM request (`overview=full&geometries=geojson&steps=false`), with Nominatim fallback only for street addresses or unmatched locations.
- **Fast corridor search (`routing/services/spatial_index.py`):** Loads the 6,166 geocoded stations once into a pure-Python `0.5° × 0.5°` lat/lon grid (~83 ms build) and simplifies dense OSRM polylines into ~15-mile segments for tangent-plane projection (~41 ms for the 2,809.3-mile NY → LA corridor vs. ~219M naive point-to-vertex checks).
- **Exact minimum-cost optimizer (`routing/services/fuel_optimizer.py`):** Uses an O(n) monotonic stack to find the next strictly cheaper station within 500 miles, buying partial fills when cheaper fuel lies ahead and filling up otherwise (0.75 ms on 640 corridor stations).
- **Compact responses & caching (`routing/services/route_service.py`):** Runs corridor matching on the full OSRM geometry, thins the returned GeoJSON `LineString` to at most 1,200 points by default (pass `full_geometry=true` for raw vertices), and caches responses in `LocMemCache` (swappable to Redis).

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env  # optional overrides
python manage.py migrate
python manage.py load_fuel_stations
python manage.py runserver
```

Run the offline test suite (`30 passed` with mocked external calls):

```bash
pytest -v
```

## Endpoints

- `GET /api/v1/health/` — reports DB readiness, total stations (`6,626`), and geocoded count (`6,166`).
- `POST /api/v1/route/` (and `GET` with query params) — returns route details, fuel cost summary, ordered fuel stops, GeoJSON `FeatureCollection`, and cache/API call telemetry.
- `GET /api/v1/route/map/?start=New%20York,%20NY&finish=Los%20Angeles,%20CA` — interactive Leaflet + OpenStreetMap preview.

```bash
curl -X POST [http://127.0.0.1:8000/api/v1/route/](http://127.0.0.1:8000/api/v1/route/) \
  -H "Content-Type: application/json" \
  -d '{"start":"New York, NY","finish":"Los Angeles, CA"}'
```

## Sample Result (NY → LA)

- Distance: `2,809.3 mi` (`~50.2 hrs`)
- Fuel consumed: `280.93 gal` (`10 MPG`) | Fuel purchased: `230.93 gal` (full `50 gal` starting tank)
- Optimal cost: `$696.62` (`$3.0165/gal` weighted average across `17` stops — about `$111.40` below the `$3.499/gal` CSV mean)
- External API calls: `1` on cache miss, `0` on cache hit

## Data Cleaning & Assumptions

- Raw CSV (`data/fuel-prices-for-be-assessment.csv`): `8,151` rows → `620` non-US rows removed → deduplicated by `OPIS Truckstop ID` keeping the lowest retail price (`330` lower-price replacements, `575` higher/equal ignored) → `6,626` unique US stations.
- Offline geocoding matches `6,166 / 6,626` stations (`93.06%`) via city centroids (`460` unresolved across `335` unincorporated/neighborhood names). A backfill job using Census Gazetteer or rate-limited Nominatim can cover the remaining ~7%.
- **Starting tank:** Defaults to `start_full=true` (pass `start_full=false` to model an empty start).
- **Zero stop penalty tradeoff:** Exact continuous pricing triggers small top-ups along rising price corridors (e.g., `0.22 gal` in Watkins, CO). Skipping the 6 micro-stops under `2.5 gal` cuts NY → LA from `17` stops to `11` for about `$0.33` extra; a configurable `min_fill_gallons` constraint is a natural production follow-up.
- **Scaling path:** Swap `LocMemCache` → Redis and `StationSpatialIndex` → PostGIS `ST_DWithin` (GiST index) when scaling beyond a single worker or larger station datasets.

## Attribution

- US city coordinates: [SimpleMaps US Cities Database (Basic)](https://simplemaps.com/data/us-cities)
- Routing geometry: Public [OSRM](https://project-osrm.org/) demo server
- Map tiles: © [OpenStreetMap](https://www.openstreetmap.org/copyright) contributors (via Leaflet)