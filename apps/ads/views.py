"""Home banner ads API: docs/api-contract.md, section 17.

GET /api/v1/ads/?village_id=12   the banners for that village's Home (public, no login)
GET /api/v1/ads/?area_level=MANDAL&area_id=4   the same for an official's wider area (2026-12-16)
POST /api/v1/ads/<id>/view/      this install (X-Citizen-Token, BVTGC-220) or this official (their login) saw the ad
/api/v1/admin/ads/               the Super Admin's list, create, change and delete
"""

from django.conf import settings
from django.shortcuts import get_object_or_404
from django.utils.decorators import method_decorator
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.cache import cache_control
from drf_spectacular.types import OpenApiTypes
from django.core.cache import caches
from drf_spectacular.utils import OpenApiParameter, extend_schema, inline_serializer
from rest_framework import mixins, status, viewsets
from rest_framework import serializers as drf_serializers
from rest_framework.throttling import SimpleRateThrottle
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.authentication import GramaJWTAuthentication
from apps.accounts.permissions import PLATFORM, HasPerm
from apps.geography.areas import AreaRef, area_exists
from apps.geography.models import AreaLevel, Village
from grama.exceptions import ApiError, AuthError, village_not_found
from grama.params import is_number

from . import services
from .models import Ad
from .serializers import AdminAdSerializer, AdViewSerializer, AdWriteSerializer, PublicAdSerializer


def village_from(request) -> int:
    """The same answers as /contacts/: 400 without a number, 404 for an unknown or inactive village."""
    raw = request.query_params.get("village_id", "").strip()
    if not is_number(raw):
        raise ApiError("validation_error", _("Give a village id."), fields={"village_id": [_("Give a village id.")]})
    village_id = int(raw)
    if not Village.objects.active().filter(id=village_id).exists():
        raise village_not_found()
    return village_id


def area_from(request) -> AreaRef:
    """village_id (the citizen's Home, as before), or area_level and area_id (an official's Home, 2026-12-16).
    Neither: 400 on village_id as before. A wrong pair: 400; an unknown or switched-off area: 404."""
    params = request.query_params
    level = params.get("area_level", "").strip().upper()
    if "village_id" in params or not level:
        return AreaRef(AreaLevel.VILLAGE, village_from(request))
    raw = params.get("area_id", "").strip()
    if level not in AreaLevel.values or not is_number(raw):
        raise ApiError(
            "validation_error", _("Give both level and area_id."), fields={"area_id": [_("Give a level and a numeric area_id.")]}
        )
    area = AreaRef(level, int(raw))
    if level == AreaLevel.VILLAGE:
        if not Village.objects.active().filter(id=area.id).exists():
            raise village_not_found()
    elif not area_exists(area, active_only=True):
        raise ApiError("not_found", _("No such area."), status=status.HTTP_404_NOT_FOUND)
    return area


@method_decorator(cache_control(public=True, max_age=settings.ADS_PUBLIC_MAX_AGE), name="dispatch")
class PublicAdsView(APIView):
    permission_classes = [AllowAny]
    authentication_classes: list = []

    @extend_schema(
        summary="Banner ads for a village's Home, or an official's area, newest first",
        parameters=[
            OpenApiParameter("village_id", OpenApiTypes.INT, description="A citizen's village (or give area_level and area_id)"),
            OpenApiParameter("area_level", OpenApiTypes.STR, enum=["STATE", "DISTRICT", "MANDAL", "VILLAGE"]),
            OpenApiParameter("area_id", OpenApiTypes.INT),
        ],
        responses=PublicAdSerializer(many=True),
    )
    def get(self, request):
        ads = services.for_area(area_from(request))
        return Response(PublicAdSerializer(ads, many=True, context={"request": request}).data)


def official_or_none(request):
    """The official whose app login came with the call, or None (no login, or a citizen's wallet login: the call
    counts the install then). A bad or expired token is 401, as anywhere."""
    from apps.accounts import authz
    from apps.citizens.services import TOKEN_HEADER

    try:
        found = GramaJWTAuthentication().authenticate(request) if request.META.get("HTTP_AUTHORIZATION") else None
    except AuthError:
        if (request.META.get(TOKEN_HEADER) or "").strip():
            return None  # a citizen app's stale wallet login next to its install token: the install counts
        raise
    user = found[0] if found else None
    request._ad_citizen_user = user if user is not None and authz.is_citizen_account(user) else None
    if user is None or authz.is_citizen_account(user) or not authz.official_grants(user):
        return None
    return user


def citizen_account_or_none(request):
    """The citizen wallet account whose login came with the call (found by official_or_none), or None. A deleted
    or blocked account counts as the install."""
    from apps.citizens.models import CitizenAccount

    user = getattr(request, "_ad_citizen_user", None)
    if user is None or not user.is_active:
        return None
    return CitizenAccount.objects.filter(user=user, deleted_at__isnull=True).first()


class AdViewThrottle(SimpleRateThrottle):
    """AD_VIEW_RATE (120 an hour) per citizen app install, keyed on its token's hash, or per official; the shared cache."""

    cache = caches["throttle"]
    scope = "ad_view"

    def get_cache_key(self, request, view):
        from apps.citizens.services import TOKEN_HEADER, hash_token

        official = getattr(request, "_ad_official", None)
        if official is not None:
            return self.cache_format % {"scope": self.scope, "ident": f"user:{official.pk}"}
        token = (request.META.get(TOKEN_HEADER) or "").strip()
        return self.cache_format % {"scope": self.scope, "ident": hash_token(token)} if token else None


class AdViewView(APIView):
    """The app tells the server that this install, or this official, saw an ad: a picture once shown on Home, a video
    after view_after_s seconds. Each install counts once per ad, each official once per ad (2026-12-16), and a
    citizen signed in to the wallet once per ad whatever the phone (2026-12-18); a repeat answers counted false. With
    an official's login and a citizen token, the official's login wins."""

    permission_classes = [AllowAny]
    authentication_classes: list = []
    throttle_classes = [AdViewThrottle]

    def get_authenticate_header(self, request):
        return 'Bearer realm="api"'  # a bad official login is 401, as anywhere (DRF makes it 403 without one)

    def initial(self, request, *args, **kwargs):
        # Who it is decides the throttle's key, so it is found before the throttle runs.
        request._ad_official = official_or_none(request)
        super().initial(request, *args, **kwargs)

    @extend_schema(
        summary="This install (X-Citizen-Token) or this official (Bearer) saw the ad (counted once each)",
        request=AdViewSerializer,
        responses=inline_serializer(
            "AdViewCounted", {"views": drf_serializers.IntegerField(), "counted": drf_serializers.BooleanField()}
        ),
    )
    def post(self, request, pk):
        from apps.citizens.services import device_from_request

        official = request._ad_official
        device = None if official is not None else device_from_request(request)  # 401 citizen_token_invalid
        account = None if official is not None else citizen_account_or_none(request)  # once per account (2026-12-18)
        data = AdViewSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        return Response(
            services.count_view(device, int(pk), data.validated_data.get("watched_s"), user=official, account=account)
        )


class AdClickThrottle(AdViewThrottle):
    """AD_CLICK_RATE (120 an hour) per citizen app install or per official, like the views."""

    scope = "ad_click"


class AdClickView(APIView):
    """The app tells the server that this install, or this official, tapped an ad's link (console review item 6,
    2026-12-29). Counted once per install (or official) per ad per India day; a repeat is still 204. With an
    official's login and a citizen token, the official's login wins."""

    permission_classes = [AllowAny]
    authentication_classes: list = []
    throttle_classes = [AdClickThrottle]

    def get_authenticate_header(self, request):
        return 'Bearer realm="api"'

    def initial(self, request, *args, **kwargs):
        request._ad_official = official_or_none(request)
        super().initial(request, *args, **kwargs)

    @extend_schema(
        summary="This install (X-Citizen-Token) or this official (Bearer) tapped the ad's link (once a day each)",
        request=None,
        responses={204: None},
    )
    def post(self, request, pk):
        from apps.citizens.services import device_from_request

        official = request._ad_official
        device = None if official is not None else device_from_request(request)  # 401 citizen_token_invalid
        services.count_click(device, int(pk), user=official)
        return Response(status=status.HTTP_204_NO_CONTENT)


class AdminAdViewSet(
    mixins.ListModelMixin, mixins.RetrieveModelMixin, mixins.DestroyModelMixin, viewsets.GenericViewSet
):
    permission_classes = [IsAuthenticated, HasPerm("ads.manage_ad", PLATFORM, gettext_lazy("Only Super Admins can do this."))]
    serializer_class = AdminAdSerializer
    parser_classes = [MultiPartParser, FormParser, JSONParser]
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]
    queryset = Ad.objects.order_by("-created_at", "-id")

    def get_object(self) -> Ad:
        return get_object_or_404(Ad, pk=self.kwargs["pk"])

    def _out(self, ad: Ad, code=status.HTTP_200_OK):
        return Response(AdminAdSerializer(ad, context=self.get_serializer_context()).data, status=code)

    def _files(self, request, data) -> dict:
        return {
            "image": request.FILES.get("image"),
            "video": request.FILES.get("video"),
            "duration_s": data.validated_data.pop("duration_s", None),
        }

    @extend_schema(summary="New ad (multipart, with the banner image or video)",
                   request={"multipart/form-data": AdWriteSerializer}, responses={201: AdminAdSerializer})
    def create(self, request):
        data = AdWriteSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        ad = services.create(request.user, data.validated_data, **self._files(request, data))
        return self._out(ad, status.HTTP_201_CREATED)

    @extend_schema(summary="Change an ad: multipart with a new image or video, or JSON with only the details",
                   request=AdWriteSerializer, responses=AdminAdSerializer)
    def partial_update(self, request, pk=None):
        ad = self.get_object()
        data = AdWriteSerializer(data=request.data, partial=True)
        data.is_valid(raise_exception=True)
        return self._out(services.update(request.user, ad, data.validated_data, **self._files(request, data)))

    @extend_schema(summary="Delete an ad, its image and its video", responses={204: None})
    def destroy(self, request, pk=None):
        services.delete(request.user, self.get_object())
        return Response(status=status.HTTP_204_NO_CONTENT)
