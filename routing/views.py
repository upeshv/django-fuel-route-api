import json

from django.db import DatabaseError
from django.http import HttpResponse
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from routing.models import FuelStation
from routing.serializers import RouteRequestSerializer
from routing.services.route_service import RouteServiceError, build_optimal_fuel_route


def _safe_json_for_script(data: dict) -> str:
    return (
        json.dumps(data, separators=(",", ":"))
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )


class HealthCheckView(APIView):
    """Lightweight readiness endpoint reporting DB and geocoded station counts."""

    def get(self, request):
        try:
            total = FuelStation.objects.count()
            geocoded = FuelStation.objects.filter(
                latitude__isnull=False, longitude__isnull=False
            ).count()
        except DatabaseError:
            return Response(
                {"status": "error", "database": "unavailable"},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        return Response(
            {
                "status": "ok" if geocoded > 0 else "degraded",
                "stations_total": total,
                "stations_geocoded": geocoded,
            }
        )


class OptimalFuelRouteView(APIView):
    """
    Compute the driving route and minimum-cost refueling stops between two US locations.
    Supports both POST (JSON body) and GET (query params) for easy testing.
    """

    def _handle(self, data):
        serializer = RouteRequestSerializer(data=data)
        if not serializer.is_valid():
            return Response(
                {"error": "Invalid request parameters.", "details": serializer.errors},
                status=status.HTTP_400_BAD_REQUEST,
            )

        params = serializer.validated_data
        try:
            payload = build_optimal_fuel_route(
                params["start"],
                params["finish"],
                start_full=params["start_full"],
                full_geometry=params["full_geometry"],
            )
        except RouteServiceError as exc:
            return Response({"error": str(exc)}, status=exc.status_code)

        return Response(payload, status=status.HTTP_200_OK)

    def post(self, request):
        return self._handle(request.data)

    def get(self, request):
        return self._handle(request.query_params)


class RouteMapPreviewView(APIView):
    """Render an interactive Leaflet map preview for visual verification and demos."""

    def get(self, request):
        serializer = RouteRequestSerializer(data=request.query_params)
        if not serializer.is_valid():
            return Response(
                {"error": "Provide valid start and finish query params.", "details": serializer.errors},
                status=status.HTTP_400_BAD_REQUEST,
            )

        params = serializer.validated_data
        try:
            payload = build_optimal_fuel_route(
                params["start"],
                params["finish"],
                start_full=params["start_full"],
                full_geometry=False,
            )
        except RouteServiceError as exc:
            return Response({"error": str(exc)}, status=exc.status_code)

        data_json = _safe_json_for_script(payload)
        html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Optimal Fuel Route Map</title>
  <link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css" />
  <style>
    html, body {{ margin: 0; padding: 0; height: 100%; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; }}
    #map {{ width: 100%; height: 100%; }}
    .summary {{
      position: fixed; top: 14px; right: 14px; z-index: 1000;
      background: rgba(255, 255, 255, 0.96); padding: 12px 16px;
      border-radius: 8px; box-shadow: 0 2px 12px rgba(0, 0, 0, 0.16);
      max-width: 300px; font-size: 13px; line-height: 1.5;
    }}
    .summary h3 {{ margin: 0 0 6px; font-size: 15px; }}
  </style>
</head>
<body>
  <div id="map"></div>
  <div class="summary" id="summary"></div>
  <script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
  <script>
    const payload = {data_json};
    const map = L.map("map");
    L.tileLayer("https://tile.openstreetmap.org/{{z}}/{{x}}/{{y}}.png", {{
      maxZoom: 18,
      referrerPolicy: "strict-origin-when-cross-origin",
      attribution: "&copy; OpenStreetMap contributors"
    }}).addTo(map);

    function el(tag, text) {{
      const node = document.createElement(tag);
      if (text !== undefined) node.textContent = text;
      return node;
    }}

    const summary = document.getElementById("summary");
    summary.appendChild(el("h3", payload.route.start.resolved_name + " → " + payload.route.finish.resolved_name));
    summary.appendChild(el("div", "Distance: " + payload.route.total_distance_miles.toFixed(1) + " mi (" + payload.route.estimated_duration_hours.toFixed(1) + " hrs)"));
    summary.appendChild(el("div", "Total Fuel Cost: $" + payload.fuel_summary.total_fuel_cost_usd.toFixed(2)));
    summary.appendChild(el("div", "Fuel Purchased: " + payload.fuel_summary.total_gallons_purchased.toFixed(2) + " gal across " + payload.fuel_summary.stop_count + " stops"));
    summary.appendChild(el("div", "External API Calls: " + payload.meta.external_api_calls + " (cache hit: " + payload.meta.cache_hit + ")"));

    const geoLayer = L.geoJSON(payload.map, {{
      style: () => ({{ color: "#2563eb", weight: 4, opacity: 0.85 }}),
      pointToLayer: (feature, latlng) => {{
        const k = feature.properties.kind;
        const color = k === "start" ? "#16a34a" : (k === "finish" ? "#dc2626" : "#f59e0b");
        return L.circleMarker(latlng, {{
          radius: k === "fuel_stop" ? 7 : 9,
          fillColor: color,
          color: "#111827",
          weight: 1.5,
          fillOpacity: 0.92
        }});
      }},
      onEachFeature: (feature, layer) => {{
        const p = feature.properties;
        const box = document.createElement("div");
        if (p.kind === "fuel_stop") {{
          box.appendChild(el("strong", "Stop #" + p.stop_number + ": " + p.name));
          box.appendChild(el("div", p.city + ", " + p.state + " (Mile " + p.mile_marker.toFixed(1) + ")"));
          box.appendChild(el("div", "$" + p.price_per_gallon.toFixed(3) + "/gal × " + p.gallons_purchased.toFixed(2) + " gal = $" + p.cost_usd.toFixed(2)));
          layer.bindPopup(box);
        }} else if (p.kind === "start" || p.kind === "finish") {{
          box.appendChild(el("strong", p.kind.toUpperCase() + ": " + p.label));
          layer.bindPopup(box);
        }}
      }}
    }}).addTo(map);

    map.fitBounds(geoLayer.getBounds(), {{ padding: [30, 30] }});
  </script>
</body>
</html>"""
        response = HttpResponse(html, content_type="text/html; charset=utf-8")
        response["Referrer-Policy"] = "strict-origin-when-cross-origin"
        return response