"""A Distributor's referral reward in plain points (owner's decision of 2026-12-30; contract section 21).

distributor_referral_points (1 to 500 since 2026-12-30; first 1 to 100) replaces "official_referral_multiplier x referral_reward_points": it is in
GET and PATCH /admin/settings/ and GET /app-config/, kept on each referral when it starts, and new referrals carry
reward_multiplier 1. Older referrals keep what they started with. "My referrals", the Super Admin's list and the
CSV export show the real points.
"""

from __future__ import annotations

import csv
import importlib
import io

import pytest
from django.apps import apps as django_apps

from apps.posts.models import SettingOverride
from apps.wallet import services
from apps.wallet.models import Referral, WalletEntry
from conftest import make_official

from .test_distributor_referrals import MINE, reward_entries, with_wallet
from .test_referrals import make_citizen

pytestmark = pytest.mark.django_db

S = WalletEntry.Status
SETTINGS, APP_CONFIG = "/api/v1/admin/settings/", "/api/v1/app-config/"
REFERRALS, EXPORT = "/api/v1/admin/referrals/", "/api/v1/admin/wallet/export/"


@pytest.fixture(autouse=True)
def wallet_on(settings):
    settings.WALLET_ENABLED = True
    settings.WALLET_PILOT_MANDALS = []
    return settings


@pytest.fixture
def distributor(world):
    official = make_official(world, "dist_kolakaluru", "DISTRIBUTOR", "kolakaluru", "9000011111")
    return with_wallet(official, "DIST0001")


# --- The setting -----------------------------------------------------------------------------------------------

def test_the_settings_and_app_config_carry_it(api, world):
    assert api(world.users["super"]).get(SETTINGS).json()["distributor_referral_points"] == 100
    assert api().get(APP_CONFIG).json()["distributor_referral_points"] == 100


@pytest.mark.parametrize("value", [1, 37, 100, 500])
def test_the_super_admin_saves_1_to_500(api, world, value):
    saved = api(world.users["super"]).patch(SETTINGS, {"distributor_referral_points": value}, format="json")
    assert saved.status_code == 200, saved.json()
    assert saved.json()["distributor_referral_points"] == value
    assert api().get(APP_CONFIG).json()["distributor_referral_points"] == value


@pytest.mark.parametrize("value", [0, -5, 501, 1000, 2.5, "lots"])
def test_outside_1_to_500_is_refused_on_the_field(api, world, value):
    refused = api(world.users["super"]).patch(SETTINGS, {"distributor_referral_points": value}, format="json")
    assert refused.status_code == 400
    error = refused.json()["error"]
    assert error["code"] == "validation_error" and "distributor_referral_points" in error["fields"]
    assert not SettingOverride.objects.filter(key="DISTRIBUTOR_REFERRAL_POINTS").exists()


@pytest.mark.parametrize("who", ["da_guntur", "ma_tenali", "va_kolakaluru", "pm_kolakaluru"])
def test_only_the_super_admin_changes_it(api, world, who):
    refused = api(world.users[who]).patch(SETTINGS, {"distributor_referral_points": 5}, format="json")
    assert refused.status_code == 403
    assert not SettingOverride.objects.filter(key="DISTRIBUTOR_REFERRAL_POINTS").exists()


# --- Paying it ---------------------------------------------------------------------------------------------------

def test_a_distributor_gets_exactly_the_points_not_a_multiple(api, world, distributor, wallet_on):
    wallet_on.REFERRAL_REWARD_POINTS = 40
    wallet_on.OFFICIAL_REFERRAL_MULTIPLIER = 3
    api(world.users["super"]).patch(SETTINGS, {"distributor_referral_points": 25}, format="json")
    referral = services.start_referral(make_citizen(world, 1, phone="friend"), distributor)
    assert reward_entries(distributor) == [(25, S.CONFIRMED)]
    assert (referral.reward_multiplier, referral.reward_points) == (1, 25)


def test_a_citizen_still_earns_the_citizen_reward(world, wallet_on):
    wallet_on.DISTRIBUTOR_REFERRAL_POINTS = 90
    referrer = make_citizen(world, 1, phone="a")
    referral = services.start_referral(make_citizen(world, 2, phone="b"), referrer)
    assert (referral.reward_multiplier, referral.reward_points) == (1, 50)


def test_another_official_still_earns_nothing(world):
    official = with_wallet(world.users["va_kolakaluru"], "OFFVA001")
    referral = services.start_referral(make_citizen(world, 1, phone="friend"), official)
    assert (referral.reward_multiplier, referral.reward_points) == (0, 0)
    assert reward_entries(official) == []


# --- Older referrals keep their points ---------------------------------------------------------------------------

def older_referral(world, distributor, n=1):
    """A Distributor referral made before 2026-12-30: multiplier 2, no points kept on it, no reward entry."""
    referral = services.start_referral(make_citizen(world, n, phone=f"old{n}"), distributor)
    WalletEntry.objects.filter(referral=referral).delete()
    Referral.objects.filter(pk=referral.pk).update(reward_multiplier=2, reward_points=None)
    referral.refresh_from_db()
    return referral


def test_an_older_referral_keeps_the_multiplier_it_started_with(api, world, distributor, wallet_on):
    older_referral(world, distributor)
    wallet_on.DISTRIBUTOR_REFERRAL_POINTS = 10
    (row,) = api(distributor).get(MINE).json()["results"]
    assert row["points"] == 100  # 2 x 50, not the new 10
    (admin_row,) = api(world.users["super"]).get(REFERRALS).json()["results"]
    assert (admin_row["reward_multiplier"], admin_row["points"]) == (2, 100)


def test_an_older_referral_with_a_reward_entry_shows_what_was_paid(api, world, distributor, wallet_on):
    referral = services.start_referral(make_citizen(world, 1, phone="friend"), distributor)
    Referral.objects.filter(pk=referral.pk).update(reward_multiplier=2, reward_points=None)
    wallet_on.DISTRIBUTOR_REFERRAL_POINTS = 10
    (row,) = api(distributor).get(MINE).json()["results"]
    assert row["points"] == 100


# --- The lists show the real points ------------------------------------------------------------------------------

def test_my_referrals_and_the_admin_list_show_the_real_points(api, world, distributor, wallet_on):
    wallet_on.DISTRIBUTOR_REFERRAL_POINTS = 35
    services.start_referral(make_citizen(world, 1, phone="friend"), distributor)
    (row,) = api(distributor).get(MINE).json()["results"]
    assert row["points"] == 35
    (admin_row,) = api(world.users["super"]).get(REFERRALS).json()["results"]
    assert (admin_row["reward_multiplier"], admin_row["points"]) == (1, 35)


def test_an_unpaid_reward_shows_0_in_the_admin_list(api, world, distributor):
    referral = services.start_referral(make_citizen(world, 1, phone="friend"), distributor)
    WalletEntry.objects.filter(referral=referral, kind=WalletEntry.Kind.REFERRAL_REWARD).update(status=S.CANCELLED)
    (admin_row,) = api(world.users["super"]).get(REFERRALS).json()["results"]
    assert admin_row["points"] == 0


def test_the_csv_export_has_the_points(api, world, distributor, wallet_on):
    wallet_on.DISTRIBUTOR_REFERRAL_POINTS = 35
    services.start_referral(make_citizen(world, 1, phone="friend"), distributor)
    older_referral(world, distributor, n=2)
    citizen = make_citizen(world, 3, phone="c")
    services.start_referral(make_citizen(world, 4, phone="d"), citizen)
    export = api(world.users["super"]).get(EXPORT, {"type": "referrals", "format": "csv"})
    assert export.status_code == 200
    rows = list(csv.DictReader(io.StringIO(export.content.decode("utf-8-sig"))))
    found = sorted((row["referrer_official"], row["reward_multiplier"], row["points"]) for row in rows)
    assert found == [("no", "1", "50"), ("yes", "1", "35"), ("yes", "2", "100")]


# --- The starting value on each server -----------------------------------------------------------------------------

migration = importlib.import_module("apps.posts.migrations.0020_distributor_referral_points")


def stored():
    return SettingOverride.objects.filter(key="DISTRIBUTOR_REFERRAL_POINTS").values_list("value", flat=True).first()


def test_with_nothing_saved_no_row_is_written_and_the_default_is_used():
    migration.starting_value(django_apps, None)
    assert stored() is None


@pytest.mark.parametrize(
    "saved, expected",
    [
        ({"OFFICIAL_REFERRAL_MULTIPLIER": 3, "REFERRAL_REWARD_POINTS": 20}, 60),
        ({"OFFICIAL_REFERRAL_MULTIPLIER": 3}, 100),  # 3 x 50 = 150, at most 100
        ({"REFERRAL_REWARD_POINTS": 30}, 60),  # 2 x 30
        ({"OFFICIAL_REFERRAL_MULTIPLIER": 1, "REFERRAL_REWARD_POINTS": 0}, 1),  # never below 1
    ],
)
def test_saved_values_give_the_multiplier_times_the_citizen_reward_at_most_100(saved, expected):
    for key, value in saved.items():
        SettingOverride.objects.create(key=key, value=value)
    migration.starting_value(django_apps, None)
    assert stored() == expected


def test_a_value_already_saved_is_kept():
    SettingOverride.objects.create(key="OFFICIAL_REFERRAL_MULTIPLIER", value=3)
    SettingOverride.objects.create(key="DISTRIBUTOR_REFERRAL_POINTS", value=12)
    migration.starting_value(django_apps, None)
    assert stored() == 12


def test_the_reverse_removes_the_row():
    SettingOverride.objects.create(key="DISTRIBUTOR_REFERRAL_POINTS", value=12)
    migration.remove(django_apps, None)
    assert stored() is None
