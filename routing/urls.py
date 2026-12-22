from django.urls import path

from routing.views import HealthCheckView, OptimalFuelRouteView, RouteMapPreviewView

app_name = "routing"

urlpatterns = [
    path("health/", HealthCheckView.as_view(), name="health"),
    path("route/", OptimalFuelRouteView.as_view(), name="route"),
    path("route/map/", RouteMapPreviewView.as_view(), name="route-map"),
]