"""No hold for the inviter (lead's decision of 2026-12-16): with referral_hold_days 0, the default, a referral is
decided at sign-up and the inviter's reward, a citizen's or an official's, is confirmed at once, like the new
citizen's welcome bonus. The checks that still mean something at sign-up apply: the monthly limit, a blocked
inviter, the same-phone rule. Contract section 21, "Settings".
"""

from __future__ import annotations

import pytest

from apps.audit.models import AuditLog
from apps.notifications.models import Device
from apps.wallet import services
from apps.wallet.models import Referral, Wallet, WalletEntry

from .test_official_wallet import official, sign_up  # noqa: F401  (fixture)
from .test_referrals import entries, make_citizen
from .test_wallet_settings import SETTINGS, admin, outbox  # noqa: F401  (fixtures)

pytestmark = pytest.mark.django_db

K, S = WalletEntry.Kind, WalletEntry.Status


@pytest.fixture
def no_hold(settings):
    settings.WALLET_ENABLED = True
    settings.WALLET_PILOT_MANDALS = []
    settings.REFERRAL_HOLD_DAYS = 0
    settings.REFERRAL_ACTIVE_DAYS = 0
    return settings


def cache(user) -> tuple[int, int]:
    wallet = Wallet.objects.get(holder=user)
    return wallet.held_points, wallet.confirmed_points


def test_the_default_is_no_hold():
    import importlib.util

    import grama.settings as base

    source = importlib.util.find_spec("grama.settings").origin
    text = open(source, encoding="utf-8").read()
    assert 'env.int("REFERRAL_HOLD_DAYS", default=0)' in text and 'env.int("REFERRAL_ACTIVE_DAYS", default=0)' in text
    assert base.REFERRAL_ACTIVE_DAYS <= base.REFERRAL_HOLD_DAYS


def test_a_citizen_inviter_is_paid_at_once(world, no_hold):
    referrer, friend = make_citizen(world, 1, phone="a"), make_citizen(world, 2, phone="b")
    referral = services.start_referral(friend, referrer)
    assert entries(referrer) == [(K.REFERRAL_REWARD, 50, S.CONFIRMED, "")]
    assert cache(referrer.user) == (0, 50)
    assert (referral.status, referral.decided_by_id, referral.reason_key) == (Referral.Status.CONFIRMED, None, "")
    assert referral.decided_at is not None
    assert AuditLog.objects.filter(action="referral.confirmed").count() == 1
    assert services.decide_due_referrals() == {"confirmed": 0, "rejected": 0}  # nothing left for the hourly job


def test_an_official_inviter_is_paid_at_once_through_sign_up(api, world, no_hold, official, mailoutbox):
    done = sign_up(api, world, mailoutbox, "offcode2")
    assert done.status_code == 201, done.json()
    assert done.json()["account"]["wallet"]["confirmed_points"] == 20  # the friend's welcome bonus, as before
    assert list(WalletEntry.objects.filter(wallet__holder=official).values_list("kind", "points", "status")) == [
        (K.REFERRAL_REWARD, 100, S.CONFIRMED)  # twice the reward, OFFICIAL_REFERRAL_MULTIPLIER
    ]
    assert cache(official) == (0, 100)
    assert Referral.objects.get().status == Referral.Status.CONFIRMED


def test_the_inviter_gets_one_push(world, no_hold, outbox, django_capture_on_commit_callbacks):
    referrer = make_citizen(world, 1, phone="a")
    Device.objects.create(user=referrer.user, fcm_token="inviter-phone", platform="android")
    with django_capture_on_commit_callbacks(execute=True):
        services.start_referral(make_citizen(world, 2, phone="b"), referrer)
    events = [message.data["event"] for message in outbox if message.token == "inviter-phone"]
    assert events == ["referral_joined"]


def test_past_the_monthly_limit_the_reward_is_not_paid_and_the_inviter_hears_why(
    world, no_hold, outbox, django_capture_on_commit_callbacks
):
    no_hold.REFERRALS_PER_MONTH = 1
    referrer = make_citizen(world, 1, phone="a")
    Device.objects.create(user=referrer.user, fcm_token="inviter-phone", platform="android")
    services.start_referral(make_citizen(world, 2, phone="b"), referrer)
    with django_capture_on_commit_callbacks(execute=True):
        second = services.start_referral(make_citizen(world, 3, phone="c"), referrer)
    assert (second.status, second.reason_key) == (Referral.Status.REJECTED, "monthly_limit")
    assert sorted(entries(referrer)) == [
        (K.REFERRAL_REWARD, 50, S.CANCELLED, "monthly_limit"), (K.REFERRAL_REWARD, 50, S.CONFIRMED, ""),
    ]
    assert cache(referrer.user) == (0, 50)
    events = [message.data["event"] for message in outbox if message.token == "inviter-phone"]
    assert events == ["referral_joined", "points_not_confirmed"]


def test_a_blocked_inviter_is_not_paid(world, no_hold, official):
    official.is_active = False
    official.save(update_fields=["is_active"])
    referral = services.start_referral(make_citizen(world, 2, phone="b"), official)
    assert (referral.status, referral.reason_key) == (Referral.Status.REJECTED, "referrer_blocked")
    assert cache(official) == (0, 0)


def test_the_same_phone_rule_still_applies(world, no_hold):
    referrer, friend = make_citizen(world, 1, phone="same"), make_citizen(world, 2, phone="same")
    services.start_referral(friend, referrer)
    assert entries(referrer) == [(K.REFERRAL_REWARD, 50, S.CANCELLED, "same_phone")]
    assert cache(referrer.user) == (0, 0)


def test_a_hold_set_later_holds_again(world, no_hold):
    no_hold.REFERRAL_HOLD_DAYS = 3
    referrer = make_citizen(world, 1, phone="a")
    referral = services.start_referral(make_citizen(world, 2, phone="b"), referrer)
    assert referral.status == Referral.Status.PENDING
    assert entries(referrer) == [(K.REFERRAL_REWARD, 50, S.HELD, "")]


def test_the_super_admin_may_set_no_hold(admin):
    response = admin.patch(SETTINGS, {"referral_hold_days": 0, "referral_active_days": 0}, format="json")
    assert response.status_code == 200, response.json()
    body = admin.get(SETTINGS).json()
    assert (body["referral_hold_days"], body["referral_active_days"]) == (0, 0)
    # Active days need a hold to count in.
    refused = admin.patch(SETTINGS, {"referral_active_days": 1}, format="json")
    assert refused.status_code == 400
