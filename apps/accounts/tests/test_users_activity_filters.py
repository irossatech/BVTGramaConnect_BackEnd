"""Officials who never sign in or are locked out (console review item 5, 2026-12-29).

GET /users/ takes ?signed_in=never, ?inactive_days=n, ?locked=1 and ?ordering=last_login_at|-last_login_at. They
work with role and district, and never widen what the actor may manage. Expected answers come from the rule here.
"""

from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from conftest import TEST_PASSWORD

pytestmark = pytest.mark.django_db

USERS = "/api/v1/users/"


def set_last_login(world, name, days_ago):
    value = None if days_ago is None else timezone.now() - timedelta(days=days_ago)
    User.objects.filter(pk=world.users[name].pk).update(last_login=value)


@pytest.fixture
def activity(world):
    """Last sign-in per official: None is never. Everyone not named here: never."""
    plan = {
        "da_guntur": 1, "da_krishna": 40, "ma_tenali": 10, "ma_mangalagiri": None, "ma_gannavaram": 2,
        "va_kolakaluru": 100, "va_nandivelugu": 5, "va_kaza": None, "va_nidamanuru": 31,
        "pm_kolakaluru": 3, "pm_nandivelugu": None, "pm_kaza": 60, "pm_nidamanuru": None, "super": 0,
    }
    for name, days in plan.items():
        set_last_login(world, name, days)
    return plan


def names(world, client, query):
    response = client.get(USERS + query + ("&" if query else "?") + "page_size=100")
    assert response.status_code == 200, response.content
    by_id = {str(user.id): name for name, user in world.users.items()}
    return [by_id.get(row["id"], row["username"]) for row in response.json()["results"]]


def test_signed_in_never(api, world, activity):
    got = set(names(world, api(world.users["super"]), "?signed_in=never"))
    assert got == {n for n, d in activity.items() if d is None}


def test_inactive_days_includes_never(api, world, activity):
    got = set(names(world, api(world.users["super"]), "?inactive_days=30"))
    expected = {n for n, d in activity.items() if n != "super" and (d is None or d > 30)}
    assert got == expected


def test_filters_with_role_and_district(api, world, activity):
    district = world.areas["guntur"].id
    got = set(names(world, api(world.users["super"]), f"?inactive_days=30&role=VILLAGE_ADMIN&district={district}"))
    assert got == {"va_kolakaluru", "va_kaza"}  # Nandivelugu signed in 5 days ago; Nidamanuru is in Krishna
    got = set(names(world, api(world.users["super"]), "?signed_in=never&role=PANCHAYAT_MEMBER"))
    assert got == {"pm_nandivelugu", "pm_nidamanuru"}


def test_ordering_newest_first_puts_never_last(api, world, activity):
    got = names(world, api(world.users["super"]), "?ordering=-last_login_at")
    seen = [n for n in got if activity[n] is not None]
    never = [n for n in got if activity[n] is None]
    assert got == seen + never
    assert seen == sorted(seen, key=lambda n: activity[n])  # fewest days ago = newest first


def test_ordering_oldest_first_puts_never_first(api, world, activity):
    got = names(world, api(world.users["super"]), "?ordering=last_login_at")
    seen = [n for n in got if activity[n] is not None]
    never = [n for n in got if activity[n] is None]
    assert got == never + seen
    assert seen == sorted(seen, key=lambda n: -activity[n])


def test_filters_stay_inside_the_actor_area(api, world, activity):
    got = set(names(world, api(world.users["da_krishna"]), "?signed_in=never"))
    assert got == {"pm_nidamanuru"}  # Krishna's only; Guntur's never-signed-in officials stay hidden


def fail_login(username, ip):
    return APIClient(REMOTE_ADDR=ip).post("/api/v1/auth/login/", {"username": username, "password": "wrong"}, format="json")


def test_locked(api, world):
    for _ in range(5):
        fail_login("va_kaza", "10.40.0.1")  # 5 from one address: the pair lockout
    for i in range(20):
        fail_login("pm_nidamanuru", f"10.41.0.{i + 1}")  # 20 from many: the ceiling per username
    fail_login("ma_tenali", "10.42.0.1")  # one failure: not locked

    got = set(names(world, api(world.users["super"]), "?locked=1"))
    assert got == {"va_kaza", "pm_nidamanuru"}
    got = set(names(world, api(world.users["da_guntur"]), "?locked=1"))
    assert got == {"va_kaza"}  # Nidamanuru is outside Guntur
    got = set(names(world, api(world.users["super"]), "?locked=1&role=PANCHAYAT_MEMBER"))
    assert got == {"pm_nidamanuru"}


def test_locked_none(api, world):
    assert names(world, api(world.users["super"]), "?locked=1") == []
    # Sanity: the right password still works for someone never locked.
    assert APIClient(REMOTE_ADDR="10.43.0.1").post(
        "/api/v1/auth/login/", {"username": "ma_tenali", "password": TEST_PASSWORD}, format="json"
    ).status_code == 200


@pytest.mark.parametrize("query", ["?signed_in=yesterday", "?inactive_days=0", "?inactive_days=abc",
                                   "?inactive_days=99999", "?ordering=title"])
def test_bad_values_are_a_400(api, world, query):
    response = api(world.users["super"]).get(USERS + query)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "validation_error"
