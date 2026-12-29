"""Subscribed citizens (BVTGC-252; contract section 21): the Super Admin makes a citizen wallet account a subscriber
or a normal citizen again, with a reason; is_subscribed in the citizen's own account and the Super Admin's rows; the
server reads the wallet login to know whether a request comes from a subscriber, and never fails the call over it."""

from __future__ import annotations

import pytest
from django.test import RequestFactory
from django.utils import timezone

from apps.accounts.models import User
from apps.accounts.tokens import issue_tokens
from apps.audit.models import AuditLog
from apps.citizens.models import CitizenAccount
from apps.citizens.services_account import subscriber_from_login

from .test_admin_accounts import OFFICIALS, admin, citizen, err, make_citizen, wallet_on  # noqa: F401  (fixtures)

pytestmark = pytest.mark.django_db

BASE = "/api/v1/admin/citizen-accounts/"
ACCOUNT = "/api/v1/citizen/account/"


def subscribe(client, account, reason="Paid for a year at the office"):
    return client.post(f"{BASE}{account.pk}/subscribe/", {"reason": reason}, format="json")


def unsubscribe(client, account, reason="Asked to stop"):
    return client.post(f"{BASE}{account.pk}/unsubscribe/", {"reason": reason}, format="json")


def test_a_new_account_is_a_normal_citizen(admin, citizen):
    row = admin.get(f"{BASE}{citizen.pk}/").json()
    assert row["is_subscribed"] is False and "subscribe" in row["allowed_actions"]


def test_subscribe_then_unsubscribe_with_the_audit_and_the_row(admin, citizen):
    response = subscribe(admin, citizen)
    assert response.status_code == 200
    row = response.json()
    assert row["is_subscribed"] is True
    assert "unsubscribe" in row["allowed_actions"] and "subscribe" not in row["allowed_actions"]
    entry = AuditLog.objects.get(action="citizen.subscribed")
    assert entry.data == {"reason": "Paid for a year at the office"} and entry.target_id == str(citizen.user.pk)

    response = unsubscribe(admin, citizen)
    assert response.status_code == 200 and response.json()["is_subscribed"] is False
    assert AuditLog.objects.get(action="citizen.unsubscribed").data == {"reason": "Asked to stop"}


def test_repeating_a_call_changes_nothing(admin, citizen):
    subscribe(admin, citizen)
    first = CitizenAccount.objects.get(pk=citizen.pk).subscribed_at
    again = subscribe(admin, citizen)
    assert again.status_code == 200 and again.json()["is_subscribed"] is True
    assert CitizenAccount.objects.get(pk=citizen.pk).subscribed_at == first
    assert AuditLog.objects.filter(action="citizen.subscribed").count() == 1

    unsubscribe(admin, citizen)
    assert unsubscribe(admin, citizen).status_code == 200
    assert AuditLog.objects.filter(action="citizen.unsubscribed").count() == 1


def test_the_list_and_find_show_it(admin, citizen):
    subscribe(admin, citizen)
    [row] = admin.get(BASE).json()["results"]
    assert row["is_subscribed"] is True
    [found] = admin.post(f"{BASE}find/", {"mobile": "9876543210"}, format="json").json()["results"]
    assert found["is_subscribed"] is True


def test_the_reason_is_required(admin, citizen):
    for body in ({}, {"reason": ""}):
        response = admin.post(f"{BASE}{citizen.pk}/subscribe/", body, format="json")
        assert response.status_code == 400 and err(response) == "validation_error"
    assert not CitizenAccount.objects.get(pk=citizen.pk).subscribed_at


def test_a_deleted_account_cannot_be_subscribed(admin, citizen):
    CitizenAccount.objects.filter(pk=citizen.pk).update(deleted_at=timezone.now())
    response = subscribe(admin, citizen)
    assert response.status_code == 409 and err(response) == "invalid_transition"
    assert not AuditLog.objects.filter(action="citizen.subscribed").exists()


def test_a_deleted_subscriber_is_no_longer_one(admin, citizen):
    subscribe(admin, citizen)
    CitizenAccount.objects.filter(pk=citizen.pk).update(deleted_at=timezone.now())
    assert admin.get(f"{BASE}{citizen.pk}/").json()["is_subscribed"] is False


def test_an_unknown_account_is_404(admin):
    response = admin.post(f"{BASE}00000000-0000-0000-0000-000000000000/subscribe/", {"reason": "x"}, format="json")
    assert response.status_code == 404


@pytest.mark.parametrize("who", OFFICIALS)
def test_only_the_super_admin_may_subscribe(api, world, citizen, who):
    """Only accounts.manage_citizen_accounts (the Super Admin): every other official, in any area, is refused."""
    client = api(world.users[who])
    assert subscribe(client, citizen).status_code == 403
    assert unsubscribe(client, citizen).status_code == 403
    assert not CitizenAccount.objects.get(pk=citizen.pk).subscribed_at


def test_a_citizen_login_cannot_subscribe_itself(api, citizen):
    client = api()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {issue_tokens(citizen.user)['access']}")
    assert subscribe(client, citizen).status_code == 403


def test_the_citizen_sees_it_in_their_own_account(api, admin, citizen):
    client = api()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {issue_tokens(citizen.user)['access']}")
    assert client.get(ACCOUNT).json()["is_subscribed"] is False
    subscribe(admin, citizen)
    assert client.get(ACCOUNT).json()["is_subscribed"] is True


# --- Who gets the discount: the wallet login next to the phone's token --------------------------------------------

def request_with(authorization: str | None):
    headers = {"HTTP_X_CITIZEN_TOKEN": "phone-token"}
    if authorization is not None:
        headers["HTTP_AUTHORIZATION"] = authorization
    return RequestFactory().post("/api/v1/citizen/service-requests/", **headers)


def test_a_subscribers_login_is_recognised(admin, citizen):
    subscribe(admin, citizen)
    assert subscriber_from_login(request_with(f"Bearer {issue_tokens(citizen.user)['access']}")) == citizen


def test_a_normal_citizen_is_not_a_subscriber(citizen):
    assert subscriber_from_login(request_with(f"Bearer {issue_tokens(citizen.user)['access']}")) is None


@pytest.mark.parametrize("case", ["none", "garbage", "expired", "official", "blocked", "deleted", "revoked"])
def test_a_missing_or_bad_login_never_fails_and_gets_the_normal_price(admin, world, citizen, case, settings):
    subscribe(admin, citizen)
    token = issue_tokens(citizen.user)["access"]
    header = f"Bearer {token}"
    if case == "none":
        header = None
    elif case == "garbage":
        header = "Bearer not-a-token"
    elif case == "expired":
        from datetime import timedelta

        from rest_framework_simplejwt.tokens import AccessToken

        old = AccessToken(token)
        old.set_exp(lifetime=-timedelta(minutes=1))
        header = f"Bearer {old}"
    elif case == "official":
        header = f"Bearer {issue_tokens(world.users['va_kolakaluru'])['access']}"
    elif case == "blocked":
        User.objects.filter(pk=citizen.user.pk).update(is_active=False)
    elif case == "deleted":
        CitizenAccount.objects.filter(pk=citizen.pk).update(deleted_at=timezone.now())
    elif case == "revoked":  # a password change or block raised the token version: the old login is stale
        User.objects.filter(pk=citizen.user.pk).update(token_version=citizen.user.token_version + 1)
    assert subscriber_from_login(request_with(header)) is None
