"""Banner link taps (console review item 6, 2026-12-29): sponsors pay for taps, so each ad counts them.

POST /ads/<id>/click/ answers 204 and counts once per citizen app install (or official) per ad per India day. The
Super Admin's banner list and the banners report (and its CSV) show the taps. Contract section 17.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.core.cache import caches
from django.utils import timezone

from apps.ads.models import Ad, AdClick
from apps.ads.tests.test_ad_views import make_ad, phone, view
from apps.ads.tests.test_officials_ads import logged_in

pytestmark = pytest.mark.django_db

R = "/api/v1/admin/reports/"


@pytest.fixture(autouse=True)
def fresh_throttle():
    caches["throttle"].clear()
    yield
    caches["throttle"].clear()


def click(client, ad):
    return client.post(f"/api/v1/ads/{ad.pk}/click/", {}, format="json")


def clicks(ad) -> int:
    return Ad.objects.get(pk=ad.pk).clicks


def test_a_tap_counts_once_per_install_per_day(world):
    ad = make_ad(world)
    first = phone(world, 1)
    assert click(first, ad).status_code == 204
    assert click(first, ad).status_code == 204  # a repeat the same day: still 204, not counted
    assert clicks(ad) == 1
    assert click(phone(world, 2), ad).status_code == 204
    assert clicks(ad) == 2
    assert AdClick.objects.count() == 2


def test_the_next_day_counts_again(world):
    ad = make_ad(world)
    client = phone(world, 1)
    click(client, ad)
    AdClick.objects.update(day=timezone.localdate() - timedelta(days=1))
    click(client, ad)
    assert clicks(ad) == 2


def test_an_official_taps_once_a_day(world):
    ad = make_ad(world, "tenali")
    client = logged_in(world.users["ma_tenali"])
    assert click(client, ad).status_code == 204
    click(client, ad)
    assert clicks(ad) == 1
    assert AdClick.objects.get().user_id == world.users["ma_tenali"].pk


def test_an_ad_not_shown_there_is_404(world):
    ad = make_ad(world, "kaza")  # another mandal than Kolakaluru's
    response = click(phone(world, 1, village="kolakaluru"), ad)
    assert response.status_code == 404
    assert clicks(ad) == 0
    off = make_ad(world, "tenali", is_active=False, title="Off")
    assert click(phone(world, 2), off).status_code == 404


def test_without_a_token_is_401(world):
    from rest_framework.test import APIClient

    ad = make_ad(world)
    assert click(APIClient(), ad).status_code == 401


def test_admin_list_and_report_show_clicks(api, world):
    ad = make_ad(world, "tenali")
    phones = [phone(world, n) for n in (1, 2, 3)]
    for client in phones:
        view(client, ad)
    click(phones[0], ad)
    click(phones[1], ad)
    click(logged_in(world.users["ma_tenali"]), ad)
    old = AdClick.objects.create(ad=ad, device=None, user=world.users["va_kolakaluru"], day=timezone.localdate())
    AdClick.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=40))  # outside the window

    client = api(world.users["super"])
    (row,) = [r for r in client.get("/api/v1/admin/ads/").json()["results"] if r["id"] == ad.pk]
    assert row["clicks"] == 3  # the list's counter only counts taps made through the API
    (report,) = client.get(f"{R}banners/?days=30").json()["results"]
    # Views are not multiplied by the clicks' join, nor the clicks by the views'.
    assert (report["views"], report["citizen_views"], report["clicks"]) == (3, 3, 3)

    csv = client.get(f"{R}banners/export/?format=csv&days=30")
    assert csv.status_code == 200
    body = (b"".join(csv.streaming_content) if csv.streaming else csv.content).decode("utf-8-sig")
    header, line = body.splitlines()[:2]
    assert header.endswith(",Clicks")
    assert line.endswith(",3")
