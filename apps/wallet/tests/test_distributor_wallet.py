"""A Distributor's wallet opens when the role is given; their referrals wait for the phone (owner, 2026-12-17,
BVTGC-232, option 2).

Until the Distributor's first Android login records the phone ID, the same-phone rule cannot run, so a referral made
with their code stays PENDING and the reward HELD. When the phone is recorded: the same phone as the new citizen's
sign-up phone cancels the reward (same_phone), as at sign-up; otherwise the usual checks decide it.
"""

from __future__ import annotations

import pytest

from apps.accounts import contact
from apps.accounts.models import RoleAssignment, User
from apps.audit.models import AuditLog
from apps.citizens.models import CitizenAccount
from apps.wallet import services
from apps.wallet.models import Referral, Wallet, WalletEntry
from conftest import TEST_PASSWORD, make_official
from conftest import contact as contact_fields

from .test_official_wallet import sign_up
from .test_referrals import make_citizen

pytestmark = pytest.mark.django_db

USERS = "/api/v1/users/"
K, S = WalletEntry.Kind, WalletEntry.Status


@pytest.fixture
def wallet_on(settings):
    settings.WALLET_ENABLED = True
    settings.WALLET_PILOT_MANDALS = []
    return settings


def add_distributor(api, world, username="dist.new") -> User:
    body = {"name": "రమేష్", "username": username, **contact_fields(username), "role": "DISTRIBUTOR",
            "area": world.area_json("kolakaluru"), "current_password": TEST_PASSWORD}
    response = api(world.users["super"]).post(USERS, body, format="json")
    assert response.status_code == 201, response.json()
    return User.objects.get(username=username)


def reward(user) -> tuple:
    return tuple(
        WalletEntry.objects.filter(wallet__holder=user, kind=K.REFERRAL_REWARD).values_list("points", "status", "reason_key")
    )


def cache(user) -> tuple[int, int]:
    wallet = Wallet.objects.get(holder=user)
    return wallet.held_points, wallet.confirmed_points


# --- The wallet opens with the role ------------------------------------------------------------------------------

def test_a_new_distributor_has_a_code_and_a_wallet_at_once(api, world, wallet_on):
    d = add_distributor(api, world)
    assert d.contact_required  # the email step is still asked at first login
    assert d.referral_code and Wallet.objects.filter(holder=d).exists()
    assert contact.wallet_open(d) and not contact.wallet_needs_app(d)
    assert AuditLog.objects.filter(action="wallet.opened", data__by="role").count() == 1


def test_me_shows_the_wallet_before_any_email_code_or_phone(api, world, wallet_on):
    d = add_distributor(api, world)
    data = api(d).get("/api/v1/me/").json()
    assert data["wallet"]["referral_code"] == d.referral_code
    assert data["wallet_needs_app"] is False


def test_the_wallet_answers_before_the_email_step(api, world, wallet_on):
    d = add_distributor(api, world)
    User.objects.filter(pk=d.pk).update(must_change_password=False)
    d.refresh_from_db()
    response = api(d).get("/api/v1/wallet/")
    assert response.status_code == 200, response.content[:200]
    assert response.json()["confirmed_points"] == 0


def test_giving_the_role_to_an_official_opens_their_wallet(api, world, wallet_on):
    target = make_official(world, "plain_official", "PANCHAYAT_MEMBER", "kolakaluru", "9000066666")
    assert not target.referral_code and not contact.wallet_open(target)
    body = {"role": "DISTRIBUTOR", "area": world.area_json("kolakaluru")}
    assert api(world.users["super"]).post(f"{USERS}{target.id}/role-assignments/", body, format="json").status_code == 201
    target.refresh_from_db()
    assert target.referral_code and contact.wallet_open(target)


def test_an_existing_code_is_kept(api, world, wallet_on):
    target = make_official(world, "has_code", "PANCHAYAT_MEMBER", "kolakaluru", "9000066667")
    User.objects.filter(pk=target.pk).update(referral_code="KEEPME12")
    body = {"role": "DISTRIBUTOR", "area": world.area_json("kolakaluru")}
    api(world.users["super"]).post(f"{USERS}{target.id}/role-assignments/", body, format="json")
    target.refresh_from_db()
    assert target.referral_code == "KEEPME12"


def test_a_village_admin_created_the_same_way_has_no_wallet(api, world, wallet_on):
    body = {"name": "సీత", "username": "va.new", **contact_fields("va.new"), "role": "VILLAGE_ADMIN",
            "area": world.area_json("nandivelugu"), "current_password": TEST_PASSWORD}
    assert api(world.users["super"]).post(USERS, body, format="json").status_code == 201
    user = User.objects.get(username="va.new")
    assert not user.referral_code and not Wallet.objects.filter(holder=user).exists()
    assert not contact.wallet_open(user)


def test_a_removed_role_closes_the_wallet_again(api, world, wallet_on):
    d = add_distributor(api, world)
    RoleAssignment.objects.filter(user=d).delete()
    assert not contact.wallet_open(d)  # back to the officials' rule: email and phone first


def test_the_official_wallets_list_shows_the_new_distributor(api, world, wallet_on):
    d = add_distributor(api, world)
    rows = api(world.users["super"]).get("/api/v1/admin/official-wallets/?page_size=100").json()["results"]
    (row,) = [r for r in rows if r.get("id") == str(d.pk) or r.get("user", {}).get("id") == str(d.pk)]
    assert d.referral_code in str(row)


# --- Referrals wait for the phone ---------------------------------------------------------------------------------

@pytest.fixture
def waiting(api, world, wallet_on, mailoutbox):
    """A Distributor without a phone ID; a citizen signs up with their code on phone-b."""
    d = add_distributor(api, world)
    done = sign_up(api, world, mailoutbox, d.referral_code)
    assert done.status_code == 201, done.json()
    assert done.json()["account"]["wallet"]["confirmed_points"] == 20  # the friend's welcome bonus as always
    return d


def test_the_reward_is_held_and_the_referral_pending(waiting):
    referral = Referral.objects.get(referrer=waiting)
    assert referral.status == Referral.Status.PENDING
    assert reward(waiting) == ((100, S.HELD, ""),)  # 50 x the officials' multiplier 2
    assert cache(waiting) == (100, 0)


def test_the_hourly_job_leaves_it(waiting):
    assert services.decide_due_referrals() == {"confirmed": 0, "rejected": 0}
    assert Referral.objects.get(referrer=waiting).status == Referral.Status.PENDING


def test_another_phone_pays_at_the_first_android_login(waiting):
    contact.record_phone(waiting, "distributors-own-phone")
    assert Referral.objects.get(referrer=waiting).status == Referral.Status.CONFIRMED
    assert reward(waiting) == ((100, S.CONFIRMED, ""),)
    assert cache(waiting) == (0, 100)


def test_the_same_phone_pays_nothing(waiting):
    contact.record_phone(waiting, "phone-b")  # the phone the friend signed up on
    assert reward(waiting) == ((100, S.CANCELLED, "same_phone"),)
    assert cache(waiting) == (0, 0)
    # The friend keeps the welcome bonus, as with a same-phone referral at sign-up.
    friend = CitizenAccount.objects.get(referral__referrer=waiting)
    assert cache(friend.user) == (0, 20)


def test_a_blocked_distributor_is_rejected_when_the_phone_arrives(waiting):
    User.objects.filter(pk=waiting.pk).update(is_active=False)
    waiting.refresh_from_db()
    contact.record_phone(waiting, "distributors-own-phone")
    referral = Referral.objects.get(referrer=waiting)
    assert (referral.status, referral.reason_key) == (Referral.Status.REJECTED, "referrer_blocked")
    assert cache(waiting) == (0, 0)


def test_a_second_phone_changes_nothing_more(waiting):
    contact.record_phone(waiting, "distributors-own-phone")
    contact.record_phone(waiting, "phone-b")  # a later phone: already decided
    assert reward(waiting) == ((100, S.CONFIRMED, ""),)


def test_the_phone_endpoint_decides_them(api, waiting):
    User.objects.filter(pk=waiting.pk).update(must_change_password=False)  # changed at first login, as in the app
    waiting.refresh_from_db()
    response =api(waiting).post("/api/v1/me/device-id/", {"android_id": "distributors-own-phone"}, format="json")
    assert response.status_code in (200, 204), response.content[:200]
    assert Referral.objects.get(referrer=waiting).status == Referral.Status.CONFIRMED


def test_a_distributor_with_a_phone_is_decided_at_sign_up(api, world, wallet_on, mailoutbox):
    d = add_distributor(api, world)
    contact.record_phone(d, "distributors-own-phone")
    assert sign_up(api, world, mailoutbox, d.referral_code).status_code == 201
    assert Referral.objects.get(referrer=d).status == Referral.Status.CONFIRMED
    assert cache(d) == (0, 100)


def test_citizen_inviters_are_unchanged(world, wallet_on):
    referrer, friend = make_citizen(world, 1, phone="a"), make_citizen(world, 2, phone="b")
    assert services.start_referral(friend, referrer).status == Referral.Status.CONFIRMED
