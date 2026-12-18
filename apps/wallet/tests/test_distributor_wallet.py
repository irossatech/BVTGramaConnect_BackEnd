"""A Distributor's wallet opens when the role is given (owner, 2026-12-17, BVTGC-232), and every referral is paid
at sign-up (owner, 2026-12-18): nothing waits for the Distributor's phone.

The same-phone rule runs only when the inviter's phone ID is known; without it the reward is confirmed at once and the
audit entry says `same_phone_checked: false`. Referrals left PENDING by the earlier rule are decided by the hourly job.
"""

from __future__ import annotations

import pytest

from apps.accounts import contact
from apps.accounts.models import RoleAssignment, User
from apps.audit.models import AuditLog
from apps.citizens.models import CitizenAccount
from apps.wallet import services
from apps.wallet.models import Referral, Wallet, WalletEntry
from conftest import TEST_PASSWORD, make_official
from conftest import contact as contact_fields

from .test_official_wallet import sign_up
from .test_referrals import make_citizen

pytestmark = pytest.mark.django_db

USERS = "/api/v1/users/"
K, S = WalletEntry.Kind, WalletEntry.Status


@pytest.fixture
def wallet_on(settings):
    settings.WALLET_ENABLED = True
    settings.WALLET_PILOT_MANDALS = []
    return settings


def add_distributor(api, world, username="dist.new") -> User:
    body = {"name": "రమేష్", "username": username, **contact_fields(username), "role": "DISTRIBUTOR",
            "area": world.area_json("kolakaluru"), "current_password": TEST_PASSWORD}
    response = api(world.users["super"]).post(USERS, body, format="json")
    assert response.status_code == 201, response.json()
    return User.objects.get(username=username)


def reward(user) -> tuple:
    return tuple(
        WalletEntry.objects.filter(wallet__holder=user, kind=K.REFERRAL_REWARD).values_list("points", "status", "reason_key")
    )


def cache(user) -> tuple[int, int]:
    wallet = Wallet.objects.get(holder=user)
    return wallet.held_points, wallet.confirmed_points


# --- The wallet opens with the role ------------------------------------------------------------------------------

def test_a_new_distributor_has_a_code_and_a_wallet_at_once(api, world, wallet_on):
    d = add_distributor(api, world)
    assert d.contact_required  # the email step is still asked at first login
    assert d.referral_code and Wallet.objects.filter(holder=d).exists()
    assert contact.wallet_open(d) and not contact.wallet_needs_app(d)
    assert AuditLog.objects.filter(action="wallet.opened", data__by="role").count() == 1


def test_me_shows_the_wallet_before_any_email_code_or_phone(api, world, wallet_on):
    d = add_distributor(api, world)
    data = api(d).get("/api/v1/me/").json()
    assert data["wallet"]["referral_code"] == d.referral_code
    assert data["wallet_needs_app"] is False


def test_the_wallet_answers_before_the_email_step(api, world, wallet_on):
    d = add_distributor(api, world)
    User.objects.filter(pk=d.pk).update(must_change_password=False)
    d.refresh_from_db()
    response = api(d).get("/api/v1/wallet/")
    assert response.status_code == 200, response.content[:200]
    assert response.json()["confirmed_points"] == 0


def test_giving_the_role_to_an_official_opens_their_wallet(api, world, wallet_on):
    target = make_official(world, "plain_official", "PANCHAYAT_MEMBER", "kolakaluru", "9000066666")
    assert not target.referral_code and not contact.wallet_open(target)
    body = {"role": "DISTRIBUTOR", "area": world.area_json("kolakaluru")}
    assert api(world.users["super"]).post(f"{USERS}{target.id}/role-assignments/", body, format="json").status_code == 201
    target.refresh_from_db()
    assert target.referral_code and contact.wallet_open(target)


def test_an_existing_code_is_kept(api, world, wallet_on):
    target = make_official(world, "has_code", "PANCHAYAT_MEMBER", "kolakaluru", "9000066667")
    User.objects.filter(pk=target.pk).update(referral_code="KEEPME12")
    body = {"role": "DISTRIBUTOR", "area": world.area_json("kolakaluru")}
    api(world.users["super"]).post(f"{USERS}{target.id}/role-assignments/", body, format="json")
    target.refresh_from_db()
    assert target.referral_code == "KEEPME12"


def test_a_village_admin_created_the_same_way_has_no_wallet(api, world, wallet_on):
    body = {"name": "సీత", "username": "va.new", **contact_fields("va.new"), "role": "VILLAGE_ADMIN",
            "area": world.area_json("nandivelugu"), "current_password": TEST_PASSWORD}
    assert api(world.users["super"]).post(USERS, body, format="json").status_code == 201
    user = User.objects.get(username="va.new")
    assert not user.referral_code and not Wallet.objects.filter(holder=user).exists()
    assert not contact.wallet_open(user)


def test_a_removed_role_closes_the_wallet_again(api, world, wallet_on):
    d = add_distributor(api, world)
    RoleAssignment.objects.filter(user=d).delete()
    assert not contact.wallet_open(d)  # back to the officials' rule: email and phone first


def test_the_official_wallets_list_shows_the_new_distributor(api, world, wallet_on):
    d = add_distributor(api, world)
    rows = api(world.users["super"]).get("/api/v1/admin/official-wallets/?page_size=100").json()["results"]
    (row,) = [r for r in rows if r.get("id") == str(d.pk) or r.get("user", {}).get("id") == str(d.pk)]
    assert d.referral_code in str(row)


# --- Referrals are paid at once ----------------------------------------------------------------------------------

@pytest.fixture
def paid(api, world, wallet_on, mailoutbox):
    """A Distributor without a phone ID; a citizen signs up with their code on phone-b."""
    d = add_distributor(api, world)
    done = sign_up(api, world, mailoutbox, d.referral_code)
    assert done.status_code == 201, done.json()
    assert done.json()["account"]["wallet"]["confirmed_points"] == 20  # the friend's welcome bonus as always
    return d


def test_no_phone_id_still_pays_at_sign_up(paid):
    referral = Referral.objects.get(referrer=paid)
    assert referral.status == Referral.Status.CONFIRMED
    assert reward(paid) == ((100, S.CONFIRMED, ""),)  # 50 x the officials' multiplier 2
    assert cache(paid) == (0, 100)


def test_the_audit_says_the_same_phone_rule_did_not_run(paid):
    entry = AuditLog.objects.get(action="referral.created")
    assert entry.data["same_phone_checked"] is False and entry.data["same_phone"] is False


def test_a_later_phone_changes_nothing(paid):
    contact.record_phone(paid, "phone-b")  # even the phone the friend signed up on: already paid
    assert reward(paid) == ((100, S.CONFIRMED, ""),)
    assert cache(paid) == (0, 100)


def test_a_known_same_phone_still_cancels(api, world, wallet_on, mailoutbox):
    d = add_distributor(api, world)
    contact.record_phone(d, "phone-b")  # the phone the friend will sign up on
    assert sign_up(api, world, mailoutbox, d.referral_code).status_code == 201
    assert reward(d) == ((100, S.CANCELLED, "same_phone"),)
    assert cache(d) == (0, 0)
    assert AuditLog.objects.get(action="referral.created").data["same_phone_checked"] is True


def test_a_known_other_phone_pays(api, world, wallet_on, mailoutbox):
    d = add_distributor(api, world)
    contact.record_phone(d, "distributors-own-phone")
    assert sign_up(api, world, mailoutbox, d.referral_code).status_code == 201
    assert Referral.objects.get(referrer=d).status == Referral.Status.CONFIRMED
    assert cache(d) == (0, 100)


def test_a_blocked_distributor_is_still_rejected_at_sign_up(api, world, wallet_on):
    # The sign-up form refuses a blocked official's code; a block between the code check and the referral is
    # still rejected by start_referral itself.
    d = add_distributor(api, world)
    friend = make_citizen(world, 2, phone="b")
    User.objects.filter(pk=d.pk).update(is_active=False)
    d.refresh_from_db()
    referral = services.start_referral(friend, d)
    assert (referral.status, referral.reason_key) == (Referral.Status.REJECTED, "referrer_blocked")
    assert cache(d) == (0, 0)


def test_the_monthly_limit_still_rejects_at_sign_up(api, world, wallet_on, mailoutbox):
    wallet_on.OFFICIAL_REFERRALS_PER_MONTH = 1
    d = add_distributor(api, world)
    assert sign_up(api, world, mailoutbox, d.referral_code).status_code == 201
    assert sign_up(api, world, mailoutbox, d.referral_code, mobile="9876543211", email="sita@gmail.com", android_id="phone-c").status_code == 201
    statuses = sorted(Referral.objects.filter(referrer=d).values_list("status", "reason_key"))
    assert statuses == [(Referral.Status.CONFIRMED, ""), (Referral.Status.REJECTED, "monthly_limit")]


def test_the_hourly_job_decides_referrals_left_waiting(paid, world):
    """A referral left PENDING with the reward HELD by the 2026-12-17 rule is decided at the job's next run; no
    HELD entry stays and every wallet's held_points is 0."""
    referral = Referral.objects.get(referrer=paid)
    entry = WalletEntry.objects.get(referral=referral, kind=K.REFERRAL_REWARD)
    # Put it back as the earlier rule left it.
    Referral.objects.filter(pk=referral.pk).update(status=Referral.Status.PENDING, decided_at=None)
    WalletEntry.objects.filter(pk=entry.pk).update(status=S.HELD, decided_at=None)
    Wallet.objects.filter(holder=paid).update(held_points=100, confirmed_points=0)

    assert services.decide_due_referrals() == {"confirmed": 1, "rejected": 0}
    assert not Referral.objects.filter(status=Referral.Status.PENDING).exists()
    assert not WalletEntry.objects.filter(status=S.HELD).exists()
    assert not Wallet.objects.exclude(held_points=0).exists()
    assert cache(paid) == (0, 100)
    assert services.check_wallets() == 0


def test_citizen_inviters_are_unchanged(world, wallet_on):
    referrer, friend = make_citizen(world, 1, phone="a"), make_citizen(world, 2, phone="b")
    assert services.start_referral(friend, referrer).status == Referral.Status.CONFIRMED
