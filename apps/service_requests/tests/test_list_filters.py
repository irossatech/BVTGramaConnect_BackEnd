"""Service requests nobody is working on (console review item 2, 2026-12-29).

?assigned=none, ?older_than=<days> and ?district=<id> narrow the officials' list, alone or together, and
`status_counts` follows them. They never widen an official's area. Expected answers are worked out here from
the rule, not by calling the code under test.
"""

from datetime import timedelta

import pytest
from django.utils import timezone

from apps.service_requests.models import ServiceRequest

from .conftest import LIST

pytestmark = pytest.mark.django_db


def set_request(request_id, *, status="NEW", days=0, assigned=True):
    """Status, age in days and whether an official is assigned (update() skips auto_now_add)."""
    changes = {"status": status, "created_at": timezone.now() - timedelta(days=days)}
    if not assigned:
        changes["assigned_to"] = None
    ServiceRequest.objects.filter(pk=request_id).update(**changes)


@pytest.fixture
def requests(request_from):
    """Six requests across both districts; name -> id."""
    plan = {
        # name: (village, status, days old, assigned)
        "guntur_new_old_unassigned": ("kolakaluru", "NEW", 10, False),
        "guntur_progress_old": ("kaza", "IN_PROGRESS", 5, True),
        "guntur_new_today_unassigned": ("nandivelugu", "NEW", 0, False),
        "guntur_done_old_unassigned": ("kolakaluru", "COMPLETED", 20, False),
        "krishna_approved_old_unassigned": ("nidamanuru", "APPROVED", 8, False),
        "krishna_cancelled_old": ("nidamanuru", "CANCELLED", 30, True),
    }
    ids = {}
    for n, (name, (village, status, days, assigned)) in enumerate(plan.items(), start=1):
        ids[name] = request_from(village, ip=f"10.9.0.{n}")[1]
        set_request(ids[name], status=status, days=days, assigned=assigned)
    return ids


def listed(client, query=""):
    response = client.get(LIST + query)
    assert response.status_code == 200, response.content
    data = response.json()
    return {row["id"] for row in data["results"]}, data


def pick(ids, *names):
    return {ids[name] for name in names}


def test_assigned_none(api, world, requests):
    got, data = listed(api(world.users["super"]), "?assigned=none")
    assert got == pick(requests, "guntur_new_old_unassigned", "guntur_new_today_unassigned",
                       "guntur_done_old_unassigned", "krishna_approved_old_unassigned")
    assert data["count"] == 4


def test_older_than_only_open_requests(api, world, requests):
    got, data = listed(api(world.users["super"]), "?older_than=3")
    # COMPLETED and CANCELLED are left out however old; today's request is too new.
    assert got == pick(requests, "guntur_new_old_unassigned", "guntur_progress_old", "krishna_approved_old_unassigned")
    assert data["status_counts"]["COMPLETED"] == 0
    assert data["status_counts"]["CANCELLED"] == 0
    assert data["status_counts"]["NEW"] == 1


def test_district(api, world, requests):
    district = world.areas["krishna"].id
    got, _data = listed(api(world.users["super"]), f"?district={district}")
    assert got == pick(requests, "krishna_approved_old_unassigned", "krishna_cancelled_old")


def test_all_three_together_and_counts_follow(api, world, requests):
    district = world.areas["guntur"].id
    got, data = listed(api(world.users["super"]), f"?assigned=none&older_than=3&district={district}")
    assert got == pick(requests, "guntur_new_old_unassigned")
    assert data["count"] == 1
    assert sum(data["status_counts"].values()) == 1
    assert data["status_counts"]["NEW"] == 1


def test_filters_work_with_status(api, world, requests):
    got, _data = listed(api(world.users["super"]), "?assigned=none&status=NEW")
    assert got == pick(requests, "guntur_new_old_unassigned", "guntur_new_today_unassigned")


def test_an_official_outside_the_area_still_sees_nothing(api, world, requests):
    krishna = world.areas["krishna"].id
    got, data = listed(api(world.users["da_guntur"]), f"?district={krishna}")
    assert got == set()
    assert sum(data["status_counts"].values()) == 0
    got, _data = listed(api(world.users["va_kaza"]), "?assigned=none&older_than=0")
    assert got == set()  # Kaza's only request is assigned


def test_district_admin_with_filters_stays_in_own_district(api, world, requests):
    got, _data = listed(api(world.users["da_krishna"]), "?assigned=none")
    assert got == pick(requests, "krishna_approved_old_unassigned")


@pytest.mark.parametrize("query", ["?older_than=abc", "?older_than=-1", "?older_than=99999", "?district=x"])
def test_bad_values_are_a_400(api, world, requests, query):
    response = api(world.users["super"]).get(LIST + query)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "validation_error"
