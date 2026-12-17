"""Banners on every official's Home and officials counted as ad views (owner's decisions of 2026-12-16; distributor
plan, sections 3 and 4). Contract section 17."""

from __future__ import annotations

import pytest
from django.core.cache import caches
from rest_framework.test import APIClient

from apps.accounts.tokens import issue_tokens
from apps.ads.models import Ad, AdView
from conftest import make_official

from .test_ad_views import make_ad, phone, view

pytestmark = pytest.mark.django_db

ADS = "/api/v1/ads/"


@pytest.fixture(autouse=True)
def fresh_throttle():
    caches["throttle"].clear()
    yield
    caches["throttle"].clear()


def titles(response) -> set[str]:
    assert response.status_code == 200, response.content[:300]
    return {row["title"] for row in response.json()}


def by_area(level: str, area_id) -> str:
    return f"{ADS}?area_level={level}&area_id={area_id}"


def logged_in(user) -> APIClient:
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {issue_tokens(user)['access']}")
    return client


@pytest.fixture
def banners(world):
    """One banner at every level along Guntur > Tenali > Kolakaluru, plus one in the other district."""
    return {
        key: make_ad(world, key, title=key)
        for key in ("ap", "guntur", "tenali", "kolakaluru", "nandivelugu", "mangalagiri", "krishna", "gannavaram")
    }


# --- GET /ads/ by area -------------------------------------------------------------------------------------

def test_a_mandal_sees_its_own_its_villages_and_the_areas_above(api, world, banners):
    shown = titles(APIClient().get(by_area("MANDAL", world.ref("tenali").id)))
    assert shown == {"ap", "guntur", "tenali", "kolakaluru", "nandivelugu"}


def test_a_district_sees_everything_inside_it_and_the_state(world, banners):
    shown = titles(APIClient().get(by_area("DISTRICT", world.ref("guntur").id)))
    assert shown == {"ap", "guntur", "tenali", "kolakaluru", "nandivelugu", "mangalagiri"}


def test_the_state_sees_every_banner(world, banners):
    assert titles(APIClient().get(by_area("STATE", world.ref("ap").id))) == set(banners)


def test_a_village_by_area_is_the_citizens_list(world, banners):
    village = world.ref("kolakaluru").id
    assert titles(APIClient().get(by_area("VILLAGE", village))) == titles(APIClient().get(f"{ADS}?village_id={village}"))
    assert titles(APIClient().get(f"{ADS}?village_id={village}")) == {"ap", "guntur", "tenali", "kolakaluru"}


def test_the_banner_limit_and_newest_first_still_apply(world, banners, settings):
    settings.ADS_PUBLIC_LIMIT = 2
    rows = APIClient().get(by_area("STATE", world.ref("ap").id)).json()
    newest = list(Ad.objects.order_by("-created_at", "-id").values_list("title", flat=True)[:2])
    assert [row["title"] for row in rows] == newest


@pytest.mark.parametrize("query", ["", "?area_level=MANDAL", "?area_level=TOWN&area_id=1", "?area_level=MANDAL&area_id=x"])
def test_a_wrong_or_missing_area_is_400(query):
    assert APIClient().get(ADS + query).status_code == 400


def test_an_unknown_area_is_404(world):
    assert APIClient().get(by_area("MANDAL", 999_999)).status_code == 404


def test_the_area_list_is_public_and_cached(world, banners):
    response = APIClient().get(by_area("MANDAL", world.ref("tenali").id))
    assert "public" in response["Cache-Control"] and "max-age=" in response["Cache-Control"]


# --- POST /ads/<id>/view/ by an official -------------------------------------------------------------------

def test_an_official_counts_once_per_user(world):
    ad = make_ad(world, "tenali")
    official = logged_in(world.users["ma_tenali"])
    assert view(official, ad).json() == {"views": 1, "counted": True}
    assert view(official, ad).json() == {"views": 1, "counted": False}
    # Another phone with the same login: still once.
    assert view(logged_in(world.users["ma_tenali"]), ad).json()["counted"] is False
    (row,) = AdView.objects.filter(ad=ad)
    assert (row.user_id, row.device_id) == (world.users["ma_tenali"].pk, None)


def test_views_add_up_citizens_and_officials(world):
    ad = make_ad(world, "tenali")
    view(phone(world), ad)
    assert view(logged_in(world.users["va_kolakaluru"]), ad).json() == {"views": 2, "counted": True}


def test_the_officials_login_wins_over_a_citizen_token(world):
    ad = make_ad(world, "tenali")
    client = phone(world)
    client.credentials(HTTP_X_CITIZEN_TOKEN="tok-1", HTTP_AUTHORIZATION=f"Bearer {issue_tokens(world.users['ma_tenali'])['access']}")
    assert view(client, ad).json()["counted"] is True
    assert AdView.objects.get(ad=ad).user_id == world.users["ma_tenali"].pk


def test_an_ad_outside_the_officials_area_is_404(world):
    ad = make_ad(world, "gannavaram")  # the other district
    response = view(logged_in(world.users["ma_tenali"]), ad)
    assert response.status_code == 404
    assert Ad.objects.get(pk=ad.pk).views == 0


def test_the_super_admin_counts_for_any_banner(world):
    assert view(logged_in(world.users["super"]), make_ad(world, "nidamanuru")).json()["counted"] is True


@pytest.mark.parametrize("area_key", ["kolakaluru", "tenali", "guntur", "ap"])
def test_a_distributor_counts_for_its_village_and_the_areas_above(world, area_key):
    distributor = make_official(world, "dist_kolakaluru", "DISTRIBUTOR", "kolakaluru", "9000077777")
    assert view(logged_in(distributor), make_ad(world, area_key)).json()["counted"] is True


@pytest.mark.parametrize("area_key", ["nandivelugu", "gannavaram"])
def test_a_distributor_does_not_count_for_another_village(world, area_key):
    """A sibling village in the same mandal, and a mandal in the other district (owner, 2026-12-17)."""
    distributor = make_official(world, "dist_kolakaluru", "DISTRIBUTOR", "kolakaluru", "9000077777")
    assert view(logged_in(distributor), make_ad(world, area_key, title="far")).status_code == 404


def test_a_video_needs_the_seconds_for_officials_too(world):
    ad = make_ad(world, "tenali", video=True)
    official = logged_in(world.users["ma_tenali"])
    assert view(official, ad, watched_s=1).status_code == 400
    assert view(official, ad, watched_s=20).json()["counted"] is True


def test_a_bad_login_alone_is_401(world):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION="Bearer not-a-token")
    assert view(client, make_ad(world)).status_code == 401


def test_a_stale_login_next_to_a_citizen_token_counts_the_install(world):
    ad = make_ad(world, "tenali")
    client = phone(world)
    client.credentials(HTTP_X_CITIZEN_TOKEN="tok-1", HTTP_AUTHORIZATION="Bearer expired-or-wrong")
    assert view(client, ad).json()["counted"] is True
    assert AdView.objects.get(ad=ad).device_id is not None


def test_the_rate_limit_is_per_official(world):
    from rest_framework.settings import api_settings

    from apps.ads.views import AdViewThrottle

    AdViewThrottle.THROTTLE_RATES = {**api_settings.DEFAULT_THROTTLE_RATES, "ad_view": "2/hour"}
    try:
        ad = make_ad(world, "tenali")
        official = logged_in(world.users["ma_tenali"])
        assert [view(official, ad).status_code for _ in range(3)] == [200, 200, 429]
        # The same official from another phone shares the count; another official has their own.
        assert view(logged_in(world.users["ma_tenali"]), ad).status_code == 429
        assert view(logged_in(world.users["va_kolakaluru"]), ad).status_code == 200
    finally:
        AdViewThrottle.THROTTLE_RATES = api_settings.DEFAULT_THROTTLE_RATES


def test_a_view_row_is_a_device_or_a_user_never_both(world):
    from django.db import IntegrityError, transaction

    ad = make_ad(world)
    with pytest.raises(IntegrityError), transaction.atomic():
        AdView.objects.create(ad=ad)
