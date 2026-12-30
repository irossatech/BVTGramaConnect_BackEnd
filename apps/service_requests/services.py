"""Services and service requests: the only writer. docs/api-contract.md, section 16.

- Services: the Super Admin adds, changes, hides and reorders them. The key is
  made from the English name on create and never changes; services are never
  deleted, so old requests stay readable. An optional logo goes through
  grama.logos (JPEG, PNG or WebP re-encoded as WebP); the file is
  services/<key>-<random>-256.webp, new on every replacement.
- A citizen's phone (citizens.CitizenDevice, X-Citizen-Token) creates a request
  for its village; a blocked phone cannot, and SERVICE_REQUESTS_PER_DAY limits
  one phone (all its installs) per 24 hours. In the same transaction it is
  assigned to the village's Village Admin (selectors.village_admin_of).
- Officials holding service_requests.manage_service_requests over the village
  (Village, Mandal and District Admins, the Super Admin) see it. An official
  with only service_requests.view_service_requests (a Panchayat member) sees
  the requests assigned to them inside their area.
- Only the assignee changes a request: any status, a note, and passing it on
  to another official of the village itself (Village Admin or Panchayat
  member there; never a Mandal, District or Super Admin). Everyone else reads it. A request nobody
  holds (no Village Admin, or the assignee was blocked or lost their role
  there) may only be assigned, by an official managing requests over it.
- Rejecting and completing need a note for the citizen.
- The citizen who sent a request may cancel it while it is New, Approved or In progress
  (cancel_request, owner's decision of 2026-11-18). Cancelled is final: nobody changes it after.
  The request is kept, like every request; the assignee is told.

Products (BVTGC-248) are Service rows with kind PRODUCT, a price and areas
(ServiceArea). Their requests carry kind PRODUCT and go to the village's
Distributor (citizens.distributors); the Distributor (view_product_requests)
handles those assigned to them, the Super Admin (manage_product_requests) sees
all and assigns one nobody holds. Every function takes the kind, so services
and products never mix.

Every change writes one ServiceRequestEvent and the audit entries in the same
transaction; notifications go out after commit. No name, phone, email or
address ever goes into the audit log.
"""

from __future__ import annotations

import logging
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.db.models import Max, ProtectedError
from django.utils import timezone
from django.utils.text import slugify
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy

from apps.accounts import authz
from apps.audit.services import record
from apps.citizens import services as citizens
from apps.geography.areas import AreaRef
from apps.geography.models import AreaLevel, Village
from apps.posts import services as post_services
from grama import logos
from grama.exceptions import ApiError, permission_denied, switch_off_first

from . import pricing
from .models import CANCELLABLE, Kind, RequestStatus, Service, ServiceArea, ServiceRequest, ServiceRequestEvent
from .selectors import RULES, assignee_for, product_available, rules_of

logger = logging.getLogger("grama.service_requests")

#: Statuses that close a request and so need a note for the citizen, with the message when it is missing.
NOTE_REQUIRED = {
    RequestStatus.REJECTED: gettext_lazy("Write the reason to reject the request."),
    RequestStatus.COMPLETED: gettext_lazy("Write a note for the citizen."),
}
#: History notes the system writes. Saved in English, whatever the language of the request that
#: caused them, and translated when shown (system_note), so each reader sees their own language.
AUTO_ASSIGNED_NOTE = "Assigned to the Village Admin automatically"
AUTO_ASSIGNED_DISTRIBUTOR_NOTE = "Assigned to the Distributor automatically"  # a product request (BVTGC-248)
MOVED_TO_DISTRIBUTOR_NOTE = "Moved to the village's new Distributor"  # citizens.distributors (BVTGC-248, rule 6)
CANCELLED_NOTE = "Cancelled by the citizen"
#: The same texts again, as literals, so grama/i18n.py finds them for the Telugu catalogue.
SYSTEM_NOTES = {
    AUTO_ASSIGNED_NOTE: gettext_lazy("Assigned to the Village Admin automatically"),
    AUTO_ASSIGNED_DISTRIBUTOR_NOTE: gettext_lazy("Assigned to the Distributor automatically"),
    MOVED_TO_DISTRIBUTOR_NOTE: gettext_lazy("Moved to the village's new Distributor"),
    CANCELLED_NOTE: gettext_lazy("Cancelled by the citizen"),
}
DAY = timedelta(hours=24)


def system_note(note: str) -> str:
    """A history note in the reader's language when the system wrote it; an official's or citizen's words as they are."""
    return str(SYSTEM_NOTES[note]) if note in SYSTEM_NOTES else note
#: Service fields the Super Admin may change; a product also has a price (and its areas, kept apart).
SERVICE_FIELDS = ("name_en", "name_te", "hint_en", "hint_te", "icon", "color", "is_active", "discount_percent")
#: A product has no colour, only a photo (the app and console, 2026-12-30): `color` stays empty for products.
PRODUCT_FIELDS = (*(name for name in SERVICE_FIELDS if name != "color"), "price")


def _fields(kind: str) -> tuple[str, ...]:
    return PRODUCT_FIELDS if kind == Kind.PRODUCT else SERVICE_FIELDS


def area_of(request: ServiceRequest) -> AreaRef:
    return AreaRef(AreaLevel.VILLAGE, request.village_id)


def _holder_id(request: ServiceRequest):
    """The assignee while they can still act on the request; None when nobody can (never assigned,
    or the assignee was blocked or lost their role over the village), so an admin of the area may assign
    it to an official of the village. A village with no official at all keeps it until one is created
    there (contract section 16, 2026-11-27).

    A new official still on their temporary password holds it too: their admin made them for this area,
    and they act on it once they have chosen their own password."""
    assignee = request.assigned_to
    if assignee is None or not assignee.is_active or not _can_view(assignee, request):
        return None
    return assignee.pk


def _can_view(official, request: ServiceRequest) -> bool:
    """May this official see the request, counting one who has not yet changed their temporary password."""
    return authz.can(official, rules_of(request).view, area_of(request), pending_change_ok=True)


def allowed_actions(user, request: ServiceRequest) -> list[str]:
    """Only the assignee changes a request; the area's admins (for a product, the Super Admin) may only assign one
    nobody holds. A request the citizen cancelled is final: nobody changes it."""
    area, rules = area_of(request), rules_of(request)
    if request.status == RequestStatus.CANCELLED or not authz.can(user, rules.view, area):
        return []
    if request.assigned_to_id == user.pk:  # an active user who can view it: they hold it
        return ["set_status", "assign"]
    if authz.can(user, rules.manage, area) and _holder_id(request) is None:
        return ["assign"]
    return []


def assignable_to(user, request: ServiceRequest) -> list:
    """Who this user may give a product request to: the village's other active Distributors, by name (the app's
    "pass it on" list; a Distributor cannot read /users/). Empty for a service request or without "assign"."""
    from apps.citizens.distributors import distributors_of

    if request.kind != Kind.PRODUCT or "assign" not in allowed_actions(user, request):
        return []
    return [
        official for official in distributors_of(request.village_id).exclude(pk=request.assigned_to_id)
        if _works_in_village(official, request)
    ]


def _validation(field: str, message) -> ApiError:
    return ApiError("validation_error", message, fields={field: [message]})


def _cancelled() -> ApiError:
    return ApiError("invalid_transition", _("The citizen cancelled this request; it cannot be changed."), status=409)


def _after_commit(function, *args) -> None:
    """Run a notification after commit; never fail the change over it."""

    def run():
        try:
            function(*args)
        except Exception:
            logger.exception("Service request notification failed")

    transaction.on_commit(run)


# --- Services (Super Admin) ------------------------------------------------------------------------


#: Keys tried when another create took the new service's key at the same moment.
KEY_TRIES = 3


def _new_key(name_en: str) -> str:
    base = slugify(name_en).replace("-", "_")[:36].strip("_") or "service"
    key, n = base, 2
    while Service.objects.filter(key=key).exists():
        key, n = f"{base}_{n}", n + 1
    return key


def _check_name(name_en: str, service: Service | None = None, kind: str = Kind.SERVICE) -> None:
    """Names are unique within a kind: a product may have a service's name."""
    taken = Service.objects.filter(kind=kind, name_en__iexact=name_en)
    if service is not None:
        taken = taken.exclude(pk=service.pk)
    if taken.exists():
        if kind == Kind.PRODUCT:
            raise _validation("name_en", _("A product with this name already exists."))
        raise _validation("name_en", _("A service with this name already exists."))


#: The most areas one product is sold in, as for a post (POST_MAX_TARGETS).
MAX_AREAS = 200
AREA_LEVELS = (AreaLevel.STATE, AreaLevel.DISTRICT, AreaLevel.MANDAL, AreaLevel.VILLAGE)


def clean_areas(areas) -> list[AreaRef]:
    """A product's areas as sent: districts, mandals and villages that exist and are active, without repeats. STATE
    is the same as none (every village), so it is dropped; 400 on `areas` otherwise."""
    from apps.geography.areas import area_exists

    message = _("Choose active districts, mandals or villages.")
    refs: list[AreaRef] = []
    for item in areas or []:
        level = str(item.get("level", "")).upper() if isinstance(item, dict) else ""
        try:
            area_id = int(item.get("id")) if level != AreaLevel.STATE else 0
        except (TypeError, ValueError):
            raise _validation("areas", message) from None
        if level not in AREA_LEVELS:
            raise _validation("areas", message)
        if level == AreaLevel.STATE:
            return []  # everywhere
        ref = AreaRef(level, area_id)
        if not area_exists(ref, active_only=True):
            raise _validation("areas", message)
        if ref not in refs:
            refs.append(ref)
    if len(refs) > MAX_AREAS:
        raise _validation("areas", _("At most %(n)d areas.") % {"n": MAX_AREAS})
    return refs


def area_refs(service: Service) -> list[AreaRef]:
    return [AreaRef(level, area_id) for level, area_id in service.areas.order_by("pk").values_list("area_level", "area_id")]


def _set_areas(service: Service, refs: list[AreaRef]) -> None:
    service.areas.all().delete()
    ServiceArea.objects.bulk_create([ServiceArea(service=service, area_level=r.level, area_id=r.id) for r in refs])


def _areas_data(refs: list[AreaRef]) -> list[dict]:
    return [{"level": ref.level, "id": ref.id} for ref in refs]


def _store_logo(service: Service, data: bytes) -> None:
    logos.store_logo(service.logo, service.key, data)


def _delete_logo_after_commit(name: str) -> None:
    logos.delete_after_commit(name, Service._meta.get_field("logo").storage)


def create_service(user, values: dict, logo=None, kind: str = Kind.SERVICE) -> Service:
    """A new service, or a product (BVTGC-248: `price` required, `areas` optional, last in the products' order)."""
    rules = RULES[kind]
    _check_name(values["name_en"], kind=kind)
    if kind == Kind.PRODUCT and values.get("price") is None:
        raise _validation("price", _("Give the price in rupees."))
    areas = clean_areas(values.get("areas")) if kind == Kind.PRODUCT else []
    data = logos.process_logo(logo) if logo is not None else None
    for attempt in range(KEY_TRIES):
        try:
            with transaction.atomic():
                last = Service.objects.filter(kind=kind).aggregate(last=Max("order"))["last"]
                service = Service.objects.create(
                    kind=kind,
                    key=_new_key(values["name_en"]),
                    order=0 if last is None else last + 1,
                    **{name: values[name] for name in _fields(kind) if name in values},
                )
                _set_areas(service, areas)
                if data is not None:
                    _store_logo(service, data)
                    service.save(update_fields=["logo"])
                extra = {"price": service.price, "areas": _areas_data(areas)} if kind == Kind.PRODUCT else {}
                record(f"{rules.audit}.created", actor=user, target=service, target_label=service.name_en,
                       data={"key": service.key, "logo": data is not None, **extra})
            return service
        except IntegrityError:
            # Two creates at once. The same name: the second gets the name check's answer. Two names
            # with the same key ("PAN Card", "PAN-Card"): the second tries the next free key
            # (audit finding BE-DB-014).
            _check_name(values["name_en"], kind=kind)
            if attempt == KEY_TRIES - 1:
                raise
    raise AssertionError("not reached")


def update_service(user, service: Service, changes: dict, logo=None, remove_logo: bool = False) -> Service:
    """Change fields; `logo` replaces the logo, `remove_logo` takes it away (the app then draws `icon`). A product's
    `price` and `areas` too (BVTGC-248)."""
    rules = rules_of(service)
    if "name_en" in changes:
        _check_name(changes["name_en"], service, kind=service.kind)
    if service.kind == Kind.PRODUCT and "price" in changes and changes["price"] is None:
        raise _validation("price", _("Give the price in rupees."))
    data = logos.process_logo(logo) if logo is not None else None
    changed = [name for name in _fields(service.kind) if name in changes and changes[name] != getattr(service, name)]
    new_areas = None
    if service.kind == Kind.PRODUCT and "areas" in changes:
        wanted = clean_areas(changes["areas"])
        if set(wanted) != set(area_refs(service)):
            new_areas = wanted
            changed.append("areas")
    drop_logo = remove_logo and data is None and bool(service.logo)
    if not changed and data is None and not drop_logo:
        return service
    with transaction.atomic():
        # Shown on Home: only the switch works. Names, hints, icon, colour and logo only while hidden
        # (2026-11-26). Read under a row lock, so a "show" sent at the same moment cannot let an edit
        # through (finding BE-QUA-203).
        if _shown_now(service) and ([name for name in changed if name != "is_active"] or data is not None or drop_logo):
            raise switch_off_first()
        for name in changed:
            if name != "areas":
                setattr(service, name, changes[name])
        if new_areas is not None:
            _set_areas(service, new_areas)
        if data is not None or drop_logo:
            _delete_logo_after_commit(service.logo.name)
            if data is not None:
                _store_logo(service, data)
            else:
                service.logo = ""
            changed.append("logo")
        service.save()
        details = [name for name in changed if name != "is_active"]
        if details:
            record(f"{rules.audit}.updated", actor=user, target=service, target_label=service.name_en,
                   data={"key": service.key, "changed": details})
        if "is_active" in changed:
            record(f"{rules.audit}.shown" if service.is_active else f"{rules.audit}.hidden", actor=user,
                   target=service, target_label=service.name_en, data={"key": service.key})
    return service


def _shown_now(service: Service) -> bool:
    """Inside a transaction: lock the service's row and read its switch as saved now."""
    return bool(Service.objects.select_for_update().filter(pk=service.pk).values_list("is_active", flat=True).first())


def _service_in_use(count: int, kind: str = Kind.SERVICE) -> ApiError:
    if kind == Kind.PRODUCT:
        message = _("%(count)d requests use this product, and requests are never deleted. Keep the product switched "
                    "off instead.") % {"count": count}
    else:
        message = _("%(count)d requests use this service, and requests are never deleted. Keep the service switched "
                    "off instead.") % {"count": count}
    return ApiError("service_in_use", message, status=409, count=count)


def delete_service(user, service: Service) -> None:
    """Delete a hidden service no request uses, such as one added by mistake (2026-11-26). Requests are kept
    permanently and keep their service (ServiceRequest.service is PROTECT), so one in use stays."""
    with transaction.atomic():
        if _shown_now(service):  # under a row lock (BE-QUA-203)
            raise switch_off_first()
        count = ServiceRequest.objects.filter(service=service).count()
        if count:
            raise _service_in_use(count, service.kind)
        record(f"{rules_of(service).audit}.deleted", actor=user, target=service, target_label=service.name_en,
               data={"key": service.key, "name_en": service.name_en, "name_te": service.name_te})
        logo = service.logo.name
        try:
            # A request sent at the same moment stops the delete here (PROTECT, and the database's own key).
            with transaction.atomic():
                service.delete()
        except (ProtectedError, IntegrityError):
            raise _service_in_use(ServiceRequest.objects.filter(service=service).count() or 1, service.kind) from None
        _delete_logo_after_commit(logo)


def reorder_services(user, keys: list[str], kind: str = Kind.SERVICE) -> None:
    """`keys` is every service's (or every product's) key in the new order; anything else is 400 on `keys`."""
    existing = dict(Service.objects.filter(kind=kind).values_list("key", "order"))
    if len(keys) != len(set(keys)) or set(keys) != set(existing):
        if kind == Kind.PRODUCT:
            raise _validation("keys", _("Send every product's key exactly once."))
        raise _validation("keys", _("Send every service's key exactly once."))
    with transaction.atomic():
        for position, key in enumerate(keys):
            if existing[key] != position:
                Service.objects.filter(key=key).update(order=position, updated_at=timezone.now())
        record(f"{RULES[kind].audit}.reordered", actor=user, data={"keys": keys})


# --- Citizens ------------------------------------------------------------------------------------


def _within_daily_limit(device, limit: int, now, *, kind: str = Kind.SERVICE, written: bool = False) -> None:
    """429 throttled once the phone sent `limit` requests of this kind in the last 24 hours (written: counting this
    one). Services and products count apart, with the same number (BVTGC-248, rule 3)."""
    recent = ServiceRequest.objects.filter(
        kind=kind, device__in=citizens.same_phone(device), created_at__gt=now - DAY
    )
    count = recent.count()
    if count > limit or (count == limit and not written):
        oldest = recent.order_by("-created_at").values_list("created_at", flat=True)[limit - 1]
        if kind == Kind.PRODUCT:
            message = _("You can send at most %(n)d product requests a day.") % {"n": limit}
        else:
            message = _("You can send at most %(n)d service requests a day.") % {"n": limit}
        raise citizens.throttled(message, max(1, int((oldest + DAY - now).total_seconds()) + 1))


def _earlier_request(device, client_ref, kind: str = Kind.SERVICE) -> ServiceRequest | None:
    """The request of this kind this install already sent with this client_ref (a repeat after a lost answer)."""
    if client_ref is None:
        return None
    earlier = ServiceRequest.objects.filter(device=device, client_ref=client_ref, kind=kind).first()
    if earlier is not None:
        earlier.repeated = True
    return earlier


def create_request(device, *, service: str, name: str, phone: str, address: str, email: str = "",
                   details: str = "", client_ref=None, subscriber=None, kind: str = Kind.SERVICE) -> ServiceRequest:
    """A citizen's request for the phone's village, assigned to its Village Admin. Officials are told after commit.

    `client_ref`: the app's id for this request. Sent again by this install, it returns the first request
    (`repeated`) before any check, with nothing created, counted or notified again (MOB-ERR-004).
    `subscriber`: the signed-in subscriber (citizens.services_account.subscriber_from_login), or None; the request
    saves the service's discount for a subscriber, else 0 (BVTGC-250). `kind` PRODUCT: `service` is a product's key;
    it must be sold in the phone's village, and the request goes to the village's Distributor (BVTGC-248).
    """
    earlier = _earlier_request(device, client_ref, kind)
    if earlier is not None:
        return earlier
    try:
        return _create_request(device, service=service, name=name, phone=phone, address=address, email=email,
                               details=details, client_ref=client_ref, subscriber=subscriber, kind=kind)
    except IntegrityError:
        # The same repeat arrived twice at the same moment: the first one's request is the answer.
        earlier = _earlier_request(device, client_ref, kind)
        if earlier is None:
            raise
        return earlier


def _create_request(device, *, service, name, phone, address, email, details, client_ref, subscriber,
                    kind) -> ServiceRequest:
    now = timezone.now()
    block = citizens.active_block(device, now)
    if block is not None:
        raise citizens.blocked_error(block)
    chosen = Service.objects.filter(key=service, kind=kind, is_active=True).first()
    if kind == Kind.PRODUCT:
        # Rule 1 again on the server: shown, sold in the phone's village, and the village has a Distributor.
        if chosen is None or not product_available(chosen, device.village_id):
            raise _validation("service", _("This product is not available in your village."))
    elif chosen is None:
        raise _validation("service", _("This service is not available."))
    limit = int(post_services.runtime("SERVICE_REQUESTS_PER_DAY"))  # the Super Admin's value, else the setting
    if limit:
        _within_daily_limit(device, limit, now, kind=kind)
    if not Village.objects.active().filter(id=device.village_id).exists():
        raise _validation("village_id", _("Your village is not available any more. Choose your village again."))

    with transaction.atomic():
        if limit:
            # The phone's installs are locked before the request is written: the insert's foreign-key
            # check takes a shared lock on the phone's row, and two requests holding it while both waiting
            # for this lock deadlock on MySQL.
            citizens.hold_phone(device)
        assignee = assignee_for(kind, device.village_id)
        request = ServiceRequest.objects.create(
            service=chosen, kind=kind, name=name, phone=phone, email=email, address=address, details=details,
            village_id=device.village_id, device=device, assigned_to=assignee, client_ref=client_ref,
            **pricing.request_prices(chosen, subscriber),
        )
        if limit:
            # Again after the write, still holding the lock: two requests sent at the same moment cannot
            # both pass the limit (audit BE-DB-014). Raising rolls the request back.
            _within_daily_limit(device, limit, now, kind=kind, written=True)
        area = area_of(request)
        # No name, phone, email or address in the audit log: only the service and the phone's device id.
        record("service_request.created", target=request, target_label=chosen.name_en, area=area, via="citizen",
               data={"service": chosen.key, "citizen": str(device.pk)})
        if assignee is not None:
            ServiceRequestEvent.objects.create(
                request=request, by=None, assigned_changed=True, assigned_to=assignee,
                note=AUTO_ASSIGNED_DISTRIBUTOR_NOTE if kind == Kind.PRODUCT else AUTO_ASSIGNED_NOTE,
            )
            record("service_request.assigned", target=request, target_label=chosen.name_en, area=area,
                   via="system", data={"to": str(assignee.pk), "to_name": assignee.name, "auto": True})
        from apps.notifications import services as notifications

        _after_commit(notifications.notify_service_request, request)
    return request


def cancel_request(device, request_id, reason: str = "", kind: str = Kind.SERVICE) -> ServiceRequest:
    """The citizen cancels one of this install's requests while it is New, Approved or In progress.

    404 for a request of another install (as the list shows only this install's). 409 invalid_transition
    once it is Completed, Rejected or Cancelled. The status changes in one conditional UPDATE, so a
    cancel and an official's change at the same moment cannot both win. The request is kept; the history
    gets the cancel with the reason, the assignee is told. The reason stays out of the audit log: it is
    the citizen's own words and may hold personal details. It counts towards the daily limit as before.
    """
    request = ServiceRequest.objects.filter(pk=request_id, device=device, kind=kind).select_related("service").first()
    if request is None:
        raise ApiError("not_found", _("No such request."), status=404)
    reason = " ".join((reason or "").split())
    with transaction.atomic():
        # The row lock gives the audit the status it really had; the conditional UPDATE is the guard
        # on every database (SQLite ignores the lock).
        before = ServiceRequest.objects.select_for_update().values_list("status", flat=True).get(pk=request.pk)
        changed = ServiceRequest.objects.filter(pk=request.pk, status__in=CANCELLABLE).update(
            status=RequestStatus.CANCELLED, updated_at=timezone.now(),
        )
        if not changed:
            request.refresh_from_db(fields=["status"])
            raise ApiError(
                "invalid_transition",
                _("This request is already %(status)s and cannot be cancelled.") % {"status": request.get_status_display().lower()},
                status=409,
            )
        request.refresh_from_db(fields=["status", "updated_at"])
        ServiceRequestEvent.objects.create(
            request=request, by=None, by_citizen=True, status=RequestStatus.CANCELLED,
            note=reason or CANCELLED_NOTE,
        )
        record("service_request.cancelled", target=request, target_label=request.service.name_en,
               area=area_of(request), via="citizen",
               data={"from": before, "citizen": str(device.pk), "reason_given": bool(reason)})
        from apps.notifications import services as notifications

        _after_commit(notifications.tell_assignee_cancelled, request)
    return request


# --- Officials ------------------------------------------------------------------------------------


def _works_in_village(official, request: ServiceRequest) -> bool:
    """Sees requests through an assignment on exactly the request's village (the Village Admin, a Panchayat
    member there), temporary password or not. A Mandal, District or Super Admin only oversees them."""
    village = area_of(request)
    return any(
        not grant.platform_wide and grant.area == village
        for grant in authz.grants_for(official, rules_of(request).view, village, pending_change_ok=True)
    )


def _assignee_or_raise(user_id, request: ServiceRequest):
    """An active official of the request's village itself. Requests are handled in the village; the levels
    above see them and assign one nobody holds, to someone there (the app and the console offer only them)."""
    from apps.accounts.models import User

    assignee = User.objects.filter(pk=user_id, is_active=True).first()
    if assignee is None or not _works_in_village(assignee, request):
        if request.kind == Kind.PRODUCT:
            raise _validation("assigned_to", _("Assign the request to an active Distributor of this village."))
        raise _validation("assigned_to", _("Assign the request to an active official of this village."))
    return assignee


UNSET = object()


def update_request(user, request: ServiceRequest, *, status=None, assigned_to=UNSET, note=None) -> ServiceRequest:
    """PATCH by an official: any of a new status, an assignee (a user id or None) and a note."""
    area = area_of(request)
    if request.status == RequestStatus.CANCELLED:
        raise _cancelled()
    if status == RequestStatus.CANCELLED:
        raise _validation("status", _("Only the citizen who sent the request can cancel it."))
    actions = allowed_actions(user, request)
    if not actions:
        raise permission_denied(_("Only the person this request is assigned to can change it."))
    note = (note or "").strip() if note is not None else None
    if (status is not None or note) and "set_status" not in actions:
        raise permission_denied(_("Assign the request first; then the assignee changes its status."))
    if assigned_to is not UNSET and "assign" not in actions:
        raise permission_denied(_("Only the person this request is assigned to can assign it."))
    rules = rules_of(request)
    grant = authz.best_grant(user, rules.manage, area) or authz.best_grant(user, rules.view, area)

    if status in NOTE_REQUIRED and not note:
        raise _validation("note", str(NOTE_REQUIRED[status]))

    new_status = status if status is not None and status != request.status else None
    assignee = None
    assign_changed = False
    if assigned_to is not UNSET:
        assignee = _assignee_or_raise(assigned_to, request) if assigned_to is not None else None
        assign_changed = (assignee.pk if assignee else None) != request.assigned_to_id
    if new_status is None and not assign_changed and not note:
        return request

    from apps.notifications import services as notifications

    with transaction.atomic():
        # Another change to this request may have landed since it was read: wait for it and decide from
        # the saved values, so history and audit name the real "from" (audit finding BE-DB-022).
        locked = ServiceRequest.objects.select_for_update().only("status", "assigned_to", "note").get(pk=request.pk)
        if locked.status == RequestStatus.CANCELLED:
            raise _cancelled()  # the citizen cancelled it while this change was on its way
        request.status, request.assigned_to_id, request.note = locked.status, locked.assigned_to_id, locked.note
        before = request.status
        new_status = status if status is not None and status != before else None
        if assigned_to is not UNSET:
            assign_changed = (assignee.pk if assignee else None) != request.assigned_to_id
        if new_status is None and not assign_changed and not note:
            return request  # the other change already did it: nothing to write
        fields = ["updated_at"]
        if new_status is not None:
            request.status = new_status
            fields.append("status")
        if assign_changed:
            request.assigned_to = assignee
            fields.append("assigned_to")
        if note:
            request.note = note
            fields.append("note")
        request.save(update_fields=fields)
        ServiceRequestEvent.objects.create(
            request=request, by=user, by_role=grant.key, status=new_status or "",
            assigned_changed=assign_changed, assigned_to=assignee if assign_changed else None, note=note or "",
        )
        common = {"actor": user, "actor_role": grant.key, "target": request,
                  "target_label": request.service.name_en, "area": area}
        if new_status is not None:
            # The note is the official's words to the citizen; it holds no personal data of theirs.
            record("service_request.status_changed", **common,
                   data={"from": before, "to": new_status, **({"note": note} if note else {})})
            _after_commit(notifications.tell_citizen_service_request, request)
        if assign_changed:
            record("service_request.assigned", **common,
                   data={"to": str(assignee.pk) if assignee else None, "to_name": assignee.name if assignee else "",
                         "auto": False})
            if assignee is not None and assignee.pk != user.pk:
                _after_commit(notifications.tell_assignee, request)
    return request


# --- A Distributor leaving or arriving (BVTGC-248, rule 6) ---------------------------------------------------------

def move_product_requests(village_id: int, old, new, *, actor, via: str) -> int:
    """The open product requests (New, Approved, In progress) of `village_id` held by `old` (None: those nobody holds)
    go to `new` (None: they wait for the next Distributor). Called by apps.citizens.distributors with the citizens'
    hand-over, inside its transaction; finished and cancelled requests stay where they are. Returns how many moved."""
    rows = ServiceRequest.objects.filter(
        kind=Kind.PRODUCT, village_id=village_id, status__in=CANCELLABLE, assigned_to=old
    ).select_related("service")
    moved = list(rows)
    if not moved or (old is None and new is None):
        return 0
    ServiceRequest.objects.filter(pk__in=[r.pk for r in moved]).update(assigned_to=new, updated_at=timezone.now())
    ServiceRequestEvent.objects.bulk_create([
        ServiceRequestEvent(request=request, by=None, assigned_changed=True, assigned_to=new,
                            note=MOVED_TO_DISTRIBUTOR_NOTE)
        for request in moved
    ])
    for request in moved:
        record("service_request.assigned", actor=actor, target=request, target_label=request.service.name_en,
               area=area_of(request), via=via,
               data={"to": str(new.pk) if new else None, "to_name": new.name if new else "", "auto": True})
    return len(moved)
