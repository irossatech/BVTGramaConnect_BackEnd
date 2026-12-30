"""Pending posts come in the same order on every page (owner's rule of 2026-12-19, console review item 1).

Waiting posts first, the newest `submitted_at` first (2026-12-30: a post just sent is the first row); escalated
ones after them, the oldest `submitted_at` first. Other statuses keep newest first. The expected order is worked out here from the rule, not by calling the code under test.
"""

from datetime import timedelta

import pytest
from django.utils import timezone

from apps.posts.models import Category, PostStatus
from conftest import make_bare_post

pytestmark = pytest.mark.django_db


def post(world, status, *, submitted_minutes_ago, escalated=False, title="t"):
    ref = world.ref("kolakaluru")
    now = timezone.now()
    return make_bare_post(
        author=world.users["pm_kolakaluru"], posted_as_role="PANCHAYAT_MEMBER", posted_as_level=ref.level,
        posted_as_area_id=ref.id, category=Category.objects.first(), title=title, body="b", target_level=ref.level,
        target_area_id=ref.id, status=status, submitted_at=now - timedelta(minutes=submitted_minutes_ago),
        escalated_at=now if escalated else None,
    )


@pytest.fixture
def pending(world):
    """25 pending posts, 3 of them escalated, submitted at scattered times (not in creation order)."""
    rows = []
    for i in range(25):
        minutes = (i * 37) % 101 + 1  # distinct ages, mixed against the creation order
        rows.append(post(world, PostStatus.PENDING, submitted_minutes_ago=minutes, escalated=i in (2, 11, 19),
                         title=f"p{i}"))
    return rows


def ids(client, url):
    response = client.get(url)
    assert response.status_code == 200, response.content
    return [row["id"] for row in response.json()["results"]]


@pytest.mark.parametrize("name", ["va_kolakaluru", "super"])
def test_pending_waiting_newest_first_then_escalated_oldest_first(api, world, pending, name):
    client = api(world.users[name])
    waiting = sorted((p for p in pending if p.escalated_at is None), key=lambda p: p.submitted_at, reverse=True)
    escalated = sorted((p for p in pending if p.escalated_at is not None), key=lambda p: p.submitted_at)
    expected = [str(p.id) for p in waiting + escalated]

    page1 = ids(client, "/api/v1/posts/?status=PENDING&page_size=20")
    page2 = ids(client, "/api/v1/posts/?status=PENDING&page_size=20&page=2")

    assert page1 + page2 == expected
    assert not set(page1) & {str(p.id) for p in escalated}  # page 1 has no escalated post
    assert page2[-3:] == [str(p.id) for p in escalated]  # page 2 ends with the 3 escalated, oldest first


def test_other_statuses_stay_newest_first(api, world):
    first = post(world, PostStatus.PUBLISHED, submitted_minutes_ago=5)
    second = post(world, PostStatus.PUBLISHED, submitted_minutes_ago=50)  # created later, submitted earlier
    listed = ids(api(world.users["super"]), "/api/v1/posts/?status=PUBLISHED")
    assert listed == [str(second.id), str(first.id)]


def test_pending_with_another_status_keeps_newest_first(api, world):
    old = post(world, PostStatus.PENDING, submitted_minutes_ago=90)
    new = post(world, PostStatus.RECHECK, submitted_minutes_ago=1)
    listed = ids(api(world.users["super"]), "/api/v1/posts/?status=PENDING,RECHECK")
    assert listed == [str(new.id), str(old.id)]


def test_a_post_just_sent_is_the_first_row(api, world, pending):
    client = api(world.users["va_kolakaluru"])
    new = post(world, PostStatus.PENDING, submitted_minutes_ago=0, title="just sent")
    assert ids(client, "/api/v1/posts/?status=PENDING&page_size=20")[0] == str(new.id)


def test_every_pending_post_shows_once_across_pages(api, world, pending):
    """26 posts (one more for ties: two submitted at the same minute), pages of 10: each once, none missing."""
    post(world, PostStatus.PENDING, submitted_minutes_ago=(3 * 37) % 101 + 1, title="same minute as p3")
    client = api(world.users["super"])
    seen = []
    for page in (1, 2, 3):
        seen += ids(client, f"/api/v1/posts/?status=PENDING&page_size=10&page={page}")
    assert len(seen) == 26 and len(set(seen)) == 26
    assert seen == ids(client, "/api/v1/posts/?status=PENDING&page_size=100")  # same order as one big page
