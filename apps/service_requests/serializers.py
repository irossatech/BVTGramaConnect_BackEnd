"""Shapes from docs/api-contract.md, section 16."""

import re

from django.utils.translation import get_language
from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from apps.accounts import authz

from . import services
from .models import CANCELLABLE, COLORS, ICONS, MAX_PRICE, MIN_PRICE, RequestStatus, Service, ServiceRequest
from .selectors import rules_of

MOBILE = re.compile(r"^[6-9][0-9]{9}$")


# --- Services ------------------------------------------------------------------------------------


class ServiceSerializer(serializers.ModelSerializer):
    logo = serializers.SerializerMethodField()

    class Meta:
        model = Service
        fields = [
            "key", "name_en", "name_te", "hint_en", "hint_te", "icon", "logo", "color", "is_active", "discount_percent",
        ]

    def get_logo(self, obj) -> str | None:
        """Absolute URL of the uploaded logo, or null: then the app draws `icon`."""
        if not obj.logo:
            return None
        request = self.context.get("request")
        return request.build_absolute_uri(obj.logo.url) if request is not None else obj.logo.url


class AdminServiceSerializer(ServiceSerializer):
    class Meta(ServiceSerializer.Meta):
        fields = [*ServiceSerializer.Meta.fields, "order", "created_at", "updated_at"]


class ServiceWriteSerializer(serializers.Serializer):
    """POST and PATCH, as JSON or multipart (with `logo`, a file). The logo itself is checked in services."""

    name_en = serializers.CharField(max_length=60)
    name_te = serializers.CharField(max_length=60, required=False, allow_blank=True)
    hint_en = serializers.CharField(max_length=100, required=False, allow_blank=True)
    hint_te = serializers.CharField(max_length=100, required=False, allow_blank=True)
    icon = serializers.ChoiceField(choices=ICONS, required=False)
    color = serializers.ChoiceField(choices=COLORS)
    is_active = serializers.BooleanField(required=False)
    #: Percent off for subscribed citizens (BVTGC-250); 0 when left out of a new service.
    discount_percent = serializers.IntegerField(min_value=0, max_value=100, required=False)

    def to_internal_value(self, data):
        if hasattr(data, "dict"):  # multipart: plain values; the logo file is read by the view
            data = {key: value for key, value in data.dict().items() if key != "logo"}
        return super().to_internal_value(data)

    def validate_name_en(self, value):
        value = " ".join(value.split())
        if len(value) < 2:
            raise serializers.ValidationError(_("Write at least 2 letters."))
        return value

    def validate_name_te(self, value):
        return " ".join(value.split())

    def validate_hint_en(self, value):
        return " ".join(value.split())

    def validate_hint_te(self, value):
        return " ".join(value.split())


class ServiceOrderSerializer(serializers.Serializer):
    keys = serializers.ListField(child=serializers.CharField(max_length=40), allow_empty=False)


# --- Products (BVTGC-248) ----------------------------------------------------------------------------


class ProductAreaSerializer(serializers.Serializer):
    level = serializers.CharField()
    id = serializers.IntegerField()
    name = serializers.CharField()


class ProductSerializer(ServiceSerializer):
    """A product: a service's fields plus its price and the areas it is sold in ([] = every village)."""

    areas = serializers.SerializerMethodField()

    class Meta(ServiceSerializer.Meta):
        # No `color`: a product shows its photo, or the drawn icon (2026-12-30).
        fields = [*(name for name in ServiceSerializer.Meta.fields if name != "color"), "price", "areas"]

    @extend_schema_field(ProductAreaSerializer(many=True))
    def get_areas(self, obj):
        from apps.geography.areas import AreaDescriber

        refs = services.area_refs(obj)
        describer = self.context.setdefault("_areas", AreaDescriber(_language()))
        describer.prime(refs)
        rows = []
        for ref in refs:
            described = describer.describe(ref)
            rows.append({"level": ref.level, "id": ref.id, "name": described["name"] if described else ""})
        return rows


class AdminProductSerializer(ProductSerializer):
    class Meta(ProductSerializer.Meta):
        fields = [*ProductSerializer.Meta.fields, "order", "created_at", "updated_at"]


class ProductAreaInputSerializer(serializers.Serializer):
    level = serializers.CharField(max_length=10)
    id = serializers.IntegerField(required=False)


class ProductWriteSerializer(ServiceWriteSerializer):
    """A service's form plus `price` (whole rupees, required on create) and `areas` ([{level, id}]: districts, mandals
    or villages; [] or STATE = every village). In multipart, `areas` arrives as a JSON string."""

    #: Products have no colour (2026-12-30): not asked for, and ignored when an older client sends it.
    color = None
    price = serializers.IntegerField(min_value=MIN_PRICE, max_value=MAX_PRICE)
    areas = ProductAreaInputSerializer(many=True, required=False)

    def to_internal_value(self, data):
        import json

        if hasattr(data, "dict"):
            data = {key: value for key, value in data.dict().items() if key != "logo"}
            if isinstance(data.get("areas"), str):
                try:
                    data["areas"] = json.loads(data["areas"] or "[]")
                except ValueError:
                    raise serializers.ValidationError({"areas": [_("Send the areas as a JSON list.")]}) from None
        return super().to_internal_value(data)


class AssigneeSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()


# --- Requests --------------------------------------------------------------------------------------


class CitizenServiceRequestWriteSerializer(serializers.Serializer):
    service = serializers.CharField(max_length=40)
    name = serializers.CharField(max_length=100)
    phone = serializers.CharField(max_length=20)
    email = serializers.EmailField(required=False, allow_blank=True, default="")
    address = serializers.CharField(max_length=300, error_messages={"required": _("Enter your address."),
                                                                    "blank": _("Enter your address.")})
    details = serializers.CharField(max_length=500, required=False, allow_blank=True, default="")
    #: The app's random UUID for this request, the same on a repeat after a lost answer (MOB-ERR-004).
    client_ref = serializers.UUIDField(required=False)

    def validate_name(self, value):
        value = " ".join(value.split())
        if len(value) < 2:
            raise serializers.ValidationError(_("Write at least 2 letters."))
        return value

    def validate_phone(self, value):
        value = "".join(value.split())
        if not MOBILE.match(value):
            raise serializers.ValidationError(_("Give a 10-digit Indian mobile number starting with 6, 7, 8 or 9."))
        return value

    def validate_email(self, value):
        return value.strip().lower()

    def validate_address(self, value):
        value = value.strip()
        if len(value) < 5:
            raise serializers.ValidationError(_("Enter your address."))
        return value

    def validate_details(self, value):
        return value.strip()


class AreaNameSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField()


def _language() -> str:
    return get_language() or "te"


def _area(obj) -> dict:
    return {"id": obj.id, "name": obj.display_name(_language())}


class CitizenServiceRequestSerializer(serializers.ModelSerializer):
    """What the citizen sees: their own fields, the area, the status and the latest note."""

    service = serializers.CharField(source="service_id")
    #: SERVICE or PRODUCT (BVTGC-248): a product request came through /citizen/product-requests/.
    kind = serializers.CharField(read_only=True)
    service_name = serializers.SerializerMethodField()
    village = serializers.SerializerMethodField()
    mandal = serializers.SerializerMethodField()
    district = serializers.SerializerMethodField()
    #: The app shows "Cancel request" while true: New, Approved or In progress (2026-11-18).
    can_cancel = serializers.SerializerMethodField()

    class Meta:
        model = ServiceRequest
        fields = [
            "id", "kind", "service", "service_name", "name", "phone", "email", "address", "details",
            "village", "mandal", "district", "status", "note", "can_cancel", "created_at", "updated_at",
            # BVTGC-250: as saved when the request was made; price and amount null for a service, all null before.
            "price", "discount_percent", "amount",
        ]

    def get_service_name(self, obj) -> str:
        return obj.service.display_name(_language())

    def get_can_cancel(self, obj) -> bool:
        return obj.status in CANCELLABLE

    @extend_schema_field(AreaNameSerializer)
    def get_village(self, obj):
        return _area(obj.village)

    @extend_schema_field(AreaNameSerializer)
    def get_mandal(self, obj):
        return _area(obj.village.mandal)

    @extend_schema_field(AreaNameSerializer)
    def get_district(self, obj):
        return _area(obj.village.mandal.district)


class OfficialSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    role = serializers.CharField()


class HistorySerializer(serializers.Serializer):
    at = serializers.DateTimeField()
    by = OfficialSerializer(allow_null=True)
    #: True for the citizen's cancel (then `by` is null and `note` is their reason).
    by_citizen = serializers.BooleanField(required=False)
    note = serializers.CharField()
    status = serializers.ChoiceField(choices=RequestStatus.choices, required=False)
    assigned_to = serializers.DictField(required=False, allow_null=True)


class ServiceRequestSerializer(CitizenServiceRequestSerializer):
    """The officials' view: the citizen's fields plus the assignee, the allowed actions and the history."""

    assigned_to = serializers.SerializerMethodField()
    allowed_actions = serializers.SerializerMethodField()
    history = serializers.SerializerMethodField()

    class Meta(CitizenServiceRequestSerializer.Meta):
        fields = [*CitizenServiceRequestSerializer.Meta.fields, "assigned_to", "allowed_actions", "history"]

    @extend_schema_field(OfficialSerializer(allow_null=True))
    def get_assigned_to(self, obj):
        user = obj.assigned_to
        if user is None:
            return None
        grant = authz.best_grant(user, rules_of(obj).view, services.area_of(obj))
        return {"id": str(user.id), "name": user.name, "role": grant.key if grant else ""}

    def get_allowed_actions(self, obj) -> list[str]:
        request = self.context.get("request")
        return services.allowed_actions(request.user, obj) if request is not None else []

    @extend_schema_field(HistorySerializer(many=True))
    def get_history(self, obj):
        rows = []
        for event in obj.history.all():
            row = {
                "at": serializers.DateTimeField().to_representation(event.at),
                "by": {"id": str(event.by.id), "name": event.by.name, "role": event.by_role} if event.by else None,
                "note": services.system_note(event.note),
            }
            if event.by_citizen:
                row["by_citizen"] = True
            if event.status:
                row["status"] = event.status
            if event.assigned_changed:
                row["assigned_to"] = (
                    {"id": str(event.assigned_to.id), "name": event.assigned_to.name} if event.assigned_to else None
                )
            rows.append(row)
        return rows


class ProductRequestSerializer(ServiceRequestSerializer):
    """One product request: also `assignable_to`, the village's other Distributors it may be passed to (id and name
    only; empty without "assign" in allowed_actions). Lists leave it out."""

    assignable_to = serializers.SerializerMethodField()

    class Meta(ServiceRequestSerializer.Meta):
        fields = [*ServiceRequestSerializer.Meta.fields, "assignable_to"]

    @extend_schema_field(AssigneeSerializer(many=True))
    def get_assignable_to(self, obj):
        request = self.context.get("request")
        if request is None:
            return []
        return [{"id": str(user.pk), "name": user.name} for user in services.assignable_to(request.user, obj)]


#: The citizen's contact details: left out of the list with `contact=0` (audit WEB-DP-001).
CONTACT_FIELDS = ("phone", "email", "address")


class ServiceRequestWithoutContactSerializer(ServiceRequestSerializer):
    """A list row without the citizen's phone, email and address; GET /service-requests/{id}/ has them."""

    class Meta(ServiceRequestSerializer.Meta):
        fields = [name for name in ServiceRequestSerializer.Meta.fields if name not in CONTACT_FIELDS]


class ServiceRequestUpdateSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=RequestStatus.choices, required=False)
    # A user id as in GET /users/ (a UUID string).
    assigned_to = serializers.UUIDField(required=False, allow_null=True)
    note = serializers.CharField(max_length=500, required=False, allow_blank=True)
