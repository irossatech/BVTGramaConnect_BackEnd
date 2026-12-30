"""Products (BVTGC-248; contract section 16, "Products"): a product is a Service with kind PRODUCT, a price and the
areas it is sold in; a product request goes to the village's Distributor. Services and products never mix: lists,
counts, limits and URLs keep them apart. Expected answers come from the plan's rules, not from the code."""

from __future__ import annotations

import json

import pytest
from django.utils import timezone

from apps.accounts.tokens import issue_tokens
from apps.audit.models import AuditLog
from apps.citizens import distributors
from apps.citizens.models import CitizenAccount
from apps.notifications.models import Notification
from apps.service_requests.models import Kind, RequestStatus, Service, ServiceRequest
from apps.wallet.tests.test_referrals import make_citizen
from conftest import make_official

from .conftest import MINE, SERVICES, ask

pytestmark = pytest.mark.django_db

PRODUCTS, ADMIN = "/api/v1/products/", "/api/v1/admin/products/"
CITIZEN, OFFICIALS = "/api/v1/citizen/product-requests/", "/api/v1/product-requests/"


@pytest.fixture
def admin(api, world):
    return api(world.users["super"])


@pytest.fixture
def distributor(world):
    """The Distributor of Kolakaluru (Tenali mandal)."""
    return make_official(world, "dist_kolakaluru", "DISTRIBUTOR", "kolakaluru", "9000011111")


def make_product(admin, world, *, name="Neem oil", price=250, areas=None, discount=0):
    body = {"name_en": name, "name_te": "వేప నూనె", "icon": "farmer", "price": price,
            "discount_percent": discount}
    if areas is not None:
        body["areas"] = areas
    response = admin.post(ADMIN, body, format="json")
    assert response.status_code == 201, response.json()
    return response.json()


def tenali(world):
    return [{"level": "MANDAL", "id": world.ref("tenali").id}]


def order(citizen, product="neem_oil", **changes):
    body = {"service": product, "name": "Lakshmi Devi", "phone": "9876543210", "address": "4-12, Temple Street",
            "details": "2", **changes}
    return citizen.client.post(CITIZEN, body, format="json")


def public(world, village):
    from rest_framework.test import APIClient

    return [row["key"] for row in APIClient().get(PRODUCTS, {"village_id": world.ref(village).id}).json()]


# --- The Super Admin's products ---------------------------------------------------------------------------------

def test_the_super_admin_adds_a_product_with_a_price_and_areas(admin, world):
    product = make_product(admin, world, areas=tenali(world), discount=10)
    assert (product["key"], product["price"], product["discount_percent"]) == ("neem_oil", 250, 10)
    assert product["areas"] == [{"level": "MANDAL", "id": world.ref("tenali").id, "name": "తెనాలి"}]
    assert Service.objects.get(key="neem_oil").kind == Kind.PRODUCT
    entry = AuditLog.objects.get(action="product.created")
    assert entry.data["price"] == 250 and entry.data["areas"] == [{"level": "MANDAL", "id": world.ref("tenali").id}]
    assert [row["key"] for row in admin.get(ADMIN).json()] == ["neem_oil"]


def test_a_multipart_form_sends_the_areas_as_a_json_string(admin, world):
    body = {"name_en": "Seeds", "price": "120", "areas": json.dumps(tenali(world))}
    response = admin.post(ADMIN, body, format="multipart")
    assert response.status_code == 201, response.json()
    assert response.json()["areas"][0]["level"] == "MANDAL"


def test_a_product_has_no_colour(admin, world):
    """The app and console send no colour (2026-12-30): not required, not returned, ignored when sent."""
    created = make_product(admin, world)
    assert "color" not in created
    assert all("color" not in row for row in admin.get(ADMIN).json())
    assert all("color" not in row for row in admin.get("/api/v1/products/", {"village_id": world.ref("kolakaluru").id}).json())
    old_client = admin.post(ADMIN, {"name_en": "Seeds", "color": "blue", "price": 10}, format="json")
    assert old_client.status_code == 201, old_client.json()
    assert "color" not in old_client.json()
    patched = admin.patch(f"{ADMIN}neem_oil/", {"is_active": False}, format="json")
    assert patched.status_code == 200
    assert admin.patch(f"{ADMIN}neem_oil/", {"price": 300, "color": "blue"}, format="json").status_code == 200
    assert Service.objects.get(key="neem_oil").color == ""


def test_services_still_need_a_colour(admin):
    response = admin.post("/api/v1/admin/services/", {"name_en": "Pension help"}, format="json")
    assert response.status_code == 400
    assert "color" in response.json()["error"]["fields"]


def test_no_areas_or_the_state_means_every_village(admin, world):
    assert make_product(admin, world, name="Fertiliser")["areas"] == []
    everywhere = make_product(admin, world, name="Seeds", areas=[{"level": "STATE", "id": world.ref("ap").id}])
    assert everywhere["areas"] == []


@pytest.mark.parametrize("body, field", [
    ({"name_en": "Oil", "color": "green"}, "price"),
    ({"name_en": "Oil", "price": 0}, "price"),
    ({"name_en": "Oil", "price": 100_001}, "price"),
    ({"name_en": "Oil", "price": 10, "areas": [{"level": "VILLAGE", "id": 999_999}]}, "areas"),
    ({"name_en": "Oil", "price": 10, "areas": [{"level": "HAMLET", "id": 1}]}, "areas"),
    ({"name_en": "Oil", "price": 10, "discount_percent": 101}, "discount_percent"),
])
def test_bad_products_are_refused(admin, world, body, field):
    response = admin.post(ADMIN, body, format="json")
    assert response.status_code == 400 and field in response.json()["error"]["fields"]
    assert not Service.objects.filter(kind=Kind.PRODUCT).exists()


def test_a_product_may_share_a_services_name_but_not_another_products(admin, world):
    make_product(admin, world, name="Aadhaar Services")  # a seeded service's name
    again = admin.post(ADMIN, {"name_en": "aadhaar services", "price": 5}, format="json")
    assert again.status_code == 400 and "name_en" in again.json()["error"]["fields"]


def test_edits_need_the_product_hidden_and_areas_and_price_change(admin, world):
    make_product(admin, world)
    assert admin.patch(f"{ADMIN}neem_oil/", {"price": 300}, format="json").status_code == 409
    admin.patch(f"{ADMIN}neem_oil/", {"is_active": False}, format="json")
    response = admin.patch(f"{ADMIN}neem_oil/", {"price": 300, "areas": tenali(world)}, format="json")
    assert response.status_code == 200 and response.json()["price"] == 300 and len(response.json()["areas"]) == 1
    entry = AuditLog.objects.filter(action="product.updated").latest("created_at")
    assert set(entry.data["changed"]) == {"price", "areas"}
    assert AuditLog.objects.filter(action="product.hidden").exists()


def test_products_and_services_are_ordered_apart(admin, world):
    make_product(admin, world, name="Oil")
    make_product(admin, world, name="Seeds")
    response = admin.post(f"{ADMIN}order/", {"keys": ["seeds", "oil"]}, format="json")
    assert [row["key"] for row in response.json()] == ["seeds", "oil"]
    bad = admin.post(f"{ADMIN}order/", {"keys": ["seeds", "oil", "aadhaar"]}, format="json")
    assert bad.status_code == 400  # a service's key is not a product's
    assert AuditLog.objects.filter(action="product.reordered").exists()


def test_a_service_url_never_reaches_a_product_and_back(admin, world):
    make_product(admin, world)
    assert admin.patch("/api/v1/admin/services/neem_oil/", {"is_active": False}, format="json").status_code == 404
    assert admin.patch(f"{ADMIN}aadhaar/", {"is_active": False}, format="json").status_code == 404
    assert "neem_oil" not in [row["key"] for row in admin.get("/api/v1/admin/services/").json()]
    assert "neem_oil" not in [row["key"] for row in admin.get(SERVICES).json()]


@pytest.mark.parametrize("who", ["da_guntur", "ma_tenali", "va_kolakaluru", "pm_kolakaluru"])
def test_only_the_super_admin_manages_products(api, world, distributor, who):
    for user in (world.users[who], distributor):
        client = api(user)
        assert client.get(ADMIN).status_code == 403
        assert client.post(ADMIN, {"name_en": "Oil", "price": 5}, format="json").status_code == 403


# --- Which products a village sees -----------------------------------------------------------------------------

def test_a_tenali_product_shows_in_its_villages_only_and_only_with_a_distributor(admin, world, distributor):
    make_product(admin, world, areas=tenali(world))
    assert public(world, "kolakaluru") == ["neem_oil"]  # Tenali, with a Distributor
    assert public(world, "nandivelugu") == []  # Tenali, but no Distributor there
    make_official(world, "dist_kaza", "DISTRIBUTOR", "kaza", "9000022222")
    assert public(world, "kaza") == []  # Mangalagiri: not sold there


def test_without_a_village_the_list_is_empty(admin, world, distributor):
    make_product(admin, world)
    from rest_framework.test import APIClient

    assert APIClient().get(PRODUCTS).json() == []
    assert APIClient().get(PRODUCTS, {"village_id": "x"}).json() == []


def test_a_hidden_product_is_not_shown(admin, world, distributor):
    make_product(admin, world)
    admin.patch(f"{ADMIN}neem_oil/", {"is_active": False}, format="json")
    assert public(world, "kolakaluru") == []


@pytest.mark.parametrize("level, key, shown", [
    ("DISTRICT", "guntur", True), ("DISTRICT", "krishna", False), ("VILLAGE", "kolakaluru", True),
    ("VILLAGE", "nandivelugu", False),
])
def test_each_area_level_counts(admin, world, distributor, level, key, shown):
    make_product(admin, world, areas=[{"level": level, "id": world.ref(key).id}])
    assert (public(world, "kolakaluru") == ["neem_oil"]) is shown


# --- Citizens' product requests ----------------------------------------------------------------------------------

def test_a_request_goes_to_the_distributor_with_its_price(admin, world, distributor, phone,
                                                          django_capture_on_commit_callbacks):
    make_product(admin, world, discount=10)
    with django_capture_on_commit_callbacks(execute=True):
        response = order(phone())
    assert response.status_code == 201, response.json()
    body = response.json()
    assert (body["kind"], body["service"], body["price"], body["discount_percent"], body["amount"]) == (
        "PRODUCT", "neem_oil", 250, 0, 250,  # a normal citizen pays the full price
    )
    saved = ServiceRequest.objects.get(pk=body["id"])
    assert saved.assigned_to_id == distributor.pk and saved.kind == Kind.PRODUCT
    note = Notification.objects.get(user=distributor)
    assert note.kind == "PRODUCT_REQUEST" and note.service_request_id == saved.pk
    assert not Notification.objects.filter(user=world.users["va_kolakaluru"]).exists()  # admins are not told


def test_a_subscriber_pays_the_discounted_amount(admin, world, distributor, phone):
    make_product(admin, world, discount=10)
    account = make_citizen(world, 1)
    CitizenAccount.objects.filter(pk=account.pk).update(subscribed_at=timezone.now())
    citizen = phone()
    citizen.client.credentials(
        HTTP_X_CITIZEN_TOKEN=citizen.token, HTTP_AUTHORIZATION=f"Bearer {issue_tokens(account.user)['access']}"
    )
    body = order(citizen).json()
    assert (body["price"], body["discount_percent"], body["amount"]) == (250, 10, 225)


def test_a_later_price_change_never_changes_an_old_request(admin, world, distributor, phone):
    make_product(admin, world)
    request_id = order(phone()).json()["id"]
    admin.patch(f"{ADMIN}neem_oil/", {"is_active": False}, format="json")
    admin.patch(f"{ADMIN}neem_oil/", {"price": 400}, format="json")
    assert ServiceRequest.objects.get(pk=request_id).price == 250


def test_a_product_outside_the_village_is_refused(admin, world, distributor, phone):
    make_product(admin, world, areas=[{"level": "MANDAL", "id": world.ref("mangalagiri").id}])
    response = order(phone())
    assert response.status_code == 400 and "service" in response.json()["error"]["fields"]
    assert not ServiceRequest.objects.exists()


def test_a_village_without_a_distributor_cannot_order(admin, world, phone):
    make_product(admin, world)
    response = order(phone())
    assert response.status_code == 400 and not ServiceRequest.objects.exists()


def test_a_service_cannot_be_ordered_as_a_product_nor_the_other_way(admin, world, distributor, phone):
    make_product(admin, world)
    citizen = phone()
    assert order(citizen, product="aadhaar").status_code == 400
    assert ask(citizen, service="neem_oil").status_code == 400


def test_services_and_products_count_apart_in_the_daily_limit(admin, world, distributor, phone, settings, english):
    settings.SERVICE_REQUESTS_PER_DAY = 1
    make_product(admin, world)
    citizen = phone()
    assert ask(citizen).status_code == 201
    assert order(citizen).status_code == 201
    second = order(citizen)
    assert second.status_code == 429 and "product requests" in second.json()["error"]["message"]


def test_the_citizens_lists_and_cancels_keep_the_kinds_apart(admin, world, distributor, phone):
    make_product(admin, world)
    citizen = phone()
    product_id = order(citizen).json()["id"]
    service_id = ask(citizen).json()["id"]
    assert [row["id"] for row in citizen.client.get(CITIZEN).json()] == [product_id]
    assert [row["id"] for row in citizen.client.get(MINE).json()] == [service_id]
    assert citizen.client.post(f"{MINE}{product_id}/cancel/", {}, format="json").status_code == 404
    cancelled = citizen.client.post(f"{CITIZEN}{product_id}/cancel/", {}, format="json")
    assert cancelled.status_code == 200 and cancelled.json()["status"] == "CANCELLED"


# --- Officials ------------------------------------------------------------------------------------------------

def test_admins_never_see_product_requests(api, admin, world, distributor, phone):
    make_product(admin, world)
    product_id = order(phone()).json()["id"]
    for who in ("va_kolakaluru", "ma_tenali", "da_guntur", "pm_kolakaluru"):
        client = api(world.users[who])
        assert client.get(OFFICIALS).status_code == 403
        rows = client.get("/api/v1/service-requests/").json()
        assert product_id not in [row["id"] for row in rows["results"]]
        assert sum(rows["status_counts"].values()) == 0  # no service requests yet, and products do not count
        assert client.get(f"/api/v1/service-requests/{product_id}/").status_code == 404


def test_the_super_admin_sees_every_product_request_but_not_under_services(api, admin, world, distributor, phone):
    make_product(admin, world)
    product_id = order(phone()).json()["id"]
    assert [row["id"] for row in admin.get(OFFICIALS).json()["results"]] == [product_id]
    assert product_id not in [row["id"] for row in admin.get("/api/v1/service-requests/").json()["results"]]
    assert admin.get(f"/api/v1/service-requests/{product_id}/").status_code == 404


def test_the_distributor_handles_only_their_own(api, admin, world, distributor, phone):
    make_product(admin, world)
    product_id = order(phone()).json()["id"]
    service_id = ask(phone(ip="10.9.9.9")).json()["id"]
    client = api(distributor)
    rows = client.get(OFFICIALS).json()
    assert [row["id"] for row in rows["results"]] == [product_id]
    assert rows["results"][0]["allowed_actions"] == ["set_status", "assign"]
    response = client.patch(f"{OFFICIALS}{product_id}/", {"status": "APPROVED", "note": "Ready on Monday"},
                            format="json")
    assert response.status_code == 200 and response.json()["status"] == "APPROVED"
    assert client.get("/api/v1/service-requests/").status_code == 403  # no service requests for a Distributor
    assert client.get(f"{OFFICIALS}{service_id}/").status_code == 404

    other = make_official(world, "dist_kaza", "DISTRIBUTOR", "kaza", "9000022222")
    assert api(other).get(f"{OFFICIALS}{product_id}/").status_code == 404  # another Distributor's request


def test_a_service_request_is_never_given_to_a_distributor(api, world, distributor, phone):
    service_id = ask(phone()).json()["id"]
    body = {"assigned_to": str(distributor.pk)}
    response = api(world.users["va_kolakaluru"]).patch(f"/api/v1/service-requests/{service_id}/", body, format="json")
    assert response.status_code == 400 and "assigned_to" in response.json()["error"]["fields"]


def test_the_super_admin_assigns_an_unheld_product_request_only_to_a_distributor_there(api, admin, world, phone):
    make_product(admin, world)
    first = make_official(world, "dist_kolakaluru", "DISTRIBUTOR", "kolakaluru", "9000011111")
    product_id = order(phone()).json()["id"]
    ServiceRequest.objects.filter(pk=product_id).update(assigned_to=None)
    to_member = admin.patch(f"{OFFICIALS}{product_id}/", {"assigned_to": str(world.users["pm_kolakaluru"].pk)},
                            format="json")
    assert to_member.status_code == 400
    assert admin.patch(f"{OFFICIALS}{product_id}/", {"assigned_to": str(first.pk)}, format="json").status_code == 200
    assert ServiceRequest.objects.get(pk=product_id).assigned_to_id == first.pk


def test_the_distributor_gets_the_village_s_other_distributors_to_pass_it_to(api, admin, world, distributor, phone):
    """`assignable_to` on one product request (2026-12-30): a Distributor cannot read /users/, so the app takes the
    names from here. Only the other active Distributors of the request's village, id and name only."""
    make_product(admin, world)
    product_id = order(phone()).json()["id"]
    second = make_official(world, "dist_two", "DISTRIBUTOR", "kolakaluru", "9000033333")
    make_official(world, "dist_kaza", "DISTRIBUTOR", "kaza", "9000022222")  # another village: never offered
    blocked = make_official(world, "dist_gone", "DISTRIBUTOR", "kolakaluru", "9000055555")
    blocked.is_active = False
    blocked.save(update_fields=["is_active"])

    body = api(distributor).get(f"{OFFICIALS}{product_id}/").json()
    assert body["assignable_to"] == [{"id": str(second.pk), "name": second.name}]
    assert "assignable_to" not in api(distributor).get(OFFICIALS).json()["results"][0]  # lists leave it out

    passed = api(distributor).patch(f"{OFFICIALS}{product_id}/", {"assigned_to": str(second.pk)}, format="json")
    assert passed.status_code == 200
    assert passed.json()["assignable_to"] == []  # passed on: no "assign" any more
    assert api(second).get(f"{OFFICIALS}{product_id}/").json()["assignable_to"] == [
        {"id": str(distributor.pk), "name": distributor.name}
    ]


def test_assignable_to_is_empty_without_assign_and_lists_everyone_for_an_unheld_one(api, admin, world, phone):
    make_product(admin, world)
    first = make_official(world, "dist_kolakaluru", "DISTRIBUTOR", "kolakaluru", "9000011111")
    product_id = order(phone()).json()["id"]
    assert admin.get(f"{OFFICIALS}{product_id}/").json()["assignable_to"] == []  # held: the Super Admin may not assign
    ServiceRequest.objects.filter(pk=product_id).update(assigned_to=None)
    assert admin.get(f"{OFFICIALS}{product_id}/").json()["assignable_to"] == [{"id": str(first.pk), "name": first.name}]
    ServiceRequest.objects.filter(pk=product_id).update(status=RequestStatus.CANCELLED)
    assert admin.get(f"{OFFICIALS}{product_id}/").json()["assignable_to"] == []


def test_a_service_request_has_no_assignable_to(api, world, phone):
    service_id = ask(phone()).json()["id"]
    assert "assignable_to" not in api(world.users["va_kolakaluru"]).get(f"/api/v1/service-requests/{service_id}/").json()


# --- A Distributor leaving (rule 6) ------------------------------------------------------------------------------

def test_open_requests_move_with_the_citizens_and_finished_ones_stay(admin, world, distributor, phone):
    make_product(admin, world)
    open_id = order(phone()).json()["id"]
    done_id = order(phone(ip="10.9.9.9")).json()["id"]
    ServiceRequest.objects.filter(pk=done_id).update(status=RequestStatus.COMPLETED)
    successor = make_official(world, "dist_two", "DISTRIBUTOR", "kolakaluru", "9000033333")
    distributors.hand_over(distributor, world.ref("kolakaluru").id, actor=world.users["super"], via="app")
    assert ServiceRequest.objects.get(pk=open_id).assigned_to_id == successor.pk
    assert ServiceRequest.objects.get(pk=done_id).assigned_to_id == distributor.pk
    moved = ServiceRequest.objects.get(pk=open_id).history.last()
    assert moved.assigned_to_id == successor.pk and moved.by is None


def test_with_nobody_left_they_wait_for_the_next_distributor(admin, world, distributor, phone):
    make_product(admin, world)
    open_id = order(phone()).json()["id"]
    village = world.ref("kolakaluru").id
    distributors.hand_over(distributor, village, actor=world.users["super"], via="app")
    assert ServiceRequest.objects.get(pk=open_id).assigned_to_id is None
    newcomer = make_official(world, "dist_new", "DISTRIBUTOR", "kolakaluru", "9000044444")
    distributors.take_waiting(newcomer, village, actor=world.users["super"], via="app")
    assert ServiceRequest.objects.get(pk=open_id).assigned_to_id == newcomer.pk


def test_a_service_request_is_never_moved_by_a_distributor_leaving(admin, world, distributor, phone):
    service_id = ask(phone()).json()["id"]
    holder = ServiceRequest.objects.get(pk=service_id).assigned_to_id
    distributors.hand_over(distributor, world.ref("kolakaluru").id, actor=world.users["super"], via="app")
    assert ServiceRequest.objects.get(pk=service_id).assigned_to_id == holder


def test_a_product_with_requests_cannot_be_deleted(admin, world, distributor, phone):
    make_product(admin, world)
    order(phone())
    admin.patch(f"{ADMIN}neem_oil/", {"is_active": False}, format="json")
    response = admin.delete(f"{ADMIN}neem_oil/")
    assert response.status_code == 409 and response.json()["error"]["code"] == "service_in_use"
    make_product(admin, world, name="Unused")
    admin.patch(f"{ADMIN}unused/", {"is_active": False}, format="json")
    assert admin.delete(f"{ADMIN}unused/").status_code == 204
    assert AuditLog.objects.filter(action="product.deleted").exists()
