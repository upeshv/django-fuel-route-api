from rest_framework.views import exception_handler


def api_exception_handler(exc, context):
    """Normalize DRF error responses to {'error': ..., 'details': ...}."""
    response = exception_handler(exc, context)
    if response is None:
        return None

    data = response.data
    if isinstance(data, dict) and "error" in data:
        return response

    if isinstance(data, dict) and "detail" in data:
        response.data = {"error": str(data["detail"])}
    else:
        response.data = {"error": "Request failed.", "details": data}
    return response