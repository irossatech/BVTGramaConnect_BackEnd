"""Reports on the wallet, referrals and banners (2026-12-17; contract section 8, "Reports")."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone

from apps.accounts.models import RoleAssignment, User
from apps.ads.models import AdView
from apps.audit.models import AuditLog
from apps.ads.tests.test_ad_views import make_ad, phone, view
from apps.ads.tests.test_officials_ads import logged_in
from apps.citizens.models import CitizenAccount
from apps.wallet import services
from apps.wallet.models import Referral, WalletEntry
from apps.wallet.tests.test_referrals import make_citizen
from apps.web_admin import growth_reports

pytestmark = pytest.mark.django_db

R = "/api/v1/admin/reports/"
WALLET_REPORTS = ["wallet", "referrals-by-area", "top-referrers"]
ALL = [*WALLET_REPORTS, "banners"]


@pytest.fixture
def wallet_on(settings):
    settings.WALLET_ENABLED = True
    settings.WALLET_PILOT_MANDALS = []
    return settings


@pytest.fixture
def referrals(world, wallet_on):
    """Citizen 1 invites citizens 2 and 3 (confirmed at once); the Mandal Admin invites citizen 4."""
    inviter = make_citizen(world, 1, phone="a")
    services.start_referral(make_citizen(world, 2, phone="b"), inviter)
    services.start_referral(make_citizen(world, 3, phone="c"), inviter)
    official = world.users["ma_tenali"]
    RoleAssignment.objects.assign(official, "DISTRIBUTOR", world.ref("kolakaluru"))  # only Distributors earn (BVTGC-258)
    User.objects.filter(pk=official.pk).update(referral_code="OFFCODE1", wallet_android_id_hash="phone-o")
    official.refresh_from_db()
    services.ensure_wallet(official)
    services.start_referral(make_citizen(world, 4, phone="d"), official)
    return inviter, official


def test_wallet_report(api, world, referrals):
    data = api(world.users["super"]).get(f"{R}wallet/?days=30").json()
    assert data["days"] == 30
    assert data["accounts"] == {"new": 4, "total": 4, "deleted": 0}
    assert data["referrals"] == {"confirmed": 3, "rejected": 0, "by_officials": 1, "by_citizens": 2}
    # 2 x 50 for the citizen inviter, 100 for the official (twice the reward); 3 x 20 welcome bonuses.
    assert data["points_given"] == {
        "REFERRAL_REWARD": 200, "WELCOME_BONUS": 60, "ADJUSTMENT": 0, "STAY_BONUS": 0, "POST_REWARD": 0,
    }
    assert data["points_balance"] == 260


def test_the_window_leaves_older_rows_out(api, world, referrals):
    old = timezone.now() - timedelta(days=40)
    Referral.objects.update(decided_at=old)
    WalletEntry.objects.update(decided_at=old)
    User.objects.filter(citizen_account__isnull=False).update(created_at=old)
    data = api(world.users["super"]).get(f"{R}wallet/?days=30").json()
    assert data["accounts"]["new"] == 0 and data["accounts"]["total"] == 4
    assert data["referrals"]["confirmed"] == 0
    assert set(data["points_given"].values()) == {0}
    assert data["points_balance"] == 260  # the balance is now, not the window


def test_a_deleted_account_counts_as_deleted(api, world, referrals):
    CitizenAccount.objects.filter(referral_code="REF00004").update(deleted_at=timezone.now())
    assert api(world.users["super"]).get(f"{R}wallet/").json()["accounts"] == {"new": 4, "total": 3, "deleted": 1}


def test_referrals_by_area_rolls_up_the_new_citizens_village(api, world, referrals):
    data = api(world.users["super"]).get(f"{R}referrals-by-area/?days=30").json()
    guntur = next(row for row in data if row["district"]["id"] == world.ref("guntur").id)
    assert (guntur["referrals"], guntur["new_accounts"], guntur["points"]) == (3, 4, 260)
    assert [m["mandal"]["id"] for m in guntur["mandals"]] == [world.ref("tenali").id]
    assert guntur["mandals"][0]["referrals"] == 3
    krishna = next(row for row in data if row["district"]["id"] == world.ref("krishna").id)
    assert (krishna["referrals"], krishna["mandals"]) == (0, [])


def test_top_referrers_by_type(api, world, referrals):
    inviter, official = referrals
    client = api(world.users["super"])
    citizens = client.get(f"{R}top-referrers/?days=30&type=citizen").json()
    assert citizens["count"] == 1 and citizens["days"] == 30
    (row,) = citizens["results"]
    assert row == {
        "name": "Citizen 1", "role": "CITIZEN", "area": row["area"], "referrals": 2, "points": 100,
        "referral_code": "REF00001",
    }
    assert row["area"]["id"] == world.ref("kolakaluru").id
    (row,) = client.get(f"{R}top-referrers/?type=official").json()["results"]
    assert (row["name"], row["role"], row["referrals"], row["points"], row["referral_code"]) == (
        official.name, "MANDAL_ADMIN", 1, 100, "OFFCODE1",
    )
    assert client.get(f"{R}top-referrers/?type=everyone").status_code == 400


def test_banners_count_citizen_and_official_views_apart(api, world):
    ad = make_ad(world, "tenali")
    view(phone(world, 1), ad)
    view(phone(world, 2), ad)
    view(logged_in(world.users["ma_tenali"]), ad)
    quiet = make_ad(world, "kolakaluru", title="Quiet")
    old = make_ad(world, "kolakaluru", title="Old", starts_on=timezone.localdate() - timedelta(days=90),
                  ends_on=timezone.localdate() - timedelta(days=60))
    data = api(world.users["super"]).get(f"{R}banners/?days=30").json()
    rows = {row["title"]: row for row in data["results"]}
    assert set(rows) == {"Eye camp", "Quiet"}  # Old ran before the window and was not seen in it
    assert [row["title"] for row in data["results"]][0] == "Eye camp"
    assert {k: rows["Eye camp"][k] for k in ("views", "citizen_views", "official_views", "kind")} == {
        "views": 3, "citizen_views": 2, "official_views": 1, "kind": "image",
    }
    assert rows["Quiet"]["views"] == 0
    assert quiet.pk and old.pk


def test_banner_views_before_the_window_are_left_out(api, world):
    ad = make_ad(world, "tenali")
    view(phone(world, 1), ad)
    AdView.objects.update(created_at=timezone.now() - timedelta(days=10))
    view(phone(world, 2), ad)
    (row,) = api(world.users["super"]).get(f"{R}banners/?days=7").json()["results"]
    assert (row["views"], row["citizen_views"]) == (1, 1)


@pytest.mark.parametrize("report", ALL)
@pytest.mark.parametrize("days, ok", [("1", True), ("366", True), ("0", False), ("367", False), ("x", False)])
def test_days_limits(api, world, wallet_on, report, days, ok):
    response = api(world.users["super"]).get(f"{R}{report}/?days={days}")
    assert response.status_code == (200 if ok else 400), response.content[:200]


@pytest.mark.parametrize("report", WALLET_REPORTS)
def test_wallet_reports_are_404_while_the_wallet_is_off(api, world, settings, report):
    settings.WALLET_ENABLED = False
    assert api(world.users["super"]).get(f"{R}{report}/").status_code == 404
    assert api(world.users["super"]).get(f"{R}{report}/export/?format=csv").status_code == 404


def test_banners_work_while_the_wallet_is_off(api, world, settings):
    settings.WALLET_ENABLED = False
    assert api(world.users["super"]).get(f"{R}banners/").status_code == 200


@pytest.mark.parametrize("report, perm", [*[(r, "wallet.view_wallets") for r in WALLET_REPORTS], ("banners", "ads.manage_ad")])
def test_each_report_needs_its_own_permission(api, world, wallet_on, monkeypatch, report, perm):
    real = growth_reports.authz.can
    monkeypatch.setattr(growth_reports.authz, "can", lambda user, p, *a, **k: p != perm and real(user, p, *a, **k))
    for url in (f"{R}{report}/", f"{R}{report}/export/?format=csv"):
        response = api(world.users["super"]).get(url)
        assert (response.status_code, response.json()["error"]["code"]) == (403, "permission_denied")


@pytest.mark.parametrize("report", ALL)
@pytest.mark.parametrize("actor", ["da_guntur", "ma_tenali", "va_kolakaluru"])
def test_only_super_admins_see_them(api, world, wallet_on, report, actor):
    assert api(world.users[actor]).get(f"{R}{report}/").status_code == 403


@pytest.mark.parametrize("report", ALL)
def test_csv_export_has_a_bom_no_contact_details_and_is_audited(api, world, referrals, report):
    make_ad(world, "tenali", title="Eye camp")
    response = api(world.users["super"]).get(f"{R}{report}/export/?format=csv&days=30&type=citizen")
    assert response.status_code == 200, response.content[:200]
    text = response.content.decode("utf-8")
    assert text.startswith("﻿")
    for account in CitizenAccount.objects.all():
        assert account.email not in text
    for user in User.objects.exclude(mobile="").exclude(mobile__isnull=True):
        assert user.mobile not in text
    assert AuditLog.objects.filter(action="report.exported", data__report=report).exists()


def test_no_contact_details_in_the_json_rows(api, world, referrals):
    client = api(world.users["super"])
    body = "".join(
        client.get(url).content.decode("utf-8")
        for url in (f"{R}top-referrers/?type=citizen", f"{R}top-referrers/?type=official", f"{R}referrals-by-area/")
    )
    for account in CitizenAccount.objects.all():
        assert account.email not in body
    for user in User.objects.exclude(mobile="").exclude(mobile__isnull=True):
        assert user.mobile not in body
