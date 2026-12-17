"""Which Distributor serves each citizen, and moving them when a Distributor leaves a village (owner's decision of
2026-12-17, BVTGC-236). The expected owner is worked out from the rules: the village's Distributor with the oldest
assignment; the Super Admin's pick when a Distributor leaves; else another one of the village; else none (waiting).
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone

from apps.accounts.models import RoleAssignment, User
from apps.audit.models import AuditLog
from apps.citizens import distributors
from apps.citizens.models import CitizenAccount
from apps.citizens.services_account import update_account
from apps.wallet.tests.test_referrals import make_citizen
from conftest import TEST_PASSWORD, contact, make_official

pytestmark = pytest.mark.django_db

USERS = "/api/v1/users/"
_mobiles = iter(range(9100000000, 9100099999))


def distributor(world, name: str, village: str = "kolakaluru", *, days_ago: int = 0) -> User:
    user = make_official(world, name, "DISTRIBUTOR", village, str(next(_mobiles)))
    RoleAssignment.objects.filter(user=user).update(assigned_at=timezone.now() - timedelta(days=days_ago))
    return user


def ra(user) -> RoleAssignment:
    return RoleAssignment.objects.get(user=user, group__role_group__key="DISTRIBUTOR")


def owner(account) -> User | None:
    account.refresh_from_db()
    return account.distributor


def citizen(world, n: int) -> CitizenAccount:
    account = make_citizen(world, n, phone=f"p{n}")
    distributors.assign(account)
    return account


# --- Automatic by village -----------------------------------------------------------------------------------

def test_a_citizen_gets_the_villages_oldest_distributor(world):
    newer, older = distributor(world, "d_new", days_ago=1), distributor(world, "d_old", days_ago=5)
    assert owner(citizen(world, 1)) == older
    assert newer  # not chosen


def test_a_village_without_a_distributor_leaves_the_citizen_waiting(world):
    distributor(world, "d_other", "nandivelugu")
    assert owner(citizen(world, 1)) is None


def test_a_blocked_or_switched_off_distributor_is_not_chosen(world):
    blocked, off, ok = distributor(world, "d_b", days_ago=9), distributor(world, "d_off", days_ago=8), distributor(world, "d_ok")
    User.objects.filter(pk=blocked.pk).update(is_active=False)
    RoleAssignment.objects.filter(user=off).update(is_active=False)
    assert owner(citizen(world, 1)) == ok


def test_sign_up_gives_the_distributor(api, world, settings, mailoutbox):
    from apps.wallet.tests.test_official_wallet import sign_up

    settings.WALLET_ENABLED = True
    settings.WALLET_PILOT_MANDALS = []
    d = distributor(world, "d1")
    done = sign_up(api, world, mailoutbox, "")
    assert done.status_code == 201, done.json()
    assert CitizenAccount.objects.get(email="lakshmi@gmail.com").distributor == d


def test_moving_village_takes_the_new_villages_distributor(world):
    here, there = distributor(world, "d_here"), distributor(world, "d_there", "nandivelugu")
    account = citizen(world, 1)
    assert owner(account) == here
    update_account(account, village_id=world.ref("nandivelugu").id)
    assert owner(account) == there
    update_account(account, village_id=world.ref("kaza").id)  # no Distributor there
    assert owner(account) is None


def test_a_new_distributor_takes_the_villages_waiting_citizens(api, world):
    a, b = citizen(world, 1), citizen(world, 2)
    other = make_citizen(world, 3, phone="p3")
    CitizenAccount.objects.filter(pk=other.pk).update(village_id=world.ref("nandivelugu").id)
    body = {"name": "రమేష్", "username": "dist.new", **contact("dist.new"), "role": "DISTRIBUTOR",
            "area": world.area_json("kolakaluru"), "current_password": TEST_PASSWORD}
    assert api(world.users["super"]).post(USERS, body, format="json").status_code == 201
    new = User.objects.get(username="dist.new")
    assert (owner(a), owner(b), owner(other)) == (new, new, None)
    row = AuditLog.objects.get(action="distributor.citizens_moved")
    assert (row.data["from"], row.data["to"], row.data["citizens"]) == (None, str(new.pk), 2)


def test_giving_the_role_to_an_official_takes_the_waiting_citizens(api, world):
    a = citizen(world, 1)
    target = world.users["va_kolakaluru"]
    body = {"role": "DISTRIBUTOR", "area": world.area_json("kolakaluru")}
    assert api(world.users["super"]).post(f"{USERS}{target.id}/role-assignments/", body, format="json").status_code == 201
    assert owner(a) == target


def test_a_second_distributor_does_not_take_served_citizens(api, world):
    first = distributor(world, "d1")
    a = citizen(world, 1)
    distributors.role_given(ra(distributor(world, "d2")), actor=None, via="console")
    assert owner(a) == first


def test_backfill_gives_existing_accounts_their_distributor(world):
    a = make_citizen(world, 1, phone="p1")
    d = distributor(world, "d1")
    assert distributors.backfill() == 1
    assert owner(a) == d


# --- Removing the role ----------------------------------------------------------------------------------------

def remove(api, world, user, to=None):
    query = f"?move_citizens_to={to}" if to is not None else ""
    return api(world.users["super"]).delete(f"{USERS}{user.id}/role-assignments/{ra(user).id}/{query}")


def test_remove_with_a_pick_moves_the_citizens(api, world):
    leaving, other, picked = distributor(world, "d1", days_ago=9), distributor(world, "d2", days_ago=8), distributor(world, "d3")
    a, b = citizen(world, 1), citizen(world, 2)
    assert remove(api, world, leaving, picked.pk).status_code == 204
    assert (owner(a), owner(b)) == (picked, picked)
    row = AuditLog.objects.get(action="distributor.citizens_moved")
    assert row.data == {"from": str(leaving.pk), "to": str(picked.pk), "village": world.ref("kolakaluru").id, "citizens": 2}
    assert row.target_label.startswith("d1 → d3 · ")
    assert other  # the oldest other one was not used: the pick wins


def test_remove_without_a_pick_goes_to_the_oldest_other_distributor(api, world):
    leaving, older, newer = distributor(world, "d1", days_ago=9), distributor(world, "d2", days_ago=5), distributor(world, "d3")
    a = citizen(world, 1)
    assert remove(api, world, leaving).status_code == 204
    assert owner(a) == older
    assert newer


def test_remove_the_only_one_leaves_citizens_waiting_for_the_next(api, world):
    leaving = distributor(world, "d1")
    a = citizen(world, 1)
    assert remove(api, world, leaving).status_code == 204
    assert owner(a) is None
    nxt = distributor(world, "d2")
    distributors.role_given(ra(nxt), actor=None, via="console")
    assert owner(a) == nxt


@pytest.mark.parametrize("case", ["blocked", "not_a_distributor", "other_village", "same_user", "not_an_id", "unknown"])
def test_remove_with_a_wrong_pick_is_400_and_changes_nothing(api, world, case):
    leaving = distributor(world, "d1", days_ago=9)
    a = citizen(world, 1)
    picks = {
        "blocked": lambda: distributor(world, "d_blocked"),
        "not_a_distributor": lambda: world.users["va_kolakaluru"],
        "other_village": lambda: distributor(world, "d_far", "nandivelugu"),
        "same_user": lambda: leaving,
    }
    if case in picks:
        target = picks[case]()
        if case == "blocked":
            User.objects.filter(pk=target.pk).update(is_active=False)
        value = target.pk
    else:
        value = "x" if case == "not_an_id" else "00000000-0000-0000-0000-000000000001"
    response = remove(api, world, leaving, value)
    assert response.status_code == 400
    assert "move_citizens_to" in response.json()["error"]["fields"]
    assert RoleAssignment.objects.filter(pk=ra(leaving).pk).exists()
    assert owner(a) == leaving


# --- Moving the role to another village -------------------------------------------------------------------------

def reassign(api, world, user, village, to=None):
    body = {"area": world.area_json(village)}
    if to is not None:
        body["move_citizens_to"] = str(to)
    return api(world.users["super"]).patch(f"{USERS}{user.id}/role-assignments/{ra(user).id}/", body, format="json")


def test_reassign_moves_citizens_to_the_pick_and_takes_the_new_villages_waiting(api, world):
    leaving, picked = distributor(world, "d1", days_ago=9), distributor(world, "d2")
    here = citizen(world, 1)
    there = make_citizen(world, 2, phone="p2")
    CitizenAccount.objects.filter(pk=there.pk).update(village_id=world.ref("nandivelugu").id)
    response = reassign(api, world, leaving, "nandivelugu", picked.pk)
    assert response.status_code == 200, response.json()
    assert (owner(here), owner(there)) == (picked, leaving)


def test_reassign_within_the_same_village_moves_nothing(api, world):
    leaving = distributor(world, "d1")
    a = citizen(world, 1)
    assert reassign(api, world, leaving, "kolakaluru").status_code == 200
    assert owner(a) == leaving
    assert not AuditLog.objects.filter(action="distributor.citizens_moved").exists()


def test_reassign_with_a_wrong_pick_is_400_and_does_not_move_the_role(api, world):
    leaving = distributor(world, "d1")
    a = citizen(world, 1)
    response = reassign(api, world, leaving, "nandivelugu", world.users["va_kolakaluru"].pk)
    assert response.status_code == 400
    assert ra(leaving).area_id == world.ref("kolakaluru").id
    assert owner(a) == leaving


def test_switching_the_role_off_hands_over_and_on_takes_waiting(api, world):
    leaving, other = distributor(world, "d1", days_ago=9), distributor(world, "d2")
    a = citizen(world, 1)
    url = f"{USERS}{leaving.id}/role-assignments/{ra(leaving).id}/"
    assert api(world.users["super"]).patch(url, {"is_active": False}, format="json").status_code == 200
    assert owner(a) == other


# --- Blocking ----------------------------------------------------------------------------------------------------

def block(api, world, user, picks=None):
    body = {} if picks is None else {"move_citizens_to": picks}
    return api(world.users["super"]).post(f"{USERS}{user.id}/block/", body, format="json")


def test_block_with_one_pick_per_village(api, world):
    leaving = distributor(world, "d1", days_ago=9)
    RoleAssignment.objects.assign(leaving, "DISTRIBUTOR", world.ref("nandivelugu"))
    here_pick, there_other = distributor(world, "d_here"), distributor(world, "d_there", "nandivelugu")
    here, there = citizen(world, 1), make_citizen(world, 2, phone="p2")
    CitizenAccount.objects.filter(pk=there.pk).update(village_id=world.ref("nandivelugu").id, distributor=leaving)
    picks = [{"area_id": world.ref("kolakaluru").id, "user": str(here_pick.pk)}]
    assert block(api, world, leaving, picks).status_code == 200
    # Kolakaluru: the pick; Nandivelugu (no pick): the other Distributor there.
    assert (owner(here), owner(there)) == (here_pick, there_other)


def test_block_without_a_pick_never_stops_the_block(api, world):
    leaving = distributor(world, "d1")
    a = citizen(world, 1)
    assert block(api, world, leaving).status_code == 200
    leaving.refresh_from_db()
    assert not leaving.is_active
    assert owner(a) is None  # waits for the next Distributor


@pytest.mark.parametrize("picks", [
    "not-a-list",
    [{"area_id": 999999, "user": None}],
    [{"area_id": "x"}],
    ["x"],
])
def test_block_with_wrong_picks_is_400_and_does_not_block(api, world, picks):
    leaving = distributor(world, "d1")
    a = citizen(world, 1)
    assert block(api, world, leaving, picks).status_code == 400
    leaving.refresh_from_db()
    assert leaving.is_active
    assert owner(a) == leaving


def test_block_with_a_pick_from_another_village_is_400(api, world):
    leaving, far = distributor(world, "d1"), distributor(world, "d_far", "nandivelugu")
    picks = [{"area_id": world.ref("kolakaluru").id, "user": str(far.pk)}]
    assert block(api, world, leaving, picks).status_code == 400


def test_unblocking_gives_nothing_back(api, world):
    leaving, other = distributor(world, "d1", days_ago=9), distributor(world, "d2")
    a = citizen(world, 1)
    block(api, world, leaving)
    assert api(world.users["super"]).post(f"{USERS}{leaving.id}/unblock/", {}, format="json").status_code == 200
    assert owner(a) == other


def test_other_roles_ignore_the_field(api, world):
    target = world.users["va_kolakaluru"]
    response = api(world.users["super"]).post(f"{USERS}{target.id}/block/", {"move_citizens_to": "nonsense"}, format="json")
    assert response.status_code == 200


@pytest.mark.parametrize("actor", ["da_guntur", "ma_tenali"])
def test_only_the_super_admin_moves_them(api, world, actor):
    leaving, other = distributor(world, "d1", days_ago=9), distributor(world, "d2")
    a = citizen(world, 1)
    client = api(world.users[actor])
    assert client.delete(f"{USERS}{leaving.id}/role-assignments/{ra(leaving).id}/?move_citizens_to={other.pk}").status_code in (403, 404)
    assert client.post(f"{USERS}{leaving.id}/block/", {}, format="json").status_code in (403, 404)
    assert owner(a) == leaving


# --- The count on GET /users/{id}/ -------------------------------------------------------------------------------

def test_the_user_detail_counts_a_distributors_citizens(api, world):
    d = distributor(world, "d1")
    citizen(world, 1), citizen(world, 2)
    deleted = citizen(world, 3)
    CitizenAccount.objects.filter(pk=deleted.pk).update(deleted_at=timezone.now())
    data = api(world.users["super"]).get(f"{USERS}{d.id}/").json()
    (row,) = data["role_assignments"]
    assert row["citizens"] == 2
    other = api(world.users["super"]).get(f"{USERS}{world.users['va_kolakaluru'].id}/").json()
    assert {r["citizens"] for r in other["role_assignments"]} == {None}
