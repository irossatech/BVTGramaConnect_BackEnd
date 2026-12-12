"""Officials' wallets and the double referral reward (official wallet, lead's decision of 2026-12-10;
docs/features/official-wallet/requirements.md OW5 to OW11, OFR-6 to OFR-17, OQ1; contract section 21,
"Officials' wallets").

An official earns 2 x referral_reward_points for each citizen who signs up with their code; the citizen gets
the normal welcome bonus. The hold, the active days, the monthly limit and the same-phone rule work as for
citizens. Only the Super Admin sees officials' wallets.
"""

from __future__ import annotations

import re
from datetime import timedelta

import pytest
from django.utils import timezone

from apps.accounts.models import User
from apps.citizens.services import hash_android_id
from apps.notifications.models import Device
from apps.wallet import services
from apps.wallet.models import Referral, Wallet, WalletEntry

from .test_referrals import entries, make_citizen, make_due
from .test_wallet_settings import outbox  # noqa: F401  (fixture)

pytestmark = pytest.mark.django_db

K, S = WalletEntry.Kind, WalletEntry.Status
SIGNUP, VERIFY = "/api/v1/citizen/auth/signup/", "/api/v1/citizen/auth/signup/verify/"


@pytest.fixture
def wallet_on(settings):
    settings.WALLET_ENABLED = True
    settings.WALLET_PILOT_MANDALS = []
    return settings


@pytest.fixture
def official(world):
    """va_kolakaluru with a confirmed email, a referral code and a wallet, as after POST /me/contact/verify/."""
    user = world.users["va_kolakaluru"]
    User.objects.filter(pk=user.pk).update(referral_code="OFFCODE2")
    user.refresh_from_db()
    Wallet.objects.create(holder=user)
    return user


def held(user) -> tuple[int, int]:
    wallet = Wallet.objects.get(holder=user)
    return wallet.held_points, wallet.confirmed_points


def official_entries(user) -> list[tuple]:
    return list(WalletEntry.objects.filter(wallet__holder=user).values_list("kind", "points", "status", "reason_key"))


def sign_up(api, world, mailoutbox, code: str, **changes):
    body = {
        "name": "లక్ష్మి", "mobile": "9876543210", "email": "lakshmi@gmail.com", "password": "Nela@4821",
        "village_id": world.ref("kolakaluru").id, "age_confirmed": True, "consent_version": "2026-11-25",
        "referral_code": code, "android_id": "phone-b", **changes,
    }
    started = api().post(SIGNUP, body, format="json")
    if started.status_code != 200:
        return started
    sent = re.search(r"\b(\d{6})\b", mailoutbox[-1].subject).group(1)
    return api().post(VERIFY, {"signup_token": started.json()["signup_token"], "code": sent}, format="json")


# --- The double reward ----------------------------------------------------------------------------------------

def test_a_citizen_with_an_officials_code_gives_the_official_twice_the_reward(api, world, wallet_on, official, mailoutbox):
    done = sign_up(api, world, mailoutbox, "offcode2")
    assert done.status_code == 201, done.json()
    assert done.json()["account"]["wallet"]["held_points"] == 20  # the citizen's welcome bonus is unchanged (OW10)
    referral = Referral.objects.get()
    assert (referral.referrer_id, referral.referrer_is_official, referral.reward_multiplier) == (official.pk, True, 2)
    assert official_entries(official) == [(K.REFERRAL_REWARD, 100, S.HELD, "")]
    assert held(official) == (100, 0)


def test_a_citizens_code_still_pays_once(world, wallet_on):
    referrer, friend = make_citizen(world, 1, phone="a"), make_citizen(world, 2, phone="b")
    referral = services.start_referral(friend, referrer)
    assert (referral.referrer_is_official, referral.reward_multiplier) == (False, 1)
    assert entries(referrer) == [(K.REFERRAL_REWARD, 50, S.HELD, "")]


def test_the_reward_follows_the_setting_and_is_fixed_at_the_start(world, wallet_on, official):
    wallet_on.REFERRAL_REWARD_POINTS = 60
    first = services.start_referral(make_citizen(world, 2, phone="b"), official)
    wallet_on.REFERRAL_REWARD_POINTS = 10
    services.start_referral(make_citizen(world, 3, phone="c"), official)
    assert sorted(points for _k, points, _s, _r in official_entries(official)) == [20, 120]
    make_due(first)
    services.decide_due_referrals()
    assert held(official) == (20, 120)


def test_after_the_hold_the_officials_points_are_confirmed_and_pushed(
    world, wallet_on, official, outbox, django_capture_on_commit_callbacks
):
    Device.objects.create(user=official, fcm_token="official-phone", platform="android")
    referral = services.start_referral(make_citizen(world, 2, phone="b"), official)
    make_due(referral)
    with django_capture_on_commit_callbacks(execute=True):
        assert services.decide_due_referrals() == {"confirmed": 1, "rejected": 0}
    assert held(official) == (0, 100)
    sent = {message.token: message for message in outbox}
    assert sent["official-phone"].title == "మీ వాలెట్‌లో 100 పాయింట్లు నిర్ధారించబడ్డాయి."
    assert sent["official-phone"].data["event"] == "points_confirmed"


def test_a_blocked_officials_referrals_are_not_confirmed(world, wallet_on, official):
    referral = services.start_referral(make_citizen(world, 2, phone="b"), official)
    make_due(referral)
    User.objects.filter(pk=official.pk).update(is_active=False)
    services.decide_due_referrals()
    assert official_entries(official) == [(K.REFERRAL_REWARD, 100, S.CANCELLED, "referrer_blocked")]


def test_officials_have_their_own_monthly_limit(world, wallet_on, official):
    """Lead's decision of 2026-12-12: OFFICIAL_REFERRALS_PER_MONTH, not the citizens' REFERRALS_PER_MONTH."""
    wallet_on.REFERRALS_PER_MONTH = 0
    wallet_on.OFFICIAL_REFERRALS_PER_MONTH = 1
    first = services.start_referral(make_citizen(world, 2, phone="b"), official)
    second = services.start_referral(make_citizen(world, 3, phone="c"), official)
    make_due(first)
    make_due(second)
    Referral.objects.filter(pk=second.pk).update(confirm_after=timezone.now() - timedelta(minutes=30))
    assert services.decide_due_referrals() == {"confirmed": 1, "rejected": 1}
    second.refresh_from_db()
    assert second.reason_key == "monthly_limit"


def test_the_officials_limit_does_not_follow_the_citizens_one(world, wallet_on, official):
    wallet_on.REFERRALS_PER_MONTH = 1
    wallet_on.OFFICIAL_REFERRALS_PER_MONTH = 0
    for n, phone in ((2, "b"), (3, "c")):
        make_due(services.start_referral(make_citizen(world, n, phone=phone), official))
    assert services.decide_due_referrals() == {"confirmed": 2, "rejected": 0}


def test_the_same_phone_rule_applies_to_officials(world, wallet_on, official):
    User.objects.filter(pk=official.pk).update(wallet_android_id_hash=hash_android_id("family"))
    official.refresh_from_db()
    services.start_referral(make_citizen(world, 2, phone="family"), official)
    assert official_entries(official) == [(K.REFERRAL_REWARD, 100, S.CANCELLED, "same_phone")]


# --- Sign-up refusals ---------------------------------------------------------------------------------------

def test_a_blocked_officials_code_is_closed(api, world, wallet_on, official, mailoutbox):
    User.objects.filter(pk=official.pk).update(is_active=False)
    response = sign_up(api, world, mailoutbox, "OFFCODE2")
    assert response.json()["error"]["code"] == "referral_not_open"


@pytest.mark.parametrize("field, value, code", [
    ("email", "VA_Kolakaluru@example.org", "email_in_use"),
    ("mobile", None, "mobile_in_use"),
])
def test_a_citizen_cannot_use_an_officials_email_or_number(api, world, wallet_on, official, mailoutbox, field, value, code, english):
    response = sign_up(api, world, mailoutbox, "", **{field: value or official.mobile})
    assert (response.status_code, response.json()["error"]["code"]) == (409, code)
    # Not "Log in or reset your password": the citizens' login refuses an official (testing round, 2026-12-11).
    message = response.json()["error"]["message"]
    assert "help line" in message and "Log in" not in message
    assert response.json()["error"]["belongs_to_official"] is True


def test_a_citizen_accounts_email_still_says_log_in(api, world, wallet_on, mailoutbox, english):
    make_citizen(world, 1, phone="a")
    from apps.citizens.models import CitizenAccount

    taken = CitizenAccount.objects.get().email
    response = sign_up(api, world, mailoutbox, "", email=taken)
    assert response.json()["error"]["code"] == "email_in_use"
    assert "Log in" in response.json()["error"]["message"]
    assert "belongs_to_official" not in response.json()["error"]


# --- The official's own wallet ------------------------------------------------------------------------------

def test_an_official_reads_their_wallet(api, world, wallet_on, official):
    services.start_referral(make_citizen(world, 2, phone="b"), official)
    body = api(official).get("/api/v1/wallet/").json()
    assert (body["held_points"], body["confirmed_points"], [row["points"] for row in body["results"]]) == (100, 0, [100])


def test_an_official_has_no_citizen_account_endpoints(api, wallet_on, official):
    response = api(official).get("/api/v1/citizen/account/")
    assert (response.status_code, response.json()["error"]["code"]) == (403, "permission_denied")


def test_app_config_names_the_multiplier(api):
    assert api().get("/api/v1/app-config/").json()["official_referral_multiplier"] == 2


# --- The Super Admin ------------------------------------------------------------------------------------------

def test_the_super_admin_lists_officials_wallets(api, world, wallet_on, official):
    services.start_referral(make_citizen(world, 2, phone="b"), official)
    body = api(world.users["super"]).get("/api/v1/admin/official-wallets/?q=OFFCODE2").json()
    assert body["count"] == 1
    row = body["results"][0]
    assert {key: row[key] for key in ("id", "referral_code", "held_points", "confirmed_points", "roles", "email_verified")} == {
        "id": str(official.pk), "referral_code": "OFFCODE2", "held_points": 100, "confirmed_points": 0,
        "roles": ["VILLAGE_ADMIN"], "email_verified": True,
    }
    assert row["allowed_actions"] == ["adjust"] and "va_kolakaluru@example.org" not in str(row)
    names = {r["id"] for r in api(world.users["super"]).get("/api/v1/admin/official-wallets/?page_size=100").json()["results"]}
    assert str(official.pk) in names and len(names) == len(world.users)


def test_the_super_admin_corrects_an_officials_points(api, world, wallet_on, official):
    response = api(world.users["super"]).post(
        f"/api/v1/admin/wallets/{official.pk}/adjust/", {"points": 25, "reason": "Camp bonus"}, format="json"
    )
    assert response.status_code == 200, response.json()
    assert held(official) == (0, 25)
    history = api(world.users["super"]).get(f"/api/v1/admin/wallets/{official.pk}/").json()
    assert history["confirmed_points"] == 25 and history["results"][0]["reason"] == "Camp bonus"


def test_no_adjustment_before_the_officials_wallet_exists(api, world):
    member = world.users["pm_kolakaluru"]
    response = api(world.users["super"]).post(
        f"/api/v1/admin/wallets/{member.pk}/adjust/", {"points": 5, "reason": "x"}, format="json"
    )
    assert (response.status_code, response.json()["error"]["code"]) == (409, "invalid_transition")


def test_referrals_show_and_filter_the_official_referrer(api, world, wallet_on, official):
    services.start_referral(make_citizen(world, 2, phone="b"), official)
    services.start_referral(make_citizen(world, 4, phone="d"), make_citizen(world, 3, phone="c"))
    admin = api(world.users["super"])
    officials = admin.get("/api/v1/admin/referrals/?referrer_type=official").json()["results"]
    assert len(officials) == 1
    assert (officials[0]["referrer"]["is_official"], officials[0]["reward_multiplier"]) == (True, 2)
    assert officials[0]["referrer"]["mobile_last4"] == official.mobile[-4:]
    citizens = admin.get("/api/v1/admin/referrals/?referrer_type=citizen").json()["results"]
    assert [row["referrer"]["is_official"] for row in citizens] == [False]
    assert admin.get("/api/v1/admin/referrals/?q=OFFCODE2").json()["count"] == 1
    entry_owners = {row["citizen"]["is_official"] for row in admin.get("/api/v1/admin/wallet/entries/").json()["results"]}
    assert entry_owners == {True, False}


def test_the_super_admin_finds_officials_not_confirmed_and_without_a_phone(api, world, wallet_on, official):
    """Testing round, 2026-12-11: who is stuck at the email step, and whose referrals the same-phone rule cannot
    check (no phone recorded: confirmed in the console or on an iPhone)."""
    stuck = world.users["pm_kolakaluru"]
    User.objects.filter(pk=stuck.pk).update(email_verified_at=None)
    User.objects.exclude(pk__in=[official.pk, stuck.pk]).update(wallet_android_id_hash=hash_android_id("phone-x"))
    admin = api(world.users["super"])

    def ids(query):
        response = admin.get(f"/api/v1/admin/official-wallets/?page_size=100&{query}")
        assert response.status_code == 200, response.json()
        return {row["id"]: row for row in response.json()["results"]}

    not_confirmed = ids("contact_details=not_confirmed")
    assert set(not_confirmed) == {str(stuck.pk)}
    assert not_confirmed[str(stuck.pk)]["contact_required"] is True
    confirmed = ids("contact_details=confirmed")
    assert str(stuck.pk) not in confirmed and len(confirmed) == len(world.users) - 1
    no_phone = ids("phone=missing")
    assert set(no_phone) == {str(official.pk)} and no_phone[str(official.pk)]["phone_recorded"] is False
    assert ids("phone=missing&contact_details=not_confirmed") == {}
    for bad in ("contact_details=maybe", "phone=yes"):
        response = admin.get(f"/api/v1/admin/official-wallets/?{bad}")
        assert (response.status_code, response.json()["error"]["code"]) == (400, "validation_error")


@pytest.mark.parametrize("name", ["da_guntur", "ma_tenali", "va_kolakaluru", "pm_kolakaluru"])
def test_no_other_official_sees_officials_wallets(api, world, name):
    assert api(world.users[name]).get("/api/v1/admin/official-wallets/").status_code == 403
