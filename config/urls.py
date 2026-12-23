from django.contrib import admin
from django.http import JsonResponse
from django.urls import include, path
from django.views.defaults import page_not_found, server_error


def api_not_found(request, exception):
    if request.path.startswith("/api/"):
        return JsonResponse({"error": "Endpoint not found."}, status=404)
    return page_not_found(request, exception)


def api_server_error(request):
    if request.path.startswith("/api/"):
        return JsonResponse({"error": "Internal server error."}, status=500)
    return server_error(request)


handler404 = api_not_found
handler500 = api_server_error

urlpatterns = [
    path("admin/", admin.site.urls),
    path("api/v1/", include("routing.urls")),
]