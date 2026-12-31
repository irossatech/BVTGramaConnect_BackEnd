"""The Super Admin's referrals, wallets and the CSV export (BVTGC-128; requirements J8, FR-29, FR-33, FR-35;
contract section 21, "Super Admin").

Only the Super Admin. A decision is one conditional UPDATE, so a second one gets 409 already_decided;
taking points away never takes the balance below zero; the export holds no full email or number.
"""

from __future__ import annotations

import csv
import io
import uuid
from datetime import timedelta

import pytest
from django.utils import timezone

from apps.accounts.models import RoleAssignment, User
from apps.audit.models import AuditLog
from apps.citizens import services_account as accounts
from apps.citizens.models import CitizenAccount
from apps.citizens.services import hash_android_id
from apps.citizens.services_account import canonical_email, hash_mobile
from apps.geography.areas import AreaRef
from apps.geography.models import AreaLevel
from apps.posts.models import CITIZEN_ROLE
from apps.wallet import services, views_admin
from apps.wallet.models import Referral, Wallet, WalletEntry

from .test_referrals import held_referral

pytestmark = pytest.mark.django_db

K, S = WalletEntry.Kind, WalletEntry.Status
REFERRALS = "/api/v1/admin/referrals/"
EXPORT = "/api/v1/admin/wallet/export/"
ENTRIES = "/api/v1/admin/wallet/entries/"
OFFICIALS = [
    "da_guntur", "da_krishna", "ma_tenali", "ma_mangalagiri", "ma_gannavaram", "va_kolakaluru", "va_nandivelugu",
    "va_kaza", "va_nidamanuru", "pm_kolakaluru", "pm_nandivelugu", "pm_kaza", "pm_nidamanuru",
]


@pytest.fixture
def wallet_on(settings):
    settings.WALLET_ENABLED = True
    settings.WALLET_PILOT_MANDALS = []
    return settings


def make_citizen(world, n: int, *, name: str | None = None) -> CitizenAccount:
    user = User.objects.create_user(username=f"citizen.w{n}", name=name or f"Citizen {n}", password="Nela@4821")
    ref = world.ref("kolakaluru")
    RoleAssignment.objects.assign(user, CITIZEN_ROLE, AreaRef(AreaLevel.VILLAGE, ref.id))
    email, mobile = f"person{n}@gmail.com", f"9{n:09d}"
    now = timezone.now()
    account = CitizenAccount.objects.create(
        user=user, village_id=ref.id, age_confirmed_at=now, consent_version="v1", consent_at=now,
        email=email, email_key=canonical_email(email), email_verified_at=now, mobile_hash=hash_mobile(mobile),
        mobile_last4=mobile[-4:], referral_code=f"WAL{n:05d}", signup_android_id_hash=hash_android_id(f"phone-{n}"),
    )
    Wallet.objects.create(holder=account.user)
    return account


@pytest.fixture
def pair(world, wallet_on):
    """Lakshmi invited Ravi: a PENDING referral, 50 and 20 points on hold."""
    referrer, friend = make_citizen(world, 1, name="లక్ష్మి"), make_citizen(world, 2, name="Ravi")
    return held_referral(friend, referrer)


@pytest.fixture
def admin(api, world):
    return api(world.users["super"])


def err(response) -> str:
    return response.json()["error"]["code"]


def cache(account) -> tuple[int, int]:
    wallet = Wallet.objects.get(holder=account.user)
    return wallet.held_points, wallet.confirmed_points


def routes(pair) -> list[tuple[str, str, dict | None]]:
    wallet = f"/api/v1/admin/wallets/{pair.referrer_id}/"
    return [
        ("get", REFERRALS, None),
        ("post", f"{REFERRALS}{pair.id}/confirm/", {"comment": "Checked"}),
        ("post", f"{REFERRALS}{pair.id}/reject/", {"comment": "Fake"}),
        ("get", wallet, None),
        ("post", wallet + "adjust/", {"points": 10, "reason": "Help-line fix"}),
        ("get", EXPORT + "?type=referrals&format=csv", None),
        ("get", ENTRIES, None),
    ]


def call(client, method, url, body):
    return client.get(url) if method == "get" else client.post(url, body, format="json")


def read_csv(response) -> list[list[str]]:
    text = response.content.decode("utf-8")
    assert text.startswith("﻿")
    return list(csv.reader(io.StringIO(text[1:])))


# --- Who may call ------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("index", range(7))
@pytest.mark.parametrize("name", OFFICIALS)
def test_no_other_official_may_call(api, world, pair, name, index):
    method, url, body = routes(pair)[index]
    response = call(api(world.users[name]), method, url, body)
    assert (response.status_code, err(response)) == (403, "permission_denied")
    pair.refresh_from_db()
    assert pair.status == Referral.Status.PENDING and cache(pair.referrer.citizen_account) == (50, 0)


@pytest.mark.parametrize("index", range(7))
def test_a_citizen_and_an_anonymous_caller_are_refused(api, pair, index):
    method, url, body = routes(pair)[index]
    assert call(api(pair.referrer), method, url, body).status_code == 403
    assert call(api(), method, url, body).status_code == 401
    assert cache(pair.referrer.citizen_account) == (50, 0)


@pytest.mark.parametrize("index", range(7))
def test_the_super_admin_may_call_each_one(admin, pair, index):
    method, url, body = routes(pair)[index]
    assert call(admin, method, url, body).status_code == 200


# --- Referrals -------------------------------------------------------------------------------------------------------

def test_the_list_counts_each_status_and_hides_full_details(admin, world, pair):
    done = held_referral(make_citizen(world, 3), make_citizen(world, 4))
    services.decide(done, confirm=False, reason_key="not_active")
    body = admin.get(REFERRALS).json()
    assert body["status_counts"] == {"PENDING": 1, "CONFIRMED": 0, "REJECTED": 1} and body["count"] == 2
    pending = admin.get(REFERRALS + "?status=PENDING").json()["results"]
    assert len(pending) == 1
    row = pending[0]
    assert row["id"] == str(pair.id) and row["allowed_actions"] == ["confirm", "reject"]
    assert row["referrer"] == {"id": str(pair.referrer_id), "name": "లక్ష్మి", "mobile_last4": "0001", "referral_code": "WAL00001",
        "is_official": False,
    }
    assert row["referee"]["name"] == "Ravi" and row["decided_by"] is None and row["reason_key"] is None
    rejected = admin.get(REFERRALS + "?status=REJECTED").json()["results"][0]
    assert (rejected["reason_key"], rejected["allowed_actions"]) == ("not_active", [])
    assert "person1@gmail.com" not in admin.get(REFERRALS).content.decode()
    assert err(admin.get(REFERRALS + "?status=done")) == "validation_error"


@pytest.mark.parametrize("q", ["ravi", "లక్ష్మి", "0002", "wal00001"])
def test_search_either_side(admin, world, pair, q):
    held_referral(make_citizen(world, 3), make_citizen(world, 4))
    body = admin.get(REFERRALS + f"?q={q}").json()
    assert [row["id"] for row in body["results"]] == [str(pair.id)]
    assert body["status_counts"]["PENDING"] == 1


def test_confirming_early_pays_both_at_once(admin, world, pair):
    response = admin.post(f"{REFERRALS}{pair.id}/confirm/", {"comment": "Known family, checked by phone"}, format="json")
    row = response.json()
    assert row["status"] == "CONFIRMED" and row["allowed_actions"] == []
    assert row["decided_by"] == {"id": str(world.users["super"].pk), "name": world.users["super"].name}
    assert row["comment"] == "Known family, checked by phone"
    assert cache(pair.referrer.citizen_account) == (0, 50) and cache(pair.referee) == (0, 20)
    entry = AuditLog.objects.get(action="referral.confirmed")
    assert (entry.via, entry.actor_id) == ("admin", world.users["super"].pk)


def test_rejecting_shows_the_comment_in_both_histories(admin, api, pair, english):
    admin.post(f"{REFERRALS}{pair.id}/reject/", {"comment": "Same family, two phones"}, format="json")
    pair.refresh_from_db()
    assert (pair.status, pair.reason_key) == (Referral.Status.REJECTED, "rejected")
    # BVTGC-217: only the inviter's reward was held; the friend keeps the welcome bonus paid at sign-up.
    assert cache(pair.referrer.citizen_account) == (0, 0) and cache(pair.referee) == (0, 20)
    entry = api(pair.referrer).get("/api/v1/wallet/").json()["results"][0]
    assert (entry["status"], entry["reason_key"], entry["reason"]) == ("CANCELLED", "rejected", "Same family, two phones")
    entry = api(pair.referee.user).get("/api/v1/wallet/").json()["results"][0]
    assert (entry["kind"], entry["status"]) == ("WELCOME_BONUS", "CONFIRMED")
    assert AuditLog.objects.get(action="referral.rejected").data["reason"] == "rejected"


def test_a_second_decision_is_409_with_the_row(admin, pair):
    User.objects.filter(pk=pair.referee.user_id).update(is_active=False)
    services.decide_due_referrals()  # the hourly job first: referee_blocked
    response = admin.post(f"{REFERRALS}{pair.id}/confirm/", {"comment": "late"}, format="json")
    assert (response.status_code, err(response)) == (409, "already_decided")
    assert response.json()["error"]["referral"]["status"] == "REJECTED"
    assert cache(pair.referrer.citizen_account) == (0, 0)


def test_a_decision_needs_a_comment_and_a_known_referral(admin, pair):
    assert err(admin.post(f"{REFERRALS}{pair.id}/reject/", {}, format="json")) == "validation_error"
    unknown = admin.post(f"{REFERRALS}{uuid.uuid4()}/reject/", {"comment": "x"}, format="json")
    assert (unknown.status_code, err(unknown)) == (404, "not_found")
    pair.refresh_from_db()
    assert pair.status == Referral.Status.PENDING


# --- One wallet and adjustments ----------------------------------------------------------------------------------------

def adjust(admin, account, points, reason="Help-line fix"):
    return admin.post(f"/api/v1/admin/wallets/{account.pk}/adjust/", {"points": points, "reason": reason}, format="json")


def test_adding_points_is_confirmed_at_once_with_the_reason(admin, api, world, pair, english):
    response = adjust(admin, pair.referrer.citizen_account, 30, "Missed reward, ticket 12")
    assert response.status_code == 200
    assert response.json() == {"confirmed_points": 30, "held_points": 50, "next_release_at": response.json()["next_release_at"]}
    entry = api(pair.referrer).get("/api/v1/wallet/").json()["results"][0]
    assert (entry["kind"], entry["points"], entry["status"], entry["reason"]) == ("ADJUSTMENT", 30, "CONFIRMED", "Missed reward, ticket 12")
    audit = AuditLog.objects.get(action="wallet.adjusted")
    assert (audit.actor_id, audit.data) == (world.users["super"].pk, {"points": 30, "reason": "Missed reward, ticket 12"})

    history = admin.get(f"/api/v1/admin/wallets/{pair.referrer_id}/").json()
    assert (history["confirmed_points"], history["held_points"], history["count"]) == (30, 50, 2)
    newest = history["results"][0]
    assert newest["created_by"] == {"id": str(world.users["super"].pk), "name": world.users["super"].name}
    assert history["results"][1]["referral_id"] == str(pair.id)


def test_taking_points_away_never_goes_below_zero(admin, pair):
    adjust(admin, pair.referrer.citizen_account, 40)
    assert adjust(admin, pair.referrer.citizen_account, -15).json()["confirmed_points"] == 25
    response = adjust(admin, pair.referrer.citizen_account, -26)
    assert (response.status_code, err(response)) == (409, "not_enough_points")
    assert response.json()["error"]["confirmed_points"] == 25
    assert cache(pair.referrer.citizen_account) == (50, 25)
    assert WalletEntry.objects.filter(kind=K.ADJUSTMENT).count() == 2
    assert AuditLog.objects.filter(action="wallet.adjusted").count() == 2
    assert services.check_wallets() == 0


@pytest.mark.parametrize("body", [
    {"points": 0, "reason": "x"},
    {"points": 100_001, "reason": "x"},
    {"points": -100_001, "reason": "x"},
    {"points": 5},
    {"points": 2.5, "reason": "x"},
])
def test_an_adjustment_needs_whole_points_and_a_reason(admin, pair, body):
    response = admin.post(f"/api/v1/admin/wallets/{pair.referrer_id}/adjust/", body, format="json")
    assert err(response) == "validation_error"
    assert not WalletEntry.objects.filter(kind=K.ADJUSTMENT).exists()


def test_no_adjustment_for_a_deleted_or_unknown_account(admin, pair):
    accounts.delete_account(pair.referrer.citizen_account, via="app")
    response = adjust(admin, pair.referrer.citizen_account, 10)
    assert (response.status_code, err(response)) == (409, "invalid_transition")
    unknown = admin.post(f"/api/v1/admin/wallets/{uuid.uuid4()}/adjust/", {"points": 1, "reason": "x"}, format="json")
    assert unknown.status_code == 404
    assert admin.get(f"/api/v1/admin/wallets/{uuid.uuid4()}/").status_code == 404


# --- Sending an adjustment again (client_ref, BACKEND.md item 3) ----------------------------------------------------

def adjust_ref(admin, account, points, ref, reason="Help-line fix"):
    return admin.post(
        f"/api/v1/admin/wallets/{account.pk}/adjust/", {"points": points, "reason": reason, "client_ref": ref},
        format="json",
    )


def test_the_same_client_ref_adds_the_points_once(admin, pair):
    account, ref = pair.referrer.citizen_account, str(uuid.uuid4())
    first = adjust_ref(admin, account, 30, ref)
    again = adjust_ref(admin, account, 30, ref)
    assert (first.status_code, again.status_code) == (200, 200)
    assert first.json() == again.json()
    assert again.json()["confirmed_points"] == 30
    assert cache(account) == (50, 30)
    assert WalletEntry.objects.filter(kind=K.ADJUSTMENT).count() == 1
    assert AuditLog.objects.filter(action="wallet.adjusted").count() == 1
    assert services.check_wallets() == 0


def test_the_same_client_ref_takes_points_away_once(admin, pair):
    account = pair.referrer.citizen_account
    adjust(admin, account, 40)
    ref = str(uuid.uuid4())
    assert adjust_ref(admin, account, -40, ref).json()["confirmed_points"] == 0
    again = adjust_ref(admin, account, -40, ref)  # would be 409 not_enough_points as a new adjustment
    assert (again.status_code, again.json()["confirmed_points"]) == (200, 0)
    assert WalletEntry.objects.filter(kind=K.ADJUSTMENT).count() == 2
    assert services.check_wallets() == 0


def test_a_new_client_ref_or_none_is_a_new_adjustment(admin, pair):
    account = pair.referrer.citizen_account
    adjust_ref(admin, account, 10, str(uuid.uuid4()))
    adjust_ref(admin, account, 10, str(uuid.uuid4()))
    adjust(admin, account, 10)
    adjust(admin, account, 10)
    assert cache(account) == (50, 40)
    assert AuditLog.objects.filter(action="wallet.adjusted").count() == 4


def test_one_client_ref_on_two_wallets_counts_on_each(admin, pair):
    ref = str(uuid.uuid4())
    adjust_ref(admin, pair.referrer.citizen_account, 5, ref)
    adjust_ref(admin, pair.referee, 7, ref)
    assert cache(pair.referrer.citizen_account) == (50, 5)
    assert cache(pair.referee) == (0, 27)  # its 20 welcome points are already confirmed


def test_a_refused_adjustment_can_be_sent_again_with_the_same_ref(admin, pair):
    account, ref = pair.referrer.citizen_account, str(uuid.uuid4())
    refused = adjust_ref(admin, account, -10, ref)
    assert (refused.status_code, err(refused)) == (409, "not_enough_points")
    adjust(admin, account, 10)
    assert adjust_ref(admin, account, -10, ref).json()["confirmed_points"] == 0
    assert WalletEntry.objects.filter(kind=K.ADJUSTMENT).count() == 2


def test_a_client_ref_must_be_a_uuid(admin, pair):
    response = adjust_ref(admin, pair.referrer.citizen_account, 10, "not-a-uuid")
    assert (response.status_code, err(response)) == (400, "validation_error")
    assert "client_ref" in response.json()["error"]["fields"]
    assert not WalletEntry.objects.filter(kind=K.ADJUSTMENT).exists()


def test_two_saves_at_the_same_moment_count_once(admin, pair, monkeypatch):
    """The other request wrote the entry between this one's check and its insert: the duplicate key rolls this
    one's balance change back, and the answer is the summary."""
    account = pair.referrer.citizen_account
    ref = uuid.uuid4()
    real = services._adjust_once

    def the_other_request_first(wallet, user, points, **kwargs):
        real(wallet, user, points, **kwargs)
        return real(wallet, user, points, **kwargs)

    monkeypatch.setattr(services, "_adjust_once", the_other_request_first)
    result = services.adjust(account, 25, reason="x", by=None, via="console", client_ref=ref)
    assert result["confirmed_points"] == 25
    assert cache(account) == (50, 25)
    assert WalletEntry.objects.filter(kind=K.ADJUSTMENT).count() == 1
    assert AuditLog.objects.filter(action="wallet.adjusted").count() == 1
    assert services.check_wallets() == 0


# --- The CSV export -----------------------------------------------------------------------------------------------------

def test_the_referrals_export_holds_no_full_email_or_number(admin, world, pair):
    rows = read_csv(admin.get(EXPORT + "?type=referrals&format=csv&q=ravi"))
    header, line = rows[0], rows[1]
    assert len(rows) == 2 and header[:4] == ["id", "started", "confirm_after", "status"]
    data = dict(zip(header, line))
    assert (data["referrer_name"], data["referrer_mobile_last4"], data["referrer_email"]) == ("లక్ష్మి", "0001", "p***@gmail.com")
    assert data["status"] == "PENDING" and "+05:30" not in data["started"]
    content = admin.get(EXPORT + "?type=referrals").content.decode()
    assert "person1@gmail.com" not in content and "9000000001" not in content
    exported = [entry.data for entry in AuditLog.objects.filter(action="report.exported")]
    assert {"report": "wallet_referrals", "filters": {"type": "referrals"}, "format": "csv"} in exported
    assert {"report": "wallet_referrals", "filters": {"type": "referrals", "q": "(given)"}, "format": "csv"} in exported


def test_the_super_admins_rows_carry_the_release_date_too(admin, pair):
    """BVTGC-157: an entry row in the console says when a held entry is decided, as the citizen's wallet does."""
    rows = admin.get(ENTRIES).json()["results"]
    held = [row for row in rows if row["status"] == "HELD"]
    assert held, rows  # at least the referrer's reward
    assert all(row["release_at"] is not None for row in held)
    assert all(row["release_at"] is None for row in rows if row["status"] != "HELD")
    reward = next(r for r in admin.get(f"/api/v1/admin/wallets/{pair.referrer_id}/").json()["results"] if r["kind"] == "REFERRAL_REWARD")
    assert reward["status"] == "HELD" and reward["release_at"] is not None


def test_the_entries_export_filters(admin, pair, english):
    adjust(admin, pair.referrer.citizen_account, 5, "Fix")
    one = read_csv(admin.get(EXPORT + f"?type=entries&account_id={pair.referrer_id}&kind=ADJUSTMENT"))
    assert len(one) == 2
    data = dict(zip(one[0], one[1]))
    assert (data["kind"], data["points"], data["reason"], data["status"]) == ("ADJUSTMENT", "5", "Fix", "CONFIRMED")
    assert data["email"] == "p***@gmail.com" and data["created_by"]
    every = read_csv(admin.get(EXPORT + "?type=entries"))
    assert len(every) == 4  # header, the reward, the welcome bonus, the adjustment
    today = timezone.localdate()
    assert len(read_csv(admin.get(EXPORT + f"?type=entries&from={today}&to={today}"))) == 4
    assert len(read_csv(admin.get(EXPORT + f"?type=entries&to={today - timedelta(days=1)}"))) == 1


@pytest.mark.parametrize("query", [
    "", "?type=points", "?type=entries&format=json", "?type=entries&from=25-11-2026", "?type=entries&kind=GIFT",
    "?type=entries&account_id=12",
])
def test_bad_export_requests_answer_in_json(admin, pair, query):
    response = admin.get(EXPORT + query)
    assert response.status_code == 400 and response["Content-Type"].startswith("application/json")
    assert err(response) == "validation_error"
    assert not AuditLog.objects.filter(action="report.exported").exists()


def test_too_many_rows_is_refused_not_cut(admin, pair, monkeypatch):
    monkeypatch.setattr(views_admin, "EXPORT_MAX_ROWS", 1)
    response = admin.get(EXPORT + "?type=entries&format=csv")
    assert (response.status_code, err(response)) == (400, "validation_error")
    assert not AuditLog.objects.filter(action="report.exported").exists()


# --- Every entry, for the console's Wallet entries tab (BVTGC-151) ---------------------------------------------------

def test_the_list_shows_every_entry_newest_first_without_full_details(admin, pair):
    adjust(admin, pair.referrer.citizen_account, 5, "Fix")
    body = admin.get(ENTRIES).json()
    assert body["count"] == 3 and [row["kind"] for row in body["results"]][0] == "ADJUSTMENT"
    newest = body["results"][0]
    assert newest["citizen"] == {"id": str(pair.referrer_id), "name": "లక్ష్మి", "mobile_last4": "0001", "is_official": False}
    assert newest["created_by"]["name"] and newest["reason"] == "Fix" and newest["points"] == 5
    held = {row["kind"]: row for row in body["results"][1:]}
    assert held["WELCOME_BONUS"]["citizen"]["name"] == "Ravi" and held["WELCOME_BONUS"]["referral_id"] == str(pair.id)
    assert set(newest) == {
        "id", "points", "kind", "status", "reason_key", "reason", "created_at", "decided_at", "release_at", "created_by",
        "referral_id", "citizen", "active_days", "active_days_needed", "hold_key",  # hold progress (#21)
        "days",  # a stay-active bonus step (BVTGC-217)
    }
    content = admin.get(ENTRIES).content.decode()
    assert "person1@gmail.com" not in content and "9000000001" not in content


@pytest.mark.parametrize("query, kinds", [
    ("?kind=WELCOME_BONUS", ["WELCOME_BONUS"]),
    ("?status=CONFIRMED", ["ADJUSTMENT", "WELCOME_BONUS"]),  # the welcome bonus is confirmed at once (BVTGC-217)
    ("?status=HELD&kind=REFERRAL_REWARD", ["REFERRAL_REWARD"]),
])
def test_the_filters_match_the_export(admin, pair, query, kinds):
    adjust(admin, pair.referrer.citizen_account, 5, "Fix")
    assert [row["kind"] for row in admin.get(ENTRIES + query).json()["results"]] == kinds


def test_one_citizen_and_dates(admin, pair):
    rows = admin.get(ENTRIES + f"?account_id={pair.referee_id}").json()["results"]
    assert [row["kind"] for row in rows] == ["WELCOME_BONUS"]
    today = timezone.localdate()
    assert admin.get(ENTRIES + f"?from={today}&to={today}").json()["count"] == 2
    assert admin.get(ENTRIES + f"?to={today - timedelta(days=1)}").json()["count"] == 0


@pytest.mark.parametrize("query", ["?kind=GIFT", "?status=DONE", "?account_id=12", "?from=25-11-2026"])
def test_a_bad_filter_is_400(admin, pair, query):
    assert err(admin.get(ENTRIES + query)) == "validation_error"


def test_pages_and_a_fixed_number_of_queries(admin, world, pair, django_assert_max_num_queries):
    for n in range(3, 14):  # 11 more referrals: 22 more entries, 24 in all
        held_referral(make_citizen(world, n + 20), make_citizen(world, n))
    first = admin.get(ENTRIES + "?page_size=10").json()
    assert first["count"] == 24 and len(first["results"]) == 10 and first["next"]
    with django_assert_max_num_queries(12):
        admin.get(ENTRIES + "?page_size=50")
