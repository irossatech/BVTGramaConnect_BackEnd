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
from .models import CANCELLABLE, RequestStatus, Service, ServiceRequest, ServiceRequestEvent
from .selectors import MANAGE, VIEW, village_admin_of

logger = logging.getLogger("grama.service_requests")

#: Statuses that close a request and so need a note for the citizen, with the message when it is missing.
NOTE_REQUIRED = {
    RequestStatus.REJECTED: gettext_lazy("Write the reason to reject the request."),
    RequestStatus.COMPLETED: gettext_lazy("Write a note for the citizen."),
}
#: History notes the system writes. Saved in English, whatever the language of the request that
#: caused them, and translated when shown (system_note), so each reader sees their own language.
AUTO_ASSIGNED_NOTE = "Assigned to the Village Admin automatically"
CANCELLED_NOTE = "Cancelled by the citizen"
#: The same texts again, as literals, so grama/i18n.py finds them for the Telugu catalogue.
SYSTEM_NOTES = {
    AUTO_ASSIGNED_NOTE: gettext_lazy("Assigned to the Village Admin automatically"),
    CANCELLED_NOTE: gettext_lazy("Cancelled by the citizen"),
}
DAY = timedelta(hours=24)


def system_note(note: str) -> str:
    """A history note in the reader's language when the system wrote it; an official's or citizen's words as they are."""
    return str(SYSTEM_NOTES[note]) if note in SYSTEM_NOTES else note
#: Service fields the Super Admin may change.
SERVICE_FIELDS = ("name_en", "name_te", "hint_en", "hint_te", "icon", "color", "is_active", "discount_percent")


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
    return authz.can(official, VIEW, area_of(request), pending_change_ok=True)


def allowed_actions(user, request: ServiceRequest) -> list[str]:
    """Only the assignee changes a request; the area's admins may only assign one nobody holds.
    A request the citizen cancelled is final: nobody changes it."""
    area = area_of(request)
    if request.status == RequestStatus.CANCELLED or not authz.can(user, VIEW, area):
        return []
    if request.assigned_to_id == user.pk:  # an active user who can view it: they hold it
        return ["set_status", "assign"]
    if authz.can(user, MANAGE, area) and _holder_id(request) is None:
        return ["assign"]
    return []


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


def _check_name(name_en: str, service: Service | None = None) -> None:
    taken = Service.objects.filter(name_en__iexact=name_en)
    if service is not None:
        taken = taken.exclude(pk=service.pk)
    if taken.exists():
        raise _validation("name_en", _("A service with this name already exists."))


def _store_logo(service: Service, data: bytes) -> None:
    logos.store_logo(service.logo, service.key, data)


def _delete_logo_after_commit(name: str) -> None:
    logos.delete_after_commit(name, Service._meta.get_field("logo").storage)


def create_service(user, values: dict, logo=None) -> Service:
    _check_name(values["name_en"])
    data = logos.process_logo(logo) if logo is not None else None
    for attempt in range(KEY_TRIES):
        try:
            with transaction.atomic():
                last = Service.objects.aggregate(last=Max("order"))["last"]
                service = Service.objects.create(
                    key=_new_key(values["name_en"]),
                    order=0 if last is None else last + 1,
                    **{name: values[name] for name in SERVICE_FIELDS if name in values},
                )
                if data is not None:
                    _store_logo(service, data)
                    service.save(update_fields=["logo"])
                record("service.created", actor=user, target=service, target_label=service.name_en,
                       data={"key": service.key, "logo": data is not None})
            return service
        except IntegrityError:
            # Two creates at once. The same name: the second gets the name check's answer. Two names
            # with the same key ("PAN Card", "PAN-Card"): the second tries the next free key
            # (audit finding BE-DB-014).
            _check_name(values["name_en"])
            if attempt == KEY_TRIES - 1:
                raise
    raise AssertionError("not reached")


def update_service(user, service: Service, changes: dict, logo=None, remove_logo: bool = False) -> Service:
    """Change fields; `logo` replaces the logo, `remove_logo` takes it away (the app then draws `icon`)."""
    if "name_en" in changes:
        _check_name(changes["name_en"], service)
    data = logos.process_logo(logo) if logo is not None else None
    changed = [name for name in SERVICE_FIELDS if name in changes and changes[name] != getattr(service, name)]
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
            setattr(service, name, changes[name])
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
            record("service.updated", actor=user, target=service, target_label=service.name_en,
                   data={"key": service.key, "changed": details})
        if "is_active" in changed:
            record("service.shown" if service.is_active else "service.hidden", actor=user, target=service,
                   target_label=service.name_en, data={"key": service.key})
    return service


def _shown_now(service: Service) -> bool:
    """Inside a transaction: lock the service's row and read its switch as saved now."""
    return bool(Service.objects.select_for_update().filter(pk=service.pk).values_list("is_active", flat=True).first())


def _service_in_use(count: int) -> ApiError:
    return ApiError(
        "service_in_use",
        _("%(count)d requests use this service, and requests are never deleted. Keep the service switched off instead.")
        % {"count": count},
        status=409,
        count=count,
    )


def delete_service(user, service: Service) -> None:
    """Delete a hidden service no request uses, such as one added by mistake (2026-11-26). Requests are kept
    permanently and keep their service (ServiceRequest.service is PROTECT), so one in use stays."""
    with transaction.atomic():
        if _shown_now(service):  # under a row lock (BE-QUA-203)
            raise switch_off_first()
        count = ServiceRequest.objects.filter(service=service).count()
        if count:
            raise _service_in_use(count)
        record("service.deleted", actor=user, target=service, target_label=service.name_en,
               data={"key": service.key, "name_en": service.name_en, "name_te": service.name_te})
        logo = service.logo.name
        try:
            # A request sent at the same moment stops the delete here (PROTECT, and the database's own key).
            with transaction.atomic():
                service.delete()
        except (ProtectedError, IntegrityError):
            raise _service_in_use(ServiceRequest.objects.filter(service=service).count() or 1) from None
        _delete_logo_after_commit(logo)


def reorder_services(user, keys: list[str]) -> None:
    """`keys` is every service's key in the new order; anything else is 400 on `keys`."""
    existing = dict(Service.objects.values_list("key", "order"))
    if len(keys) != len(set(keys)) or set(keys) != set(existing):
        raise _validation("keys", _("Send every service's key exactly once."))
    with transaction.atomic():
        for position, key in enumerate(keys):
            if existing[key] != position:
                Service.objects.filter(key=key).update(order=position, updated_at=timezone.now())
        record("service.reordered", actor=user, data={"keys": keys})


# --- Citizens ------------------------------------------------------------------------------------


def _within_daily_limit(device, limit: int, now, *, written: bool = False) -> None:
    """429 throttled once the phone sent `limit` requests in the last 24 hours (written: counting this one)."""
    recent = ServiceRequest.objects.filter(device__in=citizens.same_phone(device), created_at__gt=now - DAY)
    count = recent.count()
    if count > limit or (count == limit and not written):
        oldest = recent.order_by("-created_at").values_list("created_at", flat=True)[limit - 1]
        raise citizens.throttled(
            _("You can send at most %(n)d service requests a day.") % {"n": limit},
            max(1, int((oldest + DAY - now).total_seconds()) + 1),
        )


def _earlier_request(device, client_ref) -> ServiceRequest | None:
    """The request this install already sent with this client_ref (a repeat after a lost answer), or None."""
    if client_ref is None:
        return None
    earlier = ServiceRequest.objects.filter(device=device, client_ref=client_ref).first()
    if earlier is not None:
        earlier.repeated = True
    return earlier


def create_request(device, *, service: str, name: str, phone: str, address: str, email: str = "",
                   details: str = "", client_ref=None, subscriber=None) -> ServiceRequest:
    """A citizen's request for the phone's village, assigned to its Village Admin. Officials are told after commit.

    `client_ref`: the app's id for this request. Sent again by this install, it returns the first request
    (`repeated`) before any check, with nothing created, counted or notified again (MOB-ERR-004).
    `subscriber`: the signed-in subscriber (citizens.services_account.subscriber_from_login), or None; the request
    saves the service's discount for a subscriber, else 0 (BVTGC-250).
    """
    earlier = _earlier_request(device, client_ref)
    if earlier is not None:
        return earlier
    try:
        return _create_request(device, service=service, name=name, phone=phone, address=address, email=email,
                               details=details, client_ref=client_ref, subscriber=subscriber)
    except IntegrityError:
        # The same repeat arrived twice at the same moment: the first one's request is the answer.
        earlier = _earlier_request(device, client_ref)
        if earlier is None:
            raise
        return earlier


def _create_request(device, *, service, name, phone, address, email, details, client_ref, subscriber) -> ServiceRequest:
    now = timezone.now()
    block = citizens.active_block(device, now)
    if block is not None:
        raise citizens.blocked_error(block)
    chosen = Service.objects.filter(key=service, is_active=True).first()
    if chosen is None:
        raise _validation("service", _("This service is not available."))
    limit = int(post_services.runtime("SERVICE_REQUESTS_PER_DAY"))  # the Super Admin's value, else the setting
    if limit:
        _within_daily_limit(device, limit, now)
    if not Village.objects.active().filter(id=device.village_id).exists():
        raise _validation("village_id", _("Your village is not available any more. Choose your village again."))

    with transaction.atomic():
        if limit:
            # The phone's installs are locked before the request is written: the insert's foreign-key
            # check takes a shared lock on the phone's row, and two requests holding it while both waiting
            # for this lock deadlock on MySQL.
            citizens.hold_phone(device)
        assignee = village_admin_of(device.village_id)
        request = ServiceRequest.objects.create(
            service=chosen, name=name, phone=phone, email=email, address=address, details=details,
            village_id=device.village_id, device=device, assigned_to=assignee, client_ref=client_ref,
            **pricing.request_prices(chosen, subscriber),
        )
        if limit:
            # Again after the write, still holding the lock: two requests sent at the same moment cannot
            # both pass the limit (audit BE-DB-014). Raising rolls the request back.
            _within_daily_limit(device, limit, now, written=True)
        area = area_of(request)
        # No name, phone, email or address in the audit log: only the service and the phone's device id.
        record("service_request.created", target=request, target_label=chosen.name_en, area=area, via="citizen",
               data={"service": chosen.key, "citizen": str(device.pk)})
        if assignee is not None:
            ServiceRequestEvent.objects.create(
                request=request, by=None, assigned_changed=True, assigned_to=assignee,
                note=AUTO_ASSIGNED_NOTE,
            )
            record("service_request.assigned", target=request, target_label=chosen.name_en, area=area,
                   via="system", data={"to": str(assignee.pk), "to_name": assignee.name, "auto": True})
        from apps.notifications import services as notifications

        _after_commit(notifications.notify_service_request, request)
    return request


def cancel_request(device, request_id, reason: str = "") -> ServiceRequest:
    """The citizen cancels one of this install's requests while it is New, Approved or In progress.

    404 for a request of another install (as the list shows only this install's). 409 invalid_transition
    once it is Completed, Rejected or Cancelled. The status changes in one conditional UPDATE, so a
    cancel and an official's change at the same moment cannot both win. The request is kept; the history
    gets the cancel with the reason, the assignee is told. The reason stays out of the audit log: it is
    the citizen's own words and may hold personal details. It counts towards the daily limit as before.
    """
    request = ServiceRequest.objects.filter(pk=request_id, device=device).select_related("service").first()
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
        for grant in authz.grants_for(official, VIEW, village, pending_change_ok=True)
    )


def _assignee_or_raise(user_id, request: ServiceRequest):
    """An active official of the request's village itself. Requests are handled in the village; the levels
    above see them and assign one nobody holds, to someone there (the app and the console offer only them)."""
    from apps.accounts.models import User

    assignee = User.objects.filter(pk=user_id, is_active=True).first()
    if assignee is None or not _works_in_village(assignee, request):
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
    grant = authz.best_grant(user, MANAGE, area) or authz.best_grant(user, VIEW, area)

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
