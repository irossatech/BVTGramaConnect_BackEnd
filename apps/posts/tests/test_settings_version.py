"""Settings saved by two Super Admins at once (2026-12-18, BACKEND-CHANGES item 5).

`GET /admin/settings/` gives a `version`, raised on every save. A PATCH that sends an old version answers
409 conflict with the current settings and saves nothing; a PATCH without one saves as before.
"""

from __future__ import annotations

import pytest

from apps.audit.models import AuditLog
from apps.posts.models import SettingOverride

pytestmark = pytest.mark.django_db

URL = "/api/v1/admin/settings/"


@pytest.fixture
def admin(api, world):
    return api(world.users["super"])


def version(admin) -> int:
    return admin.get(URL).json()["version"]


def test_get_starts_at_version_0(admin):
    assert version(admin) == 0


def test_a_patch_with_the_current_version_saves_and_raises_it(admin):
    response = admin.patch(URL, {"citizen_posts_per_day": 7, "version": 0}, format="json")
    assert response.status_code == 200, response.json()
    assert response.json()["citizen_posts_per_day"] == 7 and response.json()["version"] == 1
    assert admin.patch(URL, {"citizen_posts_per_day": 8, "version": 1}, format="json").json()["version"] == 2


def test_a_patch_with_an_old_version_is_409_and_saves_nothing(admin, english):
    admin.patch(URL, {"citizen_posts_per_day": 7, "version": 0}, format="json")  # the other Super Admin, first
    audits = AuditLog.objects.filter(action="setting.changed").count()
    response = admin.patch(URL, {"citizen_posts_per_day": 9, "version": 0}, format="json")
    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "conflict"
    assert error["message"] == "Someone else changed Settings. Check and save again."
    assert error["settings"]["citizen_posts_per_day"] == 7 and error["settings"]["version"] == 1
    assert admin.get(URL).json()["citizen_posts_per_day"] == 7
    assert AuditLog.objects.filter(action="setting.changed").count() == audits


def test_a_patch_without_a_version_saves_and_still_raises_it(admin):
    response = admin.patch(URL, {"citizen_posts_per_day": 6}, format="json")
    assert response.status_code == 200 and response.json()["version"] == 1
    # The other Super Admin's screen, read at version 0, is now told.
    assert admin.patch(URL, {"citizen_posts_per_day": 4, "version": 0}, format="json").status_code == 409


def test_an_empty_patch_does_not_raise_it(admin):
    assert admin.patch(URL, {"version": 0}, format="json").json()["version"] == 0


def test_the_version_is_not_a_runtime_setting_and_cannot_be_negative(admin):
    assert admin.patch(URL, {"version": -1}, format="json").status_code == 400
    admin.patch(URL, {"citizen_posts_per_day": 6}, format="json")
    assert SettingOverride.objects.get(key="SETTINGS_VERSION").value == 1


def test_a_save_between_the_check_and_the_write_is_refused(admin, monkeypatch):
    """The compare-and-set is the real guard: another save landing after the first check still gives 409."""
    from apps.posts import views

    real = views.settings_version
    calls = {"n": 0}

    def stale(*args, **kwargs):
        calls["n"] += 1
        return 0 if calls["n"] == 1 else real()  # the first check still sees 0

    SettingOverride.objects.create(key="SETTINGS_VERSION", value=3)
    monkeypatch.setattr(views, "settings_version", stale)
    response = admin.patch(URL, {"citizen_posts_per_day": 9, "version": 0}, format="json")
    assert response.status_code == 409
    assert SettingOverride.objects.get(key="SETTINGS_VERSION").value == 3
