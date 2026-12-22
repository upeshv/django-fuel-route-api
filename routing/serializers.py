from rest_framework import serializers


class RouteRequestSerializer(serializers.Serializer):
    start = serializers.CharField(
        max_length=200,
        trim_whitespace=True,
        help_text="Start location within the USA (e.g., 'New York, NY').",
    )
    finish = serializers.CharField(
        max_length=200,
        trim_whitespace=True,
        help_text="Finish location within the USA (e.g., 'Los Angeles, CA').",
    )
    start_full = serializers.BooleanField(
        required=False,
        default=True,
        help_text="Assume vehicle starts with a full 50-gallon tank.",
    )
    full_geometry = serializers.BooleanField(
        required=False,
        default=False,
        help_text="Return full OSRM vertex list instead of ~1,200-point display geometry.",
    )