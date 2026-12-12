"""Officials' email and mobile number (official wallet, lead's decision of 2026-12-10;
docs/features/official-wallet/requirements.md OW1, OW2, OQ1, OQ2; contract sections 1, 2 and 3, "Contact details").

Every official needs an email and a mobile number, unique among officials and citizen accounts, and an email
confirmed with a code. Until then every other endpoint answers 403 contact_details_required, after the
password change; afterwards only an admin changes them, and a new email is confirmed again.
"""

from __future__ import annotations

import re
from datetime import timedelta

import pytest
from django.apps import apps as django_apps
from django.utils import timezone

from apps.accounts.models import User
from apps.audit.models import AuditLog
from apps.citizens.models import CitizenAccount
from apps.citizens.services_account import canonical_email, hash_mobile
from apps.wallet.models import Wallet
from conftest import TEST_PASSWORD, console_client_for

pytestmark = pytest.mark.django_db

ME = "/api/v1/me/"
CONTACT = "/api/v1/me/contact/"
VERIFY = "/api/v1/me/contact/verify/"


@pytest.fixture(autouse=True)
def every_app_build_asks(settings):
    """These tests are about the step itself: every app build asks for it, at once. The build rule and the grace
    period (#19) have their own tests below."""
    settings.OFFICIAL_CONTACT_MIN_BUILD = 0
    settings.OFFICIAL_CONTACT_GRACE_DAYS = 0


@pytest.fixture
def wallet_on(settings):
    settings.WALLET_ENABLED = True
    settings.WALLET_PILOT_MANDALS = []
    settings.PUBLIC_BASE_URL = "https://www.example.org/"
    return settings


@pytest.fixture
def newcomer(world):
    """va_kolakaluru as after the release: an email from before, never confirmed."""
    user = world.users["va_kolakaluru"]
    User.objects.filter(pk=user.pk).update(email_verified_at=None)
    user.refresh_from_db()
    return user


def code_in(message) -> str:
    return re.search(r"\b(\d{6})\b", message.subject).group(1)


def err(response) -> str:
    return response.json()["error"]["code"]


def send(client, email="ravi.kumar@gmail.com", mobile="98480 12345", **extra):
    return client.post(CONTACT, {"email": email, "mobile": mobile, **extra}, format="json")


# --- The next-login check -------------------------------------------------------------------------------------

def test_an_official_without_a_confirmed_email_can_only_add_it(api, newcomer):
    client = api(newcomer)
    me = client.get(ME)
    assert me.status_code == 200
    assert (me.json()["contact_required"], me.json()["email_verified"], me.json()["wallet"]) == (True, False, None)
    for url in ("/api/v1/posts/", "/api/v1/users/", "/api/v1/notifications/", "/api/v1/stats/"):
        response = client.get(url)
        assert (response.status_code, err(response)) == (403, "contact_details_required"), url


@pytest.mark.parametrize("missing", ["email", "mobile"])
def test_a_missing_email_or_mobile_also_needs_the_step(api, world, missing):
    user = world.users["pm_kolakaluru"]
    User.objects.filter(pk=user.pk).update(**{missing: None, **({"email_key": None} if missing == "email" else {})})
    assert err(api(user).get("/api/v1/posts/")) == "contact_details_required"


def test_a_temporary_password_comes_first(api, newcomer):
    User.objects.filter(pk=newcomer.pk).update(must_change_password=True)
    newcomer.refresh_from_db()
    assert err(api(newcomer).get("/api/v1/posts/")) == "password_change_required"
    assert err(send(api(newcomer))) == "password_change_required"


# --- Old app builds (Mohit's #1, 2026-12-12): the step only for builds that have it ---------------------------

@pytest.mark.parametrize("version, status", [
    ("1.0.0+37", 200),  # before the official wallet: knows nothing of the step, keeps working
    ("1.0.0+38", 403),  # the official wallet release asks for it
    ("1.0.0+39", 403),
    ("", 200),           # no header: counted as an old build
    ("1.0.0", 200),      # no build number: the same
    ("garbage+40", 200),
])
def test_only_app_builds_with_the_step_are_asked(api, newcomer, settings, version, status):
    settings.OFFICIAL_CONTACT_MIN_BUILD = 38
    client = api(newcomer)
    response = client.get("/api/v1/posts/", HTTP_X_APP_VERSION=version) if version else client.get("/api/v1/posts/")
    assert response.status_code == status, response.json()
    if status == 403:
        assert err(response) == "contact_details_required"


def test_an_old_build_still_gets_no_wallet(api, newcomer, settings, wallet_on):
    """Only the official's normal work comes back; the wallet stays closed until the email is confirmed."""
    settings.OFFICIAL_CONTACT_MIN_BUILD = 38
    me = api(newcomer).get(ME, HTTP_X_APP_VERSION="1.0.0+37").json()
    assert (me["contact_required"], me["wallet"]) == (True, None)


def test_the_console_asks_whatever_the_build_rule(world, settings):
    settings.OFFICIAL_CONTACT_MIN_BUILD = 38
    super_admin = world.users["super"]
    User.objects.filter(pk=super_admin.pk).update(email_verified_at=None)
    response = console_client_for(super_admin).get("/api/v1/admin/dashboard/")
    assert (response.status_code, err(response)) == (403, "contact_details_required")


def test_zero_asks_every_app_build(api, newcomer, settings):
    settings.OFFICIAL_CONTACT_MIN_BUILD = 0
    assert err(api(newcomer).get("/api/v1/posts/")) == "contact_details_required"


def test_the_console_asks_too(world):
    super_admin = world.users["super"]
    User.objects.filter(pk=super_admin.pk).update(email_verified_at=None)
    super_admin.refresh_from_db()
    response = console_client_for(super_admin).get("/api/v1/admin/dashboard/")
    assert (response.status_code, err(response)) == (403, "contact_details_required")


def test_confirmed_officials_are_not_asked(api, world):
    assert api(world.users["va_kolakaluru"]).get("/api/v1/posts/").status_code == 200


# --- Adding and confirming -----------------------------------------------------------------------------------

def test_the_code_confirms_the_email_and_opens_the_wallet(api, newcomer, mailoutbox, wallet_on, english):
    client = api(newcomer)
    sent = send(client, android_id="a1b2c3d4e5f6a7b8")
    assert sent.status_code == 200, sent.json()
    assert sent.json() == {"expires_in": 600, "resend_after": 60, "email_hint": sent.json()["email_hint"]}
    assert "ravi.kumar@gmail.com" not in sent.json()["email_hint"]
    assert mailoutbox[-1].to == ["ravi.kumar@gmail.com"]
    before = (newcomer.email, newcomer.mobile)
    newcomer.refresh_from_db()
    # Nothing is saved before the code is confirmed (testing round, 2026-12-11).
    assert ((newcomer.email, newcomer.mobile), newcomer.email_verified_at, newcomer.wallet_android_id_hash) == (before, None, "")

    wrong = client.post(VERIFY, {"code": "000000" if code_in(mailoutbox[-1]) != "000000" else "111111"}, format="json")
    assert (err(wrong), wrong.json()["error"]["attempts_left"]) == ("code_wrong", 4)

    done = client.post(VERIFY, {"code": code_in(mailoutbox[-1])}, format="json")
    assert done.status_code == 200, done.json()
    me = done.json()
    assert (me["contact_required"], me["email_verified"]) == (False, True)
    assert re.fullmatch(r"[A-Z2-9]{8}", me["wallet"]["referral_code"])
    assert me["wallet"]["invite_url"].endswith(f"/app/?ref={me['wallet']['referral_code']}")
    assert Wallet.objects.filter(holder=newcomer).exists()
    newcomer.refresh_from_db()
    assert (newcomer.email, newcomer.mobile) == ("ravi.kumar@gmail.com", "9848012345")
    assert newcomer.wallet_android_id_hash and "a1b2c3d4e5f6a7b8" not in newcomer.wallet_android_id_hash
    assert client.get("/api/v1/posts/").status_code == 200
    audit = AuditLog.objects.get(action="user.contact_confirmed")
    assert "ravi.kumar@gmail.com" not in str(audit.data) and audit.data["mobile"] == "2345"


def test_without_the_wallet_switched_on_the_details_are_still_required(api, newcomer, mailoutbox, settings):
    settings.WALLET_ENABLED = False
    client = api(newcomer)
    send(client)
    me = client.post(VERIFY, {"code": code_in(mailoutbox[-1])}, format="json").json()
    assert (me["contact_required"], me["wallet"]) == (False, None)  # the wallet is hidden while off (OFR-14)


def test_the_details_are_checked(api, newcomer):
    client = api(newcomer)
    assert err(send(client, email="not-an-email")) == "validation_error"
    assert err(send(client, mobile="12345")) == "validation_error"
    assert err(send(client, email="")) == "validation_error"


def test_a_code_sent_before_an_admin_changed_the_details_confirms_nothing(api, world, newcomer, mailoutbox):
    client = api(newcomer)
    send(client, email="first@example.org")
    first = code_in(mailoutbox[-1])
    changed = api(world.users["super"]).patch(
        f"/api/v1/users/{newcomer.id}/", {"email": "second@example.org"}, format="json"
    )
    assert changed.status_code == 200, changed.json()
    assert err(client.post(VERIFY, {"code": first}, format="json")) == "code_expired"
    newcomer.refresh_from_db()
    assert (newcomer.email, newcomer.email_verified_at) == ("second@example.org", None)


def test_the_newest_code_saves_what_was_typed_with_it(api, newcomer, mailoutbox):
    """A mistyped number is typed again and the old try leaves nothing behind (testing round, 2026-12-11)."""
    client = api(newcomer)
    send(client, email="ravi.kumar@gmail.com", mobile="9111111119")  # mistyped
    send(client, email="ravi.kumar@gmail.com", mobile="9848012345")  # within the 60 s wait: refused, nothing kept
    newcomer.refresh_from_db()
    assert newcomer.mobile != "9111111119"
    from apps.citizens.models import VerificationCode

    VerificationCode.objects.filter(official=newcomer).update(created_at=timezone.now() - timedelta(minutes=2))
    assert send(client, email="ravi.kumar@gmail.com", mobile="9848012345").status_code == 200
    me = client.post(VERIFY, {"code": code_in(mailoutbox[-1])}, format="json").json()
    assert me["mobile"] == "9848012345"
    assert not User.objects.filter(mobile="9111111119").exists()
    assert not VerificationCode.objects.filter(official=newcomer).exclude(new_mobile="").filter(consumed_at__isnull=False).exists()


def test_a_number_someone_else_took_meanwhile_is_refused_at_the_code(api, world, newcomer, mailoutbox):
    client = api(newcomer)
    send(client, mobile="9848012345")
    other = world.users["pm_kaza"]
    other.mobile = "9848012345"
    other.save()
    response = client.post(VERIFY, {"code": code_in(mailoutbox[-1])}, format="json")
    assert (response.status_code, err(response)) == (409, "duplicate")
    newcomer.refresh_from_db()
    assert newcomer.email_verified_at is None


def test_once_confirmed_only_an_admin_changes_them(api, world, newcomer, mailoutbox):
    client = api(newcomer)
    send(client)
    client.post(VERIFY, {"code": code_in(mailoutbox[-1])}, format="json")
    again = send(client, email="other@example.org")
    assert (again.status_code, err(again)) == (409, "invalid_transition")  # OQ2: no self-service change


# --- One email and one number per person (OFR-2, OQ1) -------------------------------------------------------

def test_another_officials_email_or_number_is_refused(api, world, newcomer):
    client = api(newcomer)
    taken_email = send(client, email="PM_Kolakaluru@example.org")
    assert (taken_email.status_code, err(taken_email), list(taken_email.json()["error"]["fields"])) == (409, "duplicate", ["email"])
    taken_mobile = send(client, mobile=world.users["pm_kolakaluru"].mobile)
    assert (err(taken_mobile), list(taken_mobile.json()["error"]["fields"])) == ("duplicate", ["mobile"])


def test_gmail_variants_count_as_one_email(api, world, newcomer):
    other = world.users["pm_kaza"]
    other.email = "ravi.kumar@gmail.com"
    other.save()
    assert err(send(api(newcomer), email="RaviKumar+wallet@googlemail.com")) == "duplicate"


def test_a_citizen_accounts_email_or_number_is_refused(api, world, newcomer):
    now = timezone.now()
    user = User.objects.create_user(username="citizen.x", name="Lakshmi", password=TEST_PASSWORD)
    CitizenAccount.objects.create(
        user=user, village_id=world.ref("kolakaluru").id, age_confirmed_at=now, consent_version="2026-11-25",
        consent_at=now, email="lakshmi@gmail.com", email_key=canonical_email("lakshmi@gmail.com"),
        mobile_hash=hash_mobile("9988776655"), mobile_last4="6655", referral_code="CITZ0001",
    )
    client = api(newcomer)
    assert list(send(client, email="lakshmi@gmail.com").json()["error"]["fields"]) == ["email"]
    assert list(send(client, mobile="9988776655").json()["error"]["fields"]) == ["mobile"]


# --- Admins: required fields, uniqueness and a changed email ------------------------------------------------

def new_member(**changes) -> dict:
    body = {
        "name": "Sita", "username": "sita.pm", "email": "sita@example.org", "mobile": "9123456780",
        "role": "PANCHAYAT_MEMBER", "area": {"level": "VILLAGE", "id": None},
    }
    body.update(changes)
    return body


@pytest.mark.parametrize("field", ["email", "mobile"])
def test_adding_an_official_needs_an_email_and_a_mobile(api, world, field):
    body = new_member(area={"level": "VILLAGE", "id": world.ref("kolakaluru").id})
    body.pop(field)
    response = api(world.users["va_kolakaluru"]).post("/api/v1/users/", body, format="json")
    assert (response.status_code, list(response.json()["error"]["fields"])) == (400, [field])


def test_adding_an_official_with_a_taken_email_is_409(api, world):
    body = new_member(area={"level": "VILLAGE", "id": world.ref("kolakaluru").id}, email="PM_kaza@Example.org")
    response = api(world.users["va_kolakaluru"]).post("/api/v1/users/", body, format="json")
    assert (response.status_code, err(response), list(response.json()["error"]["fields"])) == (409, "duplicate", ["email"])


def test_a_new_official_confirms_the_email_at_the_first_login(api, world):
    body = new_member(area={"level": "VILLAGE", "id": world.ref("kolakaluru").id})
    response = api(world.users["va_kolakaluru"]).post("/api/v1/users/", body, format="json")
    assert response.status_code == 201, response.json()
    user = User.objects.get(username="sita.pm")
    assert user.contact_required and user.email_key == "sita@example.org"


def test_an_admin_cannot_remove_an_email_or_a_mobile(api, world):
    member = world.users["pm_kolakaluru"]
    for field in ("email", "mobile"):
        response = api(world.users["va_kolakaluru"]).patch(f"/api/v1/users/{member.id}/", {field: ""}, format="json")
        assert (response.status_code, list(response.json()["error"]["fields"])) == (400, [field])


def test_an_admins_new_email_is_confirmed_again_and_the_wallet_stays(api, world, mailoutbox, wallet_on):
    member = world.users["pm_kolakaluru"]
    User.objects.filter(pk=member.pk).update(referral_code="KEEPCODE", wallet_android_id_hash="member-phone")
    Wallet.objects.create(holder=member, confirmed_points=100)
    changed = api(world.users["va_kolakaluru"]).patch(
        f"/api/v1/users/{member.id}/", {"email": "new.address@example.org"}, format="json"
    )
    assert changed.status_code == 200, changed.json()
    member.refresh_from_db()
    assert (member.email_key, member.email_verified_at, member.referral_code) == ("new.address@example.org", None, "KEEPCODE")
    client = api(member)
    assert err(client.get("/api/v1/posts/")) == "contact_details_required"
    send(client, email="new.address@example.org", mobile=member.mobile)
    me = client.post(VERIFY, {"code": code_in(mailoutbox[-1])}, format="json").json()
    assert me["wallet"]["referral_code"] == "KEEPCODE"
    assert Wallet.objects.get(holder=member).confirmed_points == 100


# --- The migration that fills the email keys ----------------------------------------------------------------

def test_the_key_migration_keeps_a_shared_email_for_the_earliest_official_only(world):
    from importlib import import_module

    fill = import_module("apps.accounts.migrations.0015_fill_official_email_keys").fill
    first, second = world.users["pm_kolakaluru"], world.users["pm_kaza"]
    User.objects.filter(pk=second.pk).update(created_at=first.created_at + timedelta(days=1))
    User.objects.update(email_key=None)
    User.objects.filter(pk__in=[first.pk, second.pk]).update(email="Shared.Name@gmail.com")
    fill(django_apps, None)
    first.refresh_from_db()
    second.refresh_from_db()
    assert (first.email_key, second.email_key) == ("sharedname@gmail.com", None)
    assert User.objects.get(pk=world.users["va_kaza"].pk).email_key == "va_kaza@example.org"


# --- Admins find who is stuck at the email step (testing round, 2026-12-11) -------------------------------------

def test_admins_filter_and_count_officials_who_have_not_confirmed(api, world):
    stuck_here, stuck_elsewhere = world.users["pm_kolakaluru"], world.users["pm_kaza"]
    User.objects.filter(pk__in=[stuck_here.pk, stuck_elsewhere.pk]).update(email_verified_at=None)

    body = api(world.users["super"]).get("/api/v1/users/?contact_details=not_confirmed&page_size=100").json()
    assert {row["id"] for row in body["results"]} == {str(stuck_here.pk), str(stuck_elsewhere.pk)}
    assert all(row["contact_required"] for row in body["results"])
    assert body["counts"]["contact_not_confirmed"] == 2

    confirmed = api(world.users["super"]).get("/api/v1/users/?contact_details=confirmed&page_size=100").json()
    assert not {str(stuck_here.pk), str(stuck_elsewhere.pk)} & {row["id"] for row in confirmed["results"]}
    assert not any(row["contact_required"] for row in confirmed["results"])

    # A Village Admin sees only their own village's officials: the filter narrows, never widens.
    village = api(world.users["va_kolakaluru"]).get("/api/v1/users/?contact_details=not_confirmed").json()
    assert [row["id"] for row in village["results"]] == [str(stuck_here.pk)]
    assert village["counts"]["contact_not_confirmed"] == 1


def test_an_unknown_contact_details_value_is_refused(api, world):
    response = api(world.users["super"]).get("/api/v1/users/?contact_details=maybe")
    assert (response.status_code, err(response)) == (400, "validation_error")


# --- #19 (2026-12-12): a grace period before the step is required ----------------------------------------------

def test_inside_the_grace_the_official_works_and_has_no_wallet(api, newcomer, settings, wallet_on):
    settings.OFFICIAL_CONTACT_GRACE_DAYS = 7
    client = api(newcomer)
    assert client.get("/api/v1/posts/").status_code == 200
    me = client.get(ME).json()
    assert (me["contact_required"], me["wallet"]) == (True, None)
    newcomer.refresh_from_db()
    due = newcomer.contact_due_at
    assert timedelta(days=6, hours=23) < due - timezone.now() <= timedelta(days=7)
    assert me["contact_due_at"] == timezone.localtime(due).isoformat()
    assert client.get("/api/v1/wallet/").json()["error"]["code"] == "contact_details_required"
    client.get("/api/v1/posts/")
    newcomer.refresh_from_db()
    assert newcomer.contact_due_at == due  # started once, never moved by later requests


def test_after_the_grace_the_step_is_required(api, newcomer, settings):
    settings.OFFICIAL_CONTACT_GRACE_DAYS = 7
    User.objects.filter(pk=newcomer.pk).update(contact_due_at=timezone.now() - timedelta(minutes=1))
    assert err(api(newcomer).get("/api/v1/posts/")) == "contact_details_required"


def test_the_console_has_the_same_grace(world, settings):
    settings.OFFICIAL_CONTACT_GRACE_DAYS = 7
    super_admin = world.users["super"]
    User.objects.filter(pk=super_admin.pk).update(email_verified_at=None)
    assert console_client_for(super_admin).get("/api/v1/admin/dashboard/").status_code == 200


def test_an_admins_change_starts_a_new_grace_and_confirming_clears_it(api, world, settings, mailoutbox):
    settings.OFFICIAL_CONTACT_GRACE_DAYS = 7
    member = world.users["pm_kolakaluru"]
    User.objects.filter(pk=member.pk).update(contact_due_at=timezone.now() - timedelta(days=30))
    changed = api(world.users["va_kolakaluru"]).patch(
        f"/api/v1/users/{member.id}/", {"email": "fresh.address@example.org"}, format="json"
    )
    assert changed.status_code == 200, changed.json()
    member.refresh_from_db()
    assert member.contact_due_at > timezone.now() + timedelta(days=6)
    client = api(member)
    assert client.get("/api/v1/posts/").status_code == 200
    send(client, email="fresh.address@example.org", mobile=member.mobile)
    me = client.post(VERIFY, {"code": code_in(mailoutbox[-1])}, format="json").json()
    assert (me["contact_required"], me["contact_due_at"]) == (False, None)
    member.refresh_from_db()
    assert member.contact_due_at is None


def test_zero_days_is_no_grace(api, newcomer, settings):
    settings.OFFICIAL_CONTACT_GRACE_DAYS = 0
    assert err(api(newcomer).get("/api/v1/posts/")) == "contact_details_required"
    assert api(newcomer).get(ME).json()["contact_due_at"] is None
    newcomer.refresh_from_db()
    assert newcomer.contact_due_at is None
