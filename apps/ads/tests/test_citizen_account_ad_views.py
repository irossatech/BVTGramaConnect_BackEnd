"""Ad views counted once per citizen wallet account (2026-12-18, BACKEND-CHANGES item 4).

With the wallet login on the call, a citizen counts once per ad whatever the phone; without it, the install rule of
BVTGC-220 stays. A phone counted before the citizen signed in is not counted again for that account.
"""

from __future__ import annotations

import pytest
from django.core.cache import caches

from apps.accounts.models import User
from apps.accounts.tokens import issue_tokens
from apps.ads.models import Ad, AdView
from apps.wallet.tests.test_referrals import make_citizen

from .test_ad_views import make_ad, phone, view

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def fresh_throttle():
    caches["throttle"].clear()
    yield
    caches["throttle"].clear()


def signed_in(world, n: int, account) -> object:
    """Install n with the citizen's wallet login, as the app sends it."""
    client = phone(world, n)
    client.credentials(HTTP_X_CITIZEN_TOKEN=f"tok-{n}", HTTP_AUTHORIZATION=f"Bearer {issue_tokens(account.user)['access']}")
    return client


def views(ad) -> int:
    return Ad.objects.get(pk=ad.pk).views


def test_one_account_on_two_installs_counts_once(world):
    ad, account = make_ad(world), make_citizen(world, 1, phone="a")
    assert view(signed_in(world, 1, account), ad).json()["counted"] is True
    assert view(signed_in(world, 2, account), ad).json()["counted"] is False
    assert views(ad) == 1
    row = AdView.objects.get(ad=ad)
    assert (row.citizen_account_id, row.device_id, row.user_id) == (account.pk, None, None)


def test_two_accounts_on_one_phone_count_twice(world):
    ad = make_ad(world)
    first, second = make_citizen(world, 1, phone="a"), make_citizen(world, 2, phone="a")
    client = signed_in(world, 1, first)
    assert view(client, ad).json()["counted"] is True
    client.credentials(HTTP_X_CITIZEN_TOKEN="tok-1", HTTP_AUTHORIZATION=f"Bearer {issue_tokens(second.user)['access']}")
    assert view(client, ad).json()["counted"] is True
    assert views(ad) == 2


def test_without_a_login_the_install_rule_stays(world):
    ad = make_ad(world)
    client = phone(world, 1)
    assert view(client, ad).json()["counted"] is True
    assert view(client, ad).json()["counted"] is False
    assert view(phone(world, 2), ad).json()["counted"] is True
    assert views(ad) == 2


def test_a_phone_counted_before_the_sign_in_is_not_counted_again(world):
    ad, account = make_ad(world), make_citizen(world, 1, phone="a")
    client = phone(world, 1)
    assert view(client, ad).json()["counted"] is True  # before signing in
    client.credentials(HTTP_X_CITIZEN_TOKEN="tok-1", HTTP_AUTHORIZATION=f"Bearer {issue_tokens(account.user)['access']}")
    assert view(client, ad).json()["counted"] is False
    assert views(ad) == 1


def test_a_blocked_account_counts_as_the_install(world):
    ad, account = make_ad(world), make_citizen(world, 1, phone="a")
    client = signed_in(world, 1, account)
    User.objects.filter(pk=account.user_id).update(is_active=False)
    # A blocked login next to the install token is ignored, as a stale one is: the install counts.
    assert view(client, ad).json()["counted"] is True
    row = AdView.objects.get(ad=ad)
    assert (row.device_id is not None, row.citizen_account_id) == (True, None)
