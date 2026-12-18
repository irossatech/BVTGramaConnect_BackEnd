"""The stay-active bonus (BVTGC-217; docs/api-contract.md, section 21, "Stay-active bonus").

A citizen earns each step's points once their lifetime count of active days reaches the step's days (earning()):
an invited citizen (the referee of a referral that is not rejected, whose welcome bonus was granted), and since
2026-12-18 a citizen who joined without an invite code, under the welcome bonus's limits (a recognised phone, at most
WELCOME_BONUSES_PER_PHONE accounts with a bonus per phone, no deleted account with the same number or email). The
count is
CitizenAccount.active_days_total: one more for each new CitizenActiveDay row from the account's own sign-up day (day 1),
not while the account or its phone is blocked; accounts made before the bonus got their saved days counted once
(citizens migration 0012). Steps are paid on an app open (record_active_day), each once: the entry's
idempotency key is "stay:<account id>:<days>", so a retry or two opens at once still pay once.

The Super Admin's steps are stored as days and points (STAY_BONUS_STEPS). The multiplier and the cap are only
remembered for the console's "Fill points": the server never works points out from them, so adding or removing a
step never changes what the other steps pay. Paid entries never change; an unpaid step pays its points at the time
it is paid. Written only through apps.wallet.services._add_entry.
"""

from __future__ import annotations

from django.db import transaction
from django.db.models import Count, Exists, F, OuterRef, Q, Sum
from django.utils import timezone
from django.utils.translation import gettext as _
from rest_framework import status as http

from apps.audit.services import record
from apps.posts.services import runtime
from grama.exceptions import ApiError

from .models import Referral, WalletEntry

MAX_STEPS = 20
MAX_STEP_DAYS = 3650
MAX_STEP_POINTS = 100_000


def reason_key(days: int) -> str:
    return f"stay_{days}"


def days_of(entry_reason_key: str) -> int | None:
    """The days of a STAY_BONUS entry, from its reason_key "stay_<days>"."""
    if entry_reason_key.startswith("stay_") and entry_reason_key[5:].isdigit():
        return int(entry_reason_key[5:])
    return None


# --- Settings --------------------------------------------------------------------------------------------

def steps() -> list[dict]:
    """The saved steps, sorted by days: [{"days", "points"}]."""
    rows = runtime("STAY_BONUS_STEPS") or []
    return sorted(({"days": int(r["days"]), "points": int(r["points"])} for r in rows), key=lambda r: r["days"])


def clean_steps(value) -> list[dict]:
    """The steps of a settings PATCH, checked one by one; 400 validation_error naming the step (1 = the first)."""
    def refuse(message: str):
        raise ApiError("validation_error", message, fields={"stay_bonus_steps": [message]})

    if not isinstance(value, list):
        refuse(_("Give a list of steps, each with days and points."))
    if len(value) > MAX_STEPS:
        refuse(_("At most %(n)d steps.") % {"n": MAX_STEPS})
    cleaned, seen = [], set()
    for number, row in enumerate(value, start=1):
        days = row.get("days") if isinstance(row, dict) else None
        points = row.get("points") if isinstance(row, dict) else None
        if not all(isinstance(v, int) and not isinstance(v, bool) for v in (days, points)):
            refuse(_("Step %(n)d: give whole numbers for days and points.") % {"n": number})
        if not 1 <= days <= MAX_STEP_DAYS:
            refuse(_("Step %(n)d: days must be 1 to 3,650.") % {"n": number})
        if not 1 <= points <= MAX_STEP_POINTS:
            refuse(_("Step %(n)d: points must be 1 to 100,000.") % {"n": number})
        if days in seen:
            refuse(_("Step %(n)d: %(days)d days is already a step.") % {"n": number, "days": days})
        seen.add(days)
        cleaned.append({"days": days, "points": points})
    return sorted(cleaned, key=lambda r: r["days"])


def _wallet_open_for(account) -> bool:
    """The wallet is on, and the citizen's village is inside the pilot mandals (when there are any)."""
    from apps.citizens.services_account import pilot_mandals, wallet_enabled

    if not wallet_enabled():
        return False
    mandals = pilot_mandals()
    if not mandals:
        return True
    from apps.geography.models import Village

    return Village.objects.filter(pk=account.village_id, mandal_id__in=mandals).exists()


def running_for(account) -> bool:
    """Steps are paid now: the bonus is on, the wallet is on and the village is in the pilot. Else paused."""
    return bool(runtime("STAY_BONUS_ENABLED")) and _wallet_open_for(account)


# --- Who qualifies -------------------------------------------------------------------------------------

def _phone_blocked(account, now) -> bool:
    """The sign-up phone has a running block (any of its installs)."""
    from apps.citizens.models import CitizenDevice

    if not account.signup_android_id_hash:
        return False
    return CitizenDevice.objects.filter(
        android_id_hash=account.signup_android_id_hash, blocked_at__isnull=False
    ).filter(Q(blocked_until__isnull=True) | Q(blocked_until__gt=now)).exists()


def blocked(account, now=None) -> bool:
    return not account.user.is_active or _phone_blocked(account, now or timezone.now())


def invited_referral(account) -> Referral | None:
    """The account's own referral when it earns steps: not rejected, and its welcome bonus granted (CONFIRMED)."""
    referral = Referral.objects.filter(referee=account).exclude(status=Referral.Status.REJECTED).first()
    if referral is None:
        return None
    granted = WalletEntry.objects.filter(
        referral=referral, kind=WalletEntry.Kind.WELCOME_BONUS, status=WalletEntry.Status.CONFIRMED,
        wallet_id=account.user_id,
    ).exists()
    return referral if granted else None


def _shown_referral(account) -> Referral | None:
    """The referral whose card the wallet shows: not rejected, and the welcome bonus not refused (it may still be
    held on a referral that started before BVTGC-217)."""
    referral = Referral.objects.filter(referee=account).exclude(status=Referral.Status.REJECTED).first()
    if referral is None:
        return None
    refused = WalletEntry.objects.filter(
        referral=referral, kind=WalletEntry.Kind.WELCOME_BONUS, wallet_id=account.user_id,
        status=WalletEntry.Status.CANCELLED,
    ).exists()
    return None if refused else referral


def _has_referral(account) -> bool:
    """The account joined with an invite code (any status, a rejected one included)."""
    return Referral.objects.filter(referee=account).exists()


def _bonus_entries():
    """Entries that use up one of a phone's bonus places: a granted welcome bonus, or any stay-active step."""
    from .services import NOT_GRANTED

    welcome = Q(kind=WalletEntry.Kind.WELCOME_BONUS) & ~Q(reason_key__in=NOT_GRANTED)
    return WalletEntry.objects.filter(welcome | Q(kind=WalletEntry.Kind.STAY_BONUS))


def _uninvited_earns(account) -> bool:
    """A citizen who joined without an invite code earns steps under the welcome bonus's limits (2026-12-18): a
    recognised sign-up phone, at most WELCOME_BONUSES_PER_PHONE accounts of that phone with a bonus (a welcome bonus
    or a step; deleted accounts included), and no deleted account with the same number or email had one. An account
    already paid a step keeps earning."""
    if WalletEntry.objects.filter(wallet_id=account.user_id, kind=WalletEntry.Kind.STAY_BONUS).exists():
        return True
    if not account.signup_android_id_hash:
        return False
    holder = "wallet__holder__citizen_account__"
    others = _bonus_entries().exclude(wallet_id=account.user_id)
    on_phone = (
        others.filter(**{f"{holder}signup_android_id_hash": account.signup_android_id_hash})
        .values("wallet_id").distinct().count()
    )
    if on_phone >= runtime("WELCOME_BONUSES_PER_PHONE"):
        return False
    before = Q()
    if account.mobile_hash:
        before |= Q(**{f"{holder}deleted_mobile_hash": account.mobile_hash})
    if account.email_key:
        from apps.citizens.services import hash_deleted_email

        before |= Q(**{f"{holder}deleted_email_key": hash_deleted_email(account.email_key)})
    return not (bool(before) and others.filter(before).exists())


def earning(account) -> tuple[bool, Referral | None]:
    """(whether the account earns steps now, the referral its entries name). Invited: the referral is not rejected
    and its welcome bonus was granted. Not invited: _uninvited_earns()."""
    if _has_referral(account):
        referral = invited_referral(account)
        return referral is not None, referral
    return _uninvited_earns(account), None


def shows_card(account) -> bool:
    """The wallet shows the stay-active card: invited, with the welcome bonus not refused (it may still be held on a
    referral that started before BVTGC-217); or not invited and earning."""
    if _has_referral(account):
        return _shown_referral(account) is not None
    return _uninvited_earns(account)


# --- Counting and paying ---------------------------------------------------------------------------------

def counts_today(account, now=None) -> bool:
    """A new day of using the app adds to the lifetime count, unless the account or its phone is blocked."""
    return not blocked(account, now or timezone.now())


def add_day(account, now=None) -> None:
    """One more active day; call in the transaction that made the new CitizenActiveDay row."""
    from apps.citizens.models import CitizenAccount

    if counts_today(account, now):
        CitizenAccount.objects.filter(pk=account.pk).update(active_days_total=F("active_days_total") + 1)


def pay_due(account, now=None) -> list[dict]:
    """Pay every step at or below the account's count that has no entry yet; [{"days", "points"}] paid now.
    Nothing while paused, blocked or deleted, or when the account does not earn (earning()). Several steps at once:
    one push and one audit entry."""
    from apps.citizens.models import CitizenAccount

    from .services import _add_entry

    now = now or timezone.now()
    total = CitizenAccount.objects.filter(pk=account.pk).values_list("active_days_total", flat=True).first() or 0
    due_steps = [step for step in steps() if step["days"] <= total]
    if not due_steps or account.deleted_at is not None or not running_for(account) or blocked(account, now):
        return []
    earns, referral = earning(account)
    if not earns:
        return []
    wallet = account.user.wallet
    have = set(
        WalletEntry.objects.filter(wallet=wallet, kind=WalletEntry.Kind.STAY_BONUS).values_list("reason_key", flat=True)
    )
    paid = []
    with transaction.atomic():
        for step in due_steps:
            if reason_key(step["days"]) in have:
                continue
            entry = _add_entry(
                wallet, points=step["points"], kind=WalletEntry.Kind.STAY_BONUS, status=WalletEntry.Status.CONFIRMED,
                key=f"stay:{account.pk}:{step['days']}", referral=referral, reason_key=reason_key(step["days"]),
            )
            if entry is not None:  # None: another open paid it first
                paid.append(step)
        if paid:
            points = sum(step["points"] for step in paid)
            record(
                "wallet.stay_bonus", target=account.user, target_label=account.user.name, via="citizen",
                data={"steps": [step["days"] for step in paid], "points": points, "active_days": total},
            )
            referral_id = referral.id if referral is not None else None
            user, values = account.user, {"points": points, "steps": len(paid)}
            transaction.on_commit(lambda: _tell(referral_id, user, values))
    return paid


def _tell(referral_id, user, values) -> None:
    from apps.notifications.services import tell_wallets

    tell_wallets("stay_bonus", referral_id, [(user, values)])


# --- What the wallet shows -------------------------------------------------------------------------------

def card(user) -> dict | None:
    """GET /wallet/'s "stay_bonus": null for officials and for citizens who do not earn steps (shows_card())."""
    from .services import citizen_of

    account = citizen_of(user)
    if account is None or account.deleted_at is not None or not shows_card(account):
        return None
    paid = {
        days_of(key): (points, created_at)
        for key, points, created_at in WalletEntry.objects.filter(
            wallet_id=user.pk, kind=WalletEntry.Kind.STAY_BONUS
        ).values_list("reason_key", "points", "created_at")
    }
    by_days = {step["days"]: step["points"] for step in steps()}
    rows = []
    for days in sorted(set(by_days) | set(paid)):
        points, paid_at = paid.get(days, (by_days.get(days), None))
        rows.append({"days": days, "points": points, "paid_at": paid_at})
    active = account.active_days_total
    following = next((row for row in rows if row["paid_at"] is None and row["days"] in by_days), None)
    return {
        "enabled": running_for(account),
        "active_days": active,
        "steps": rows,
        "next": None if following is None else {
            "days": following["days"], "points": following["points"], "days_left": max(0, following["days"] - active)
        },
    }


# --- The Super Admin -------------------------------------------------------------------------------------

def _qualifying_accounts():
    """Accounts that earn steps (the payout check), not deleted or blocked, inside the pilot: invited with the
    welcome bonus granted, or not invited with a recognised sign-up phone. The per-phone limit and a blocked phone
    are not looked at here (the figure is at most this); pay_due() still applies them."""
    from apps.citizens.models import CitizenAccount
    from apps.citizens.services_account import pilot_mandals

    granted = WalletEntry.objects.filter(
        wallet_id=OuterRef("user_id"), kind=WalletEntry.Kind.WELCOME_BONUS, status=WalletEntry.Status.CONFIRMED,
        referral__isnull=False,
    )
    invited = Q(referral__status__in=[Referral.Status.PENDING, Referral.Status.CONFIRMED]) & Q(Exists(granted))
    uninvited = Q(referral__isnull=True) & ~Q(signup_android_id_hash="")
    rows = CitizenAccount.objects.filter(deleted_at__isnull=True, user__is_active=True).filter(invited | uninvited)
    mandals = pilot_mandals()
    if mandals:
        from apps.geography.models import Village

        rows = rows.filter(village_id__in=Village.objects.filter(mandal_id__in=mandals).values("id"))
    return rows


def payout_now(new_steps: list[dict], enabled: bool) -> dict:
    """What saving these steps would pay at once, on each citizen's next app open: {"citizens", "points"}."""
    from apps.citizens.services_account import wallet_enabled

    if not enabled or not wallet_enabled() or not new_steps:
        return {"citizens": 0, "points": 0}
    base = _qualifying_accounts()
    citizens, points = set(), 0
    for step in new_steps:
        has_it = WalletEntry.objects.filter(
            wallet_id=OuterRef("user_id"), kind=WalletEntry.Kind.STAY_BONUS, reason_key=reason_key(step["days"])
        )
        ids = list(base.filter(active_days_total__gte=step["days"]).exclude(Exists(has_it)).values_list("pk", flat=True))
        citizens.update(ids)
        points += len(ids) * step["points"]
    return {"citizens": len(citizens), "points": points}


def check_payout(changes: dict, confirmed: bool) -> None:
    """409 stay_bonus_payout before a settings change that pays citizens at once (switching the bonus on, or a new
    or changed step at or below citizens' counts), unless the PATCH says confirm_stay_payout."""
    if confirmed:
        return
    was_on = bool(runtime("STAY_BONUS_ENABLED"))
    now_on = bool(changes.get("STAY_BONUS_ENABLED", was_on))
    if not now_on:
        return
    new_steps = changes.get("STAY_BONUS_STEPS", steps())
    if was_on:
        if "STAY_BONUS_STEPS" not in changes:
            return
        old = {(s["days"], s["points"]) for s in steps()}
        new_steps = [s for s in new_steps if (s["days"], s["points"]) not in old]
    due = payout_now(new_steps, True)
    if due["citizens"]:
        raise ApiError(
            "stay_bonus_payout",
            _("This pays %(citizens)d citizens %(points)d points now, on their next app open. Save anyway?") % due,
            status=http.HTTP_409_CONFLICT,
            **due,
        )


def admin_summary(now=None) -> dict:
    """GET /admin/wallet/stay-bonus/summary/: citizens paid each current step, and points paid this India month."""
    from .services import _india_month_start

    now = now or timezone.now()
    stay = WalletEntry.objects.filter(kind=WalletEntry.Kind.STAY_BONUS)
    reached = dict(stay.values("reason_key").annotate(n=Count("wallet", distinct=True)).values_list("reason_key", "n"))
    month = stay.filter(created_at__gte=_india_month_start(now)).aggregate(total=Sum("points"))["total"] or 0
    return {
        "steps": [{"days": s["days"], "citizens": reached.get(reason_key(s["days"]), 0)} for s in steps()],
        "points_this_month": month,
    }
