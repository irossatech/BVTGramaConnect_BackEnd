"""Shapes from docs/api-contract.md, section 17."""

from collections.abc import Mapping

from django.core.validators import URLValidator
from django.utils.translation import gettext as _
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from apps.accounts.serializers import describer_from
from apps.geography.models import AreaLevel
from grama.params import DbIdField

from .models import Ad


def absolute(request, field) -> str:
    return request.build_absolute_uri(field.url) if request is not None else field.url


class AdWriteSerializer(serializers.Serializer):
    """POST (multipart, with `image` or `video`) and PATCH (multipart with a new image or video, or JSON).
    The files themselves are checked in services; `duration_s` is the phone's measure of the video."""

    title = serializers.CharField(max_length=80)
    link = serializers.CharField(max_length=500, required=False, allow_blank=True, default="")
    area_level = serializers.ChoiceField(choices=AreaLevel.choices)
    area_id = DbIdField()
    starts_on = serializers.DateField(required=False, allow_null=True, default=None)
    ends_on = serializers.DateField(required=False, allow_null=True, default=None)
    is_active = serializers.BooleanField(required=False, default=True)
    duration_s = serializers.IntegerField(required=False, allow_null=True, min_value=1, max_value=32767)

    def to_internal_value(self, data):
        if not isinstance(data, Mapping):  # a JSON list or text: DRF's own 400 "Invalid data"
            return super().to_internal_value(data)
        # An empty string means "none", in multipart forms and JSON alike.
        if hasattr(data, "dict"):
            data = data.dict()
        data = {
            key: (None if key in ("starts_on", "ends_on", "duration_s") and value == "" else value)
            for key, value in data.items()
        }
        return super().to_internal_value(data)

    def validate_link(self, value):
        value = value.strip()
        if value:
            # Only https (decision of 2026-11-13, audit WEB-SEC-010): no plain http, and no javascript:,
            # intent:, file: or similar links in the app. Saved ads keep their link until it is changed.
            URLValidator(schemes=["https"], message=_("Give an https:// link."))(value)
        return value


class AdViewSerializer(serializers.Serializer):
    """POST /ads/<id>/view/ (BVTGC-220): the seconds of a video watched; ignored for a picture."""

    watched_s = serializers.IntegerField(required=False, allow_null=True, min_value=0, max_value=86_400)


class AdAreaSerializer(serializers.Serializer):
    level = serializers.ChoiceField(choices=AreaLevel.choices)
    id = serializers.IntegerField()
    name = serializers.CharField()


class AdminAdSerializer(serializers.ModelSerializer):
    image = serializers.SerializerMethodField()
    video = serializers.SerializerMethodField()
    area = serializers.SerializerMethodField()

    class Meta:
        model = Ad
        fields = [
            "id", "title", "image", "video", "duration_s", "link", "area", "starts_on", "ends_on", "is_active",
            "views", "clicks", "created_at", "updated_at",
        ]
        read_only_fields = ["views", "clicks"]

    def get_image(self, obj) -> str:
        return absolute(self.context.get("request"), obj.image)

    def get_video(self, obj) -> str:
        return absolute(self.context.get("request"), obj.video) if obj.video else ""

    @extend_schema_field(AdAreaSerializer)
    def get_area(self, obj):
        described = describer_from(self.context).describe(obj.area)
        return {"level": obj.area_level, "id": obj.area_id, "name": described["name"] if described else ""}


class PublicAdSerializer(serializers.ModelSerializer):
    """Only what the banner needs: never who made it or anything internal."""

    image = serializers.SerializerMethodField()
    video = serializers.SerializerMethodField()
    #: BVTGC-220: people who saw it (up to ADS_PUBLIC_MAX_AGE old, the list is cached), and the seconds of this ad's
    #: video the app waits before POST /ads/<id>/view/: the setting, never more than the video's length.
    view_after_s = serializers.SerializerMethodField()

    class Meta:
        model = Ad
        fields = ["id", "title", "image", "video", "duration_s", "link", "views", "view_after_s"]

    def get_view_after_s(self, obj) -> int:
        from .services import needed_s, view_after_s

        if "_view_after_s" not in self.context:  # the setting is read once per list
            self.context["_view_after_s"] = view_after_s()
        return needed_s(obj, self.context["_view_after_s"])

    def get_image(self, obj) -> str:
        return absolute(self.context.get("request"), obj.image)

    def get_video(self, obj) -> str:
        return absolute(self.context.get("request"), obj.video) if obj.video else ""
