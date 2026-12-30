"""Which Distributor serves each citizen account, and moving them when a Distributor leaves a village
(owner's decision of 2026-12-17, BVTGC-236; the clients' BACKEND-CHANGES.md, item 5).

The only writer of CitizenAccount.distributor. The link is automatic by village:
- a new account, or one that moves village, gets the village's Distributor with the oldest assignment;
- a Distributor newly serving a village takes that village's citizens who have none;
- a Distributor leaving a village (role removed, switched off, moved elsewhere, or blocked) hands their citizens to
  the Distributor the Super Admin picked (`move_citizens_to`), else to another Distributor of the village, else
  the citizens wait for the next one. Unblocking gives nothing back. Blocking is never stopped by this.
- their open product requests (New, Approved, In progress) go the same way, and a new Distributor takes the
  village's waiting ones (BVTGC-248, rule 6); finished ones stay.

"A Distributor of a village" is an active, unblocked user with an active assignment AT that village whose group
grants `bills.make_recharge` (only the Distributor group does; the permission, not the group's name, decides).
"""

from __future__ import annotations

import uuid

from django.contrib.auth.models import Group
from django.db import transaction
from django.utils.translation import gettext as _

from apps.accounts.models import RoleAssignment, User
from apps.audit.services import record
from apps.geography.areas import AreaRef
from apps.geography.models import AreaLevel, Village
from grama.exceptions import ApiError

from .models import CitizenAccount

PERM_APP, PERM_CODE = "bills", "make_recharge"
FIELD = "move_citizens_to"


def serves_citizens(group_id, area_level) -> bool:
    """Does an assignment of this group at this level serve a village's citizens?"""
    return area_level == AreaLevel.VILLAGE and Group.objects.filter(
        pk=group_id, permissions__content_type__app_label=PERM_APP, permissions__codename=PERM_CODE
    ).exists()


def _assignments(village_id: int):
    return RoleAssignment.objects.filter(
        is_active=True, user__is_active=True, area_level=AreaLevel.VILLAGE, area_id=village_id,
        group__permissions__content_type__app_label=PERM_APP, group__permissions__codename=PERM_CODE,
    )


def distributor_of(village_id: int, *, exclude=None) -> User | None:
    """The village's Distributor with the oldest assignment (None: the village has none)."""
    rows = _assignments(village_id)
    if exclude is not None:
        rows = rows.exclude(user_id=exclude.pk)
    row = rows.select_related("user").order_by("assigned_at", "pk").first()
    return row.user if row else None


def distributors_of(village_id: int):
    """Every active Distributor of the village, by name (the "pass it on" list of a product request)."""
    return User.objects.filter(pk__in=_assignments(village_id).values("user_id")).order_by("name", "pk")


def citizens_of(user, village_id: int):
    return CitizenAccount.objects.filter(distributor=user, village_id=village_id, deleted_at__isnull=True)


def _invalid(message: str | None = None) -> ApiError:
    message = message or _("Choose an active Distributor of this village, other than the one leaving.")
    return ApiError("validation_error", message, fields={FIELD: [message]})


def check_target(value, village_id: int, leaving) -> User | None:
    """`move_citizens_to` as sent: None or empty when not given; else an active Distributor of that same village
    who is not the one leaving, or 400 on the field."""
    if value in (None, ""):
        return None
    try:
        pk = uuid.UUID(str(value))
    except (TypeError, ValueError):
        raise _invalid() from None
    if pk == leaving.pk:
        raise _invalid()
    row = _assignments(village_id).filter(user_id=pk).select_related("user").first()
    if row is None:
        raise _invalid()
    return row.user


def block_targets(value, leaving) -> dict[int, User]:
    """POST /users/{id}/block/: [{"area_id", "user"}], one per village the Distributor serves; checked before the
    block so a wrong pick changes nothing."""
    if value in (None, ""):
        return {}
    if not isinstance(value, list):
        raise _invalid(_("Send one choice per village."))
    villages = set(
        RoleAssignment.objects.filter(user=leaving, is_active=True, area_level=AreaLevel.VILLAGE,
                                      group__permissions__content_type__app_label=PERM_APP,
                                      group__permissions__codename=PERM_CODE).values_list("area_id", flat=True)
    )
    picks: dict[int, User] = {}
    for item in value:
        if not isinstance(item, dict):
            raise _invalid(_("Send one choice per village."))
        try:
            village_id = int(item.get("area_id"))
        except (TypeError, ValueError):
            raise _invalid(_("Send one choice per village.")) from None
        if village_id not in villages or village_id in picks:
            raise _invalid(_("Send one choice per village."))
        target = check_target(item.get("user"), village_id, leaving)
        if target is not None:
            picks[village_id] = target
    return picks


def _label(old, new, village_id: int) -> str:
    village = Village.objects.filter(pk=village_id).values_list("name_en", flat=True).first() or str(village_id)
    return f"{old.name if old else 'Waiting'} → {new.name if new else 'Waiting'} · {village}"[:255]


def _move(rows, old, new, village_id: int, *, actor, via: str) -> int:
    count = rows.update(distributor=new)
    if count:
        record(
            "distributor.citizens_moved", actor=actor, target=new or old, target_label=_label(old, new, village_id),
            area=AreaRef(AreaLevel.VILLAGE, village_id), via=via,
            data={"from": str(old.pk) if old else None, "to": str(new.pk) if new else None,
                  "village": village_id, "citizens": count},
        )
    return count


def hand_over(leaving, village_id: int, to=None, *, actor, via: str) -> int:
    """`leaving` no longer serves `village_id`: their citizens go to `to` (already checked), else to another
    Distributor of the village, else they wait (null) for the next one. Inside the caller's transaction."""
    target = to or distributor_of(village_id, exclude=leaving)
    _move_product_requests(village_id, leaving, target, actor=actor, via=via)
    return _move(citizens_of(leaving, village_id), leaving, target, village_id, actor=actor, via=via)


def take_waiting(distributor, village_id: int, *, actor, via: str) -> int:
    """A Distributor newly serving `village_id` takes its citizens who have none."""
    if not distributor.is_active:
        return 0
    rows = CitizenAccount.objects.filter(village_id=village_id, distributor__isnull=True, deleted_at__isnull=True)
    _move_product_requests(village_id, None, distributor, actor=actor, via=via)
    return _move(rows, None, distributor, village_id, actor=actor, via=via)


def _move_product_requests(village_id: int, old, new, *, actor, via: str) -> int:
    """Open product requests go with the citizens (BVTGC-248, rule 6)."""
    from apps.service_requests.services import move_product_requests  # service_requests builds on citizens

    return move_product_requests(village_id, old, new, actor=actor, via=via)


def assign(account: CitizenAccount) -> None:
    """A new account, or one in a new village: the village's Distributor, or none yet."""
    target = distributor_of(account.village_id)
    CitizenAccount.objects.filter(pk=account.pk).update(distributor=target)
    account.distributor = target


def counts_for(user) -> dict:
    """{assignment id: citizens} for the user's Distributor assignments (GET /users/{id}/): two queries."""
    rows = [ra for ra in user.role_assignments.all() if ra.area_level == AreaLevel.VILLAGE]
    if not rows:
        return {}
    serving = set(
        Group.objects.filter(
            pk__in={ra.group_id for ra in rows},
            permissions__content_type__app_label=PERM_APP, permissions__codename=PERM_CODE,
        ).values_list("pk", flat=True)
    )
    rows = [ra for ra in rows if ra.group_id in serving]
    if not rows:
        return {}
    from django.db.models import Count

    per_village = dict(
        CitizenAccount.objects.filter(distributor=user, deleted_at__isnull=True)
        .order_by().values("village_id").annotate(n=Count("pk")).values_list("village_id", "n")
    )
    return {ra.pk: per_village.get(ra.area_id, 0) for ra in rows}


# --- Hooks for the users API (apps/accounts/views_users.py) -----------------------------------------------------

def role_given(assignment, *, actor, via: str) -> None:
    """A Distributor role given, moved to a village or switched on: the village's waiting citizens, and the
    Distributor's wallet and referral code at once (BVTGC-232)."""
    if assignment.is_active and serves_citizens(assignment.group_id, assignment.area_level):
        take_waiting(assignment.user, assignment.area_id, actor=actor, via=via)
        from apps.accounts.contact import open_distributor_wallet

        open_distributor_wallet(assignment.user, actor=actor, via=via)


def blocking(user, value, *, actor, via: str):
    """Before the block: check the picks. Returns a function to call inside the block's transaction. A user who
    serves no village (every other role) ignores the field."""
    villages = list(
        RoleAssignment.objects.filter(user=user, is_active=True, area_level=AreaLevel.VILLAGE,
                                      group__permissions__content_type__app_label=PERM_APP,
                                      group__permissions__codename=PERM_CODE).values_list("area_id", flat=True)
    )
    picks = block_targets(value, user) if villages else {}

    def done():
        for village_id in villages:
            hand_over(user, village_id, picks.get(village_id), actor=actor, via=via)

    return done


@transaction.atomic
def backfill() -> int:
    """Every account without a Distributor in a village that has one (the data migration's step, kept here so
    it is tested)."""
    moved = 0
    villages = (
        CitizenAccount.objects.filter(distributor__isnull=True, deleted_at__isnull=True)
        .order_by().values_list("village_id", flat=True).distinct()
    )
    for village_id in list(villages):
        target = distributor_of(village_id)
        if target is not None:
            moved += CitizenAccount.objects.filter(
                village_id=village_id, distributor__isnull=True, deleted_at__isnull=True
            ).update(distributor=target)
    return moved
