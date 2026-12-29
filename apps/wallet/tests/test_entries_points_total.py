"""Total points in the console's wallet entries (console review item 6, 2026-12-29).

GET /admin/wallet/entries/ returns `points_total` next to `count`: the sum of `points` over every filtered entry, not
only the page shown; `account_id` and the other filters narrow it.
"""

import pytest

from apps.wallet.models import WalletEntry

from .test_admin_wallet import ENTRIES, admin, make_citizen, wallet_on  # noqa: F401  (fixtures)

pytestmark = pytest.mark.django_db


def entry(account, points, kind=WalletEntry.Kind.WELCOME_BONUS, status=WalletEntry.Status.CONFIRMED, key=""):
    return WalletEntry.objects.create(
        wallet=account.user.wallet, points=points, kind=kind, status=status,
        idempotency_key=key or f"t:{account.pk}:{points}:{kind}:{status}",
    )


@pytest.fixture
def two(world, wallet_on):
    first, second = make_citizen(world, 1), make_citizen(world, 2)
    entry(first, 50)
    entry(first, 20, kind=WalletEntry.Kind.ADJUSTMENT)
    entry(first, -5, kind=WalletEntry.Kind.ADJUSTMENT, key="minus")
    entry(second, 100)
    entry(second, 30, status=WalletEntry.Status.HELD)
    return first, second


def total(client, query=""):
    response = client.get(ENTRIES + query)
    assert response.status_code == 200, response.content
    return response.json()


def test_total_over_every_entry(admin, two):
    data = total(admin, "?page_size=2")
    assert data["count"] == 5 and len(data["results"]) == 2
    assert data["points_total"] == 50 + 20 - 5 + 100 + 30  # all pages, not only the 2 rows shown


def test_total_follows_filters(admin, two):
    first, second = two
    assert total(admin, f"?account_id={first.pk}")["points_total"] == 65
    assert total(admin, f"?account_id={second.pk}&status=CONFIRMED")["points_total"] == 100
    assert total(admin, "?kind=ADJUSTMENT")["points_total"] == 15


def test_total_is_zero_when_nothing_matches(admin, world, wallet_on):
    assert total(admin)["points_total"] == 0
