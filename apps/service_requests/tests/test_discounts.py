"""The subscriber discount (BVTGC-250; contract section 16, "Discounts"): discount_percent (0 to 100) on every service
and bill, in the public and admin lists and the admin forms; a request saves the discount the citizen got at that
moment (0 unless a subscriber signed in, BVTGC-252), and the server alone decides it."""

from __future__ import annotations

import pytest
from django.utils import timezone

from apps.accounts.tokens import issue_tokens
from apps.audit.models import AuditLog
from apps.bills.models import Bill
from apps.citizens.models import CitizenAccount
from apps.service_requests.models import Service, ServiceRequest
from apps.service_requests.pricing import discounted, request_prices
from apps.wallet.tests.test_referrals import make_citizen

from .conftest import ADMIN, SERVICES, ask

pytestmark = pytest.mark.django_db

BILLS, ADMIN_BILLS = "/api/v1/bills/", "/api/v1/admin/bills/"


@pytest.fixture
def admin(api, world):
    return api(world.users["super"])


def hide_and_set(admin, key: str, percent: int):
    """Edits other than the on/off switch need the item hidden first (2026-11-26), then it is shown again."""
    assert admin.patch(f"{ADMIN}{key}/", {"is_active": False}, format="json").status_code == 200
    response = admin.patch(f"{ADMIN}{key}/", {"discount_percent": percent}, format="json")
    assert response.status_code == 200, response.json()
    assert admin.patch(f"{ADMIN}{key}/", {"is_active": True}, format="json").status_code == 200
    return response


def subscriber(world, n=1) -> CitizenAccount:
    account = make_citizen(world, n)
    CitizenAccount.objects.filter(pk=account.pk).update(subscribed_at=timezone.now())
    return CitizenAccount.objects.get(pk=account.pk)


def signed_in(citizen, account):
    citizen.client.credentials(
        HTTP_X_CITIZEN_TOKEN=citizen.token, HTTP_AUTHORIZATION=f"Bearer {issue_tokens(account.user)['access']}"
    )
    return citizen


# --- Rounding ---------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("price, percent, amount", [
    (250, 10, 225), (25, 10, 23), (99, 50, 50), (100, 0, 100), (100, 100, 0), (1, 50, 1), (3, 50, 2), (199, 15, 169),
])
def test_half_a_rupee_goes_up_whole_rupees_only(price, percent, amount):
    assert discounted(price, percent) == amount


def test_a_service_has_no_price_so_only_the_percent_is_kept():
    service = Service(discount_percent=10)
    assert request_prices(service, subscriber=object()) == {"price": None, "discount_percent": 10, "amount": None}
    assert request_prices(service, subscriber=None) == {"price": None, "discount_percent": 0, "amount": None}


# --- Services and bills ---------------------------------------------------------------------------------------

def test_the_super_admin_sets_a_services_discount_and_every_list_shows_it(admin, world):
    response = hide_and_set(admin, "aadhaar", 10)
    assert response.json()["discount_percent"] == 10
    public = {row["key"]: row for row in admin.get(SERVICES).json()}
    assert public["aadhaar"]["discount_percent"] == 10 and public["pan"]["discount_percent"] == 0
    assert {row["key"]: row["discount_percent"] for row in admin.get(ADMIN).json()}["aadhaar"] == 10
    entry = AuditLog.objects.filter(action="service.updated").latest("created_at")
    assert "discount_percent" in entry.data["changed"]


def test_a_new_service_has_no_discount_unless_given(admin, world):
    plain = admin.post(ADMIN, {"name_en": "Ration card", "color": "green"}, format="json").json()
    given = admin.post(ADMIN, {"name_en": "Pension help", "color": "green", "discount_percent": 15}, format="json").json()
    assert (plain["discount_percent"], given["discount_percent"]) == (0, 15)


def test_a_bills_discount_is_saved_and_sent(admin, world):
    assert admin.patch(f"{ADMIN_BILLS}electricity/", {"is_active": False}, format="json").status_code == 200
    assert admin.patch(f"{ADMIN_BILLS}electricity/", {"discount_percent": 5}, format="json").json()["discount_percent"] == 5
    assert Bill.objects.get(key="electricity").discount_percent == 5
    admin.patch(f"{ADMIN_BILLS}electricity/", {"is_active": True}, format="json")
    assert {row["key"]: row for row in admin.get(BILLS).json()}["electricity"]["discount_percent"] == 5


@pytest.mark.parametrize("value", [-1, 101, "ten", 10.5])
def test_a_discount_outside_0_to_100_is_refused(admin, world, value):
    admin.patch(f"{ADMIN}aadhaar/", {"is_active": False}, format="json")
    response = admin.patch(f"{ADMIN}aadhaar/", {"discount_percent": value}, format="json")
    assert response.status_code == 400 and "discount_percent" in response.json()["error"]["fields"]
    assert Service.objects.get(key="aadhaar").discount_percent == 0
    bill = admin.post(ADMIN_BILLS, {"name_en": "Gas bill", "color": "green", "discount_percent": value}, format="json")
    assert bill.status_code == 400 and "discount_percent" in bill.json()["error"]["fields"]


def test_the_discount_cannot_change_while_the_service_is_shown(admin, world):
    """Like every other detail (2026-11-26): only the on/off switch works on a shown service."""
    response = admin.patch(f"{ADMIN}aadhaar/", {"discount_percent": 10}, format="json")
    assert response.status_code == 409 and response.json()["error"]["code"] == "switch_off_first"


@pytest.mark.parametrize("who", ["da_guntur", "ma_tenali", "va_kolakaluru", "pm_kolakaluru"])
def test_only_the_super_admin_sets_discounts(api, world, who):
    client = api(world.users[who])
    assert client.patch(f"{ADMIN}aadhaar/", {"discount_percent": 50}, format="json").status_code == 403
    assert client.patch(f"{ADMIN_BILLS}electricity/", {"discount_percent": 50}, format="json").status_code == 403
    assert Service.objects.get(key="aadhaar").discount_percent == 0


# --- Requests ----------------------------------------------------------------------------------------------------

def test_a_subscribers_request_saves_the_discount(admin, world, phone):
    hide_and_set(admin, "aadhaar", 10)
    citizen = signed_in(phone(), subscriber(world))
    response = ask(citizen)
    assert response.status_code == 201
    body = response.json()
    assert (body["price"], body["discount_percent"], body["amount"]) == (None, 10, None)


@pytest.mark.parametrize("who", ["normal", "signed_out", "expired", "garbage", "blocked"])
def test_everyone_else_gets_no_discount_and_no_error(admin, world, phone, who):
    hide_and_set(admin, "aadhaar", 10)
    citizen = phone()
    if who == "normal":
        signed_in(citizen, make_citizen(world, 1))
    elif who == "expired":
        from datetime import timedelta

        from rest_framework_simplejwt.tokens import AccessToken

        old = AccessToken(issue_tokens(subscriber(world).user)["access"])
        old.set_exp(lifetime=-timedelta(minutes=1))
        citizen.client.credentials(HTTP_X_CITIZEN_TOKEN=citizen.token, HTTP_AUTHORIZATION=f"Bearer {old}")
    elif who == "garbage":
        citizen.client.credentials(HTTP_X_CITIZEN_TOKEN=citizen.token, HTTP_AUTHORIZATION="Bearer not-a-token")
    elif who == "blocked":
        account = subscriber(world)
        signed_in(citizen, account)
        account.user.__class__.objects.filter(pk=account.user.pk).update(is_active=False)
    response = ask(citizen)
    assert response.status_code == 201
    assert response.json()["discount_percent"] == 0


def test_a_discount_sent_by_the_app_is_ignored(admin, world, phone):
    response = ask(phone(), discount_percent=90, price=1, amount=0, is_subscribed=True)
    assert response.status_code == 201
    body = response.json()
    assert (body["price"], body["discount_percent"], body["amount"]) == (None, 0, None)


def test_a_later_discount_change_never_changes_an_old_request(admin, world, phone):
    hide_and_set(admin, "aadhaar", 10)
    request_id = ask(signed_in(phone(), subscriber(world))).json()["id"]
    hide_and_set(admin, "aadhaar", 40)
    assert ServiceRequest.objects.get(pk=request_id).discount_percent == 10


def test_officials_see_the_saved_discount(api, admin, world, phone):
    hide_and_set(admin, "aadhaar", 10)
    request_id = ask(signed_in(phone(), subscriber(world))).json()["id"]
    row = api(world.users["va_kolakaluru"]).get(f"/api/v1/service-requests/{request_id}/").json()
    assert (row["price"], row["discount_percent"], row["amount"]) == (None, 10, None)


def test_requests_made_before_show_nothing(world, phone, api):
    request_id = ask(phone()).json()["id"]
    ServiceRequest.objects.filter(pk=request_id).update(price=None, discount_percent=None, amount=None)
    row = api(world.users["va_kolakaluru"]).get(f"/api/v1/service-requests/{request_id}/").json()
    assert (row["price"], row["discount_percent"], row["amount"]) == (None, None, None)
