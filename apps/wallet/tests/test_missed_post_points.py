"""Paying officials' posts that missed their points because the author had no wallet yet (owner's decision of
2026-12-30): `manage.py pay_missed_post_points`. Only posts still PUBLISHED, by an active official, with no post
reward, published since post points went live on the server; once, with the key "post:<id>:0"; a dry run first."""

from __future__ import annotations

from datetime import timedelta
from io import StringIO

import pytest
from django.core.management import call_command
from django.utils import timezone

from apps.accounts.models import User
from apps.audit.models import AuditLog
from apps.posts.models import Category, Post, PostStatus
from apps.posts.services import PostInput, create_post, review
from apps.wallet import services
from apps.wallet.models import Wallet, WalletEntry

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def wallet_on(settings):
    settings.WALLET_ENABLED = True
    settings.WALLET_PILOT_MANDALS = []
    return settings


def missed(world, settings, author="pm_kolakaluru", title="గ్రామ సభ") -> Post:
    """A post published while it could not pay (as for an official with no wallet before this fix)."""
    settings.WALLET_ENABLED = False
    post = create_post(world.users[author], PostInput(
        category=Category.objects.get(key="announce"), language="te", title=title, body="రేపు.",
        target=world.ref("kolakaluru"),
    ))
    if post.status == PostStatus.PENDING:
        post = review(world.users["va_kolakaluru"], post, "publish")
    settings.WALLET_ENABLED = True
    return post


def rewards(user) -> list:
    return list(WalletEntry.objects.filter(wallet__holder=user, kind=WalletEntry.Kind.POST_REWARD).order_by("idempotency_key")
                .values_list("points", "idempotency_key"))


def run(*args) -> str:
    out = StringIO()
    call_command("pay_missed_post_points", *args, stdout=out)
    return out.getvalue()


def test_a_dry_run_counts_and_pays_nothing(world, settings):
    missed(world, settings)
    missed(world, settings, title="రెండవ")
    out = run("--since", "2026-01-01")
    assert "2 post(s) by 1 official(s), 100 point(s) in all." in out and "Dry run" in out
    assert not WalletEntry.objects.exists() and not Wallet.objects.filter(holder=world.users["pm_kolakaluru"]).exists()


def test_apply_pays_each_once_with_the_live_key(world, settings):
    post = missed(world, settings)
    out = run("--since", "2026-01-01", "--apply")
    assert "Paid 1 post(s)." in out
    author = world.users["pm_kolakaluru"]
    assert rewards(author) == [(50, f"post:{post.pk}:0")]
    assert Wallet.objects.get(holder=author).confirmed_points == 50
    assert AuditLog.objects.get(action="wallet.post_reward").data == {"points": 50, "post": str(post.pk)}
    assert "0 post(s)" in run("--since", "2026-01-01", "--apply")  # a second run pays nothing
    assert rewards(author) == [(50, f"post:{post.pk}:0")]


def test_a_later_take_down_takes_the_paid_points_back(world, settings):
    post = missed(world, settings)
    run("--since", "2026-01-01", "--apply")
    review(world.users["ma_tenali"], Post.objects.get(pk=post.pk), "unpublish", comment="Old")
    assert [points for points, _ in rewards(world.users["pm_kolakaluru"])] == [50, -50]


def test_only_live_posts_of_active_officials_since_the_start_without_a_reward(world, settings):
    taken_down = missed(world, settings, title="taken down")
    review(world.users["ma_tenali"], taken_down, "unpublish", comment="Old")
    blocked = missed(world, settings, author="va_kolakaluru", title="blocked author")
    User.objects.filter(pk=blocked.author_id).update(is_active=False)
    old = missed(world, settings, author="ma_tenali", title="before the start")
    Post.objects.filter(pk=old.pk).update(published_at=timezone.now() - timedelta(days=30))
    paid_live = create_post(world.users["da_guntur"], PostInput(  # paid when it went live: never paid again
        category=Category.objects.get(key="announce"), language="te", title="paid", body="b",
        target=world.ref("guntur"),
    ))
    due = missed(world, settings, title="due")
    since = timezone.now() - timedelta(days=1)
    assert [post.pk for post in services.missed_post_points(since) if post.pk != paid_live.pk] == [due.pk]
    assert services.pay_missed_post_points(since, apply=True) == {"posts": 1, "officials": 1, "points": 50, "paid": 1}
    assert rewards(world.users["pm_kolakaluru"]) == [(50, f"post:{due.pk}:0")]
    assert [p for p, _ in rewards(world.users["da_guntur"])] == [50]


def test_without_since_it_starts_when_post_points_went_live_here(world, settings):
    assert services.post_points_started() is not None  # the test database applied wallet 0005
    missed(world, settings)
    assert "1 post(s)" in run()


def test_nothing_is_due_while_the_wallet_is_off(world, settings):
    missed(world, settings)
    settings.WALLET_ENABLED = False
    assert services.pay_missed_post_points(timezone.now() - timedelta(days=1), apply=True)["posts"] == 0
