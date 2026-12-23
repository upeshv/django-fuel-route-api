from django.db import DatabaseError
from django.shortcuts import render
from rest_framework import status
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle
from rest_framework.views import APIView

from routing.models import FuelStation
from routing.serializers import RouteRequestSerializer
from routing.services.route_service import RouteServiceError, build_optimal_fuel_route


class RouteRateThrottle(AnonRateThrottle):
    scope = "route"


class HealthCheckView(APIView):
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
    throttle_classes = [RouteRateThrottle]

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
    throttle_classes = [RouteRateThrottle]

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

        response = render(request, "routing/route_map.html", {"payload": payload})
        # OSM tile servers reject requests without a Referer header.
        response["Referrer-Policy"] = "strict-origin-when-cross-origin"
        return response