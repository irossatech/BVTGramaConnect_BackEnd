"""GET /users/: newest added first by default (2026-12-30: a user just added is the first row, under every role
filter); ordering=name gives the old order by name. The same on every page."""

from datetime import timedelta

import pytest
from django.utils import timezone

from apps.accounts.models import User
from conftest import make_official

pytestmark = pytest.mark.django_db

USERS = "/api/v1/users/"


def names(client, query=""):
    response = client.get(USERS + "?page_size=100" + query)
    assert response.status_code == 200, response.json()
    return [row["username"] for row in response.json()["results"]]


def test_a_new_user_is_the_first_row(api, world):
    new = make_official(world, "aaa_newest", "PANCHAYAT_MEMBER", "kolakaluru", "9000022222")
    client = api(world.users["super"])
    assert names(client)[0] == new.username
    assert names(client, "&role=PANCHAYAT_MEMBER")[0] == new.username
    assert names(api(world.users["va_kolakaluru"]))[0] == new.username  # a Village Admin's list too


def test_the_default_is_newest_added_first(api, world):
    now = timezone.now()
    for days, user in enumerate(User.objects.order_by("username")):
        User.objects.filter(pk=user.pk).update(created_at=now - timedelta(days=days))
    listed = names(api(world.users["super"]))
    added = dict(User.objects.values_list("username", "created_at"))
    assert len(listed) > 5
    assert listed == sorted(listed, key=lambda u: added[u], reverse=True)  # each day apart, so no ties


def test_ordering_name_keeps_the_order_by_name(api, world):
    listed = names(api(world.users["super"]), "&ordering=name")
    assert listed == sorted(listed, key=lambda u: User.objects.get(username=u).name)


def test_pages_show_each_user_once(api, world):
    client = api(world.users["super"])
    total = client.get(USERS + "?page_size=5").json()["count"]
    seen = []
    for page in range(1, total // 5 + 2):
        response = client.get(USERS + f"?page_size=5&page={page}")
        if response.status_code == 404:
            break
        seen += [row["id"] for row in response.json()["results"]]
    assert len(seen) == total == len(set(seen))
