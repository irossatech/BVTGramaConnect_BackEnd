"""A note on a handled contact message (console review item 6, 2026-12-29).

PATCH /admin/contact-messages/{id}/ takes an optional `note` (at most 500 characters), stored with `handled_by` and
returned as `note` on the message. Opening the message again clears it. The note never goes into the audit log.
"""

import pytest

from apps.audit.models import AuditLog
from apps.web_public.models import ContactMessage

from .test_showcase_and_console import INBOX, message

pytestmark = pytest.mark.django_db


def patch(client, item, body):
    return client.patch(f"{INBOX}{item.pk}/", body, format="json")


def test_handled_with_a_note(api, world):
    item = message()
    response = patch(api(world.users["super"]), item, {"handled": True, "note": "  Called back; added to the list.  "})
    assert response.status_code == 200, response.content
    data = response.json()
    assert data["handled"] is True and data["handled_by"]["id"] == str(world.users["super"].pk)
    assert data["note"] == "Called back; added to the list."
    assert ContactMessage.objects.get(pk=item.pk).handled_note == "Called back; added to the list."
    assert list(AuditLog.objects.values_list("action", flat=True)) == ["contact.handled"]


def test_change_the_note_of_a_handled_message(api, world):
    item = message()
    client = api(world.users["super"])
    patch(client, item, {"handled": True})
    response = patch(client, item, {"note": "గ్రామం చేర్చబడింది"})  # Telugu stays as typed
    assert response.status_code == 200
    assert response.json()["note"] == "గ్రామం చేర్చబడింది"
    assert patch(client, item, {"note": "గ్రామం చేర్చబడింది"}).status_code == 200  # the same note: no new entry
    actions = list(AuditLog.objects.order_by("created_at").values_list("action", flat=True))
    assert actions == ["contact.handled", "contact.note_changed"]
    entry = AuditLog.objects.get(action="contact.note_changed")
    assert "గ్రామం" not in str(entry.data) and "గ్రామం" not in entry.target_label


def test_opening_again_clears_the_note(api, world):
    item = message()
    client = api(world.users["super"])
    patch(client, item, {"handled": True, "note": "Done"})
    data = patch(client, item, {"handled": False}).json()
    assert (data["handled"], data["handled_by"], data["note"]) == (False, None, "")


def test_a_note_needs_a_handled_message(api, world):
    item = message()
    response = patch(api(world.users["super"]), item, {"note": "Too early"})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "validation_error"
    response = patch(api(world.users["super"]), item, {"handled": False, "note": "Too early"})
    assert response.status_code == 400
    assert ContactMessage.objects.get(pk=item.pk).handled_note == ""


def test_note_limits_and_an_empty_body(api, world):
    item = message()
    client = api(world.users["super"])
    assert patch(client, item, {"handled": True, "note": "x" * 501}).status_code == 400
    assert patch(client, item, {"handled": True, "note": "x" * 500}).status_code == 200
    assert patch(client, item, {}).status_code == 400


def test_the_note_is_on_the_list_rows(api, world):
    item = message()
    client = api(world.users["super"])
    patch(client, item, {"handled": True, "note": "Done"})
    (row,) = client.get(INBOX).json()["results"]
    assert row["note"] == "Done"
    (row,) = client.get(INBOX + "?contact=0").json()["results"]
    assert row["note"] == "Done"


@pytest.mark.parametrize("who", ["da_guntur", "va_kolakaluru"])
def test_only_super_admins_write_a_note(api, world, who):
    item = message(handled=True)
    assert patch(api(world.users[who]), item, {"note": "x"}).status_code == 403
