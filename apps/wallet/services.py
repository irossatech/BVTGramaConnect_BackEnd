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


#: An active Distributor assignment: the permission that makes someone a village's Distributor (citizens.distributors).
DISTRIBUTOR_PERMISSION = "bills.make_recharge"


def is_distributor(user) -> bool:
    """Does the official hold an active Distributor assignment, whatever other roles they have (BVTGC-258)?"""
    from apps.accounts import authz

    return authz.can(user, DISTRIBUTOR_PERMISSION, pending_change_ok=True)


def referral_reward(referral) -> int:
    """The inviter's reward a referral was started with: kept on it since 2026-12-30; on an older one, the referral
    setting × its multiplier."""
    if referral.reward_points is not None:
        return referral.reward_points
    return setting("REFERRAL_REWARD_POINTS") * referral.reward_multiplier


def referrer_points(referrals) -> dict:
    """{referral id: what its inviter earns or earned}, in one query: their reward entry's points, 0 when that entry
    was not paid (CANCELLED: same phone, or a rejected referral), else the referral's reward. "My referrals", the
    Super Admin's list and the CSV export show the same number."""
    referrals = list(referrals)
    entries = {
        entry.referral_id: entry
        for entry in WalletEntry.objects.filter(
            referral__in=referrals, kind=WalletEntry.Kind.REFERRAL_REWARD
        ).only("referral_id", "points", "status")
    }
    points = {}
    for referral in referrals:
        entry = entries.get(referral.pk)
        if entry is None:
            points[referral.pk] = referral_reward(referral)
        else:
            points[referral.pk] = 0 if entry.status == WalletEntry.Status.CANCELLED else entry.points
    return points


def start_referral(referee, referrer, *, now=None) -> Referral:
    """A friend signed up with `referrer`'s code. Call inside the sign-up transaction, after the wallet exists.

    `referee` is the new citizen account; `referrer` a user (or a citizen account): a citizen's, or an
    official's. A citizen earns REFERRAL_REWARD_POINTS. Among officials only a Distributor earns (BVTGC-258):
    DISTRIBUTOR_REFERRAL_POINTS, plain points (owner's decision of 2026-12-30; was OFFICIAL_REFERRAL_MULTIPLIER × the
    citizen reward). The points are kept on the referral, so a later change of either setting does not touch it.
    Any other official's referral is still recorded and the friend still gets the welcome bonus, but the official
    gets no reward entry (0 points, multiplier 0, so "My referrals" shows 0 points)."""
    now = now or timezone.now()
    referrer = as_user(referrer)
    official = citizen_of(referrer) is None
    if not official:
        multiplier, reward = 1, setting("REFERRAL_REWARD_POINTS")
    elif is_distributor(referrer):
        # 1, so lists that still multiply show no "x 2"; the points are reward_points.
        multiplier, reward = 1, setting("DISTRIBUTOR_REFERRAL_POINTS")
    else:
        multiplier, reward = 0, 0
    referral = Referral.objects.create(
        referrer=referrer, referee=referee, pending_at=now, confirm_after=now,
        created_at=now, referrer_is_official=official, reward_multiplier=multiplier, reward_points=reward,
    )
    welcome = setting("WELCOME_BONUS_POINTS")
    referrer_phone = holder_phone(referrer)
    # The same-phone rule runs only when the inviter's phone ID is known. An official without one (a Distributor
    # before their first Android login, or on an iPhone) is paid at once without it (owner, 2026-12-18).
    same_phone_checked = bool(referrer_phone)
    same_phone = same_phone_checked and referee.signup_android_id_hash == referrer_phone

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
              "same_phone_checked": same_phone_checked},
    )
    # FR-30: the referrer hears that a friend joined, once the sign-up has committed.
    referrer_user, friend_name = referrer, referee.user.name
    transaction.on_commit(lambda: _tell("referral_joined", referral.id, [(referrer_user, {"name": friend_name})]))
    # No hold (lead's decision of 2026-12-16; every inviter, owner's rule of 2026-12-18): decided now with the job's
    # checks (blocked or deleted, the monthly limit), so the inviter's reward is confirmed at once, like the welcome
    # bonus. A rejection still tells the inviter why; a confirmation adds no second push.
    reason = reject_reason(referral, now)
    decide(referral, confirm=not reason, reason_key=reason, now=now, tell=bool(reason))
    referral.refresh_from_db()
    return referral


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
    """The hourly job: every PENDING referral (one started before 2026-12-16 with a hold, or before 2026-12-18 waiting
    for a Distributor's phone), confirmed or rejected. Its first run after the deploy leaves none PENDING."""
    now = now or timezone.now()
    counts = {"confirmed": 0, "rejected": 0}
    # Every PENDING referral is due: there is no hold since 2026-12-16, so those started with one are decided at the
    # next run, not at the end of their old hold.
    due = Referral.objects.filter(status=Referral.Status.PENDING).select_related(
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


def adjust(holder, points: int, *, reason: str, by, via: str, client_ref=None) -> dict:
    """An ADJUSTMENT entry, CONFIRMED at once, with the Super Admin's reason shown in the holder's history.
    `holder` is a citizen account or a user (an official). Taking points away is one conditional UPDATE
    (confirmed_points >= n), so the balance never goes below zero, even with two corrections at once:
    409 not_enough_points. Returns the wallet summary.

    `client_ref`: the console's id for one opened Adjust dialog (a UUID). Sent again after a lost answer, or by
    two clicks at once, it changes nothing and returns the summary as it is now, so the points count once. It
    is the entry's idempotency key (unique per wallet); without it every call is a new adjustment."""
    user = as_user(holder)
    account = citizen_of(user)
    if account is not None and account.deleted_at is not None:
        raise ApiError(
            "invalid_transition", _("This account was deleted; it cannot be changed."), status=http.HTTP_409_CONFLICT
        )
    wallet = Wallet.objects.get(holder=user)
    key = f"adj:{client_ref.hex}" if client_ref else f"adj:{uuid.uuid4().hex}"
    done = WalletEntry.objects.filter(wallet=wallet, idempotency_key=key)
    if client_ref and done.exists():
        return summary(wallet)
    try:
        return _adjust_once(wallet, user, points, key=key, reason=reason, by=by, via=via)
    except IntegrityError:
        if client_ref and done.exists():  # the same Save at the same moment: the other request wrote it
            return summary(wallet)
        raise
    except ApiError as error:
        if error.error_code == "not_enough_points" and client_ref and done.exists():
            return summary(wallet)  # a taking-away whose first try already took the points
        raise


def _adjust_once(wallet, user, points: int, *, key: str, reason: str, by, via: str) -> dict:
    """One adjustment in one transaction: a duplicate key rolls the balance change back with it."""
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
            reason_key="adjustment", reason=reason, created_by=by, idempotency_key=key,
            decided_at=timezone.now(),
        )
        record(
            "wallet.adjusted", actor=by, target=user, target_label=user.name, via=via,
            data={"points": points, "reason": reason},
        )
    return summary(wallet)


# --- Points for posts (BVTGC-254) ---------------------------------------------------------------------------

def post_earner(post):
    """The user who earns a post's points: an official's post, its author; a citizen post, the wallet account that
    was signed in on the phone when it was sent (Post.citizen_account), else nobody."""
    if post.citizen_id is not None:
        return post.citizen_account.user if post.citizen_account_id is not None else None
    return post.author


def _post_entries(wallet: Wallet, post) -> list[WalletEntry]:
    """The post's reward entries in this wallet, oldest first (by the n of their key "post:<id>:<n>")."""
    prefix = f"post:{post.pk}:"
    entries = WalletEntry.objects.filter(wallet=wallet, kind=WalletEntry.Kind.POST_REWARD, idempotency_key__startswith=prefix)
    return sorted(entries, key=lambda entry: int(entry.idempotency_key[len(prefix):]))


def _may_earn(user, post) -> bool:
    """Rule 6: the wallet is on, and the earner is neither blocked nor a deleted citizen account."""
    if not runtime("WALLET_ENABLED") or not user.is_active:
        return False
    return post.citizen_account_id is None or post.citizen_account.deleted_at is None


def settle_post_points(post) -> WalletEntry | None:
    """Give or take back a post's points after its status changed, inside the caller's transaction (only
    apps.posts.services calls it, after each move). A post holds at most one reward: its newest entry decides.

    - Live (PUBLISHED) and no reward held (no entry, or the newest is a take-back): the setting's points are given,
      except to a post that went live before this feature (no entry yet and not published in this very move).
    - Not live and a reward held (the newest entry is positive): that same amount is taken back, even if the
      setting changed since, but never below a zero balance: what is left is taken. With nothing left, a
      CANCELLED take-back is written, so the post is marked as not holding points any more.

    The post's status move is one conditional UPDATE, so two reviewers at once never both get here; the
    idempotency key would refuse the second entry anyway. Returns the entry written, or None."""
    user = post_earner(post)
    if user is None:
        return None
    live = post.status == "PUBLISHED"
    wallet = Wallet.objects.filter(holder=user).first()
    if wallet is None and not live:
        return None  # no wallet: nothing was given, so nothing to take back
    entries = _post_entries(wallet, post) if wallet is not None else []
    holding = bool(entries) and entries[-1].points > 0
    key = f"post:{post.pk}:{len(entries)}"
    if live and not holding:
        went_live_now = post.published_at is not None and post.decided_at is not None and post.published_at >= post.decided_at
        if not entries and not went_live_now:
            return None  # rule 7: live before this release (shown again now by a reversal)
        if not _may_earn(user, post):
            return None
        points = setting("CITIZEN_POST_POINTS" if post.citizen_id else "OFFICIAL_POST_POINTS")
        if points <= 0:
            return None
        # An official whose email or phone ID is not confirmed yet has no wallet: it is made now, so the points wait
        # for them. Seeing the wallet still waits for both (wallet_open; owner's decision of 2026-12-30).
        wallet = wallet or ensure_wallet(user)
        entry = _add_entry(
            wallet, points=points, kind=WalletEntry.Kind.POST_REWARD, status=WalletEntry.Status.CONFIRMED, key=key,
            reason_key="post_reward", reason=post.title,
        )
    elif not live and holding:
        entry = _take_back(wallet, entries[-1].points, key=key, title=post.title)
    else:
        return None
    return _post_entry_written(user, post, entry)


def _post_entry_written(user, post, entry: WalletEntry | None) -> WalletEntry | None:
    """Audit a post's reward or take-back and tell the earner after commit. None when nothing was written."""
    if entry is None:
        return None
    record(
        "wallet.post_reward", target=user, target_label=user.name, via="system",
        data={"points": entry.points if entry.status == WalletEntry.Status.CONFIRMED else 0, "post": str(post.pk)},
    )
    event = "post_points" if entry.points > 0 else "post_points_taken"
    shown = abs(entry.points) if entry.status == WalletEntry.Status.CONFIRMED else 0
    if shown:
        transaction.on_commit(lambda: _tell(event, None, [(user, {"points": shown, "title": post.title})]))
    return entry


# --- Paying officials' posts missed before 2026-12-30 (once) ------------------------------------------------------

POST_POINTS_MIGRATION = ("wallet", "0005_walletentry_kind_post_reward")


def post_points_started():
    """When post points (BVTGC-254) went live on this server: the time its migration was applied, else None."""
    from django.db.migrations.recorder import MigrationRecorder

    app, name = POST_POINTS_MIGRATION
    row = MigrationRecorder.Migration.objects.filter(app=app, name=name).first()
    return row.applied if row is not None else None


def missed_post_points(since) -> list:
    """Officials' posts that earned nothing because the author had no wallet yet (before 2026-12-30): still
    PUBLISHED, published on or after `since`, an active author, and no post reward entry at all. Oldest first."""
    from apps.posts.models import Post

    prefix = "post:"
    rewarded = {
        key[len(prefix):].split(":", 1)[0]
        for key in WalletEntry.objects.filter(kind=WalletEntry.Kind.POST_REWARD).values_list("idempotency_key", flat=True)
        if key and key.startswith(prefix)
    }
    posts = (
        Post.objects.filter(status="PUBLISHED", citizen__isnull=True, author__is_active=True, published_at__gte=since)
        .select_related("author").order_by("published_at", "pk")
    )
    return [post for post in posts if str(post.pk) not in rewarded]


def pay_missed_post_points(since, *, apply: bool) -> dict:
    """Pay each missed post once (owner's decision of 2026-12-30), with the key a live payment uses
    ("post:<id>:0"), so a second run pays nothing. Dry run unless `apply`. Returns the counts."""
    points = setting("OFFICIAL_POST_POINTS")
    due = [post for post in missed_post_points(since) if _may_earn(post.author, post)] if points > 0 else []
    paid = 0
    if apply:
        for post in due:
            with transaction.atomic():
                wallet = ensure_wallet(post.author)
                entry = _add_entry(
                    wallet, points=points, kind=WalletEntry.Kind.POST_REWARD, status=WalletEntry.Status.CONFIRMED,
                    key=f"post:{post.pk}:0", reason_key="post_reward", reason=post.title,
                )
                if _post_entry_written(post.author, post, entry) is not None:
                    paid += 1
    return {
        "posts": len(due), "officials": len({post.author_id for post in due}), "points": points * len(due),
        "paid": paid,
    }


def _take_back(wallet: Wallet, points: int, *, key: str, title: str) -> WalletEntry | None:
    """Take back up to `points` confirmed points, never below zero: one conditional UPDATE (confirmed_points >= n),
    tried again with the new balance if another change came first. The wallet row before the entry, the lock
    order of _add_entry."""
    for _attempt in range(3):
        balance = Wallet.objects.filter(pk=wallet.pk).values_list("confirmed_points", flat=True).first() or 0
        taken = min(points, max(balance, 0))
        if taken <= 0:
            return _add_entry(
                wallet, points=-points, kind=WalletEntry.Kind.POST_REWARD, status=WalletEntry.Status.CANCELLED,
                key=key, reason_key="post_taken_down", reason=title,
            )
        now = timezone.now()
        try:
            with transaction.atomic():
                if not Wallet.objects.filter(pk=wallet.pk, confirmed_points__gte=taken).update(
                    confirmed_points=F("confirmed_points") - taken, updated_at=now
                ):
                    continue  # the balance changed under us: read it again
                return WalletEntry.objects.create(
                    wallet=wallet, points=-taken, kind=WalletEntry.Kind.POST_REWARD,
                    status=WalletEntry.Status.CONFIRMED, reason_key="post_taken_down", reason=title,
                    idempotency_key=key, decided_at=now,
                )
        except IntegrityError:
            return None
    return None
