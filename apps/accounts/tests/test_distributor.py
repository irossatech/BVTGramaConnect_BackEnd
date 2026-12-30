"""The Distributor role (owner's decisions of 2026-12-16; docs/distributor plan, section 1).

One village per assignment (a mandal until the owner's change of 2026-12-17); given only by the Super Admin; Home and Bills & Recharges only. Login, /me, the inbox
and the wallet as every official; posts, users, reviews and service requests answer 403.
"""

from __future__ import annotations

import pytest
from django.contrib.auth.models import Group

from apps.accounts.models import RoleGroup, User
from conftest import TEST_PASSWORD, contact, make_official

pytestmark = pytest.mark.django_db

USERS = "/api/v1/users/"


@pytest.fixture
def distributor(world):
    return make_official(world, "dist_kolakaluru", "DISTRIBUTOR", "kolakaluru", "9000088888")


def new_distributor(world, area_key: str = "kolakaluru", username: str = "dist.new") -> dict:
    return {"name": "రమేష్", "username": username, **contact(username), "role": "DISTRIBUTOR",
            "area": world.area_json(area_key), "current_password": TEST_PASSWORD}


def test_the_group_exists_with_its_level_and_telugu_name():
    row = RoleGroup.objects.select_related("group").get(key="DISTRIBUTOR")
    assert (row.group.name, row.name_te, row.level, row.platform_wide) == ("Distributor", "డిస్ట్రిబ్యూటర్", "VILLAGE", False)
    assert row.manage_permission == "accounts.manage_distributor"
    assert Group.objects.filter(name="Distributor").exists()


def test_the_super_admin_adds_a_distributor_for_a_village(api, world):
    response = api(world.users["super"]).post(USERS, new_distributor(world), format="json")
    assert response.status_code == 201, response.json()
    user = User.objects.get(username="dist.new")
    (assignment,) = user.role_assignments.all()
    assert (assignment.group.role_group.key, assignment.area_level, assignment.area_id) == (
        "DISTRIBUTOR", "VILLAGE", world.ref("kolakaluru").id,
    )


@pytest.mark.parametrize("area_key", ["tenali", "guntur", "ap"])
def test_a_distributor_is_for_one_village_only(api, world, area_key):
    response = api(world.users["super"]).post(USERS, new_distributor(world, area_key), format="json")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "validation_error"
    assert not User.objects.filter(username="dist.new").exists()


@pytest.mark.parametrize("actor", ["da_guntur", "ma_tenali", "va_kolakaluru", "pm_kolakaluru"])
def test_no_one_but_the_super_admin_adds_a_distributor(api, world, actor):
    response = api(world.users[actor]).post(USERS, new_distributor(world), format="json")
    assert response.status_code == 403
    assert not User.objects.filter(username="dist.new").exists()


@pytest.mark.parametrize("actor", ["da_guntur", "ma_tenali"])
def test_no_one_but_the_super_admin_gives_an_official_the_role(api, world, actor):
    """Add role on an existing official: the same rule."""
    target = world.users["va_kolakaluru"]
    body = {"role": "DISTRIBUTOR", "area": world.area_json("kolakaluru")}
    response = api(world.users[actor]).post(f"{USERS}{target.id}/role-assignments/", body, format="json")
    assert response.status_code in (403, 404)
    assert not target.role_assignments.filter(group__role_group__key="DISTRIBUTOR").exists()
    ok = api(world.users["super"]).post(f"{USERS}{target.id}/role-assignments/", body, format="json")
    assert ok.status_code == 201, ok.json()


@pytest.mark.parametrize("actor", ["da_guntur", "ma_tenali"])
def test_only_the_super_admin_blocks_or_resets_a_distributor(api, world, distributor, actor):
    client = api(world.users[actor])
    assert client.post(f"{USERS}{distributor.id}/block/", {}, format="json").status_code in (403, 404)
    assert client.post(f"{USERS}{distributor.id}/reset-password/", {}, format="json").status_code in (403, 404)
    distributor.refresh_from_db()
    assert distributor.is_active
    assert api(world.users["super"]).post(f"{USERS}{distributor.id}/block/", {}, format="json").status_code == 200


def test_me_names_the_role(api, world, distributor):
    data = api(distributor).get("/api/v1/me/").json()
    assert [row["group"]["key"] for row in data["role_assignments"]] == ["DISTRIBUTOR"]
    assert set(data["permissions"]) == {
        "accounts.use_official_api", "wallet.use_wallet", "bills.make_recharge",
        "service_requests.view_product_requests",  # the product requests assigned to them (BVTGC-248)
        "bills.send_recharge",  # sending recharges in their village (BVTGC-260)
    }


@pytest.mark.parametrize("url", [
    "/api/v1/me/", "/api/v1/notifications/", "/api/v1/bills/", "/api/v1/app-config/",
    f"/api/v1/ads/?village_id={{kolakaluru}}",
])
def test_home_and_bills_answer(api, world, distributor, url):
    response = api(distributor).get(url.format(kolakaluru=world.ref("kolakaluru").id))
    assert response.status_code == 200, (url, response.content[:200])


def test_the_wallet_answers(api, world, distributor, settings):
    settings.WALLET_ENABLED = True
    User.objects.filter(pk=distributor.pk).update(referral_code="DISTCODE", wallet_android_id_hash="phone")
    distributor.refresh_from_db()
    assert api(distributor).get("/api/v1/wallet/").status_code == 200


@pytest.mark.parametrize("method, url", [
    ("get", "/api/v1/posts/"),
    ("post", "/api/v1/posts/"),
    ("get", "/api/v1/review/queue/"),
    ("get", "/api/v1/users/"),
    ("get", "/api/v1/service-requests/"),
    ("get", "/api/v1/stats/"),
    ("post", "/api/v1/admin/contacts/"),
])
def test_posts_users_reviews_and_requests_are_refused(api, world, distributor, method, url):
    response = getattr(api(distributor), method)(url, {}, format="json")
    assert (response.status_code, response.json()["error"]["code"]) == (403, "permission_denied")
