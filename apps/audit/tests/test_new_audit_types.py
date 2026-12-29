"""Wallet, Citizens and Services audit types, and the Dashboard's risk counts (console review item 3, 2026-12-29).

Before, every wallet.*, referral.*, citizen.*, distributor.*, service_request.*, service.* and bill.* entry was
filed under System. The expected type is written out here from the rule, not read from TYPE_BY_PREFIX.
"""

import importlib
from datetime import timedelta

import pytest
from django.apps import apps as django_apps
from django.utils import timezone

from apps.audit.models import AuditLog
from apps.audit.services import record

pytestmark = pytest.mark.django_db

backfill = importlib.import_module("apps.audit.migrations.0005_backfill_new_audit_types")

EXPECTED = {
    "wallet.adjusted": "wallet",
    "wallet.stay_bonus": "wallet",
    "referral.confirmed": "wallet",
    "citizen.blocked": "citizens",
    "citizen.account_viewed": "citizens",
    "distributor.citizens_moved": "citizens",
    "service_request.created": "services",
    "service.updated": "services",
    "bill.created": "services",
    "product.created": "services",
    # Unchanged: still System, or their own type.
    "ad.created": "system",
    "contact.created": "system",
    "contact_type.created": "system",
    "push.failed": "system",
    "post.published": "posts",
}


@pytest.mark.parametrize("action,expected", EXPECTED.items())
def test_new_entries_get_their_type(action, expected):
    assert record(action).type == expected


@pytest.mark.parametrize("wanted", ["wallet", "citizens", "services"])
def test_audit_list_filters_by_new_type(api, world, wanted):
    for action in EXPECTED:
        record(action)
    response = api(world.users["super"]).get(f"/api/v1/audit/?type={wanted}&page_size=100")
    assert response.status_code == 200, response.content
    data = response.json()
    listed = sorted(row["action"] for row in data["results"])
    assert listed == sorted(a for a, t in EXPECTED.items() if t == wanted)
    assert data["counts_by_type"][wanted] == len(listed)


def test_csv_export_takes_new_type(api, world):
    record("wallet.adjusted")
    record("citizen.blocked")
    response = api(world.users["super"]).get("/api/v1/audit/export/?format=csv&type=wallet")
    assert response.status_code == 200
    body = b"".join(response.streaming_content).decode("utf-8-sig") if response.streaming else response.content.decode("utf-8-sig")
    assert "wallet.adjusted" in body
    assert "citizen.blocked" not in body


def test_backfill_moves_old_system_rows_only():
    old = {action: AuditLog.objects.create(action=action, type="system") for action in EXPECTED if action != "post.published"}
    posts = AuditLog.objects.create(action="post.published", type="posts")

    backfill.forwards(django_apps, None)
    backfill.forwards(django_apps, None)  # twice changes nothing more

    for action, row in old.items():
        assert AuditLog.objects.get(pk=row.pk).type == EXPECTED[action], action
    assert AuditLog.objects.get(pk=posts.pk).type == "posts"

    backfill.backwards(django_apps, None)
    assert set(AuditLog.objects.exclude(pk=posts.pk).values_list("type", flat=True)) == {"system"}


def test_dashboard_risk_counts_last_7_days_only(api, world):
    now = timezone.now()
    for action, n in (("wallet.mismatch", 2), ("push.failed", 1), ("auth.locked_out", 3), ("email.failed", 1)):
        for _ in range(n):
            record(action)
    old = record("wallet.mismatch")
    AuditLog.objects.filter(pk=old.pk).update(created_at=now - timedelta(days=8))  # outside the window
    record("wallet.adjusted")  # not a risk

    response = api(world.users["super"]).get("/api/v1/admin/dashboard/")
    assert response.status_code == 200, response.content
    assert response.json()["risk"] == {"wallet_mismatch": 2, "push_failed": 1, "email_failed": 1, "locked_out": 3}


def test_dashboard_risk_is_zero_when_quiet(api, world):
    response = api(world.users["super"]).get("/api/v1/admin/dashboard/")
    assert response.json()["risk"] == {"wallet_mismatch": 0, "push_failed": 0, "email_failed": 0, "locked_out": 0}
