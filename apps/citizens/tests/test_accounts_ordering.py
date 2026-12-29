"""Sorting citizen accounts (console review item 6, 2026-12-29): "top inviters" and "gone quiet".

GET /admin/citizen-accounts/ takes ordering=-created_at (the default), -confirmed_points or last_active_at. The
expected order is worked out here from the values, not by calling the code under test.
"""

from datetime import timedelta

import pytest
from django.utils import timezone

from apps.citizens.models import CitizenAccount
from apps.wallet.models import Wallet

from .test_admin_accounts import BASE, admin, make_citizen, wallet_on  # noqa: F401  (fixtures)

pytestmark = pytest.mark.django_db


@pytest.fixture
def four(world, wallet_on):
    """name -> (confirmed points, days since last active or None, days since sign-up)."""
    plan = {"A": (10, 1, 4), "B": (300, None, 3), "C": (0, 30, 2), "D": (75, 5, 1)}
    now = timezone.now()
    for n, (name, (points, active, created)) in enumerate(plan.items(), start=1):
        account = make_citizen(world, n, name=name)
        Wallet.objects.filter(holder=account.user).update(confirmed_points=points)
        CitizenAccount.objects.filter(pk=account.pk).update(
            last_active_at=None if active is None else now - timedelta(days=active),
            created_at=now - timedelta(days=created),
        )
    return plan


def names(client, query=""):
    response = client.get(BASE + query)
    assert response.status_code == 200, response.content
    return [row["name"] for row in response.json()["results"]]


def test_default_is_newest_first(admin, four):
    assert names(admin) == sorted(four, key=lambda n: four[n][2])
    assert names(admin, "?ordering=-created_at") == names(admin)


def test_top_points_first(admin, four):
    assert names(admin, "?ordering=-confirmed_points") == sorted(four, key=lambda n: -four[n][0])


def test_gone_quiet_first(admin, four):
    # Never active is the quietest, then the longest since last active.
    expected = sorted(four, key=lambda n: (four[n][1] is not None, -(four[n][1] or 0)))
    assert names(admin, "?ordering=last_active_at") == expected


@pytest.mark.parametrize("bad", ["name", "-referrals_count", "confirmed_points"])
def test_unknown_ordering_is_a_400(admin, four, bad):
    response = admin.get(BASE + f"?ordering={bad}")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "validation_error"
