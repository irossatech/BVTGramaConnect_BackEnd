"""Reads for services, products and their requests. docs/api-contract.md, section 16.

Services and products share the tables (Service.kind, ServiceRequest.kind; BVTGC-248): every read here takes the
kind, so a product never shows under Services, nor a service request among product requests, and the other way round.
"""

from __future__ import annotations

from dataclasses import dataclass

from django.db.models import Exists, OuterRef, Q, QuerySet

from apps.accounts import authz
from apps.geography.areas import AreaRef
from apps.geography.models import AreaLevel, Village

from .models import Kind, Service, ServiceArea, ServiceRequest

VIEW = "service_requests.view_service_requests"
MANAGE = "service_requests.manage_service_requests"
VIEW_PRODUCT = "service_requests.view_product_requests"
MANAGE_PRODUCT = "service_requests.manage_product_requests"
AREA = {"level_field": "area_level", "id_field": "village_id"}


@dataclass(frozen=True)
class KindRules:
    """What differs between services and products: the permissions over their requests, the audit codes' first
    part, and who gets a new request (the Village Admin, or the village's Distributor)."""

    kind: str
    view: str
    manage: str
    audit: str


SERVICES = KindRules(Kind.SERVICE, VIEW, MANAGE, "service")
PRODUCTS = KindRules(Kind.PRODUCT, VIEW_PRODUCT, MANAGE_PRODUCT, "product")
RULES = {Kind.SERVICE: SERVICES, Kind.PRODUCT: PRODUCTS}


def rules_of(request_or_kind) -> KindRules:
    """The rules for a request (or a Service) by its kind, or for a kind's value."""
    return RULES[getattr(request_or_kind, "kind", request_or_kind)]


def active_services(kind: str = Kind.SERVICE) -> QuerySet:
    """What the citizen's Home shows, in order."""
    return Service.objects.filter(kind=kind, is_active=True).order_by("order", "id")


def all_services(kind: str = Kind.SERVICE) -> QuerySet:
    """The Super Admin's list: hidden ones too."""
    return Service.objects.filter(kind=kind).order_by("order", "id")


def _sold_in(village: Village) -> Q:
    """A product sold in the village: no areas (every village), or one of them is the village, its mandal, its
    district, or the state (the same as none)."""
    places = ServiceArea.objects.filter(service=OuterRef("pk"))
    here = places.filter(
        Q(area_level=AreaLevel.STATE)
        | Q(area_level=AreaLevel.DISTRICT, area_id=village.mandal.district_id)
        | Q(area_level=AreaLevel.MANDAL, area_id=village.mandal_id)
        | Q(area_level=AreaLevel.VILLAGE, area_id=village.pk)
    )
    return ~Exists(places) | Exists(here)


def products_for_village(village_id) -> QuerySet:
    """The products a village's citizens see (BVTGC-248, rule 1): shown, sold there, and only while the village has
    a Distributor to handle the requests. An unknown or inactive village, or none given: nothing."""
    from apps.citizens.distributors import distributor_of

    village = Village.objects.active().select_related("mandal").filter(pk=village_id).first() if village_id else None
    if village is None or distributor_of(village.pk) is None:
        return Service.objects.none()
    return active_services(Kind.PRODUCT).filter(_sold_in(village))


def product_available(product: Service, village_id: int) -> bool:
    return products_for_village(village_id).filter(pk=product.pk).exists()


def visible_requests(user, kind: str = Kind.SERVICE) -> QuerySet:
    """Requests of this kind inside the areas where the user manages them, plus those assigned to them inside their
    view area. Products: the Super Admin sees all; a Distributor only those assigned to them."""
    rules = RULES[kind]
    requests = ServiceRequest.objects.filter(kind=kind)
    if authz.areas_for(user, rules.manage) is authz.ALL_AREAS:
        # area_q gives Q() for "everywhere", and Q() | X would collapse to X: return everything explicitly.
        return requests
    scope = authz.area_q(user, rules.manage, **AREA) | (authz.area_q(user, rules.view, **AREA) & Q(assigned_to=user))
    return requests.filter(scope)


def prime_page(user, requests) -> None:
    """Before serializing requests for `user`: load, once for the whole page, the villages' ancestry and the
    assignees' roles that allowed_actions and assigned_to check row by row (audit finding BE-DB-006)."""
    requests = list(requests)
    villages = {AreaRef(AreaLevel.VILLAGE, request.village_id) for request in requests}
    assignees = [request.assigned_to for request in requests if request.assigned_to_id is not None]
    authz.prime_users([user, *assignees], villages)


def assignee_for(kind: str, village_id: int):
    """Who gets a new request: a service's goes to the Village Admin, a product's to the village's Distributor."""
    if kind == Kind.PRODUCT:
        from apps.citizens.distributors import distributor_of

        return distributor_of(village_id)
    return village_admin_of(village_id)


def village_admin_of(village_id: int):
    """The official who gets a new request: an active user managing requests with an assignment on exactly
    this village (the Village Admin). The earliest such assignment wins; None when there is none.

    Asks for the permission, not a group name (docs/authorization.md).
    """
    village = AreaRef(AreaLevel.VILLAGE, village_id)
    return (
        authz.holders(MANAGE, [village], platform_wide=False)
        .filter(
            role_assignments__is_active=True,
            role_assignments__area_level=AreaLevel.VILLAGE,
            role_assignments__area_id=village_id,
        )
        .order_by("role_assignments__assigned_at", "pk")
        .first()
    )
