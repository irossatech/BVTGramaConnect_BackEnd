"""The invite bonus (BVTGC-217): the welcome bonus confirmed at once, then the stay-active bonus steps paid on the
lifetime count of active days (contract section 21, "Stay-active bonus").
"""

from __future__ import annotations

import threading
from datetime import timedelta

import pytest
from django.db import connection, connections, transaction
from django.utils import timezone

from apps.accounts.models import RoleAssignment, User
from apps.audit.models import AuditLog
from apps.citizens.models import CitizenAccount, CitizenActiveDay, CitizenDevice
from apps.citizens.services import hash_android_id
from apps.citizens.services_account import canonical_email, hash_mobile, record_active_day
from apps.geography.areas import AreaRef
from apps.geography.models import AreaLevel, Mandal
from apps.notifications.models import Device
from apps.notifications.push import LocmemPushGateway
from apps.posts.models import CITIZEN_ROLE
from apps.wallet import services, stay_bonus
from apps.wallet.models import Referral, Wallet, WalletEntry

from .test_referrals import held_referral

pytestmark = pytest.mark.django_db

K, S = WalletEntry.Kind, WalletEntry.Status
SETTINGS = "/api/v1/admin/settings/"
SUMMARY = "/api/v1/admin/wallet/stay-bonus/summary/"
DEFAULT_STEPS = [
    {"days": 7, "points": 40}, {"days": 15, "points": 80}, {"days": 30, "points": 160},
    {"days": 60, "points": 320}, {"days": 90, "points": 640}, {"days": 180, "points": 1280},
]


@pytest.fixture(autouse=True)
def outbox():
    LocmemPushGateway.outbox.clear()
    yield LocmemPushGateway.outbox
    LocmemPushGateway.outbox.clear()


@pytest.fixture
def wallet_on(settings):
    settings.WALLET_ENABLED = True
    settings.WALLET_PILOT_MANDALS = []
    return settings


@pytest.fixture
def admin(api, world):
    return api(world.users["super"])


def make_citizen(world, n: int, *, phone: str | None = None) -> CitizenAccount:
    user = User.objects.create_user(username=f"citizen.sb{n}", name=f"Citizen {n}", password="Nela@4821")
    ref = world.ref("kolakaluru")
    RoleAssignment.objects.assign(user, CITIZEN_ROLE, AreaRef(AreaLevel.VILLAGE, ref.id))
    email, mobile = f"stay{n}@gmail.com", f"7{n:09d}"
    now = timezone.now()
    account = CitizenAccount.objects.create(
        user=user, village_id=ref.id, age_confirmed_at=now, consent_version="v1", consent_at=now,
        email=email, email_key=canonical_email(email), email_verified_at=now, mobile_hash=hash_mobile(mobile),
        mobile_last4=mobile[-4:], referral_code=f"STY{n:05d}",
        signup_android_id_hash=hash_android_id(f"phone-{n}" if phone is None else phone),
    )
    Wallet.objects.create(holder=account.user)
    Device.objects.create(user=user, fcm_token=f"tok-stay-{n}", platform="android")
    return account


@pytest.fixture
def invited(world, wallet_on):
    """A citizen who joined with a friend's code: the referral and the welcome bonus."""
    friend = make_citizen(world, 2)
    held_referral(friend, make_citizen(world, 1))
    return friend


def at_days(account, days: int) -> CitizenAccount:
    """The account's lifetime count set to `days`, and today's row removed so the next open is a new day."""
    CitizenAccount.objects.filter(pk=account.pk).update(active_days_total=days)
    CitizenActiveDay.objects.filter(account=account, day=timezone.localdate()).delete()
    account.refresh_from_db()
    return account


def stay_entries(account) -> list[tuple]:
    return list(
        WalletEntry.objects.filter(wallet_id=account.pk, kind=K.STAY_BONUS)
        .order_by("created_at", "points").values_list("points", "status", "reason_key")
    )


def balance(account) -> tuple[int, int]:
    wallet = Wallet.objects.get(pk=account.pk)
    return wallet.held_points, wallet.confirmed_points


def total(account) -> int:
    return CitizenAccount.objects.get(pk=account.pk).active_days_total


# --- The welcome bonus at once -------------------------------------------------------------------------------

def test_the_welcome_bonus_is_confirmed_at_once(invited):
    rows = list(WalletEntry.objects.filter(wallet_id=invited.pk).values_list("kind", "points", "status"))
    assert rows == [(K.WELCOME_BONUS, 20, S.CONFIRMED)]
    assert balance(invited) == (0, 20)
    # The inviter's reward is still held.
    referral = Referral.objects.get(referee=invited)
    assert WalletEntry.objects.get(referral=referral, kind=K.REFERRAL_REWARD).status == S.HELD


def test_a_rejected_referral_keeps_the_welcome_bonus(invited, world):
    referral = Referral.objects.get(referee=invited)
    assert services.decide(referral, confirm=False, reason_key="rejected", by=world.users["super"], comment="x")
    assert WalletEntry.objects.get(referral=referral, kind=K.WELCOME_BONUS).status == S.CONFIRMED
    assert balance(invited) == (0, 20)


def test_no_device_and_welcome_limit_still_cancel_the_welcome_bonus(world, wallet_on):
    no_phone = make_citizen(world, 2, phone="")
    held_referral(no_phone, make_citizen(world, 1))
    assert list(WalletEntry.objects.filter(wallet_id=no_phone.pk).values_list("status", "reason_key")) == [
        (S.CANCELLED, "no_device")
    ]
    wallet_on.WELCOME_BONUSES_PER_PHONE = 0
    limited = make_citizen(world, 3)
    held_referral(limited, make_citizen(world, 4))
    assert list(WalletEntry.objects.filter(wallet_id=limited.pk).values_list("status", "reason_key")) == [
        (S.CANCELLED, "welcome_limit")
    ]


# --- The lifetime count ------------------------------------------------------------------------------------

def test_one_more_day_for_each_new_day_only(invited):
    at_days(invited, 3)
    record_active_day(invited)
    record_active_day(invited)
    assert total(invited) == 4


def test_there_is_no_launch_date(settings):
    """Each citizen counts from their own sign-up day: no STAY_BONUS_START setting cuts days off."""
    assert not hasattr(settings, "STAY_BONUS_START")


def run_count_from_signup():
    import importlib

    from django.apps import apps as django_apps

    importlib.import_module("apps.citizens.migrations.0012_count_active_days_from_signup").forwards(django_apps, None)


def saved_days(account, days_ago: list[int]) -> None:
    today = timezone.localdate()
    CitizenActiveDay.objects.filter(account=account).delete()
    CitizenActiveDay.objects.bulk_create(
        CitizenActiveDay(account=account, day=today - timedelta(days=d)) for d in days_ago
    )


def test_existing_accounts_count_their_saved_days_from_sign_up(world, wallet_on):
    used_ten = make_citizen(world, 11)  # signed up 16 days ago, opened the app on 10 of the days since
    saved_days(used_ten, [16, 15, 13, 12, 9, 7, 5, 3, 2, 1])
    used_two = make_citizen(world, 12)
    saved_days(used_two, [3, 2])
    never_opened = make_citizen(world, 13)
    saved_days(never_opened, [])
    run_count_from_signup()
    assert (total(used_ten), total(used_two), total(never_opened)) == (10, 2, 0)
    # Run again: the same counts, nothing doubled.
    run_count_from_signup()
    assert (total(used_ten), total(used_two)) == (10, 2)


def test_the_count_is_never_lowered_and_deleted_accounts_are_left(world, wallet_on):
    counted_more = make_citizen(world, 14)
    saved_days(counted_more, [2, 1])
    CitizenAccount.objects.filter(pk=counted_more.pk).update(active_days_total=5)
    deleted = make_citizen(world, 15)
    saved_days(deleted, [3, 2, 1])
    CitizenAccount.objects.filter(pk=deleted.pk).update(deleted_at=timezone.now())
    run_count_from_signup()
    assert (total(counted_more), total(deleted)) == (5, 0)


def test_steps_reached_before_the_deploy_are_paid_on_the_next_open(invited, outbox, django_capture_on_commit_callbacks):
    saved_days(invited, [10, 9, 8, 7, 6, 5, 4, 3, 2, 1])  # 10 days used, none of them today
    with django_capture_on_commit_callbacks(execute=True):
        run_count_from_signup()
    assert total(invited) == 10
    assert stay_entries(invited) == []  # the deploy itself pays nothing
    with django_capture_on_commit_callbacks(execute=True):
        record_active_day(invited)  # the next app open: day 11, and the 7-day step
    assert total(invited) == 11
    assert stay_entries(invited) == [(40, S.CONFIRMED, "stay_7")]


def test_not_counted_while_the_phone_is_blocked(invited):
    at_days(invited, 3)
    CitizenDevice.objects.create(
        token_hash="blocked-phone", platform="android", android_id_hash=invited.signup_android_id_hash,
        village_id=invited.village_id, blocked_at=timezone.now(),
        blocked_until=timezone.now() + timedelta(days=1),
    )
    record_active_day(invited)
    assert total(invited) == 3


def test_a_new_account_row_starts_at_zero(world):
    assert CitizenAccount._meta.get_field("active_days_total").default == 0
    assert make_citizen(world, 9).active_days_total == 0


def test_a_new_sign_up_day_counts(api, world, wallet_on, mailoutbox):
    import re

    referrer = make_citizen(world, 1)
    body = {
        "name": "లక్ష్మి", "mobile": "9876543210", "email": "lakshmi@gmail.com", "password": "Nela@4821",
        "village_id": world.ref("kolakaluru").id, "age_confirmed": True, "consent_version": "2026-11-25",
        "referral_code": referrer.referral_code, "android_id": "phone-new",
    }
    token = api().post("/api/v1/citizen/auth/signup/", body, format="json").json()["signup_token"]
    code = re.search(r"\b(\d{6})\b", mailoutbox[-1].subject).group(1)
    done = api().post("/api/v1/citizen/auth/signup/verify/", {"signup_token": token, "code": code}, format="json")
    assert done.status_code == 201
    assert done.json()["account"]["wallet"]["confirmed_points"] == 20
    friend = Referral.objects.get().referee
    assert friend.active_days_total == 1  # the wallet sign-up day is day 1


# --- Paying the steps -------------------------------------------------------------------------------------

def test_a_step_is_paid_once_with_its_stored_points(invited, outbox, django_capture_on_commit_callbacks):
    at_days(invited, 6)
    with django_capture_on_commit_callbacks(execute=True):
        record_active_day(invited)  # the 7th day
    assert stay_entries(invited) == [(40, S.CONFIRMED, "stay_7")]
    assert balance(invited) == (0, 60)
    with django_capture_on_commit_callbacks(execute=True):
        record_active_day(invited)
        stay_bonus.pay_due(invited)
    assert stay_entries(invited) == [(40, S.CONFIRMED, "stay_7")]
    assert len(outbox) == 1 and outbox[0].data["event"] == "stay_bonus"
    assert AuditLog.objects.filter(action="wallet.stay_bonus").count() == 1


def test_several_steps_at_once_send_one_push(invited, outbox, django_capture_on_commit_callbacks):
    at_days(invited, 14)
    with django_capture_on_commit_callbacks(execute=True):
        record_active_day(invited)  # 15
    assert [row[2] for row in stay_entries(invited)] == ["stay_7", "stay_15"]
    assert balance(invited) == (0, 20 + 40 + 80)
    assert len(outbox) == 1 and "120" in outbox[0].title


def test_the_server_pays_the_stored_points_not_the_multiplier(invited, wallet_on):
    wallet_on.STAY_BONUS_STEPS = [{"days": 7, "points": 55}, {"days": 45, "points": 999}]
    wallet_on.STAY_BONUS_MULTIPLIER = 5
    at_days(invited, 6)
    record_active_day(invited)
    assert stay_entries(invited) == [(55, S.CONFIRMED, "stay_7")]


@pytest.mark.skipif(connection.vendor == "sqlite", reason="needs MySQL, MariaDB or PostgreSQL: SQLite hides locking")
# Committed rows, since each thread has its own connection; serialized_rollback puts the seed data (role groups,
# templates) back afterwards, as in grama/tests/test_concurrency_threads.py.
@pytest.mark.django_db(transaction=True, serialized_rollback=True)
def test_two_opens_at_once_pay_once(invited):  # pragma: no cover - real databases in CI
    at_days(invited, 6)
    barrier = threading.Barrier(4)
    errors = []

    def open_app():
        try:
            account = CitizenAccount.objects.select_related("user").get(pk=invited.pk)
            barrier.wait(timeout=30)
            record_active_day(account)
        except Exception as exc:  # noqa: BLE001 - reported below
            errors.append(exc)
        finally:
            connections.close_all()

    threads = [threading.Thread(target=open_app) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)
    assert errors == []  # no deadlock (MySQL/MariaDB 1213)
    assert len(stay_entries(invited)) == 1 and total(invited) == 7
    assert balance(invited) == (0, 20 + 40)


@pytest.mark.skipif(connection.vendor == "sqlite", reason="needs MySQL, MariaDB or PostgreSQL: SQLite hides locking")
@pytest.mark.django_db(transaction=True, serialized_rollback=True)
def test_friends_joining_at_once_with_one_code(world, wallet_on):  # pragma: no cover - real databases in CI
    """Each friend's reward goes into the same inviter's wallet at the same moment: no deadlock, all counted.
    The real sign-up path (no hold since 2026-12-16: each reward is confirmed in the same transaction); never
    held_referral() here, whose mock.patch is process-wide and is undone by one thread while another runs."""
    inviter = make_citizen(world, 1)
    friends = [make_citizen(world, n) for n in range(2, 6)]
    barrier = threading.Barrier(len(friends))
    errors = []

    def join(friend_id):
        try:
            friend = CitizenAccount.objects.select_related("user").get(pk=friend_id)
            referrer = User.objects.get(pk=inviter.pk)
            barrier.wait(timeout=30)
            with transaction.atomic():
                services.start_referral(friend, referrer)
        except Exception as exc:  # noqa: BLE001 - reported below
            errors.append(exc)
        finally:
            connections.close_all()

    threads = [threading.Thread(target=join, args=(friend.pk,)) for friend in friends]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)
    assert errors == []
    assert balance(inviter) == (0, 50 * len(friends))
    assert set(Referral.objects.values_list("status", flat=True)) == {Referral.Status.CONFIRMED}
    assert services.check_wallets() == 0


def test_a_retry_pays_once(invited):
    at_days(invited, 7)
    stay_bonus.pay_due(invited)
    stay_bonus.pay_due(invited)
    assert len(stay_entries(invited)) == 1


def test_paid_without_an_invite_too(world, wallet_on, outbox, django_capture_on_commit_callbacks):
    """Since 2026-12-18 a citizen who joined without an invite code earns the steps too."""
    alone = make_citizen(world, 5)
    at_days(alone, 6)
    with django_capture_on_commit_callbacks(execute=True):
        record_active_day(alone)  # the 7th day
    assert stay_entries(alone) == [(40, S.CONFIRMED, "stay_7")]
    assert WalletEntry.objects.get(wallet_id=alone.pk, kind=K.STAY_BONUS).referral_id is None
    assert balance(alone) == (0, 40)
    assert len(outbox) == 1 and outbox[0].data["event"] == "stay_bonus" and outbox[0].data["referral_id"] == ""


def pay_seven(account):
    at_days(account, 7)
    return stay_bonus.pay_due(account)


# Since 2026-12-19 every citizen account earns the steps; the welcome bonus's limits decide the welcome bonus only.

def test_paid_without_a_saved_phone(api, world, wallet_on):
    no_phone = make_citizen(world, 5, phone="")
    assert api(no_phone.user).get("/api/v1/wallet/").json()["stay_bonus"] is not None
    assert [step["days"] for step in pay_seven(no_phone)] == [7]


def test_paid_on_a_phone_that_already_has_three_bonus_accounts(api, world, wallet_on):
    first, second, third, fourth = (make_citizen(world, n, phone="shared") for n in (21, 22, 23, 24))
    for n, account in enumerate((first, second, third)):
        held_referral(account, make_citizen(world, 25 + n))  # three welcome bonuses granted on the phone
    assert api(fourth.user).get("/api/v1/wallet/").json()["stay_bonus"] is not None
    assert all(pay_seven(account) for account in (first, second, third, fourth))


def test_paid_after_a_deleted_account_with_the_same_number(world, wallet_on):
    gone = make_citizen(world, 41)
    assert pay_seven(gone)
    number = hash_mobile("7000000041")
    CitizenAccount.objects.filter(pk=gone.pk).update(
        deleted_at=timezone.now(), mobile_hash=hash_mobile("7999999999"), deleted_mobile_hash=number
    )
    again = make_citizen(world, 42)
    CitizenAccount.objects.filter(pk=again.pk).update(mobile_hash=number)
    again.refresh_from_db()
    assert pay_seven(again)


def test_paid_after_a_rejected_referral(api, invited, world):
    referral = Referral.objects.get(referee=invited)
    services.decide(referral, confirm=False, reason_key="not_active")
    assert api(invited.user).get("/api/v1/wallet/").json()["stay_bonus"] is not None
    at_days(invited, 6)
    record_active_day(invited)
    assert stay_entries(invited) == [(40, S.CONFIRMED, "stay_7")]
    assert WalletEntry.objects.get(wallet_id=invited.pk, kind=K.STAY_BONUS).referral_id == referral.id


@pytest.mark.parametrize("why", ["no_device", "welcome_limit"])
def test_paid_when_the_welcome_bonus_was_cancelled(api, world, wallet_on, why):
    if why == "welcome_limit":
        wallet_on.WELCOME_BONUSES_PER_PHONE = 0
    friend = make_citizen(world, 2, phone="" if why == "no_device" else None)
    held_referral(friend, make_citizen(world, 1))
    welcome = WalletEntry.objects.get(wallet_id=friend.pk, kind=K.WELCOME_BONUS)
    assert (welcome.status, welcome.reason_key) == (S.CANCELLED, why)
    assert api(friend.user).get("/api/v1/wallet/").json()["stay_bonus"] is not None
    assert [step["days"] for step in pay_seven(friend)] == [7]


def test_the_welcome_bonus_still_stops_at_three_per_phone(world, wallet_on):
    accounts = [make_citizen(world, n, phone="shared") for n in (51, 52, 53, 54)]
    for n, account in enumerate(accounts):
        held_referral(account, make_citizen(world, 60 + n))
    statuses = [
        WalletEntry.objects.get(wallet_id=a.pk, kind=K.WELCOME_BONUS).reason_key for a in accounts
    ]
    assert statuses == ["", "", "", "welcome_limit"]


def test_stay_steps_use_up_no_welcome_places(world, wallet_on):
    wallet_on.WELCOME_BONUSES_PER_PHONE = 1
    alone = make_citizen(world, 71, phone="family")
    assert pay_seven(alone)  # a stay step on the phone
    invited_here = make_citizen(world, 72, phone="family")
    held_referral(invited_here, make_citizen(world, 73))
    welcome = WalletEntry.objects.get(wallet_id=invited_here.pk, kind=K.WELCOME_BONUS)
    assert (welcome.status, welcome.reason_key) == (S.CONFIRMED, "")


def test_not_paid_to_a_deleted_or_blocked_account(invited):
    at_days(invited, 7)
    User.objects.filter(pk=invited.pk).update(is_active=False)
    invited.user.refresh_from_db()
    assert stay_bonus.pay_due(invited) == []
    User.objects.filter(pk=invited.pk).update(is_active=True)
    CitizenAccount.objects.filter(pk=invited.pk).update(deleted_at=timezone.now())
    invited.refresh_from_db()
    invited.user.refresh_from_db()
    assert stay_bonus.pay_due(invited) == []


def test_never_for_officials(world, wallet_on):
    assert stay_bonus.card(world.users["va_kolakaluru"]) is None


@pytest.mark.parametrize("pause", ["bonus_off", "wallet_off", "outside_pilot"])
def test_paused_then_paid_on_the_next_open(invited, wallet_on, world, pause):
    if pause == "bonus_off":
        wallet_on.STAY_BONUS_ENABLED = False
    elif pause == "wallet_off":
        wallet_on.WALLET_ENABLED = False
    else:
        other = Mandal.objects.exclude(villages__id=invited.village_id).first()
        wallet_on.WALLET_PILOT_MANDALS = [other.id]
    at_days(invited, 6)
    record_active_day(invited)
    assert stay_entries(invited) == [] and total(invited) == 7  # the count goes on
    wallet_on.STAY_BONUS_ENABLED, wallet_on.WALLET_ENABLED, wallet_on.WALLET_PILOT_MANDALS = True, True, []
    record_active_day(invited)  # same day: no new count, but the due step is paid
    assert stay_entries(invited) == [(40, S.CONFIRMED, "stay_7")] and total(invited) == 7


# --- GET /wallet/ ------------------------------------------------------------------------------------------

def test_the_wallet_shows_the_stay_bonus_card(api, invited):
    at_days(invited, 44)
    record_active_day(invited)  # 45: 7, 15 and 30 paid
    body = api(invited.user).get("/api/v1/wallet/").json()
    card = body["stay_bonus"]
    assert card["enabled"] is True and card["active_days"] == 45
    assert [(s["days"], s["points"], s["paid_at"] is not None) for s in card["steps"]] == [
        (7, 40, True), (15, 80, True), (30, 160, True), (60, 320, False), (90, 640, False), (180, 1280, False),
    ]
    assert card["next"] == {"days": 60, "points": 320, "days_left": 15}
    rows = {row["reason_key"]: row for row in body["results"]}
    assert rows["stay_30"]["kind"] == "STAY_BONUS" and rows["stay_30"]["days"] == 30
    assert rows[""]["days"] is None  # the welcome bonus


def test_next_is_null_after_the_last_step(api, invited, wallet_on):
    wallet_on.STAY_BONUS_STEPS = [{"days": 7, "points": 40}]
    at_days(invited, 7)
    stay_bonus.pay_due(invited)
    assert api(invited.user).get("/api/v1/wallet/").json()["stay_bonus"]["next"] is None


def test_the_card_is_shown_without_an_invite(api, world, wallet_on):
    alone = make_citizen(world, 5)
    at_days(alone, 4)
    card = api(alone.user).get("/api/v1/wallet/").json()["stay_bonus"]
    assert card["active_days"] == 4 and card["next"] == {"days": 7, "points": 40, "days_left": 3}


def test_the_card_is_null_for_a_deleted_account(world, wallet_on):
    gone = make_citizen(world, 5)
    CitizenAccount.objects.filter(pk=gone.pk).update(deleted_at=timezone.now())
    assert stay_bonus.card(User.objects.get(pk=gone.pk)) is None


def test_the_card_says_paused(api, invited, wallet_on):
    wallet_on.STAY_BONUS_ENABLED = False
    assert api(invited.user).get("/api/v1/wallet/").json()["stay_bonus"]["enabled"] is False


# --- The console settings --------------------------------------------------------------------------------

def test_the_settings_show_the_defaults(admin):
    body = admin.get(SETTINGS).json()
    assert body["stay_bonus_enabled"] is True and body["stay_bonus_steps"] == DEFAULT_STEPS
    assert (body["stay_bonus_multiplier"], body["stay_bonus_max_points"]) == (2, 2000)


def test_steps_are_saved_sorted(admin):
    steps = [{"days": 30, "points": 100}, {"days": 7, "points": 50}]
    response = admin.patch(SETTINGS, {"stay_bonus_steps": steps, "stay_bonus_multiplier": 3}, format="json")
    assert response.status_code == 200
    assert response.json()["stay_bonus_steps"] == [{"days": 7, "points": 50}, {"days": 30, "points": 100}]
    assert stay_bonus.steps() == [{"days": 7, "points": 50}, {"days": 30, "points": 100}]


def test_an_empty_list_means_no_steps(admin):
    assert admin.patch(SETTINGS, {"stay_bonus_steps": []}, format="json").json()["stay_bonus_steps"] == []


@pytest.mark.parametrize("steps, words", [
    ([{"days": n, "points": 1} for n in range(1, 22)], "At most 20 steps."),
    ([{"days": 0, "points": 10}], "Step 1: days must be 1 to 3,650."),
    ([{"days": 7, "points": 1}, {"days": 3651, "points": 10}], "Step 2: days must be 1 to 3,650."),
    ([{"days": 7, "points": 1}, {"days": 7, "points": 2}], "Step 2: 7 days is already a step."),
    ([{"days": 7, "points": 1}, {"days": 8, "points": 2}, {"days": 9, "points": 0}],
     "Step 3: points must be 1 to 100,000."),
    ([{"days": 7, "points": 100_001}], "Step 1: points must be 1 to 100,000."),
    ([{"days": "7", "points": 1}], "Step 1: give whole numbers for days and points."),
])
def test_bad_steps_save_nothing(admin, english, steps, words):
    response = admin.patch(SETTINGS, {"stay_bonus_steps": steps}, format="json")
    assert response.status_code == 400
    assert response.json()["error"]["fields"] == {"stay_bonus_steps": [words]}
    assert stay_bonus.steps() == DEFAULT_STEPS


@pytest.mark.parametrize("change", [
    {"stay_bonus_multiplier": 0}, {"stay_bonus_multiplier": 0.5}, {"stay_bonus_multiplier": 0.999},
    {"stay_bonus_multiplier": 5.001}, {"stay_bonus_multiplier": 5.1}, {"stay_bonus_multiplier": 6},
    {"stay_bonus_multiplier": 1.1255}, {"stay_bonus_multiplier": "abc"}, {"stay_bonus_multiplier": None},
    {"stay_bonus_max_points": -1}, {"stay_bonus_max_points": 100_001},
])
def test_fill_points_values_out_of_range(admin, change):
    response = admin.patch(SETTINGS, change, format="json")
    assert response.status_code == 400 and set(response.json()["error"]["fields"]) == set(change)
    assert admin.get(SETTINGS).json()["stay_bonus_multiplier"] == 2  # nothing saved


@pytest.mark.parametrize("sent, shown", [
    (1, 1), (5, 5), (1.5, 1.5), (2.25, 2.25), (1.125, 1.125), (4.999, 4.999), ("3.75", 3.75), (2.0, 2), ("2.500", 2.5),
])
def test_the_multiplier_takes_up_to_three_decimals(admin, sent, shown):
    response = admin.patch(SETTINGS, {"stay_bonus_multiplier": sent}, format="json")
    assert response.status_code == 200, response.json()
    assert response.json()["stay_bonus_multiplier"] == shown
    assert admin.get(SETTINGS).json()["stay_bonus_multiplier"] == shown


def test_a_decimal_multiplier_changes_no_points_and_pays_nobody(admin, invited):
    at_days(invited, 40)  # past three steps, none paid yet
    response = admin.patch(SETTINGS, {"stay_bonus_multiplier": 1.125}, format="json")
    assert response.status_code == 200  # no 409 stay_bonus_payout
    assert response.json()["stay_bonus_steps"] == DEFAULT_STEPS
    assert stay_entries(invited) == []


def test_a_change_that_pays_at_once_asks_first(admin, invited, world):
    at_days(invited, 10)
    other = make_citizen(world, 3)
    held_referral(other, make_citizen(world, 4))
    at_days(other, 3)
    steps = DEFAULT_STEPS + [{"days": 2, "points": 5}]
    response = admin.patch(SETTINGS, {"stay_bonus_steps": steps}, format="json")
    # The 2-day step: both citizens; the 7-day step is already in force (not new), so not counted.
    assert response.status_code == 409
    error = response.json()["error"]
    assert (error["code"], error["citizens"], error["points"]) == ("stay_bonus_payout", 2, 10)
    assert stay_bonus.steps() == DEFAULT_STEPS  # nothing saved

    saved = admin.patch(SETTINGS, {"stay_bonus_steps": steps, "confirm_stay_payout": True}, format="json")
    assert saved.status_code == 200 and {"days": 2, "points": 5} in saved.json()["stay_bonus_steps"]


def test_the_payout_check_counts_every_account_but_blocked_and_deleted(admin, world, wallet_on):
    no_phone = make_citizen(world, 81, phone="")
    rejected = make_citizen(world, 82)
    held_referral(rejected, make_citizen(world, 83))
    services.decide(Referral.objects.get(referee=rejected), confirm=False, reason_key="not_active")
    blocked_one, deleted_one = make_citizen(world, 84), make_citizen(world, 85)
    User.objects.filter(pk=blocked_one.pk).update(is_active=False)
    CitizenAccount.objects.filter(pk=deleted_one.pk).update(deleted_at=timezone.now())
    for account in (no_phone, rejected, blocked_one, deleted_one):
        at_days(account, 3)
    response = admin.patch(SETTINGS, {"stay_bonus_steps": DEFAULT_STEPS + [{"days": 2, "points": 5}]}, format="json")
    error = response.json()["error"]
    assert (error["code"], error["citizens"], error["points"]) == ("stay_bonus_payout", 2, 10)


def test_switching_the_bonus_on_asks_first(admin, invited, wallet_on):
    wallet_on.STAY_BONUS_ENABLED = False
    at_days(invited, 16)
    response = admin.patch(SETTINGS, {"stay_bonus_enabled": True}, format="json")
    assert response.status_code == 409
    assert (response.json()["error"]["citizens"], response.json()["error"]["points"]) == (1, 120)


def test_a_change_nobody_reached_saves_at_once(admin, invited):
    at_days(invited, 3)
    response = admin.patch(SETTINGS, {"stay_bonus_steps": DEFAULT_STEPS + [{"days": 45, "points": 300}]}, format="json")
    assert response.status_code == 200


def test_adding_a_step_never_changes_the_others(admin, invited):
    steps = DEFAULT_STEPS + [{"days": 45, "points": 320}]
    body = admin.patch(SETTINGS, {"stay_bonus_steps": steps}, format="json").json()
    points = {step["days"]: step["points"] for step in body["stay_bonus_steps"]}
    assert points[60] == 320 and points[45] == 320


# --- The Super Admin's summary and account row ---------------------------------------------------------------

def test_the_summary_counts_citizens_per_step_and_this_month(admin, invited, world):
    at_days(invited, 15)
    stay_bonus.pay_due(invited)
    other = make_citizen(world, 3)
    held_referral(other, make_citizen(world, 4))
    at_days(other, 7)
    stay_bonus.pay_due(other)
    body = admin.get(SUMMARY).json()
    assert body["steps"][:3] == [{"days": 7, "citizens": 2}, {"days": 15, "citizens": 1}, {"days": 30, "citizens": 0}]
    assert body["points_this_month"] == 40 + 80 + 40


@pytest.mark.parametrize("who", ["da_guntur", "va_kolakaluru", "pm_kolakaluru"])
def test_the_summary_is_for_the_super_admin_only(api, world, who):
    assert api(world.users[who]).get(SUMMARY).status_code == 403
    assert api().get(SUMMARY).status_code == 401


def test_the_account_row_has_the_lifetime_count(admin, invited):
    at_days(invited, 12)
    rows = admin.get("/api/v1/admin/citizen-accounts/").json()["results"]
    assert {row["id"]: row["active_days_total"] for row in rows}[str(invited.pk)] == 12


def test_the_entries_filter_knows_stay_bonus(admin, invited):
    at_days(invited, 7)
    stay_bonus.pay_due(invited)
    rows = admin.get("/api/v1/admin/wallet/entries/?kind=STAY_BONUS").json()["results"]
    assert [row["points"] for row in rows] == [40]
