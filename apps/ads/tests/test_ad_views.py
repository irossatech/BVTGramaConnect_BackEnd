"""Ad views (BVTGC-220): how many people saw each banner. Contract section 17, "Views"."""

from __future__ import annotations

import threading
from datetime import timedelta

import pytest
from django.core.cache import caches
from django.db import connection, connections
from django.utils import timezone
from rest_framework.test import APIClient

from apps.ads.models import Ad, AdView
from apps.citizens.models import CitizenDevice
from apps.citizens.services import hash_token

pytestmark = pytest.mark.django_db

SETTINGS = "/api/v1/admin/settings/"


@pytest.fixture(autouse=True)
def fresh_throttle():
    caches["throttle"].clear()
    yield
    caches["throttle"].clear()


def make_ad(world, area="tenali", *, video=False, **changes) -> Ad:
    ref = world.ref(area)
    fields = {"title": "Eye camp", "image": "ads/x-1600.webp", "area_level": ref.level, "area_id": ref.id}
    if video:
        fields.update(video="ads/x.mp4", duration_s=20)
    fields.update(changes)
    return Ad.objects.create(**fields)


def phone(world, n: int = 1, village="kolakaluru") -> APIClient:
    """A citizen app install for that village: a client sending its X-Citizen-Token."""
    CitizenDevice.objects.create(
        token_hash=hash_token(f"tok-{n}"), nonce=f"nonce-{n}", platform="android", village_id=world.areas[village].id
    )
    client = APIClient()
    client.credentials(HTTP_X_CITIZEN_TOKEN=f"tok-{n}")
    return client


def view(client, ad, **body):
    return client.post(f"/api/v1/ads/{ad.pk}/view/", body, format="json")


def code(response):
    return response.json()["error"]["code"]


# --- Counting --------------------------------------------------------------------------------------------

def test_a_picture_counts_once_per_install(world):
    ad = make_ad(world)
    client = phone(world)
    assert view(client, ad).json() == {"views": 1, "counted": True}
    assert view(client, ad).json() == {"views": 1, "counted": False}  # a retry is safe
    assert view(phone(world, 2), ad).json() == {"views": 2, "counted": True}
    assert AdView.objects.filter(ad=ad).count() == 2


def test_a_picture_ignores_watched_seconds(world):
    assert view(phone(world), make_ad(world), watched_s=0).json()["counted"] is True


@pytest.mark.parametrize("watched, counted", [(None, False), (2, False), (3, True), (40, True)])
def test_a_video_counts_after_the_setting(world, english, watched, counted):
    ad = make_ad(world, video=True)
    response = view(phone(world), ad, **({} if watched is None else {"watched_s": watched}))
    if counted:
        assert response.json() == {"views": 1, "counted": True}
    else:
        assert (response.status_code, code(response)) == (400, "validation_error")
        assert response.json()["error"]["fields"] == {"watched_s": ["Watch at least 3 seconds of the video."]}
        assert Ad.objects.get(pk=ad.pk).views == 0


def test_the_super_admins_seconds_are_used(admin_client_settings, world):
    ad = make_ad(world, video=True)
    assert view(phone(world), ad, watched_s=4).status_code == 400
    assert view(phone(world, 2), ad, watched_s=5).json()["counted"] is True


@pytest.fixture
def admin_client_settings(api, world):
    assert api(world.users["super"]).patch(SETTINGS, {"ad_video_view_seconds": 5}, format="json").status_code == 200


@pytest.mark.parametrize("change", [
    {"area": "krishna"},  # another village's ad
    {"is_active": False},
    {"ends_on": "past"},
    {"starts_on": "future"},
])
def test_an_ad_not_shown_here_is_404(world, change):
    today = timezone.localdate()
    fields = {}
    if "area" in change:
        ad = make_ad(world, change["area"])
    else:
        if "is_active" in change:
            fields["is_active"] = False
        if change.get("ends_on") == "past":
            fields.update(starts_on=today - timedelta(days=5), ends_on=today - timedelta(days=1))
        if change.get("starts_on") == "future":
            fields["starts_on"] = today + timedelta(days=1)
        ad = make_ad(world, **fields)
    response = view(phone(world), ad)
    assert (response.status_code, code(response)) == (404, "not_found")
    assert not AdView.objects.exists()


def test_an_unknown_ad_is_404(world):
    assert phone(world).post("/api/v1/ads/999999/view/", {}, format="json").status_code == 404


def test_a_state_wide_ad_counts_everywhere(world):
    assert view(phone(world, village="kaza"), make_ad(world, "ap")).json()["counted"] is True


@pytest.mark.parametrize("token", [None, "wrong"])
def test_no_or_a_wrong_token_is_401(world, token):
    ad = make_ad(world)
    client = APIClient()
    if token:
        client.credentials(HTTP_X_CITIZEN_TOKEN=token)
    response = view(client, ad)
    assert (response.status_code, code(response)) == (401, "citizen_token_invalid")


def test_the_rate_per_install(world, settings):
    from rest_framework.settings import api_settings

    from apps.ads.views import AdViewThrottle

    AdViewThrottle.THROTTLE_RATES = {**api_settings.DEFAULT_THROTTLE_RATES, "ad_view": "3/hour"}
    try:
        ad = make_ad(world)
        client = phone(world)
        assert [view(client, ad).status_code for _ in range(4)] == [200, 200, 200, 429]
        assert view(phone(world, 2), ad).status_code == 200  # another install has its own count
    finally:
        AdViewThrottle.THROTTLE_RATES = api_settings.DEFAULT_THROTTLE_RATES


def together(calls):
    """Run every call at the same instant, one thread each; their results (or exceptions) in order."""
    barrier = threading.Barrier(len(calls))
    results: list = [None] * len(calls)

    def run(index, call):
        try:
            barrier.wait(timeout=30)
            results[index] = call()
        except Exception as exc:  # noqa: BLE001 - the test reads it
            results[index] = exc
        finally:
            connections.close_all()

    threads = [threading.Thread(target=run, args=(i, call)) for i, call in enumerate(calls)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)
    return results


def client_for_token(token: str) -> APIClient:
    client = APIClient()
    client.credentials(HTTP_X_CITIZEN_TOKEN=token)
    return client


real_db = [
    pytest.mark.skipif(connection.vendor == "sqlite", reason="needs MySQL, MariaDB or PostgreSQL: SQLite hides locking"),
    pytest.mark.django_db(transaction=True, serialized_rollback=True),
]


@real_db[0]
@real_db[1]
def test_one_install_twice_at_once_counts_once(world):  # pragma: no cover - real databases in CI
    ad = make_ad(world)
    phone(world)
    results = together([lambda: view(client_for_token("tok-1"), ad).status_code for _ in range(4)])
    assert results == [200, 200, 200, 200]
    assert Ad.objects.get(pk=ad.pk).views == 1 and AdView.objects.filter(ad=ad).count() == 1


@real_db[0]
@real_db[1]
def test_many_phones_at_once_all_count(world):  # pragma: no cover - real databases in CI
    """The common case for a popular ad: no deadlock (MySQL/MariaDB 1213), every phone counted."""
    ad = make_ad(world)
    for n in range(1, 7):
        phone(world, n)
    results = together([lambda n=n: view(client_for_token(f"tok-{n}"), ad).status_code for n in range(1, 7)])
    assert results == [200] * 6
    assert Ad.objects.get(pk=ad.pk).views == 6 and AdView.objects.filter(ad=ad).count() == 6


# --- The lists and the setting ------------------------------------------------------------------------------

def test_the_public_list_has_views_and_the_seconds(world):
    ad = make_ad(world)
    view(phone(world), ad)
    rows = APIClient().get(f"/api/v1/ads/?village_id={world.areas['kolakaluru'].id}").json()
    assert [(row["id"], row["views"], row["view_after_s"]) for row in rows] == [(ad.pk, 1, 3)]


def test_the_admin_list_has_views(api, world):
    ad = make_ad(world)
    view(phone(world), ad)
    rows = api(world.users["super"]).get("/api/v1/admin/ads/").json()
    rows = rows["results"] if isinstance(rows, dict) else rows
    assert {row["id"]: row["views"] for row in rows}[ad.pk] == 1


def test_views_cannot_be_written_by_the_admin(api, world):
    ad = make_ad(world)
    api(world.users["super"]).patch(f"/api/v1/admin/ads/{ad.pk}/", {"views": 999}, format="json")
    assert Ad.objects.get(pk=ad.pk).views == 0


def test_deleting_an_ad_deletes_its_views(world):
    ad = make_ad(world)
    view(phone(world), ad)
    ad.delete()
    assert not AdView.objects.exists()


@pytest.mark.parametrize("value, ok", [(2, False), (3, True), (5, True), (6, False)])
def test_the_setting_is_three_to_five(api, world, value, ok):
    response = api(world.users["super"]).patch(SETTINGS, {"ad_video_view_seconds": value}, format="json")
    assert response.status_code == (200 if ok else 400)
    expected = value if ok else 3
    assert api(world.users["super"]).get(SETTINGS).json()["ad_video_view_seconds"] == expected


def test_only_the_super_admin_changes_the_setting(api, world):
    response = api(world.users["da_guntur"]).patch(SETTINGS, {"ad_video_view_seconds": 4}, format="json")
    assert response.status_code == 403
