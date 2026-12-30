"""Referrals, wallet entries, the hourly decisions and the daily check (BVTGC-126; requirements D3, D10,
FR-17 to FR-29; contract section 21).
"""

from __future__ import annotations

import re
from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django_q.models import Schedule

from apps.accounts.models import RoleAssignment, User
from apps.audit.models import AuditLog
from apps.citizens.models import CitizenAccount, CitizenActiveDay
from apps.citizens.services import hash_android_id, hash_deleted_email
from apps.citizens.services_account import canonical_email, hash_mobile
from apps.geography.areas import AreaRef
from apps.geography.models import AreaLevel
from apps.posts.models import CITIZEN_ROLE
from apps.wallet import services
from apps.wallet.models import Referral, Wallet, WalletEntry
from apps.wallet.tasks import CHECK_WALLETS_SCHEDULE, DECIDE_REFERRALS_SCHEDULE, ensure_wallet_schedules

pytestmark = pytest.mark.django_db

K, S = WalletEntry.Kind, WalletEntry.Status


@pytest.fixture
def wallet_on(settings):
    settings.WALLET_ENABLED = True
    settings.WALLET_PILOT_MANDALS = []
    return settings


def make_citizen(world, n: int, *, phone: str = "", email: str | None = None, mobile: str | None = None) -> CitizenAccount:
    user = User.objects.create_user(username=f"citizen.r{n}", name=f"Citizen {n}", password="Nela@4821")
    ref = world.ref("kolakaluru")
    RoleAssignment.objects.assign(user, CITIZEN_ROLE, AreaRef(AreaLevel.VILLAGE, ref.id))
    email = email or f"citizen{n}@gmail.com"
    mobile = mobile or f"9{n:09d}"
    now = timezone.now()
    account = CitizenAccount.objects.create(
        user=user, village_id=ref.id, age_confirmed_at=now, consent_version="v1", consent_at=now,
        email=email, email_key=canonical_email(email), email_verified_at=now, mobile_hash=hash_mobile(mobile),
        mobile_last4=mobile[-4:], referral_code=f"REF{n:05d}", signup_android_id_hash=hash_android_id(phone),
    )
    Wallet.objects.create(holder=account.user)
    return account


def held_referral(referee, referrer, *, now=None) -> Referral:
    """A referral as one started before 2026-12-16 is now: PENDING on its 7-day hold, the inviter's reward HELD.
    There is no hold since (lead's decision): a new referral is decided at sign-up (test_referral_no_hold.py)."""
    from unittest import mock

    now = now or timezone.now()
    with mock.patch.object(services, "decide", return_value=True):
        referral = services.start_referral(referee, referrer, now=now)
    Referral.objects.filter(pk=referral.pk).update(confirm_after=now + timedelta(days=7))
    referral.refresh_from_db()
    return referral


def entries(account) -> list[tuple]:
    return list(WalletEntry.objects.filter(wallet=account.wallet).values_list("kind", "points", "status", "reason_key"))


def cache(account) -> tuple[int, int]:
    wallet = Wallet.objects.get(pk=account.pk)
    return wallet.held_points, wallet.confirmed_points


def make_due(referral, *, active_days: int = 2) -> None:
    """Move a referral's hold into the past, with `active_days` app-use days of the new citizen inside it."""
    now = timezone.now()
    Referral.objects.filter(pk=referral.pk).update(pending_at=now - timedelta(days=8), confirm_after=now - timedelta(hours=1))
    for back in range(7, 7 - active_days, -1):
        CitizenActiveDay.objects.get_or_create(account=referral.referee, day=timezone.localdate(now - timedelta(days=back)))


# --- Starting a referral ---------------------------------------------------------------------------------

def test_a_friend_signing_up_with_a_code_pays_both_at_once(api, world, wallet_on, mailoutbox):
    """No hold (lead's decision of 2026-12-16): the referral is decided at sign-up; the inviter's reward and the
    friend's welcome bonus are both confirmed at once."""
    referrer = make_citizen(world, 1, phone="phone-a")
    body = {
        "name": "లక్ష్మి", "mobile": "9876543210", "email": "lakshmi@gmail.com", "password": "Nela@4821",
        "village_id": world.ref("kolakaluru").id, "age_confirmed": True, "consent_version": "2026-11-25",
        "referral_code": referrer.referral_code, "android_id": "phone-b",
    }
    token = api().post("/api/v1/citizen/auth/signup/", body, format="json").json()["signup_token"]
    code = re.search(r"\b(\d{6})\b", mailoutbox[-1].subject).group(1)
    done = api().post("/api/v1/citizen/auth/signup/verify/", {"signup_token": token, "code": code}, format="json")
    assert done.status_code == 201
    assert done.json()["account"]["referral"]["status"] == "CONFIRMED"
    assert done.json()["account"]["wallet"]["confirmed_points"] == 20
    assert done.json()["account"]["wallet"]["held_points"] == 0

    referral = Referral.objects.get()
    assert referral.referrer.citizen_account == referrer and referral.status == Referral.Status.CONFIRMED
    assert referral.confirm_after == referral.pending_at and referral.decided_by is None
    assert entries(referrer) == [(K.REFERRAL_REWARD, 50, S.CONFIRMED, "")]
    assert entries(referral.referee) == [(K.WELCOME_BONUS, 20, S.CONFIRMED, "")]
    assert cache(referrer) == (0, 50) and cache(referral.referee) == (0, 20)
    assert AuditLog.objects.filter(action="referral.created").exists()
    assert AuditLog.objects.filter(action="referral.confirmed", via="system").exists()


def test_the_sign_up_day_is_recorded(api, world, wallet_on, mailoutbox):
    """BVTGC-154: the sign-up day is a day of using the app (it counts for the stay-active bonus, BVTGC-217)."""
    referrer = make_citizen(world, 1, phone="phone-a")
    body = {
        "name": "లక్ష్మి", "mobile": "9876543210", "email": "lakshmi@gmail.com", "password": "Nela@4821",
        "village_id": world.ref("kolakaluru").id, "age_confirmed": True, "consent_version": "2026-11-25",
        "referral_code": referrer.referral_code, "android_id": "phone-b",
    }
    token = api().post("/api/v1/citizen/auth/signup/", body, format="json").json()["signup_token"]
    code = re.search(r"\b(\d{6})\b", mailoutbox[-1].subject).group(1)
    assert api().post("/api/v1/citizen/auth/signup/verify/", {"signup_token": token, "code": code}, format="json").status_code == 201
    friend = Referral.objects.get().referee
    assert list(friend.active_days.values_list("day", flat=True)) == [timezone.localdate()]


def test_two_accounts_of_one_phone_pay_only_the_welcome_bonus(world, wallet_on):
    referrer, friend = make_citizen(world, 1, phone="family"), make_citizen(world, 2, phone="family")
    held_referral(friend, referrer)
    assert entries(referrer) == [(K.REFERRAL_REWARD, 50, S.CANCELLED, "same_phone")]
    assert cache(referrer) == (0, 0)
    assert entries(friend) == [(K.WELCOME_BONUS, 20, S.CONFIRMED, "")]


def test_no_welcome_bonus_without_a_phone_id(world, wallet_on):
    referrer, friend = make_citizen(world, 1, phone="a"), make_citizen(world, 2, phone="")
    held_referral(friend, referrer)
    assert entries(friend) == [(K.WELCOME_BONUS, 20, S.CANCELLED, "no_device")] and cache(friend) == (0, 0)
    assert entries(referrer) == [(K.REFERRAL_REWARD, 50, S.HELD, "")]


def test_at_most_three_welcome_bonuses_per_phone_deleted_accounts_included(world, wallet_on):
    referrer = make_citizen(world, 1, phone="referrer-phone")
    earlier = [make_citizen(world, n, phone="shared") for n in (2, 3, 4)]
    for friend in earlier:
        held_referral(friend, referrer)
    CitizenAccount.objects.filter(pk=earlier[0].pk).update(deleted_at=timezone.now(), email_key=None, mobile_hash=None)
    fourth = make_citizen(world, 5, phone="shared")
    held_referral(fourth, make_citizen(world, 6, phone="other"))
    assert entries(fourth) == [(K.WELCOME_BONUS, 20, S.CANCELLED, "welcome_limit")]


def test_no_second_welcome_bonus_after_deleting_the_account(world, wallet_on):
    referrer = make_citizen(world, 1, phone="a")
    first = make_citizen(world, 2, phone="b", mobile="9876543210", email="lakshmi@gmail.com")
    held_referral(first, referrer)
    CitizenAccount.objects.filter(pk=first.pk).update(
        deleted_at=timezone.now(), deleted_mobile_hash=first.mobile_hash, mobile_hash=None,
        deleted_email_key=hash_deleted_email(first.email_key), email_key=None,
    )
    again = make_citizen(world, 3, phone="c", mobile="9876543210", email="other@gmail.com")
    held_referral(again, make_citizen(world, 4, phone="d"))
    assert entries(again) == [(K.WELCOME_BONUS, 20, S.CANCELLED, "welcome_limit")]


def test_the_deleted_email_alone_still_stops_a_second_welcome_bonus(world, wallet_on):
    """BVTGC-144 (G1): a deleted account keeps only a keyed hash of its email. The same person back with a
    Gmail variant of it, on another phone and another number, still gets no second welcome bonus."""
    from apps.citizens.services_account import delete_account

    referrer = make_citizen(world, 1, phone="a")
    first = make_citizen(world, 2, phone="b", mobile="9876543210", email="lakshmi.devi@gmail.com")
    held_referral(first, referrer)
    delete_account(first, via="app")
    first.refresh_from_db()
    assert "@" not in first.deleted_email_key

    again = make_citizen(world, 3, phone="c", mobile="9123456780", email="Lakshmi.Devi+new@googlemail.com")
    held_referral(again, make_citizen(world, 4, phone="d"))
    assert entries(again) == [(K.WELCOME_BONUS, 20, S.CANCELLED, "welcome_limit")]

    stranger = make_citizen(world, 5, phone="e", mobile="9123456781", email="ravi@gmail.com")
    held_referral(stranger, make_citizen(world, 6, phone="f"))
    assert entries(stranger) == [(K.WELCOME_BONUS, 20, S.CONFIRMED, "")]


def test_zero_points_settings_write_no_entry(world, wallet_on):
    wallet_on.REFERRAL_REWARD_POINTS = 0
    wallet_on.WELCOME_BONUS_POINTS = 0
    referrer, friend = make_citizen(world, 1, phone="a"), make_citizen(world, 2, phone="b")
    held_referral(friend, referrer)
    assert entries(referrer) == [] and entries(friend) == []


def test_an_idempotency_key_pays_once(world, wallet_on):
    account = make_citizen(world, 1)
    for _ in range(2):
        services._add_entry(account.wallet, points=20, kind=K.WELCOME_BONUS, status=S.HELD, key="ref:x:welcome")
    assert len(entries(account)) == 1 and cache(account) == (20, 0)


# --- The hourly decisions ----------------------------------------------------------------------------------

@pytest.fixture
def pair(world, wallet_on):
    referrer, friend = make_citizen(world, 1, phone="a"), make_citizen(world, 2, phone="b")
    return held_referral(friend, referrer)


def test_an_active_friend_confirms_both_points(pair):
    make_due(pair, active_days=2)
    assert services.decide_due_referrals() == {"confirmed": 1, "rejected": 0}
    pair.refresh_from_db()
    assert pair.status == Referral.Status.CONFIRMED and pair.decided_at is not None
    assert cache(pair.referrer.citizen_account) == (0, 50) and cache(pair.referee) == (0, 20)
    assert all(status == S.CONFIRMED for _k, _p, status, _r in entries(pair.referrer.citizen_account) + entries(pair.referee))
    entry = AuditLog.objects.get(action="referral.confirmed")
    assert entry.via == "system"


@pytest.mark.parametrize("change, reason", [
    (lambda pair: User.objects.filter(pk=pair.referrer_id).update(is_active=False), "referrer_blocked"),
    (lambda pair: User.objects.filter(pk=pair.referee.user_id).update(is_active=False), "referee_blocked"),
    (lambda pair: CitizenAccount.objects.filter(pk=pair.referee_id).update(deleted_at=timezone.now()), "deleted"),
])
def test_a_referral_is_not_confirmed_with_its_reason(pair, change, reason):
    make_due(pair)
    change(pair)
    assert services.decide_due_referrals() == {"confirmed": 0, "rejected": 1}
    pair.refresh_from_db()
    assert (pair.status, pair.reason_key) == (Referral.Status.REJECTED, reason)
    # BVTGC-217: the inviter's held reward is cancelled; the friend keeps the welcome bonus paid at sign-up.
    assert cache(pair.referrer.citizen_account) == (0, 0) and cache(pair.referee) == (0, 20)
    assert entries(pair.referee) == [(K.WELCOME_BONUS, 20, S.CONFIRMED, "")]
    assert entries(pair.referrer.citizen_account) == [(K.REFERRAL_REWARD, 50, S.CANCELLED, reason)]


def test_the_monthly_limit_per_referrer(world, wallet_on):
    wallet_on.REFERRALS_PER_MONTH = 1
    referrer = make_citizen(world, 1, phone="a")
    first = held_referral(make_citizen(world, 2, phone="b"), referrer)
    second = held_referral(make_citizen(world, 3, phone="c"), referrer)
    make_due(first)
    make_due(second)
    Referral.objects.filter(pk=second.pk).update(confirm_after=timezone.now() - timedelta(minutes=30))  # decided after the first
    assert services.decide_due_referrals() == {"confirmed": 1, "rejected": 1}
    second.refresh_from_db()
    assert second.reason_key == "monthly_limit"


def test_the_citizens_limit_ignores_the_officials_setting(world, wallet_on):
    wallet_on.REFERRALS_PER_MONTH = 1
    wallet_on.OFFICIAL_REFERRALS_PER_MONTH = 0
    referrer = make_citizen(world, 1, phone="a")
    for n in (2, 3):
        make_due(held_referral(make_citizen(world, n, phone=f"p{n}"), referrer))
    assert services.decide_due_referrals() == {"confirmed": 1, "rejected": 1}


def test_no_monthly_limit_when_zero(world, wallet_on):
    wallet_on.REFERRALS_PER_MONTH = 0
    referrer = make_citizen(world, 1, phone="a")
    for n in (2, 3):
        make_due(held_referral(make_citizen(world, n, phone=f"p{n}"), referrer))
    assert services.decide_due_referrals() == {"confirmed": 2, "rejected": 0}


def test_a_referral_started_with_a_hold_is_decided_at_the_next_run(pair):
    """There is no hold since 2026-12-16: one started before it is decided at the next hourly run, not at the end
    of its old hold, and without the old active-days rule."""
    assert pair.confirm_after > timezone.now()
    assert services.decide_due_referrals() == {"confirmed": 1, "rejected": 0}
    pair.refresh_from_db()
    assert pair.status == Referral.Status.CONFIRMED
    assert cache(pair.referrer.citizen_account) == (0, 50)


def test_the_first_decision_wins_and_the_job_runs_twice_safely(pair):
    make_due(pair)
    assert services.decide(pair, confirm=False, reason_key="rejected") is True
    assert services.decide(pair, confirm=True) is False
    assert services.decide_due_referrals() == {"confirmed": 0, "rejected": 0}
    assert cache(pair.referrer.citizen_account) == (0, 0)


# --- The daily check ----------------------------------------------------------------------------------------

def test_the_daily_check_finds_a_cache_that_differs(pair):
    assert services.check_wallets() == 0
    Wallet.objects.filter(pk=pair.referrer_id).update(held_points=999)
    assert services.check_wallets() == 1
    entry = AuditLog.objects.get(action="wallet.mismatch")
    assert entry.data == {"cache": [999, 0], "entries": [50, 0]}


def test_the_schedules_are_registered():
    ensure_wallet_schedules()
    ensure_wallet_schedules()  # safe to run on every deploy
    names = dict(Schedule.objects.values_list("name", "schedule_type"))
    assert names[DECIDE_REFERRALS_SCHEDULE] == Schedule.HOURLY and names[CHECK_WALLETS_SCHEDULE] == Schedule.DAILY
    assert Schedule.objects.filter(name=DECIDE_REFERRALS_SCHEDULE).count() == 1


# --- GET /wallet/ ---------------------------------------------------------------------------------------------

WALLET = "/api/v1/wallet/"


def test_the_wallet_is_hidden_while_off_and_needs_a_login(api, world, settings):
    assert api().get(WALLET).status_code == 404
    settings.WALLET_ENABLED = True
    assert api().get(WALLET).status_code == 401
    # Officials have their own wallet since 2026-12-10 (officials' wallet): 200, not 403 any more, once the app
    # recorded their phone (#23, 2026-12-12).
    official = world.users["va_kolakaluru"]
    User.objects.filter(pk=official.pk).update(referral_code="OFFCODE9", wallet_android_id_hash="phone")
    assert api(official).get(WALLET).status_code == 200


def test_the_wallet_shows_the_balance_and_the_history_with_reasons(api, pair, english):
    inviter = pair.referrer.citizen_account
    User.objects.filter(pk=pair.referee.user_id).update(is_active=False)
    services.decide_due_referrals()
    body = api(inviter.user).get(WALLET).json()
    assert (body["confirmed_points"], body["held_points"], body["next_release_at"]) == (0, 0, None)
    assert [(row["kind"], row["points"], row["status"], row["reason_key"]) for row in body["results"]] == [
        ("REFERRAL_REWARD", 50, "CANCELLED", "referee_blocked")
    ]
    assert body["results"][0]["reason"] == "Not confirmed: the new citizen's account was blocked."


def test_each_held_row_has_its_own_release_date(api, world, wallet_on):
    """BVTGC-157: two friends who joined on different days. Each held row says when it is decided (its referral's
    end of hold); the summary's next_release_at is the earliest; a decided row has none."""
    referrer = make_citizen(world, 1, phone="a")
    first = held_referral(make_citizen(world, 2, phone="b"), referrer)
    second = held_referral(make_citizen(world, 3, phone="c"), referrer)
    now = timezone.now()
    Referral.objects.filter(pk=first.pk).update(confirm_after=now + timedelta(days=2))
    Referral.objects.filter(pk=second.pk).update(confirm_after=now + timedelta(days=5))
    first.refresh_from_db()
    second.refresh_from_db()

    def release_dates() -> tuple[dict, str | None]:
        body = api(referrer.user).get(WALLET).json()
        return {row["id"]: row["release_at"] for row in body["results"]}, body["next_release_at"]

    rows, next_release = release_dates()
    first_row = str(WalletEntry.objects.get(wallet_id=referrer.pk, referral=first).pk)
    second_row = str(WalletEntry.objects.get(wallet_id=referrer.pk, referral=second).pk)
    assert parse_datetime(rows[first_row]) == first.confirm_after
    assert parse_datetime(rows[second_row]) == second.confirm_after
    assert rows[first_row].endswith("+05:30")  # India time, as every time the API sends
    assert parse_datetime(next_release) == first.confirm_after  # the earliest

    assert services.decide(first, confirm=True) is True
    rows, next_release = release_dates()
    assert rows[first_row] is None  # decided: nothing left to wait for
    assert parse_datetime(next_release) == second.confirm_after


def test_the_history_takes_the_same_queries_however_many_rows(api, world, wallet_on):
    """release_at reads each entry's referral: loaded with the entries, never one query per row (BVTGC-157)."""
    referrer = make_citizen(world, 1, phone="a")
    held_referral(make_citizen(world, 2, phone="b"), referrer)
    client = api(referrer.user)
    assert client.get(WALLET).status_code == 200  # warms the runtime settings' cache, as on a server
    with CaptureQueriesContext(connection) as few:
        assert client.get(WALLET).status_code == 200
    for n in range(3, 7):
        held_referral(make_citizen(world, n, phone=f"p{n}"), referrer)
    with CaptureQueriesContext(connection) as many:
        assert len(client.get(WALLET).json()["results"]) == 5
    assert len(many.captured_queries) == len(few.captured_queries)


def test_the_reasons_are_telugu_by_default(api, world, wallet_on):
    referrer, friend = make_citizen(world, 1, phone="family"), make_citizen(world, 2, phone="family")
    held_referral(friend, referrer)
    row = api(referrer.user).get(WALLET).json()["results"][0]
    assert row["reason"] == "బహుమతి లేదు: రెండు ఖాతాలు ఒకే ఫోన్‌లో నమోదయ్యాయి."


def test_the_history_pages_newest_first_with_the_balance_on_every_page(api, world, wallet_on):
    account = make_citizen(world, 1)
    for n in range(25):
        services._add_entry(account.wallet, points=1, kind=K.ADJUSTMENT, status=S.CONFIRMED, key=f"adj:{n}", reason=f"#{n}")
    first = api(account.user).get(WALLET).json()
    assert len(first["results"]) == 20 and first["results"][0]["reason"] == "#24" and first["confirmed_points"] == 25
    second = api(account.user).get(first["next"]).json()
    assert len(second["results"]) == 5 and second["confirmed_points"] == 25 and second["next"] is None


# --- #21 (2026-12-12): why points are on hold ------------------------------------------------------------------

def held_rows(api, account) -> list[dict]:
    body = api(account.user).get(WALLET).json()
    return [row for row in body["results"] if row["status"] == "HELD"]


@pytest.mark.parametrize("days", [0, 1, 2])
def test_a_held_entry_says_how_many_active_days_so_far(api, pair, days):
    Referral.objects.filter(pk=pair.pk).update(pending_at=timezone.now() - timedelta(days=3))  # signed up 3 days ago
    today = timezone.localdate()
    for back in range(days):
        CitizenActiveDay.objects.get_or_create(account=pair.referee, day=today - timedelta(days=back))
    (row,) = held_rows(api, pair.referrer.citizen_account)  # the inviter's reward; the friend's bonus is not held
    # No active days are needed any more (no hold since 2026-12-16); the count is still shown.
    assert (row["active_days"], row["active_days_needed"], row["hold_key"]) == (days, 0, "waiting_days")
    assert held_rows(api, pair.referee) == []


def test_after_the_hold_with_enough_days_it_waits_for_nothing(api, pair):
    make_due(pair, active_days=2)
    (row,) = held_rows(api, pair.referrer.citizen_account)
    assert (row["active_days"], row["hold_key"]) == (2, None)


def test_days_outside_the_hold_do_not_count_and_decided_entries_have_none(api, pair):
    CitizenActiveDay.objects.create(account=pair.referee, day=timezone.localdate() - timedelta(days=30))
    (row,) = held_rows(api, pair.referrer.citizen_account)
    assert row["active_days"] == 0
    make_due(pair, active_days=2)
    services.decide_due_referrals()
    body = api(pair.referrer).get(WALLET).json()
    assert all((r["active_days"], r["active_days_needed"], r["hold_key"]) == (None, None, None) for r in body["results"])


# --- #20 (2026-12-12): My referrals ----------------------------------------------------------------------------

MINE = "/api/v1/wallet/referrals/"


@pytest.mark.parametrize("name, shown", [
    ("Ravi", "Ra***"), ("  Sita Devi", "Si***"), ("A", "A***"), ("", "***"),
    ("లక్ష్మి", "లక్***"),      # whole Telugu letters: ల, then క with its mark
    ("రవి కుమార్", "రవి***"),
])
def test_names_are_masked_to_two_letters(name, shown):
    assert services.masked_name(name) == shown


def test_an_inviter_sees_their_referrals_with_the_friend_masked(api, world, pair):
    User.objects.filter(pk=pair.referee.user_id).update(name="Lakshmi Devi")
    body = api(pair.referrer).get(MINE).json()
    (row,) = body["results"]
    assert row["id"] == str(pair.pk) and row["friend"] == "La***" and row["status"] == "PENDING"
    assert (row["points"], row["active_days"], row["active_days_needed"], row["reason"]) == (50, 0, 0, None)
    assert row["release_at"] and row["started_at"] and row["decided_at"] is None
    content = api(pair.referrer).get(MINE).content.decode()
    assert "Lakshmi" not in content and "citizen2@gmail.com" not in content and "000000002" not in content


def test_decided_referrals_give_the_reason_and_no_progress(api, pair):
    User.objects.filter(pk=pair.referee.user_id).update(is_active=False)
    services.decide_due_referrals()
    (row,) = api(pair.referrer).get(MINE).json()["results"]
    assert (row["status"], row["reason_key"], row["release_at"], row["active_days"]) == ("REJECTED", "referee_blocked", None, None)
    assert row["reason"]
    assert row["points"] == 0  # rejected: the reward was not paid


def test_a_same_phone_referral_shows_no_points_and_why(api, world, wallet_on):
    """Mohit's report of 2026-12-30: the referral is CONFIRMED, but the inviter's reward was never paid (CANCELLED,
    same_phone), so My referrals shows 0 and the reason, never +50."""
    referrer, friend = make_citizen(world, 1, phone="family"), make_citizen(world, 2, phone="family")
    services.start_referral(friend, referrer)  # decided at sign-up, no hold
    (row,) = api(referrer.user).get(MINE).json()["results"]
    assert (row["status"], row["points"], row["reason_key"]) == ("CONFIRMED", 0, "same_phone")
    assert row["reason"]


def test_a_paid_referral_shows_its_points_and_no_reason(api, world, wallet_on):
    referrer, friend = make_citizen(world, 1, phone="a"), make_citizen(world, 2, phone="b")
    services.start_referral(friend, referrer)  # decided at sign-up, no hold
    (row,) = api(referrer.user).get(MINE).json()["results"]
    assert (row["status"], row["points"], row["reason_key"], row["reason"]) == ("CONFIRMED", 50, "", None)


def test_a_deleted_friend_shows_no_name(api, pair):
    CitizenAccount.objects.filter(pk=pair.referee_id).update(deleted_at=timezone.now())
    assert api(pair.referrer).get(MINE).json()["results"][0]["friend"] is None


def test_only_ones_own_referrals_are_listed(api, world, pair):
    other = make_citizen(world, 3, phone="c")
    held_referral(make_citizen(world, 4, phone="d"), other.user)
    assert [row["id"] for row in api(pair.referrer).get(MINE).json()["results"]] == [str(pair.pk)]
    assert api(pair.referee.user).get(MINE).json()["results"] == []  # the friend invited nobody


def test_an_official_sees_their_own_with_twice_the_points(api, world, wallet_on):
    official = world.users["va_kolakaluru"]
    RoleAssignment.objects.assign(official, "DISTRIBUTOR", world.ref("kolakaluru"))  # only Distributors earn (BVTGC-258)
    User.objects.filter(pk=official.pk).update(referral_code="OFFMINE1", wallet_android_id_hash=hash_android_id("off"))
    official.refresh_from_db()
    Wallet.objects.create(holder=official)
    referral = held_referral(make_citizen(world, 5, phone="e"), official)
    (row,) = api(official).get(MINE).json()["results"]
    assert (row["id"], row["points"]) == (str(referral.pk), 100)


def test_an_official_without_an_open_wallet_is_refused(api, world, wallet_on):
    official = world.users["va_kolakaluru"]
    User.objects.filter(pk=official.pk).update(referral_code="OFFMINE2", wallet_android_id_hash="")
    response = api(official).get(MINE)
    assert (response.status_code, response.json()["error"]["code"]) == (403, "wallet_needs_app")


def test_it_pages_by_twenty_newest_first_in_a_fixed_number_of_queries(api, world, wallet_on, django_assert_max_num_queries):
    referrer = make_citizen(world, 1, phone="a")
    for n in range(2, 25):
        held_referral(make_citizen(world, n, phone=f"p{n}"), referrer.user)
    client = api(referrer.user)
    with django_assert_max_num_queries(12):
        first = client.get(MINE).json()
    assert len(first["results"]) == 20 and first["next"]
    rest = client.get(first["next"]).json()
    assert len(rest["results"]) == 3 and rest["next"] is None
    started = [row["started_at"] for row in first["results"] + rest["results"]]
    assert started == sorted(started, reverse=True)


def test_hidden_while_the_wallet_is_off(api, pair, wallet_on):
    wallet_on.WALLET_ENABLED = False
    assert api(pair.referrer).get(MINE).status_code == 404
