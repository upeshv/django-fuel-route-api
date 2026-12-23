# Fuel Route API

Django REST Framework service that computes a US driving route between two locations and returns the minimum-cost refueling plan for a vehicle with a 500-mile range and 10 MPG fuel economy.

## Design Overview

- **External API calls:** Standard `City, ST` inputs resolve offline against `data/us_cities_coords.csv`, so a typical route makes one pooled request to OSRM (`overview=full&geometries=geojson&steps=false`). Street addresses or unmatched cities fall back to Nominatim (with short negative caching for misses) and are cached in Django's cache.
- **Corridor search (`routing/services/spatial_index.py`):** Loads the 6,166 geocoded stations once into an in-memory `0.5° × 0.5°` lat/lon grid (~83 ms warm-up), simplifies the OSRM polyline to ~15-mile segments, and projects nearby bucket candidates onto each segment (~41 ms for the 2,809.3-mile NY to LA route).
- **Fuel optimization (`routing/services/fuel_optimizer.py`):** Uses a monotonic stack to find the next strictly cheaper station within 500 miles in `O(n)` time (0.75 ms on 640 corridor stations). It buys partial fills when a cheaper station is reachable ahead and fills up otherwise.
- **Response size & caching (`routing/services/route_service.py`):** Corridor matching always uses the full OSRM vertex list, while the returned GeoJSON `LineString` is thinned to at most 1,200 points by default (pass `full_geometry=true` for raw coordinates). Repeated requests with normalized whitespace hit `LocMemCache` with `0` external calls.
- **Hardening:** Strict input sanitization (control characters rejected, numeric env/coordinate/price bounds checked for `NaN`/`inf`), database `CheckConstraint`s for positive prices and valid paired coordinates, per-IP rate limiting (`ROUTE_RATE_LIMIT`, default `60/min`) on route and map endpoints, normalized JSON error payloads, and `json_script` serialization in the map template.

## Local Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env  # optional local overrides
python manage.py migrate
python manage.py load_fuel_stations
python manage.py runserver
```

Run the test suite (external calls mocked, no internet required):

```bash
pytest -v
```

A Postman collection is included at `docs/fuel-route-api.postman_collection.json`.

## Endpoints

| Method | Path | Notes |
| --- | --- | --- |
| `GET` | `/api/v1/health/` | DB readiness, total stations (`6,626`), geocoded count (`6,166`), exempt from throttling |
| `POST` / `GET` | `/api/v1/route/` | Route details, fuel summary, ordered stops, GeoJSON `FeatureCollection`, telemetry |
| `GET` | `/api/v1/route/map/?start=...&finish=...` | Leaflet + OpenStreetMap preview of the route and stops |

```bash
curl -X POST [http://127.0.0.1:8000/api/v1/route/](http://127.0.0.1:8000/api/v1/route/) \
  -H "Content-Type: application/json" \
  -d '{"start":"New York, NY","finish":"Los Angeles, CA"}'
```

### Sample Response (Trimmed, NY → LA)

```json
{
  "route": {
    "start": { "query": "New York, NY", "resolved_name": "New York, NY", "geocoding_source": "local_city_index" },
    "finish": { "query": "Los Angeles, CA", "resolved_name": "Los Angeles, CA", "geocoding_source": "local_city_index" },
    "total_distance_miles": 2809.3,
    "estimated_duration_hours": 50.2
  },
  "fuel_summary": {
    "total_fuel_cost_usd": 696.62,
    "total_gallons_consumed": 280.93,
    "starting_fuel_gallons": 50.0,
    "total_gallons_purchased": 230.93,
    "remaining_fuel_gallons": 0.0,
    "weighted_avg_price_per_gallon": 3.0165,
    "stop_count": 17
  },
  "fuel_stops": [
    {
      "stop_number": 1,
      "name": "SHEETZ #639",
      "city": "Youngstown",
      "state": "OH",
      "mile_marker": 393.2,
      "price_per_gallon": 3.059,
      "gallons_purchased": 5.86,
      "cost_usd": 17.91
    }
  ],
  "map": { "type": "FeatureCollection", "features": ["..."] },
  "meta": { "cache_hit": false, "external_api_calls": 1, "corridor_candidates_evaluated": 640 }
}
```

## Data Cleaning & Trade-offs

- **CSV cleaning (`load_fuel_stations`):** `8,151` rows read → `620` non-US rows skipped → deduplicated by `OPIS Truckstop ID` keeping the lowest retail price (`330` lower-price replacements, `575` higher/equal ignored) → `6,626` unique US stations.
- **Coordinate coverage:** Offline city-centroid matching resolves `6,166 / 6,626` stations (`93.06%`), `460` remain unresolved across `335` unincorporated places or neighborhoods. An offline backfill job (Census Gazetteer or rate-limited Nominatim) could close the remaining ~7%.
- **Starting tank:** Defaults to `start_full=true` (pass `start_full=false` to model starting empty).
- **Zero stop penalty:** Exact continuous optimization inserts small top-ups along rising price corridors (for example, `0.22 gal` in Watkins, CO). Skipping the 6 stops under `2.5 gal` drops NY → LA from `17` stops to `11` for about `$0.33` extra, adding a `min_fill_gallons` parameter is the natural next step for real fleet dispatch.
- **Scaling path:** Replace `LocMemCache` with Redis (needed for shared cache and throttle counters across multiple workers), swap `StationSpatialIndex` for PostGIS `ST_DWithin` with a GiST index on larger datasets, and run a self-hosted OSRM instance instead of the public demo server.

## Attribution

- US city coordinates: [SimpleMaps US Cities Database (Basic)](https://simplemaps.com/data/us-cities)
- Routing engine: Public [OSRM](https://project-osrm.org/) demo server
- Map tiles: © [OpenStreetMap](https://www.openstreetmap.org/copyright) contributors (via Leaflet)