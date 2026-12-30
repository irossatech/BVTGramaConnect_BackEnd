"""Wallet points and monthly limits take at most 500 (2026-12-30; were 10,000 and 1,000).

referral_reward_points, welcome_bonus_points, official_post_points and citizen_post_points: 0 to 500.
referrals_per_month and official_referrals_per_month: 0 to 500, 0 is no limit. distributor_referral_points: 1 to 500
(test_distributor_referral_points.py). Outside the range: 400 validation_error on the field, nothing saved.
"""

import pytest

from apps.posts.models import SettingOverride

pytestmark = pytest.mark.django_db

SETTINGS = "/api/v1/admin/settings/"
FIELDS = {
    "referral_reward_points": "REFERRAL_REWARD_POINTS",
    "welcome_bonus_points": "WELCOME_BONUS_POINTS",
    "official_post_points": "OFFICIAL_POST_POINTS",
    "citizen_post_points": "CITIZEN_POST_POINTS",
    "referrals_per_month": "REFERRALS_PER_MONTH",
    "official_referrals_per_month": "OFFICIAL_REFERRALS_PER_MONTH",
}


@pytest.mark.parametrize("field", FIELDS)
@pytest.mark.parametrize("value", [0, 10, 500])
def test_0_to_500_is_saved(api, world, field, value):
    saved = api(world.users["super"]).patch(SETTINGS, {field: value}, format="json")
    assert saved.status_code == 200, saved.json()
    assert saved.json()[field] == value


@pytest.mark.parametrize("field", FIELDS)
@pytest.mark.parametrize("value", [501, 1000, 10_000, -1])
def test_outside_0_to_500_is_refused_on_the_field(api, world, field, value):
    refused = api(world.users["super"]).patch(SETTINGS, {field: value}, format="json")
    assert refused.status_code == 400
    error = refused.json()["error"]
    assert error["code"] == "validation_error" and field in error["fields"]
    assert not SettingOverride.objects.filter(key=FIELDS[field]).exists()
