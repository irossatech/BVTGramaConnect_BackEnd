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

from apps.accounts.models import RoleAssignment, User
from apps.citizens.services import hash_android_id
from apps.notifications.models import Device
from apps.wallet import services
from apps.wallet.models import Referral, Wallet, WalletEntry

from .test_referrals import entries, held_referral, make_citizen, make_due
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
    """va_kolakaluru with a confirmed email, a referral code, the phone ID from the app (#23) and a wallet, as after
    POST /me/contact/verify/ from the app."""
    user = world.users["va_kolakaluru"]
    # Among officials only Distributors earn referral points (BVTGC-258): this Village Admin is also the village's
    # Distributor, which counts whatever other role they hold.
    RoleAssignment.objects.assign(user, "DISTRIBUTOR", world.ref("kolakaluru"))
    User.objects.filter(pk=user.pk).update(referral_code="OFFCODE2", wallet_android_id_hash=hash_android_id("official-own"))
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

def test_a_citizen_with_an_officials_code_gives_the_official_the_distributor_points(api, world, wallet_on, official, mailoutbox):
    done = sign_up(api, world, mailoutbox, "offcode2")
    assert done.status_code == 201, done.json()
    # The citizen's welcome bonus is unchanged (OW10), and confirmed at once since BVTGC-217.
    assert done.json()["account"]["wallet"]["confirmed_points"] == 20
    referral = Referral.objects.get()
    assert (referral.referrer_id, referral.referrer_is_official, referral.reward_multiplier) == (official.pk, True, 1)
    assert referral.reward_points == 100  # DISTRIBUTOR_REFERRAL_POINTS (owner's decision of 2026-12-30)
    # No hold since 2026-12-16: the official's reward is confirmed at sign-up too.
    assert official_entries(official) == [(K.REFERRAL_REWARD, 100, S.CONFIRMED, "")]
    assert held(official) == (0, 100)


def test_a_citizens_code_still_pays_once(world, wallet_on):
    referrer, friend = make_citizen(world, 1, phone="a"), make_citizen(world, 2, phone="b")
    referral = held_referral(friend, referrer)
    assert (referral.referrer_is_official, referral.reward_multiplier) == (False, 1)
    assert entries(referrer) == [(K.REFERRAL_REWARD, 50, S.HELD, "")]


def test_the_reward_follows_the_setting_and_is_fixed_at_the_start(world, wallet_on, official):
    wallet_on.DISTRIBUTOR_REFERRAL_POINTS = 60
    wallet_on.REFERRAL_REWARD_POINTS = 7  # the citizen reward no longer changes a Distributor's (2026-12-30)
    first = held_referral(make_citizen(world, 2, phone="b"), official)
    wallet_on.DISTRIBUTOR_REFERRAL_POINTS = 10
    held_referral(make_citizen(world, 3, phone="c"), official)
    assert sorted(points for _k, points, _s, _r in official_entries(official)) == [10, 60]
    services.decide(first, confirm=True)
    assert held(official) == (10, 60)


def test_after_the_hold_the_officials_points_are_confirmed_and_pushed(
    world, wallet_on, official, outbox, django_capture_on_commit_callbacks
):
    Device.objects.create(user=official, fcm_token="official-phone", platform="android")
    referral = held_referral(make_citizen(world, 2, phone="b"), official)
    make_due(referral)
    with django_capture_on_commit_callbacks(execute=True):
        assert services.decide_due_referrals() == {"confirmed": 1, "rejected": 0}
    assert held(official) == (0, 100)
    sent = {message.token: message for message in outbox}
    assert sent["official-phone"].title == "మీ వాలెట్‌లో 100 పాయింట్లు నిర్ధారించబడ్డాయి."
    assert sent["official-phone"].data["event"] == "points_confirmed"


def test_a_blocked_officials_referrals_are_not_confirmed(world, wallet_on, official):
    referral = held_referral(make_citizen(world, 2, phone="b"), official)
    make_due(referral)
    User.objects.filter(pk=official.pk).update(is_active=False)
    services.decide_due_referrals()
    assert official_entries(official) == [(K.REFERRAL_REWARD, 100, S.CANCELLED, "referrer_blocked")]


def test_officials_have_their_own_monthly_limit(world, wallet_on, official):
    """Lead's decision of 2026-12-12: OFFICIAL_REFERRALS_PER_MONTH, not the citizens' REFERRALS_PER_MONTH."""
    wallet_on.REFERRALS_PER_MONTH = 0
    wallet_on.OFFICIAL_REFERRALS_PER_MONTH = 1
    first = held_referral(make_citizen(world, 2, phone="b"), official)
    second = held_referral(make_citizen(world, 3, phone="c"), official)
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
        make_due(held_referral(make_citizen(world, n, phone=phone), official))
    assert services.decide_due_referrals() == {"confirmed": 2, "rejected": 0}


def test_the_same_phone_rule_applies_to_officials(world, wallet_on, official):
    User.objects.filter(pk=official.pk).update(wallet_android_id_hash=hash_android_id("family"))
    official.refresh_from_db()
    held_referral(make_citizen(world, 2, phone="family"), official)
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
    held_referral(make_citizen(world, 2, phone="b"), official)
    body = api(official).get("/api/v1/wallet/").json()
    assert (body["held_points"], body["confirmed_points"], [row["points"] for row in body["results"]]) == (100, 0, [100])


def test_an_official_has_no_citizen_account_endpoints(api, wallet_on, official):
    response = api(official).get("/api/v1/citizen/account/")
    assert (response.status_code, response.json()["error"]["code"]) == (403, "permission_denied")


def test_app_config_names_the_multiplier(api):
    assert api().get("/api/v1/app-config/").json()["official_referral_multiplier"] == 2


# --- The Super Admin ------------------------------------------------------------------------------------------

def test_the_super_admin_lists_officials_wallets(api, world, wallet_on, official):
    held_referral(make_citizen(world, 2, phone="b"), official)
    body = api(world.users["super"]).get("/api/v1/admin/official-wallets/?q=OFFCODE2").json()
    assert body["count"] == 1
    row = body["results"][0]
    assert {key: row[key] for key in ("id", "referral_code", "held_points", "confirmed_points", "roles", "email_verified")} == {
        "id": str(official.pk), "referral_code": "OFFCODE2", "held_points": 100, "confirmed_points": 0,
        "roles": ["DISTRIBUTOR", "VILLAGE_ADMIN"], "email_verified": True,  # also the Distributor (BVTGC-258)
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
    held_referral(make_citizen(world, 2, phone="b"), official)
    held_referral(make_citizen(world, 4, phone="d"), make_citizen(world, 3, phone="c"))
    admin = api(world.users["super"])
    officials = admin.get("/api/v1/admin/referrals/?referrer_type=official").json()["results"]
    assert len(officials) == 1
    assert (officials[0]["referrer"]["is_official"], officials[0]["reward_multiplier"]) == (True, 1)
    assert officials[0]["points"] == 100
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
    User.objects.filter(pk=official.pk).update(wallet_android_id_hash="")  # confirmed in the console: no phone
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


# --- #23 (2026-12-12): the wallet opens only once the app has sent the official's phone ID -----------------------

ME, DEVICE_ID = "/api/v1/me/", "/api/v1/me/device-id/"


@pytest.fixture
def console_confirmed(world):
    """va_kolakaluru confirmed in the console: a referral code and a wallet, but no phone ID."""
    user = world.users["va_kolakaluru"]
    User.objects.filter(pk=user.pk).update(referral_code="OFFCODE3", wallet_android_id_hash="")
    user.refresh_from_db()
    return user


def test_without_the_phone_the_wallet_and_code_stay_closed(api, world, wallet_on, console_confirmed, mailoutbox):
    client = api(console_confirmed)
    me = client.get(ME).json()
    assert (me["contact_required"], me["wallet"], me["wallet_needs_app"]) == (False, None, True)
    response = client.get("/api/v1/wallet/")
    assert (response.status_code, response.json()["error"]["code"]) == (403, "wallet_needs_app")
    refused = sign_up(api, world, mailoutbox, "offcode3")
    assert (refused.status_code, refused.json()["error"]["code"]) == (400, "referral_not_open")
    assert not Wallet.objects.filter(holder=console_confirmed).exists()


def test_the_app_sends_the_phone_and_the_wallet_opens(api, wallet_on, console_confirmed):
    from apps.audit.models import AuditLog

    response = api(console_confirmed).post(DEVICE_ID, {"android_id": "my-phone-1"}, format="json")
    assert response.status_code == 200, response.json()
    me = response.json()
    assert (me["wallet"]["referral_code"], me["wallet_needs_app"]) == ("OFFCODE3", False)
    console_confirmed.refresh_from_db()
    assert console_confirmed.wallet_android_id_hash == hash_android_id("my-phone-1")
    assert Wallet.objects.filter(holder=console_confirmed).exists()
    assert api(console_confirmed).get("/api/v1/wallet/").status_code == 200
    entry = AuditLog.objects.get(action="user.phone_recorded")
    assert entry.data == {"first": True} and "my-phone-1" not in str(entry.data)


def test_another_phone_replaces_the_id_and_the_same_one_changes_nothing(api, wallet_on, console_confirmed):
    from apps.audit.models import AuditLog

    client = api(console_confirmed)
    client.post(DEVICE_ID, {"android_id": "phone-one"}, format="json")
    client.post(DEVICE_ID, {"android_id": "phone-one"}, format="json")
    client.post(DEVICE_ID, {"android_id": "phone-two"}, format="json")
    console_confirmed.refresh_from_db()
    assert console_confirmed.wallet_android_id_hash == hash_android_id("phone-two")
    # Two records (the first phone, then another); the same ID again wrote none.
    assert sorted(row.data["first"] for row in AuditLog.objects.filter(action="user.phone_recorded")) == [False, True]


def test_a_self_invite_from_the_recorded_phone_earns_nothing(api, world, wallet_on, console_confirmed, mailoutbox):
    RoleAssignment.objects.assign(console_confirmed, "DISTRIBUTOR", world.ref("kolakaluru"))  # one who earns (BVTGC-258)
    api(console_confirmed).post(DEVICE_ID, {"android_id": "phone-b"}, format="json")
    done = sign_up(api, world, mailoutbox, "offcode3", android_id="phone-b")
    assert done.status_code == 201, done.json()
    assert official_entries(console_confirmed) == [(K.REFERRAL_REWARD, 100, S.CANCELLED, "same_phone")]


def test_it_is_open_before_the_email_is_confirmed(api, world, wallet_on):
    user = world.users["va_kolakaluru"]
    User.objects.filter(pk=user.pk).update(email_verified_at=None)
    response = api(user).post(DEVICE_ID, {"android_id": "phone-early"}, format="json", HTTP_X_APP_VERSION="1.0.0+40")
    assert response.status_code == 200, response.json()
    assert (response.json()["contact_required"], response.json()["wallet"], response.json()["wallet_needs_app"]) == (True, None, False)
    assert not Wallet.objects.filter(holder=user).exists()  # the wallet waits for the confirmed email


def test_the_console_cannot_send_it_and_an_empty_id_is_refused(api, world, wallet_on, console_confirmed):
    from conftest import console_client_for

    response = console_client_for(world.users["super"]).post(DEVICE_ID, {"android_id": "browser"}, format="json")
    assert (response.status_code, response.json()["error"]["code"]) == (403, "permission_denied")
    response = api(console_confirmed).post(DEVICE_ID, {"android_id": "   "}, format="json")
    assert (response.status_code, response.json()["error"]["code"]) == (400, "validation_error")


def test_ten_a_day(api, wallet_on, console_confirmed):
    client = api(console_confirmed)
    for n in range(10):
        assert client.post(DEVICE_ID, {"android_id": f"p{n}"}, format="json").status_code == 200
    response = client.post(DEVICE_ID, {"android_id": "p10"}, format="json")
    assert (response.status_code, response.json()["error"]["code"]) == (429, "throttled")


def test_an_old_build_does_not_reach_an_unconfirmed_wallet(api, world, wallet_on, settings):
    """Build 37 is let through the email step (2026-12-12); the wallet still is not."""
    settings.OFFICIAL_CONTACT_MIN_BUILD = 38
    user = world.users["va_kolakaluru"]
    User.objects.filter(pk=user.pk).update(email_verified_at=None, referral_code="OLDBUILD", wallet_android_id_hash="x")
    response = api(user).get("/api/v1/wallet/", HTTP_X_APP_VERSION="1.0.0+37")
    assert (response.status_code, response.json()["error"]["code"]) == (403, "contact_details_required")
    assert not Wallet.objects.filter(holder=user).exists()


# --- The Distributor's points as a console setting (owner's decision of 2026-12-30; was a multiplier) -------------

def test_the_super_admin_changes_the_points_for_new_referrals_only(api, world, wallet_on, official):
    before = held_referral(make_citizen(world, 2, phone="b"), official)
    admin = api(world.users["super"])
    saved = admin.patch("/api/v1/admin/settings/", {"distributor_referral_points": 30}, format="json")
    assert saved.status_code == 200 and saved.json()["distributor_referral_points"] == 30
    after = held_referral(make_citizen(world, 3, phone="c"), official)
    before.refresh_from_db()
    assert (before.reward_points, after.reward_points) == (100, 30)
    assert sorted(points for _k, points, _s, _r in official_entries(official)) == [30, 100]  # 100 kept; 30 for the new
    assert api().get("/api/v1/app-config/").json()["distributor_referral_points"] == 30


def test_the_old_multiplier_is_still_saved_and_sent_but_pays_nothing(api, world, wallet_on, official):
    admin = api(world.users["super"])
    saved = admin.patch("/api/v1/admin/settings/", {"official_referral_multiplier": 3}, format="json")
    assert saved.status_code == 200 and saved.json()["official_referral_multiplier"] == 3
    assert api().get("/api/v1/app-config/").json()["official_referral_multiplier"] == 3  # older apps read it
    held_referral(make_citizen(world, 2, phone="b"), official)
    assert official_entries(official) == [(K.REFERRAL_REWARD, 100, S.HELD, "")]
