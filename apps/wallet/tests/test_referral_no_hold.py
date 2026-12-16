"""No hold for the inviter (lead's decision of 2026-12-16): a referral is decided at sign-up and the inviter's
reward, a citizen's or an official's, is confirmed at once, like the new citizen's welcome bonus. The checks that
still mean something at sign-up apply: the monthly limit, a blocked inviter, the same-phone rule. The settings
referral_hold_days and referral_active_days are gone. Contract section 21.
"""

from __future__ import annotations

import pytest
from django.conf import settings as django_settings

from apps.audit.models import AuditLog
from apps.notifications.models import Device
from apps.wallet import services
from apps.wallet.models import Referral, Wallet, WalletEntry

from .test_official_wallet import official, sign_up  # noqa: F401  (fixture)
from .test_referrals import entries, make_citizen
from .test_wallet_settings import outbox  # noqa: F401  (fixture)

pytestmark = pytest.mark.django_db

K, S = WalletEntry.Kind, WalletEntry.Status


@pytest.fixture
def wallet_on(settings):
    settings.WALLET_ENABLED = True
    settings.WALLET_PILOT_MANDALS = []
    return settings


def cache(user) -> tuple[int, int]:
    wallet = Wallet.objects.get(holder=user)
    return wallet.held_points, wallet.confirmed_points


def test_the_hold_settings_are_gone():
    assert not hasattr(django_settings, "REFERRAL_HOLD_DAYS")
    assert not hasattr(django_settings, "REFERRAL_ACTIVE_DAYS")


def test_a_citizen_inviter_is_paid_at_once(world, wallet_on):
    referrer, friend = make_citizen(world, 1, phone="a"), make_citizen(world, 2, phone="b")
    referral = services.start_referral(friend, referrer)
    assert entries(referrer) == [(K.REFERRAL_REWARD, 50, S.CONFIRMED, "")]
    assert cache(referrer.user) == (0, 50)
    assert (referral.status, referral.decided_by_id, referral.reason_key) == (Referral.Status.CONFIRMED, None, "")
    assert referral.decided_at is not None
    assert AuditLog.objects.filter(action="referral.confirmed").count() == 1
    assert services.decide_due_referrals() == {"confirmed": 0, "rejected": 0}  # nothing left for the hourly job


def test_an_official_inviter_is_paid_at_once_through_sign_up(api, world, wallet_on, official, mailoutbox):
    done = sign_up(api, world, mailoutbox, "offcode2")
    assert done.status_code == 201, done.json()
    assert done.json()["account"]["wallet"]["confirmed_points"] == 20  # the friend's welcome bonus, as before
    assert list(WalletEntry.objects.filter(wallet__holder=official).values_list("kind", "points", "status")) == [
        (K.REFERRAL_REWARD, 100, S.CONFIRMED)  # twice the reward, OFFICIAL_REFERRAL_MULTIPLIER
    ]
    assert cache(official) == (0, 100)
    assert Referral.objects.get().status == Referral.Status.CONFIRMED


def test_the_inviter_gets_one_push(world, wallet_on, outbox, django_capture_on_commit_callbacks):
    referrer = make_citizen(world, 1, phone="a")
    Device.objects.create(user=referrer.user, fcm_token="inviter-phone", platform="android")
    with django_capture_on_commit_callbacks(execute=True):
        services.start_referral(make_citizen(world, 2, phone="b"), referrer)
    events = [message.data["event"] for message in outbox if message.token == "inviter-phone"]
    assert events == ["referral_joined"]


def test_past_the_monthly_limit_the_reward_is_not_paid_and_the_inviter_hears_why(
    world, wallet_on, outbox, django_capture_on_commit_callbacks
):
    wallet_on.REFERRALS_PER_MONTH = 1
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


def test_a_blocked_inviter_is_not_paid(world, wallet_on, official):
    official.is_active = False
    official.save(update_fields=["is_active"])
    referral = services.start_referral(make_citizen(world, 2, phone="b"), official)
    assert (referral.status, referral.reason_key) == (Referral.Status.REJECTED, "referrer_blocked")
    assert cache(official) == (0, 0)


def test_the_same_phone_rule_still_applies(world, wallet_on):
    referrer, friend = make_citizen(world, 1, phone="same"), make_citizen(world, 2, phone="same")
    services.start_referral(friend, referrer)
    assert entries(referrer) == [(K.REFERRAL_REWARD, 50, S.CANCELLED, "same_phone")]
    assert cache(referrer.user) == (0, 0)
