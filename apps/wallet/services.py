"""The only writer of referrals and wallet entries (BVTGC-126; requirements D3, D10, FR-17 to FR-29).

A referral starts at sign-up (apps.citizens.services_account.finish_signup), inside the same transaction
that makes the account: PENDING, with the referrer's reward HELD and the new citizen's welcome bonus CONFIRMED at
once (BVTGC-217; it was held until the referral was decided before). A rejected referral keeps the welcome bonus. Points that the family rules (D10) do not pay are kept as CANCELLED entries with a reason,
so each wallet's history says why. The hourly job confirms or rejects every PENDING referral past its hold;
a Super Admin may decide one earlier (BVTGC-128). Each decision is one conditional UPDATE on the
referral's status, so the first decision wins on any database; the entries and the wallet's cache move in
the same transaction. A daily check compares each cache with the sum of its entries: the entries are the truth.
"""

from __future__ import annotations

import uuid

from django.db import IntegrityError, transaction
from django.db.models import F, Min, Q, Sum
from django.utils import timezone
from django.utils.translation import gettext as _
from rest_framework import status as http

from apps.audit.services import record
from apps.posts.services import runtime
from grama.exceptions import ApiError

from .models import Referral, Wallet, WalletEntry

#: WalletEntry reasons that mean "never paid": they do not count as a welcome bonus received.
NOT_GRANTED = ("welcome_limit", "no_device", "same_phone")


def setting(name: str) -> int:
    return int(runtime(name))


# --- Holders: a citizen account's user, or an official (official wallet) --------------------------------------

def citizen_of(user):
    """The user's citizen account, or None for an official. Django caches the answer on the user object."""
    from django.core.exceptions import ObjectDoesNotExist

    try:
        return user.citizen_account
    except ObjectDoesNotExist:
        return None


def as_user(holder):
    """A user, given a user or a citizen account."""
    from apps.citizens.models import CitizenAccount

    return holder.user if isinstance(holder, CitizenAccount) else holder


def holder_phone(user) -> str:
    """The hashed Android ID of the holder's phone, for the same-phone rule: a citizen's sign-up phone, or the
    phone an official confirmed their email on (OFR-9). Empty when unknown (OQ3)."""
    account = citizen_of(user)
    return account.signup_android_id_hash if account is not None else user.wallet_android_id_hash


def holder_card(user) -> dict:
    """What the Super Admin's screens show of a holder: never the full number or email."""
    from apps.audit.masking import mask_email

    account = citizen_of(user)
    if account is not None:
        return {
            "id": user.pk, "name": user.name, "mobile_last4": account.mobile_last4,
            "email_hint": mask_email(account.email), "referral_code": account.referral_code, "is_official": False,
        }
    return {
        "id": user.pk, "name": user.name, "mobile_last4": (user.mobile or "")[-4:],
        "email_hint": mask_email(user.email or ""), "referral_code": user.referral_code, "is_official": True,
    }


# --- Entries and the cache -------------------------------------------------------------------------------

def _add_entry(wallet: Wallet, *, points: int, kind: str, status: str, key: str, referral=None, reason_key: str = "",
               reason: str = "", created_by=None) -> WalletEntry | None:
    """One entry; HELD or CONFIRMED points also move the cache. The idempotency key makes a repeat a no-op.

    The wallet row is updated BEFORE the entry is inserted, in one savepoint. Inserting an entry takes a shared lock
    on its wallet (the foreign key) on MySQL/MariaDB; updating the wallet afterwards needs an exclusive one, so two
    requests doing insert-then-update on one wallet at once deadlocked (1213, a 500): two app opens paying a stay
    step, or two friends signing up with one code. Updating first takes the exclusive lock at once, so the second
    request waits instead; a duplicate key rolls the savepoint back, cache change included."""
    now = timezone.now()
    try:
        with transaction.atomic():
            wallets = Wallet.objects.filter(pk=wallet.pk)
            if status == WalletEntry.Status.HELD:
                wallets.update(held_points=F("held_points") + points, updated_at=now)
            elif status == WalletEntry.Status.CONFIRMED:
                wallets.update(confirmed_points=F("confirmed_points") + points, updated_at=now)
            else:
                wallets.update(updated_at=now)  # the same lock order for a CANCELLED note
            entry = WalletEntry.objects.create(
                wallet=wallet, points=points, kind=kind, status=status, referral=referral, reason_key=reason_key,
                reason=reason, created_by=created_by, idempotency_key=key,
                decided_at=now if status != WalletEntry.Status.HELD else None,
            )
    except IntegrityError:
        return None  # already written by an earlier try, or by a request at the same moment
    return entry


def ensure_wallet(user) -> Wallet:
    """The user's wallet, made empty when there is none (an official's, once their email is confirmed)."""
    wallet, _created = Wallet.objects.get_or_create(holder=user)
    return wallet


def summary(wallet: Wallet) -> dict:
    """The balance part of GET /wallet/ and of the Account: the cache, and the date the first held
    points are decided."""
    wallet.refresh_from_db()
    next_release = (
        WalletEntry.objects.filter(wallet=wallet, status=WalletEntry.Status.HELD, referral__isnull=False)
        .aggregate(first=Min("referral__confirm_after"))["first"]
    )
    return {"confirmed_points": wallet.confirmed_points, "held_points": wallet.held_points, "next_release_at": next_release}


# --- Starting a referral at sign-up ---------------------------------------------------------------------

def _welcome_bonuses_given(*, android_id_hash: str, mobile_hash: str, email_key: str) -> tuple[int, bool]:
    """(welcome bonuses already given on this phone, whether a deleted account with this number or email got one).
    A bonus counts once granted, even if it was later cancelled; deleted accounts included (FR-21)."""
    granted = WalletEntry.objects.filter(kind=WalletEntry.Kind.WELCOME_BONUS).exclude(reason_key__in=NOT_GRANTED)
    account = "wallet__holder__citizen_account__"
    on_phone = granted.filter(**{f"{account}signup_android_id_hash": android_id_hash}).count() if android_id_hash else 0
    before = Q()
    if mobile_hash:
        before |= Q(**{f"{account}deleted_mobile_hash": mobile_hash})
    if email_key:
        from apps.citizens.services import hash_deleted_email

        before |= Q(**{f"{account}deleted_email_key": hash_deleted_email(email_key)})
    deleted_had_one = bool(before) and granted.filter(before).exists()
    return on_phone, deleted_had_one


def referral_label(referral: Referral) -> str:
    """The audit log's target of a referral entry: "inviter → new citizen", names only, never a number or email
    (2026-12-17). A deleted account already carries the name "Deleted citizen"."""
    from apps.audit.models import AuditLog

    limit = AuditLog._meta.get_field("target_label").max_length
    return f"{referral.referrer.name} → {referral.referee.user.name}"[:limit]


def start_referral(referee, referrer, *, now=None) -> Referral:
    """A friend signed up with `referrer`'s code. Call inside the sign-up transaction, after the wallet exists.

    `referee` is the new citizen account; `referrer` a user (or a citizen account): a citizen's, or an
    official's, whose reward is OFFICIAL_REFERRAL_MULTIPLIER × the setting (official wallet, OW7; the Super Admin's
    setting since 2026-12-12, kept on the referral so a later change does not touch it)."""
    now = now or timezone.now()
    referrer = as_user(referrer)
    official = citizen_of(referrer) is None
    multiplier = setting("OFFICIAL_REFERRAL_MULTIPLIER") if official else 1
    referral = Referral.objects.create(
        referrer=referrer, referee=referee, pending_at=now, confirm_after=now,
        created_at=now, referrer_is_official=official, reward_multiplier=multiplier,
    )
    reward, welcome = setting("REFERRAL_REWARD_POINTS") * multiplier, setting("WELCOME_BONUS_POINTS")
    referrer_phone = holder_phone(referrer)
    same_phone = bool(referee.signup_android_id_hash) and referee.signup_android_id_hash == referrer_phone
    # An official whose phone the server does not know yet (a Distributor, whose wallet opens with the role,
    # BVTGC-232): the same-phone rule cannot run, so the reward is held and the referral waits for the phone.
    waits_for_phone = official and not referrer_phone

    if reward > 0:
        # D10, FR-20: no referrer reward between accounts that signed up on one phone; kept as a note.
        _add_entry(
            referrer.wallet, points=reward, kind=WalletEntry.Kind.REFERRAL_REWARD,
            status=WalletEntry.Status.CANCELLED if same_phone else WalletEntry.Status.HELD,
            reason_key="same_phone" if same_phone else "", referral=referral, key=f"ref:{referral.id}:referrer",
        )
    if welcome > 0:
        reason_key = ""
        if not referee.signup_android_id_hash:
            reason_key = "no_device"
        else:
            on_phone, deleted_had_one = _welcome_bonuses_given(
                android_id_hash=referee.signup_android_id_hash, mobile_hash=referee.mobile_hash or "",
                email_key=referee.email_key or "",
            )
            if deleted_had_one or on_phone >= setting("WELCOME_BONUSES_PER_PHONE"):
                reason_key = "welcome_limit"
        _add_entry(
            referee.wallet, points=welcome, kind=WalletEntry.Kind.WELCOME_BONUS,
            # Granted at once, confirmed, not held (BVTGC-217); a rejected referral keeps it.
            status=WalletEntry.Status.CANCELLED if reason_key else WalletEntry.Status.CONFIRMED,
            reason_key=reason_key, referral=referral, key=f"ref:{referral.id}:welcome",
        )
    record(
        "referral.created", target_label=referral_label(referral), via="citizen",
        data={"referral": str(referral.id), "same_phone": same_phone, "official": official,
              "waits_for_phone": waits_for_phone},
    )
    # FR-30: the referrer hears that a friend joined, once the sign-up has committed.
    referrer_user, friend_name = referrer, referee.user.name
    transaction.on_commit(lambda: _tell("referral_joined", referral.id, [(referrer_user, {"name": friend_name})]))
    # No hold (lead's decision of 2026-12-16): decided now with the job's checks (blocked or deleted, the monthly
    # limit), so the inviter's reward is confirmed at once, like the welcome bonus. A rejection still tells the
    # inviter why; a confirmation adds no second push.
    if waits_for_phone:
        return referral  # PENDING, reward HELD: decided by phone_now_known() at the official's first Android login
    reason = reject_reason(referral, now)
    decide(referral, confirm=not reason, reason_key=reason, now=now, tell=bool(reason))
    referral.refresh_from_db()
    return referral


def waiting_for_phone() -> Q:
    """Referrals whose official inviter has no phone ID yet: the hourly job leaves them to phone_now_known()."""
    return Q(status=Referral.Status.PENDING, referrer_is_official=True, referrer__wallet_android_id_hash="")


def phone_now_known(user, now=None) -> dict:
    """The official's phone ID was just recorded (first Android login, or an email confirmation that carried it):
    decide the referrals that waited for it (BVTGC-232). The same phone as the new citizen's sign-up phone: the
    inviter's reward is cancelled (same_phone), as at sign-up; then the usual checks decide the referral.
    Inside the caller's transaction."""
    now = now or timezone.now()
    phone = holder_phone(user)
    counts = {"confirmed": 0, "rejected": 0, "same_phone": 0}
    if not phone:
        return counts
    waiting = (
        Referral.objects.filter(referrer=user, status=Referral.Status.PENDING)
        .select_related("referee__user").order_by("created_at", "pk")
    )
    for referral in waiting:
        if referral.referee.signup_android_id_hash and referral.referee.signup_android_id_hash == phone:
            for entry in WalletEntry.objects.filter(
                referral=referral, wallet_id=user.pk, kind=WalletEntry.Kind.REFERRAL_REWARD,
                status=WalletEntry.Status.HELD,
            ):
                Wallet.objects.filter(pk=entry.wallet_id).update(
                    held_points=F("held_points") - entry.points, updated_at=now
                )
                WalletEntry.objects.filter(pk=entry.pk).update(
                    status=WalletEntry.Status.CANCELLED, reason_key="same_phone", decided_at=now
                )
            counts["same_phone"] += 1
        reason = reject_reason(referral, now)
        if decide(referral, confirm=not reason, reason_key=reason, now=now):
            counts["rejected" if reason else "confirmed"] += 1
    return counts


# --- Deciding a referral ----------------------------------------------------------------------------------

def decide(
    referral: Referral, *, confirm: bool, reason_key: str = "", by=None, comment: str = "", now=None, tell: bool = True
) -> bool:
    """Confirm or reject a PENDING referral. False when it was already decided (the first decision wins).
    `tell` False sends no points push (a referral confirmed at sign-up: the referrer hears "A friend joined")."""
    now = now or timezone.now()
    status = Referral.Status.CONFIRMED if confirm else Referral.Status.REJECTED
    with transaction.atomic():
        moved = Referral.objects.filter(pk=referral.pk, status=Referral.Status.PENDING).update(
            status=status, reason_key="" if confirm else reason_key, comment=comment, decided_at=now, decided_by=by
        )
        if not moved:
            return False
        paid: list[tuple] = []  # (wallet id = user id, points) of every held entry decided here
        for entry in WalletEntry.objects.filter(referral=referral, status=WalletEntry.Status.HELD):
            paid.append((entry.wallet_id, entry.points))
            if confirm:
                WalletEntry.objects.filter(pk=entry.pk).update(status=WalletEntry.Status.CONFIRMED, decided_at=now)
                Wallet.objects.filter(pk=entry.wallet_id).update(
                    held_points=F("held_points") - entry.points, confirmed_points=F("confirmed_points") + entry.points
                )
            else:
                # A Super Admin's comment is the entry's reason in both histories (contract section 21).
                WalletEntry.objects.filter(pk=entry.pk).update(
                    status=WalletEntry.Status.CANCELLED, decided_at=now, reason_key=reason_key,
                    reason=comment if by is not None else "",
                )
                Wallet.objects.filter(pk=entry.wallet_id).update(held_points=F("held_points") - entry.points)
        record(
            "referral.confirmed" if confirm else "referral.rejected", actor=by, target_label=referral_label(referral),
            via="admin" if by is not None else "system", data={"referral": str(referral.id), "reason": reason_key or None},
        )
        # FR-30: both citizens hear the outcome of their held points, once it has committed.
        comment_shown = comment if by is not None else ""
        if tell:
            transaction.on_commit(lambda: _tell_decision(referral.id, paid, confirm, reason_key, comment_shown))
    return True


def _tell(event: str, referral_id, recipients: list[tuple]) -> None:
    from apps.notifications.services import tell_wallets

    tell_wallets(event, referral_id, recipients)


def _tell_decision(referral_id, paid: list[tuple], confirmed: bool, reason_key: str, comment: str) -> None:
    """points_confirmed or points_not_confirmed to each account whose held points were decided."""
    from django.contrib.auth import get_user_model
    from django.utils import translation

    from .serializers import REASONS

    users = get_user_model().objects.in_bulk([user_id for user_id, _points in paid])
    recipients = []
    for user_id, points in paid:
        user = users.get(user_id)
        if user is None:
            continue
        values = {"points": points}
        if not confirmed:
            with translation.override(user.preferred_language or "te"):
                values["reason"] = comment or (str(REASONS[reason_key]) if reason_key in REASONS else "")
        recipients.append((user, values))
    _tell("points_confirmed" if confirmed else "points_not_confirmed", referral_id, recipients)


def _india_month_start(now):
    local = timezone.localtime(now)
    return local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def masked_name(name: str) -> str:
    """#20: the first two letters of a name and "***", never more (a friend's privacy). A letter is a base character
    with its marks, so a Telugu name keeps whole letters: "Ravi" -> "Ra***", "లక్ష్మి" -> "లక్***"."""
    import unicodedata

    letters: list[str] = []
    for char in (name or "").strip():
        if letters and unicodedata.category(char).startswith("M"):
            letters[-1] += char
        elif len(letters) == 2:
            break
        else:
            letters.append(char)
    return "".join(letters) + "***" if letters else "***"


def hold_progress_many(referrals, now=None) -> dict:
    """hold_progress() for several referrals with one query: {referral id: progress}. A page of the history."""
    from apps.citizens.models import CitizenActiveDay

    referrals = list(referrals)
    if not referrals:
        return {}
    now = now or timezone.now()
    needed = 0  # no active-days rule since there is no hold (2026-12-16)
    windows = {
        r.pk: (timezone.localtime(r.pending_at).date(), timezone.localtime(r.confirm_after).date()) for r in referrals
    }
    days_by_account: dict = {}
    rows = CitizenActiveDay.objects.filter(
        account_id__in={r.referee_id for r in referrals},
        day__gte=min(start for start, _end in windows.values()),
        day__lte=max(end for _start, end in windows.values()),
    ).values_list("account_id", "day")
    for account_id, day in rows:
        days_by_account.setdefault(account_id, []).append(day)
    result = {}
    for r in referrals:
        start, end = windows[r.pk]
        days = sum(1 for day in days_by_account.get(r.referee_id, ()) if start <= day <= end)
        key = "waiting_days" if now < r.confirm_after else ("waiting_active" if days < needed else None)
        result[r.pk] = {"active_days": days, "active_days_needed": needed, "hold_key": key}
    return result


def hold_progress(referral: Referral, now=None) -> dict:
    """#21 (2026-12-12): for a referral still on hold, the active days so far, the days needed (today's setting,
    the one the job will use) and why it still waits: waiting_days (the hold has not ended) or waiting_active
    (it has, without enough days; the job rejects it at its next run). None once it is due and qualifies."""
    return hold_progress_many([referral], now)[referral.pk]


def reject_reason(referral: Referral, now=None) -> str:
    """Why a referral past its hold is not confirmed, or "" (FR-24, FR-25)."""
    now = now or timezone.now()
    referrer, referee = referral.referrer, referral.referee
    referrer_account = citizen_of(referrer)  # None for an official, who is never deleted, only blocked
    if (referrer_account is not None and referrer_account.deleted_at is not None) or referee.deleted_at is not None:
        return "deleted"  # before "blocked": a deleted account is inactive too
    # Which side was blocked (lead's decision of 2026-12-12); "blocked" stays only on older rows.
    if not referrer.is_active:
        return "referrer_blocked"
    if not referee.user.is_active:
        return "referee_blocked"
    # Officials have their own limit (lead's decision of 2026-12-12).
    limit = setting("OFFICIAL_REFERRALS_PER_MONTH" if referral.referrer_is_official else "REFERRALS_PER_MONTH")
    if limit:
        confirmed = Referral.objects.filter(
            referrer=referrer, status=Referral.Status.CONFIRMED, decided_at__gte=_india_month_start(now)
        ).count()
        if confirmed >= limit:
            return "monthly_limit"
    return ""


def decide_due_referrals(now=None) -> dict:
    """The hourly job: every PENDING referral (one started before 2026-12-16, with a hold), confirmed or rejected."""
    now = now or timezone.now()
    counts = {"confirmed": 0, "rejected": 0}
    # Every PENDING referral is due: there is no hold since 2026-12-16, so those started with one are decided at the
    # next run, not at the end of their old hold.
    due = Referral.objects.filter(status=Referral.Status.PENDING).exclude(waiting_for_phone()).select_related(
        "referrer__citizen_account", "referee__user"
    ).order_by("confirm_after")
    for referral in due.iterator():
        reason = reject_reason(referral, now)
        if decide(referral, confirm=not reason, reason_key=reason, now=now):
            counts["rejected" if reason else "confirmed"] += 1
    return counts


# --- The daily check ------------------------------------------------------------------------------------------

def check_wallets() -> int:
    """Compare every wallet's cache with the sum of its entries; audit each mismatch (wallet.mismatch)."""
    mismatches = 0
    sums = {
        (row["wallet"], row["status"]): row["total"]
        for row in WalletEntry.objects.filter(status__in=[WalletEntry.Status.HELD, WalletEntry.Status.CONFIRMED])
        .values("wallet", "status").annotate(total=Sum("points"))
    }
    for wallet in Wallet.objects.all().iterator():
        held = sums.get((wallet.pk, WalletEntry.Status.HELD), 0)
        confirmed = sums.get((wallet.pk, WalletEntry.Status.CONFIRMED), 0)
        if (held, confirmed) != (wallet.held_points, wallet.confirmed_points):
            mismatches += 1
            record(
                "wallet.mismatch", target_label=str(wallet.pk)[:8], via="system",
                data={"cache": [wallet.held_points, wallet.confirmed_points], "entries": [held, confirmed]},
            )
    return mismatches


# --- The Super Admin's corrections (BVTGC-128, FR-29) -------------------------------------------------------

#: The most points one adjustment may add or take away.
MAX_ADJUSTMENT = 100_000


def adjust(holder, points: int, *, reason: str, by, via: str) -> dict:
    """An ADJUSTMENT entry, CONFIRMED at once, with the Super Admin's reason shown in the holder's history.
    `holder` is a citizen account or a user (an official). Taking points away is one conditional UPDATE
    (confirmed_points >= n), so the balance never goes below zero, even with two corrections at once:
    409 not_enough_points. Returns the wallet summary."""
    user = as_user(holder)
    account = citizen_of(user)
    if account is not None and account.deleted_at is not None:
        raise ApiError(
            "invalid_transition", _("This account was deleted; it cannot be changed."), status=http.HTTP_409_CONFLICT
        )
    wallet = Wallet.objects.get(holder=user)
    with transaction.atomic():
        if points < 0:
            taken = Wallet.objects.filter(pk=wallet.pk, confirmed_points__gte=-points).update(
                confirmed_points=F("confirmed_points") + points
            )
            if not taken:
                wallet.refresh_from_db()
                raise ApiError(
                    "not_enough_points",
                    _("Only %(n)d confirmed points: the balance cannot go below zero.") % {"n": wallet.confirmed_points},
                    status=http.HTTP_409_CONFLICT,
                    confirmed_points=wallet.confirmed_points,
                )
        else:  # the wallet row first, then the entry: the lock order of _add_entry (no deadlock on MySQL)
            Wallet.objects.filter(pk=wallet.pk).update(confirmed_points=F("confirmed_points") + points)
        WalletEntry.objects.create(
            wallet=wallet, points=points, kind=WalletEntry.Kind.ADJUSTMENT, status=WalletEntry.Status.CONFIRMED,
            reason_key="adjustment", reason=reason, created_by=by, idempotency_key=f"adj:{uuid.uuid4().hex}",
            decided_at=timezone.now(),
        )
        record(
            "wallet.adjusted", actor=by, target=user, target_label=user.name, via=via,
            data={"points": points, "reason": reason},
        )
    return summary(wallet)
