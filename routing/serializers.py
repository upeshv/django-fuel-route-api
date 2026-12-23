import re

from rest_framework import serializers

from routing.services.city_data import clean_text

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")


def _sanitize_location(value: str) -> str:
    if _CONTROL_CHAR_RE.search(value):
        raise serializers.ValidationError("Control characters are not allowed.")
    cleaned = clean_text(value)
    if not cleaned:
        raise serializers.ValidationError("Location cannot be blank.")
    return cleaned


class RouteRequestSerializer(serializers.Serializer):
    start = serializers.CharField(
        max_length=200,
        trim_whitespace=False,
        help_text="Start location within the USA (e.g., 'New York, NY').",
    )
    finish = serializers.CharField(
        max_length=200,
        trim_whitespace=False,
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
        help_text="Return full OSRM geometry instead of thinned display coordinates.",
    )

    def validate_start(self, value: str) -> str:
        return _sanitize_location(value)

    def validate_finish(self, value: str) -> str:
        return _sanitize_location(value)