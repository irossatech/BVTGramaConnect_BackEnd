"""Points for posts (BVTGC-254; contract section 21, "Points for posts"): an official's post that goes live earns its
author official_post_points (50), a citizen's approved post earns the wallet account signed in when it was sent
citizen_post_points (10). Taken down or reversed away from Published: the same points are taken back, never below
zero. Expected answers are worked out from those rules, not from the code under test."""

from __future__ import annotations

import pytest
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.accounts.tokens import issue_tokens
from apps.audit.models import AuditLog
from apps.citizens.models import CitizenAccount
from apps.citizens.tests.conftest import Phone, register
from apps.notifications.push import LocmemPushGateway
from apps.posts.models import Category, Post, PostStatus
from apps.posts.services import PostInput, create_post, review
from apps.wallet.models import Wallet, WalletEntry

from .test_referrals import make_citizen

pytestmark = pytest.mark.django_db

ENTRIES = "/api/v1/admin/wallet/entries/"
SETTINGS = "/api/v1/admin/settings/"


@pytest.fixture(autouse=True)
def wallet_on(settings):
    settings.WALLET_ENABLED = True
    settings.WALLET_PILOT_MANDALS = []
    LocmemPushGateway.outbox.clear()
    yield settings
    LocmemPushGateway.outbox.clear()


@pytest.fixture
def announce(db):
    return Category.objects.get(key="announce")


def wallet_of(user) -> Wallet:
    return Wallet.objects.get_or_create(holder=user)[0]


def balance(user) -> int:
    return Wallet.objects.get(holder=user).confirmed_points


def rewards(user) -> list[tuple[int, str]]:
    return list(
        WalletEntry.objects.filter(wallet__holder=user, kind=WalletEntry.Kind.POST_REWARD)
        .order_by("created_at").values_list("points", "status")
    )


def official_post(world, announce, author: str, target: str, *, title="గ్రామ సభ సమావేశం") -> Post:
    return create_post(
        world.users[author],
        PostInput(category=announce, language="te", title=title, body="అక్టోబర్ 20న గ్రామ సభ.", target=world.ref(target)),
    )


def citizen_phone(world, village="kolakaluru") -> Phone:
    data = register(world, village).json()
    return Phone(data["token"], data["device"]["id"])


def signed_in(phone: Phone, account: CitizenAccount) -> Phone:
    phone.client.credentials(
        HTTP_X_CITIZEN_TOKEN=phone.token, HTTP_AUTHORIZATION=f"Bearer {issue_tokens(account.user)['access']}"
    )
    return phone


# --- Officials --------------------------------------------------------------------------------------------------

def test_an_admins_post_that_goes_live_at_once_earns_50(world, announce):
    author = world.users["va_kolakaluru"]
    wallet_of(author)
    post = official_post(world, announce, "va_kolakaluru", "kolakaluru")
    assert post.status == PostStatus.PUBLISHED  # inside the admin's own village: live without review
    assert rewards(author) == [(50, "CONFIRMED")] and balance(author) == 50
    entry = AuditLog.objects.get(action="wallet.post_reward")
    assert entry.data == {"points": 50, "post": str(post.pk)}


def test_a_post_waiting_for_review_earns_nothing_until_approved_and_the_reviewer_earns_nothing(world, announce):
    author, reviewer = world.users["pm_kolakaluru"], world.users["va_kolakaluru"]
    wallet_of(author), wallet_of(reviewer)
    post = official_post(world, announce, "pm_kolakaluru", "kolakaluru")
    assert post.status == PostStatus.PENDING and rewards(author) == []
    review(reviewer, post, "publish")
    assert rewards(author) == [(50, "CONFIRMED")]
    assert rewards(reviewer) == []  # the author earns, not the person who approves


def test_approve_take_down_and_publish_again_gives_plus_minus_plus(world, announce):
    author = world.users["pm_kolakaluru"]
    wallet_of(author)
    post = official_post(world, announce, "pm_kolakaluru", "kolakaluru")
    post = review(world.users["va_kolakaluru"], post, "publish")
    post = review(world.users["ma_tenali"], post, "unpublish", comment="Wrong date")
    assert balance(author) == 0
    review(world.users["da_guntur"], post, "reverse", comment="Date was right", to_status=PostStatus.PUBLISHED)
    assert [points for points, _ in rewards(author)] == [50, -50, 50]
    assert balance(author) == 50


def test_a_reversal_away_from_published_takes_the_points_back(world, announce):
    author = world.users["pm_kolakaluru"]
    wallet_of(author)
    post = review(world.users["va_kolakaluru"], official_post(world, announce, "pm_kolakaluru", "kolakaluru"), "publish")
    review(world.users["super"], post, "reverse", comment="Not village news", to_status=PostStatus.DISCARDED)
    assert [points for points, _ in rewards(author)] == [50, -50] and balance(author) == 0


def test_the_points_given_are_taken_back_even_after_the_setting_changed(world, announce, settings):
    author = world.users["pm_kolakaluru"]
    wallet_of(author)
    post = review(world.users["va_kolakaluru"], official_post(world, announce, "pm_kolakaluru", "kolakaluru"), "publish")
    settings.OFFICIAL_POST_POINTS = 80
    Wallet.objects.filter(holder=author).update(confirmed_points=500)  # other points earned since
    review(world.users["ma_tenali"], post, "unpublish", comment="Old news")
    assert [points for points, _ in rewards(author)] == [50, -50]


def test_a_take_back_never_goes_below_zero(world, announce):
    author = world.users["pm_kolakaluru"]
    wallet = wallet_of(author)
    post = review(world.users["va_kolakaluru"], official_post(world, announce, "pm_kolakaluru", "kolakaluru"), "publish")
    Wallet.objects.filter(pk=wallet.pk).update(confirmed_points=20)  # 30 spent or taken by an adjustment
    review(world.users["ma_tenali"], post, "unpublish", comment="Old news")
    assert rewards(author)[-1] == (-20, "CONFIRMED") and balance(author) == 0


def test_with_nothing_left_the_take_back_is_noted_and_a_new_publish_pays_again(world, announce):
    author = world.users["pm_kolakaluru"]
    wallet = wallet_of(author)
    post = review(world.users["va_kolakaluru"], official_post(world, announce, "pm_kolakaluru", "kolakaluru"), "publish")
    Wallet.objects.filter(pk=wallet.pk).update(confirmed_points=0)
    post = review(world.users["ma_tenali"], post, "unpublish", comment="Old news")
    assert rewards(author)[-1] == (-50, "CANCELLED") and balance(author) == 0
    review(world.users["da_guntur"], post, "reverse", comment="Fine", to_status=PostStatus.PUBLISHED)
    assert rewards(author)[-1] == (50, "CONFIRMED") and balance(author) == 50


def test_two_approvals_at_the_same_moment_pay_once(world, announce):
    """The second reviewer finds the post already decided (409), so only one reward is written."""
    from apps.posts.services import AlreadyDecided

    author = world.users["pm_kolakaluru"]
    wallet_of(author)
    post = official_post(world, announce, "pm_kolakaluru", "kolakaluru")
    review(world.users["va_kolakaluru"], post, "publish")
    with pytest.raises(AlreadyDecided):
        review(world.users["ma_tenali"], post, "publish")  # the same stale post object, as a second request has
    assert rewards(author) == [(50, "CONFIRMED")]


@pytest.mark.parametrize("why", ["wallet_off", "zero", "blocked"])
def test_no_points_when_rule_6_says_so(world, announce, settings, why):
    author = world.users["pm_kolakaluru"]
    if why == "wallet_off":
        settings.WALLET_ENABLED = False
    if why == "zero":
        settings.OFFICIAL_POST_POINTS = 0
    post = official_post(world, announce, "pm_kolakaluru", "kolakaluru")
    if why == "blocked":
        User.objects.filter(pk=author.pk).update(is_active=False)
    review(world.users["va_kolakaluru"], post, "publish")
    assert rewards(author) == []


def test_an_official_without_a_wallet_yet_is_paid_and_still_cannot_open_it(world, announce, api):
    """Owner's decision of 2026-12-30: the wallet is made when the post goes live, so the 50 points wait for the
    official; seeing the wallet still waits for the confirmed email and the phone ID."""
    author = world.users["pm_kolakaluru"]
    assert not Wallet.objects.filter(holder=author).exists()
    review(world.users["va_kolakaluru"], official_post(world, announce, "pm_kolakaluru", "kolakaluru"), "publish")
    assert rewards(author) == [(50, "CONFIRMED")] and balance(author) == 50
    assert api(author).get("/api/v1/wallet/").status_code == 403


@pytest.mark.parametrize("why", ["pending", "wallet_off", "zero", "blocked"])
def test_no_wallet_is_made_when_nothing_is_paid(world, announce, settings, why):
    author = world.users["pm_kolakaluru"]
    settings.WALLET_ENABLED = why != "wallet_off"
    if why == "zero":
        settings.OFFICIAL_POST_POINTS = 0
    post = official_post(world, announce, "pm_kolakaluru", "kolakaluru")
    if why == "blocked":
        User.objects.filter(pk=author.pk).update(is_active=False)
    if why != "pending":
        review(world.users["va_kolakaluru"], post, "publish")
    assert not Wallet.objects.filter(holder=author).exists()


def test_a_post_live_before_this_release_earns_nothing_when_shown_again(world, announce, settings):
    author = world.users["pm_kolakaluru"]
    settings.WALLET_ENABLED = False  # as before the release: no entry written when it went live
    post = review(world.users["va_kolakaluru"], official_post(world, announce, "pm_kolakaluru", "kolakaluru"), "publish")
    post = review(world.users["ma_tenali"], post, "unpublish", comment="Old")
    settings.WALLET_ENABLED = True
    wallet_of(author)
    review(world.users["da_guntur"], post, "reverse", comment="Back", to_status=PostStatus.PUBLISHED)
    assert rewards(author) == []


def test_the_author_is_told_by_push_with_the_post_title(world, announce, django_capture_on_commit_callbacks):
    from apps.notifications.models import Device

    author = world.users["va_kolakaluru"]
    wallet_of(author)
    Device.objects.create(user=author, fcm_token="tok-author", platform="android")
    with django_capture_on_commit_callbacks(execute=True):
        official_post(world, announce, "va_kolakaluru", "kolakaluru", title="రోడ్డు మరమ్మతు")
    sent = [m for m in LocmemPushGateway.outbox if m.token == "tok-author" and m.data.get("type") == "WALLET"]
    assert len(sent) == 1 and sent[0].data["event"] == "post_points"
    assert "50" in sent[0].title and "రోడ్డు మరమ్మతు" in sent[0].title  # Telugu, the default language


# --- Citizens ---------------------------------------------------------------------------------------------------

def test_a_citizen_signed_in_when_sending_earns_10_on_approval_even_after_signing_out(world):
    account = make_citizen(world, 1)
    phone = signed_in(citizen_phone(world), account)
    response = phone.post()
    assert response.status_code == 201
    post = Post.objects.get(pk=response.json()["id"])
    assert post.citizen_account_id == account.pk and rewards(account.user) == []
    phone.client.credentials(HTTP_X_CITIZEN_TOKEN=phone.token)  # signs out before the approval
    review(world.users["va_kolakaluru"], post, "publish")
    assert rewards(account.user) == [(10, "CONFIRMED")]


def test_a_citizen_post_sent_signed_out_earns_nothing_even_after_signing_in(world):
    account = make_citizen(world, 1)
    phone = citizen_phone(world)
    post = Post.objects.get(pk=phone.post().json()["id"])
    signed_in(phone, account)
    review(world.users["va_kolakaluru"], post, "publish")
    assert Post.objects.get(pk=post.pk).citizen_account_id is None
    assert rewards(account.user) == []


@pytest.mark.parametrize("login", ["Bearer not-a-token", "official", "blocked", "deleted"])
def test_a_bad_login_never_fails_the_post_and_earns_nothing(world, login):
    account = make_citizen(world, 1)
    phone = citizen_phone(world)
    header = login
    if login == "official":
        header = f"Bearer {issue_tokens(world.users['va_kolakaluru'])['access']}"
    elif login in ("blocked", "deleted"):
        header = f"Bearer {issue_tokens(account.user)['access']}"
        if login == "blocked":
            User.objects.filter(pk=account.user.pk).update(is_active=False)
        else:
            CitizenAccount.objects.filter(pk=account.pk).update(deleted_at=account.created_at)
    phone.client.credentials(HTTP_X_CITIZEN_TOKEN=phone.token, HTTP_AUTHORIZATION=header)
    response = phone.post()
    assert response.status_code == 201
    assert Post.objects.get(pk=response.json()["id"]).citizen_account_id is None


def test_the_account_signed_in_at_sending_earns_not_the_one_at_approval(world):
    first, second = make_citizen(world, 1), make_citizen(world, 2)
    phone = signed_in(citizen_phone(world), first)
    post = Post.objects.get(pk=phone.post().json()["id"])
    signed_in(phone, second)
    review(world.users["va_kolakaluru"], post, "publish")
    assert rewards(first.user) == [(10, "CONFIRMED")] and rewards(second.user) == []


def test_a_repeat_send_keeps_who_the_first_send_saved(world):
    first, second = make_citizen(world, 1), make_citizen(world, 2)
    phone = signed_in(citizen_phone(world), first)
    created = phone.post(client_ref="b2b5f1a8-6d5e-4c1e-9b0a-1f2e3d4c5b6a")
    signed_in(phone, second)
    repeat = phone.post(client_ref="b2b5f1a8-6d5e-4c1e-9b0a-1f2e3d4c5b6a")
    assert repeat.status_code == 200 and repeat.json()["id"] == created.json()["id"]
    assert Post.objects.get(pk=created.json()["id"]).citizen_account_id == first.pk


def test_a_citizen_account_blocked_by_approval_time_earns_nothing(world):
    account = make_citizen(world, 1)
    post = Post.objects.get(pk=signed_in(citizen_phone(world), account).post().json()["id"])
    User.objects.filter(pk=account.user.pk).update(is_active=False)
    review(world.users["va_kolakaluru"], post, "publish")
    assert rewards(account.user) == []


# --- What the Super Admin and the reviewers see ----------------------------------------------------------------

def test_the_reward_is_listed_under_the_citizens_name_with_the_post_title(world, api, english):
    account = make_citizen(world, 1)
    post = Post.objects.get(pk=signed_in(citizen_phone(world), account).post(title="Road repair").json()["id"])
    review(world.users["va_kolakaluru"], post, "publish")
    body = api(world.users["super"]).get(ENTRIES, {"kind": "POST_REWARD"}).json()
    [row] = body["results"]
    assert (row["kind"], row["points"], row["citizen"]["name"]) == ("POST_REWARD", 10, "Citizen 1")
    assert row["reason"] == "For your post: Road repair"
    export = api(world.users["super"]).get("/api/v1/admin/wallet/export/", {"type": "entries", "format": "csv"})
    assert "For your post: Road repair" in export.content.decode("utf-8-sig")


def test_the_reason_is_in_telugu_by_default(world, api):
    account = make_citizen(world, 1)
    post = Post.objects.get(pk=signed_in(citizen_phone(world), account).post(title="రోడ్డు").json()["id"])
    review(world.users["va_kolakaluru"], post, "publish")
    [row] = api(world.users["super"]).get(ENTRIES, {"kind": "POST_REWARD"}).json()["results"]
    assert row["reason"] == "మీ పోస్ట్ కోసం: రోడ్డు"


def test_reviewers_never_see_who_earns_a_citizen_post(world, api):
    account = make_citizen(world, 1)
    post = Post.objects.get(pk=signed_in(citizen_phone(world), account).post().json()["id"])
    reviewer = api(world.users["va_kolakaluru"])
    for url in (f"/api/v1/posts/{post.pk}/", "/api/v1/review/queue/", "/api/v1/posts/"):
        text = reviewer.get(url).content.decode()
        assert "Citizen 1" not in text and "citizen_account" not in text and str(account.pk) not in text


# --- Settings ---------------------------------------------------------------------------------------------------

def test_the_settings_and_app_config_carry_both_amounts(world, api):
    admin = api(world.users["super"])
    body = admin.get(SETTINGS).json()
    assert (body["official_post_points"], body["citizen_post_points"]) == (50, 10)
    assert admin.patch(SETTINGS, {"official_post_points": 80, "citizen_post_points": 0}, format="json").status_code == 200
    config = APIClient().get("/api/v1/app-config/").json()
    assert (config["official_post_points"], config["citizen_post_points"]) == (80, 0)


@pytest.mark.parametrize("change", [
    {"official_post_points": -1}, {"official_post_points": 10_001}, {"citizen_post_points": -1},
    {"citizen_post_points": 10_001}, {"citizen_post_points": "ten"},
])
def test_amounts_out_of_range_are_refused(world, api, change):
    response = api(world.users["super"]).patch(SETTINGS, change, format="json")
    assert response.status_code == 400 and set(response.json()["error"]["fields"]) == set(change)


def test_a_settings_change_applies_to_the_next_post(world, announce, settings):
    settings.OFFICIAL_POST_POINTS = 80
    author = world.users["va_kolakaluru"]
    wallet_of(author)
    official_post(world, announce, "va_kolakaluru", "kolakaluru")
    assert rewards(author) == [(80, "CONFIRMED")]
