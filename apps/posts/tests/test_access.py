"""Cross-area access: every official against a village post and a mandal post.

Expected answers come from CLAUDE.md's rules and the map's parent links in
conftest.py, not from posts.services.
"""

import pytest

from apps.accounts.roles import Role
from conftest import OFFICIALS, inside

pytestmark = pytest.mark.django_db

REVIEWERS = {Role.SUPER_ADMIN, Role.DISTRICT_ADMIN, Role.MANDAL_ADMIN, Role.VILLAGE_ADMIN}
ACTORS = list(OFFICIALS)


def reviews(actor: str, target: str) -> bool:
    role, area = OFFICIALS[actor]
    return role in REVIEWERS and (role == Role.SUPER_ADMIN or inside(target, area))


CASES = [
    # (author, target): a village post by a member, a mandal post by a mandal admin
    ("pm_kolakaluru", "kolakaluru"),
    ("ma_tenali", "tenali"),
]


@pytest.fixture
def pending(settings, make_post):
    settings.ADMIN_POSTS_AUTO_PUBLISH = False
    return {case: make_post(*case) for case in CASES}


@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize("actor", ACTORS)
def test_read_queue_and_publish(api, world, pending, case, actor):
    author, target = case
    post = pending[case]
    client = api(world.users[actor])
    is_author = actor == author
    can_review = reviews(actor, target)

    read = client.get(f"/api/v1/posts/{post.id}/")
    assert read.status_code == (200 if (is_author or can_review) else 404)

    queue = client.get("/api/v1/review/queue/?page_size=100")
    if OFFICIALS[actor][0] not in REVIEWERS:
        assert queue.status_code == 403
    else:
        ids = {row["id"] for row in queue.json()["results"]}
        assert (str(post.id) in ids) == (can_review and not is_author)

    publish = client.post(f"/api/v1/posts/{post.id}/review/", {"action": "publish"}, format="json")
    if can_review and not is_author:
        assert publish.status_code == 200
    elif is_author:
        assert publish.status_code == 403
    else:
        assert publish.status_code == 404


@pytest.mark.parametrize("actor", ACTORS)
def test_take_down_matrix(api, world, make_post, actor):
    # Post is by a Village Admin (rank 3). Rule of 2026-11-17:
    #   Super Admin → any post.
    #   Author → own post.
    #   Dist/Mandal Admin in area → 403 (cannot take down a Village Admin post).
    #   Panchayat member of the village → 403 (they see the published post since 2026-11-20, but may
    #     not take down an admin's post); of another village → 404.
    #   Anyone outside the area → 404.
    post = make_post("va_kolakaluru", "kolakaluru")  # auto-published
    response = api(world.users[actor]).post(
        f"/api/v1/posts/{post.id}/review/", {"action": "unpublish", "comment": "తప్పు"}, format="json"
    )
    role, area = OFFICIALS[actor]
    is_author = actor == "va_kolakaluru"
    is_super = role == Role.SUPER_ADMIN
    in_area = inside("kolakaluru", area) or is_super
    is_panchayat = role == Role.PANCHAYAT_MEMBER

    if is_super or is_author:
        assert response.status_code == 200
    elif is_panchayat:
        # The post is for their village, so they see it (published posts reaching their area, 2026-11-20);
        # the take-down rule still refuses it. Members of other villages do not see it.
        assert response.status_code == (403 if area == "kolakaluru" else 404)
    elif in_area:
        # District/Mandal Admin in the area: can see the post but rank rule blocks the take-down.
        assert response.status_code == 403
    else:
        assert response.status_code == 404


@pytest.mark.parametrize("actor, expected", [("va_kolakaluru", 200), ("ma_tenali", 200), ("va_kaza", 403), ("pm_kolakaluru", 200)])
def test_area_stats(api, world, make_post, actor, expected):
    make_post("pm_kolakaluru", "kolakaluru")
    tenali = world.areas["tenali"]
    query = "" if actor == "pm_kolakaluru" else f"?level=MANDAL&area_id={tenali.id}"
    if actor == "va_kolakaluru":
        query = ""
    response = api(world.users[actor]).get(f"/api/v1/stats/{query}")
    assert response.status_code == expected
    if expected == 200 and actor != "pm_kolakaluru":
        assert response.json()["pending_review"] == 1


def test_stats_count_officials_only_not_citizens(api, world):
    """Mohit's report of 2026-12-30: citizens' wallet accounts hold the Citizen group for their village; /stats/
    leaves them out of active_users and blocked_users, as the console dashboard does."""
    from apps.accounts.models import User
    from apps.wallet.tests.test_referrals import make_citizen

    client = api(world.users["va_kolakaluru"])
    before = client.get("/api/v1/stats/").json()
    officials = User.objects.filter(
        role_assignments__area_level="VILLAGE", role_assignments__area_id=world.ref("kolakaluru").id,
        citizen_account__isnull=True,
    ).distinct()
    assert before["active_users"] == officials.filter(is_active=True).count()
    make_citizen(world, 1, phone="a")
    blocked = make_citizen(world, 2, phone="b")
    User.objects.filter(pk=blocked.user_id).update(is_active=False)
    after = client.get("/api/v1/stats/").json()
    assert (after["active_users"], after["blocked_users"]) == (before["active_users"], before["blocked_users"])
