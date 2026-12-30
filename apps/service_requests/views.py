"""Services, products and their requests API: docs/api-contract.md, section 16.

Public (no login):          GET services/, GET products/?village_id=
Citizens (X-Citizen-Token): create and list their own requests (citizen/service-requests/, citizen/product-requests/).
Officials (JWT or session): list, read and change the requests they may see (service-requests/, product-requests/).
Super Admin:                admin/services/ and admin/products/ list, create, change, reorder.

Products (BVTGC-248) are the same views with kind PRODUCT: a service's URL never shows a product or its requests,
and the other way round (404).
"""


from datetime import timedelta

from django.conf import settings
from django.db.models import Count, Prefetch, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.cache import cache_control
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import generics, serializers, status
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.permissions import PLATFORM, HasPerm
from apps.citizens import services as citizens
from apps.citizens import services_account
from apps.citizens.views import TOKEN_PARAM, CitizenView
from grama.exceptions import ApiError
from grama.pagination import use_known_count
from grama.params import is_number

from . import selectors, services
from .models import Kind, RequestStatus, Service, ServiceRequest, ServiceRequestEvent
from .serializers import (
    AdminProductSerializer,
    AdminServiceSerializer,
    CitizenServiceRequestSerializer,
    CitizenServiceRequestWriteSerializer,
    ProductRequestSerializer,
    ProductSerializer,
    ProductWriteSerializer,
    ServiceOrderSerializer,
    ServiceRequestSerializer,
    ServiceRequestUpdateSerializer,
    ServiceRequestWithoutContactSerializer,
    ServiceSerializer,
    ServiceWriteSerializer,
)

MY_REQUESTS_LIMIT = 50


def with_related(queryset):
    return queryset.select_related("service", "village__mandal__district", "assigned_to", "device").prefetch_related(
        Prefetch("history", queryset=ServiceRequestEvent.objects.select_related("by", "assigned_to"))
    )


# --- Public and citizens ---------------------------------------------------------------------------


@method_decorator(cache_control(public=True, max_age=settings.SERVICES_PUBLIC_MAX_AGE), name="dispatch")
class PublicServicesView(APIView):
    permission_classes = [AllowAny]
    authentication_classes: list = []

    @extend_schema(summary="The services citizens can ask for, in Home order", responses=ServiceSerializer(many=True))
    def get(self, request):
        return Response(ServiceSerializer(selectors.active_services(), many=True, context={"request": request}).data)


@method_decorator(cache_control(public=True, max_age=settings.SERVICES_PUBLIC_MAX_AGE), name="dispatch")
class PublicProductsView(APIView):
    permission_classes = [AllowAny]
    authentication_classes: list = []

    @extend_schema(
        summary="The products sold in a village, in Home order (BVTGC-248); [] without a village or a Distributor there",
        parameters=[OpenApiParameter("village_id", OpenApiTypes.INT)],
        responses=ProductSerializer(many=True),
    )
    def get(self, request):
        try:
            village_id = int(request.query_params.get("village_id") or 0)
        except ValueError:
            village_id = 0
        rows = selectors.products_for_village(village_id).prefetch_related("areas")
        return Response(ProductSerializer(rows, many=True, context={"request": request}).data)


class CitizenServiceRequestsView(CitizenView):
    kind = Kind.SERVICE

    @extend_schema(
        summary="This install's service requests, newest first",
        parameters=TOKEN_PARAM,
        responses=CitizenServiceRequestSerializer(many=True),
    )
    def get(self, request):
        device = citizens.device_from_request(request)
        # Only this install's requests (decided 2026-11-09 on audit BE_01, BE-SEC-002): they hold
        # the citizen's name, phone and address, and the Android ID that links installs is sent by the
        # app unchecked. The daily limit and blocks still count every install of the phone.
        rows = with_related(ServiceRequest.objects.filter(device=device, kind=self.kind)).order_by("-created_at", "-id")
        return Response(CitizenServiceRequestSerializer(rows[:MY_REQUESTS_LIMIT], many=True).data)

    @extend_schema(
        summary="Ask the officials of your village for help with a service",
        parameters=TOKEN_PARAM,
        request=CitizenServiceRequestWriteSerializer,
        responses={201: CitizenServiceRequestSerializer, 200: CitizenServiceRequestSerializer},
    )
    def post(self, request):
        device = citizens.device_from_request(request)
        data = CitizenServiceRequestWriteSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        # The discount goes by the wallet login sent with the phone's token (BVTGC-250); a bad one pays the normal price.
        subscriber = services_account.subscriber_from_login(request)
        created = services.create_request(device, **data.validated_data, subscriber=subscriber, kind=self.kind)
        # 200 for a repeat of an earlier send (same client_ref): the request as it is now.
        code = status.HTTP_200_OK if getattr(created, "repeated", False) else status.HTTP_201_CREATED
        created = with_related(ServiceRequest.objects.filter(pk=created.pk)).get()
        return Response(CitizenServiceRequestSerializer(created).data, status=code)


class CancelReasonSerializer(serializers.Serializer):
    reason = serializers.CharField(max_length=300, required=False, allow_blank=True, default="")


class CitizenCancelServiceRequestView(CitizenView):
    kind = Kind.SERVICE

    @extend_schema(
        summary="Cancel one of this install's requests while it is New, Approved or In progress",
        parameters=TOKEN_PARAM,
        request=CancelReasonSerializer,
        responses=CitizenServiceRequestSerializer,
    )
    def post(self, request, pk):
        device = citizens.device_from_request(request)
        data = CancelReasonSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        cancelled = services.cancel_request(device, pk, data.validated_data["reason"], kind=self.kind)
        cancelled = with_related(ServiceRequest.objects.filter(pk=cancelled.pk)).get()
        return Response(CitizenServiceRequestSerializer(cancelled).data)


# --- Officials --------------------------------------------------------------------------------------

VIEW_PERM = HasPerm(selectors.VIEW, message=gettext_lazy("Your role cannot see service requests."))

#: Finished requests.
CLOSED = (RequestStatus.COMPLETED, RequestStatus.REJECTED, RequestStatus.CANCELLED)

#: The largest ?older_than= (days): about ten years, so the date stays in range on every database.
MAX_OLDER_THAN_DAYS = 3650


class ServiceRequestListView(generics.ListAPIView):
    permission_classes = [IsAuthenticated, VIEW_PERM]
    serializer_class = ServiceRequestSerializer
    kind = Kind.SERVICE

    @extend_schema(
        summary="Service requests you may see, newest change first, with counts per status",
        parameters=[
            OpenApiParameter("status", OpenApiTypes.STR, enum=RequestStatus.values),
            OpenApiParameter("assigned", OpenApiTypes.STR, enum=["me", "none"],
                             description="me: only those assigned to you; none: those with no official assigned"),
            OpenApiParameter("older_than", OpenApiTypes.INT,
                             description="Open requests (New, Approved, In progress) made more than this many days ago"),
            OpenApiParameter("district", OpenApiTypes.INT, description="Requests from villages in this district"),
            OpenApiParameter("q", OpenApiTypes.STR, description="The citizen's name or phone"),
            OpenApiParameter("contact", OpenApiTypes.STR, enum=["0"],
                             description="0: leave out the citizen's phone, email and address (the console's table)"),
        ],
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)

    def get_serializer_class(self):
        # The console's table shows only the name; its panel reads one request with its details
        # (audit WEB-DP-001). The app's list still gets them: it shows them without a second call.
        if self.request.query_params.get("contact") == "0":
            return ServiceRequestWithoutContactSerializer
        return ServiceRequestSerializer

    def _filtered_except_status(self):
        params = self.request.query_params
        queryset = selectors.visible_requests(self.request.user, self.kind)
        if params.get("assigned") == "me":
            queryset = queryset.filter(assigned_to=self.request.user)
        elif params.get("assigned") == "none":  # console review item 2: nobody is working on it
            queryset = queryset.filter(assigned_to__isnull=True)
        older_than = params.get("older_than", "").strip()
        if older_than:
            if not is_number(older_than) or int(older_than) > MAX_OLDER_THAN_DAYS:
                message = _("Give a number of days from 0 to %(n)d.") % {"n": MAX_OLDER_THAN_DAYS}
                raise ApiError("validation_error", message, fields={"older_than": [message]})
            since = timezone.now() - timedelta(days=int(older_than))
            queryset = queryset.exclude(status__in=CLOSED).filter(created_at__lt=since)
        district = params.get("district", "").strip()
        if district:
            if not is_number(district):
                message = _("Give a district id.")
                raise ApiError("validation_error", message, fields={"district": [message]})
            queryset = queryset.filter(village__mandal__district_id=int(district))
        query = " ".join(params.get("q", "").split())
        if query:
            digits = "".join(ch for ch in query if ch.isdigit())
            match = Q(name__icontains=query)
            if digits:
                match |= Q(phone__contains=digits)
            queryset = queryset.filter(match)
        return queryset

    def get_queryset(self):
        queryset = self._filtered_except_status()
        wanted = self.request.query_params.get("status", "").strip().upper()
        if wanted:
            if wanted not in RequestStatus.values:
                raise ApiError("validation_error", _("Unknown status."), fields={"status": RequestStatus.values})
            queryset = queryset.filter(status=wanted)
        return with_related(queryset).order_by("-updated_at", "-id")

    def list(self, request, *args, **kwargs):
        # One grouped count gives the tab counts and the page total (audit finding BE-DB-009).
        counts = {
            row["status"]: row["n"]
            for row in self._filtered_except_status().order_by().values("status").annotate(n=Count("id"))
        }
        queryset = self.get_queryset()  # checks ?status=
        wanted = self.request.query_params.get("status", "").strip().upper()
        use_known_count(self.paginator, counts.get(wanted, 0) if wanted else sum(counts.values()))
        page = self.paginate_queryset(queryset)
        selectors.prime_page(request.user, page)  # areas and assignees' roles once, not per row
        response = self.get_paginated_response(self.get_serializer(page, many=True).data)
        response.data["status_counts"] = {value: counts.get(value, 0) for value in RequestStatus.values}
        return response


class ServiceRequestDetailView(APIView):
    permission_classes = [IsAuthenticated, VIEW_PERM]
    kind = Kind.SERVICE
    serializer = ServiceRequestSerializer

    def get_object(self, pk) -> ServiceRequest:
        # Outside the official's reach answers 404, so its existence stays hidden; so does a request of the other kind.
        return get_object_or_404(with_related(selectors.visible_requests(self.request.user, self.kind)), pk=pk)

    def _out(self, pk):
        return Response(self.serializer(self.get_object(pk), context={"request": self.request}).data)

    @extend_schema(summary="One service request with its history", responses=ServiceRequestSerializer)
    def get(self, request, pk):
        return self._out(pk)

    @extend_schema(
        summary="Change the status, assign, or write a note to the citizen",
        request=ServiceRequestUpdateSerializer,
        responses=ServiceRequestSerializer,
    )
    def patch(self, request, pk):
        target = self.get_object(pk)
        data = ServiceRequestUpdateSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        values = data.validated_data
        services.update_request(
            request.user,
            target,
            status=values.get("status"),
            assigned_to=values["assigned_to"] if "assigned_to" in values else services.UNSET,
            note=values.get("note"),
        )
        # Not through visible_requests again: a Panchayat member who passed it on no longer sees it,
        # but still gets the saved request (with no allowed_actions) instead of a 404.
        saved = with_related(ServiceRequest.objects.all()).get(pk=target.pk)
        return Response(self.serializer(saved, context={"request": request}).data)


# --- Super Admin: the services list -------------------------------------------------------------------

MANAGE_SERVICES = HasPerm("service_requests.manage_services", PLATFORM, gettext_lazy("Only Super Admins can do this."))


ADMIN_SERIALIZER = {Kind.SERVICE: AdminServiceSerializer, Kind.PRODUCT: AdminProductSerializer}
WRITE_SERIALIZER = {Kind.SERVICE: ServiceWriteSerializer, Kind.PRODUCT: ProductWriteSerializer}


def _all_services(request, kind=Kind.SERVICE):
    rows = selectors.all_services(kind).prefetch_related("areas")
    return ADMIN_SERIALIZER[kind](rows, many=True, context={"request": request}).data


def _out(request, service, code=status.HTTP_200_OK):
    return Response(ADMIN_SERIALIZER[service.kind](service, context={"request": request}).data, status=code)


def _logo_removed(request) -> bool:
    """`"logo": null` in JSON, or an empty `logo` field in a form, takes the logo away."""
    return "logo" in request.data and not request.FILES.get("logo") and request.data.get("logo") in (None, "")


class AdminServicesView(APIView):
    permission_classes = [IsAuthenticated, MANAGE_SERVICES]
    parser_classes = [JSONParser, MultiPartParser, FormParser]
    kind = Kind.SERVICE

    @extend_schema(summary="Every service, hidden ones too, in Home order", responses=AdminServiceSerializer(many=True))
    def get(self, request):
        return Response(_all_services(request, self.kind))

    @extend_schema(summary="Add a service (JSON, or multipart with a `logo` image); the server makes its key and "
                           "puts it last", request=ServiceWriteSerializer, responses={201: AdminServiceSerializer})
    def post(self, request):
        data = WRITE_SERIALIZER[self.kind](data=request.data)
        data.is_valid(raise_exception=True)
        service = services.create_service(request.user, data.validated_data, request.FILES.get("logo"), kind=self.kind)
        return _out(request, service, status.HTTP_201_CREATED)


class AdminServiceDetailView(APIView):
    permission_classes = [IsAuthenticated, MANAGE_SERVICES]
    parser_classes = [JSONParser, MultiPartParser, FormParser]
    kind = Kind.SERVICE

    @extend_schema(summary="Change, hide or show a service; multipart with `logo` replaces the logo, "
                           '`"logo": null` removes it', request=ServiceWriteSerializer, responses=AdminServiceSerializer)
    def patch(self, request, key):
        service = get_object_or_404(Service, key=key, kind=self.kind)
        data = WRITE_SERIALIZER[self.kind](data=request.data, partial=True)
        data.is_valid(raise_exception=True)
        service = services.update_service(
            request.user, service, data.validated_data, request.FILES.get("logo"), remove_logo=_logo_removed(request)
        )
        return _out(request, service)

    @extend_schema(summary="Delete a hidden service no request uses (409 switch_off_first or service_in_use otherwise)",
                   responses={204: None})
    def delete(self, request, key):
        services.delete_service(request.user, get_object_or_404(Service, key=key, kind=self.kind))
        return Response(status=status.HTTP_204_NO_CONTENT)


class AdminServiceOrderView(APIView):
    permission_classes = [IsAuthenticated, MANAGE_SERVICES]
    kind = Kind.SERVICE

    @extend_schema(summary="Put the services in a new order (every key, once)", request=ServiceOrderSerializer,
                   responses=AdminServiceSerializer(many=True))
    def post(self, request):
        data = ServiceOrderSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        services.reorder_services(request.user, data.validated_data["keys"], kind=self.kind)
        return Response(_all_services(request, self.kind))


# --- Products (BVTGC-248): the same views, kind PRODUCT ------------------------------------------------------

VIEW_PRODUCT_PERM = HasPerm(selectors.VIEW_PRODUCT, message=gettext_lazy("Your role cannot see product requests."))


class CitizenProductRequestsView(CitizenServiceRequestsView):
    kind = Kind.PRODUCT

    @extend_schema(summary="This install's product requests, newest first", parameters=TOKEN_PARAM,
                   responses=CitizenServiceRequestSerializer(many=True))
    def get(self, request):
        return super().get(request)

    @extend_schema(
        summary="Ask the village's Distributor for a product (a product sold in the phone's village)",
        parameters=TOKEN_PARAM,
        request=CitizenServiceRequestWriteSerializer,
        responses={201: CitizenServiceRequestSerializer, 200: CitizenServiceRequestSerializer},
    )
    def post(self, request):
        return super().post(request)


class CitizenCancelProductRequestView(CitizenCancelServiceRequestView):
    kind = Kind.PRODUCT


class ProductRequestListView(ServiceRequestListView):
    permission_classes = [IsAuthenticated, VIEW_PRODUCT_PERM]
    kind = Kind.PRODUCT


class ProductRequestDetailView(ServiceRequestDetailView):
    permission_classes = [IsAuthenticated, VIEW_PRODUCT_PERM]
    kind = Kind.PRODUCT
    serializer = ProductRequestSerializer

    @extend_schema(summary="One product request with its history and who it may be passed to",
                   responses=ProductRequestSerializer)
    def get(self, request, pk):
        return super().get(request, pk)

    @extend_schema(summary="Change the status, pass it to another Distributor, or write a note to the citizen",
                   request=ServiceRequestUpdateSerializer, responses=ProductRequestSerializer)
    def patch(self, request, pk):
        return super().patch(request, pk)


class AdminProductsView(AdminServicesView):
    kind = Kind.PRODUCT

    @extend_schema(summary="Every product, hidden ones too, in Home order", responses=AdminProductSerializer(many=True))
    def get(self, request):
        return super().get(request)

    @extend_schema(summary="Add a product (JSON, or multipart with a `logo` image and `areas` as a JSON string)",
                   request=ProductWriteSerializer, responses={201: AdminProductSerializer})
    def post(self, request):
        return super().post(request)


class AdminProductDetailView(AdminServiceDetailView):
    kind = Kind.PRODUCT

    @extend_schema(summary="Change, hide or show a product (price and areas too)", request=ProductWriteSerializer,
                   responses=AdminProductSerializer)
    def patch(self, request, key):
        return super().patch(request, key)

    @extend_schema(summary="Delete a hidden product nobody asked for", responses={204: None})
    def delete(self, request, key):
        return super().delete(request, key)


class AdminProductOrderView(AdminServiceOrderView):
    kind = Kind.PRODUCT

    @extend_schema(summary="Put the products in a new order (every key, once)", request=ServiceOrderSerializer,
                   responses=AdminProductSerializer(many=True))
    def post(self, request):
        return super().post(request)
