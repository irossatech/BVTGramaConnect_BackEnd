"""Important numbers that need a check (console review item 4, 2026-12-29).

?needs_recheck=1 lists only numbers never verified or verified more than CONTACTS_VERIFY_DAYS ago, the same rule as
each row's `needs_recheck`; `recheck_count` counts them with every other filter applied. Area scoping holds.
"""

from datetime import timedelta

import pytest
from django.utils import timezone

from .conftest import ADMIN_URL

pytestmark = pytest.mark.django_db


@pytest.fixture
def numbers(world, number, settings):
    settings.CONTACTS_VERIFY_DAYS = 180
    now = timezone.now()
    return {
        "kolakaluru_never": number("kolakaluru", name="Never checked", phone="08644222301"),
        "kolakaluru_old": number("kolakaluru", name="Checked long ago", phone="08644222302",
                                 verified_at=now - timedelta(days=200)),
        "kolakaluru_fresh": number("kolakaluru", name="Checked lately", phone="08644222303",
                                   verified_at=now - timedelta(days=10)),
        "kaza_never": number("kaza", name="Kaza office", phone="08644222304"),
        "nidamanuru_never": number("nidamanuru", name="Krishna office", phone="08644222305"),
    }


def listed(client, query=""):
    response = client.get(ADMIN_URL + query)
    assert response.status_code == 200, response.content
    data = response.json()
    return {row["name"] for row in data["results"]}, data


def test_filter_lists_only_numbers_that_need_a_check(api, world, numbers):
    names, data = listed(api(world.users["super"]), "?needs_recheck=1&page_size=100")
    assert names == {"Never checked", "Checked long ago", "Kaza office", "Krishna office"}
    assert all(row["needs_recheck"] for row in data["results"])
    assert data["recheck_count"] == data["count"] == 4


def test_count_without_the_filter(api, world, numbers):
    names, data = listed(api(world.users["super"]), "?page_size=100")
    assert len(names) == 5
    assert data["recheck_count"] == 4


def test_count_follows_other_filters(api, world, numbers):
    _names, data = listed(api(world.users["super"]), "?q=checked")
    assert data["recheck_count"] == 2  # "Never checked" and "Checked long ago"; not "Checked lately"
    village = world.areas["kaza"].id
    _names, data = listed(api(world.users["super"]), f"?level=VILLAGE&area_id={village}")
    assert data["recheck_count"] == 1


def test_area_scoping_holds(api, world, numbers):
    names, data = listed(api(world.users["da_guntur"]), "?needs_recheck=1")
    assert names == {"Never checked", "Checked long ago", "Kaza office"}  # not Krishna's
    assert data["recheck_count"] == 3
    names, data = listed(api(world.users["va_kolakaluru"]), "?needs_recheck=1")
    assert names == {"Never checked", "Checked long ago"}
    assert data["recheck_count"] == 2
