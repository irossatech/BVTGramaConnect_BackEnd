"""Referral points among officials go only to Distributors (BVTGC-258; contract section 21, "Officials' wallets"):
a Distributor earns official_referral_multiplier x referral_reward_points; any other official's referral is still
recorded and the friend still gets the welcome bonus, but the official gets no reward entry and "My referrals" shows
0. A citizen who refers a friend earns as before. "Distributor" is an active Distributor assignment, whatever other
role the person holds."""

from __future__ import annotations

import pytest

from apps.accounts.models import RoleAssignment, User
from apps.citizens.services import hash_android_id
from apps.wallet import services
from apps.wallet.models import Referral, Wallet, WalletEntry
from conftest import make_official

from .test_referrals import make_citizen

pytestmark = pytest.mark.django_db

K, S = WalletEntry.Kind, WalletEntry.Status
MINE = "/api/v1/wallet/referrals/"


@pytest.fixture(autouse=True)
def wallet_on(settings):
    settings.WALLET_ENABLED = True
    settings.WALLET_PILOT_MANDALS = []
    return settings


def with_wallet(user, code: str):
    User.objects.filter(pk=user.pk).update(referral_code=code, wallet_android_id_hash=hash_android_id(f"own-{code}"))
    user.refresh_from_db()
    Wallet.objects.get_or_create(holder=user)
    return user


def reward_entries(user) -> list:
    return list(WalletEntry.objects.filter(wallet__holder=user, kind=K.REFERRAL_REWARD).values_list("points", "status"))


@pytest.mark.parametrize("who", ["super", "da_guntur", "ma_tenali", "va_kolakaluru", "pm_kolakaluru"])
def test_any_other_official_earns_nothing_but_the_friend_gets_the_welcome_bonus(world, who):
    official = with_wallet(world.users[who], f"OFF{who[:5].upper()}")
    friend = make_citizen(world, 1, phone="friend")
    referral = services.start_referral(friend, official)
    assert reward_entries(official) == []
    assert (referral.referrer_is_official, referral.reward_multiplier, referral.status) == (
        True, 0, Referral.Status.CONFIRMED,  # still recorded
    )
    welcome = WalletEntry.objects.get(wallet__holder=friend.user, kind=K.WELCOME_BONUS)
    assert (welcome.points, welcome.status) == (20, S.CONFIRMED)


def test_my_referrals_shows_0_points_for_an_admin(api, world):
    official = with_wallet(world.users["va_kolakaluru"], "OFFVA001")
    services.start_referral(make_citizen(world, 1, phone="friend"), official)
    (row,) = api(official).get(MINE).json()["results"]
    assert row["points"] == 0


def test_a_distributor_earns_the_distributor_points(world):
    distributor = with_wallet(make_official(world, "dist_kolakaluru", "DISTRIBUTOR", "kolakaluru", "9000011111"), "DIST0001")
    referral = services.start_referral(make_citizen(world, 1, phone="friend"), distributor)
    assert reward_entries(distributor) == [(100, S.CONFIRMED)]  # DISTRIBUTOR_REFERRAL_POINTS, 100 by default
    assert (referral.reward_multiplier, referral.reward_points) == (1, 100)  # 1: no "x 2" in the lists (2026-12-30)


def test_an_admin_who_is_also_a_distributor_earns(world):
    official = world.users["va_kolakaluru"]
    RoleAssignment.objects.assign(official, "DISTRIBUTOR", world.ref("kolakaluru"))
    with_wallet(official, "BOTH0001")
    services.start_referral(make_citizen(world, 1, phone="friend"), official)
    assert reward_entries(official) == [(100, S.CONFIRMED)]


def test_a_switched_off_distributor_role_no_longer_earns(world):
    distributor = with_wallet(make_official(world, "dist_kolakaluru", "DISTRIBUTOR", "kolakaluru", "9000011111"), "DIST0002")
    RoleAssignment.objects.filter(user=distributor).update(is_active=False)
    from apps.accounts import authz

    authz.forget(distributor)
    services.start_referral(make_citizen(world, 1, phone="friend"), distributor)
    assert reward_entries(distributor) == []


def test_a_citizen_who_refers_a_friend_earns_as_before(world):
    inviter = make_citizen(world, 1, phone="inviter")
    services.start_referral(make_citizen(world, 2, phone="friend"), inviter)
    assert reward_entries(inviter.user) == [(50, S.CONFIRMED)]


def test_points_already_earned_stay(world):
    official = with_wallet(world.users["va_kolakaluru"], "OFFOLD01")
    Wallet.objects.filter(holder=official).update(confirmed_points=100)
    services.start_referral(make_citizen(world, 1, phone="friend"), official)
    assert Wallet.objects.get(holder=official).confirmed_points == 100
