"""A post whose category the Super Admin deleted (owner's decision of 2026-12-30): it stays, with no category.
Citizens still see it everywhere a published post shows, with "category": null; a post in a switched-off
category stays hidden. The share page, its preview picture and the push text work without a category."""

import pytest
from rest_framework.test import APIClient

from apps.notifications.services import render
from apps.notifications.services import _values as push_values
from apps.posts.models import Category, Post
from apps.posts.sharing import new_share_code

pytestmark = pytest.mark.django_db


def test_citizens_still_see_a_post_with_no_category(world, make_post):
    lost = make_post("kolakaluru", category="news", title="no category")
    hidden = make_post("kolakaluru", category="announce", title="switched off", minutes_ago=5)
    Post.objects.filter(pk=lost.pk).update(category=None)
    Category.objects.filter(key="announce").update(is_active=False)
    client = APIClient()
    village = world.areas["kolakaluru"].id

    rows = client.get(f"/api/v1/feed/?village_id={village}").json()["results"]
    assert [(row["id"], row["category"]) for row in rows] == [(str(lost.pk), None)]
    assert client.get(f"/api/v1/feed/posts/{lost.pk}/").json()["category"] is None
    assert client.get(f"/api/v1/feed/posts/{hidden.pk}/").status_code == 404
    saved = client.get(f"/api/v1/feed/posts/?ids={lost.pk},{hidden.pk}").json()
    assert [row["id"] for row in saved] == [str(lost.pk)]
    assert client.get(f"/api/v1/feed/?village_id={village}&category=news").json()["results"] == []


def test_the_share_page_and_its_preview_work_without_a_category(world, make_post):
    post = make_post("kolakaluru", category="news", title="గ్రామ సభ")
    Post.objects.filter(pk=post.pk).update(category=None, share_code=new_share_code())
    post.refresh_from_db()
    response = APIClient().get(f"/p/{post.share_code}/")
    assert response.status_code == 200
    assert "గ్రామ సభ" in response.content.decode()
    assert 'class="pill"' not in response.content.decode()


def test_the_push_says_post_when_the_category_is_gone(world, make_post):
    post = make_post("kolakaluru", category="news")
    Post.objects.filter(pk=post.pk).update(category=None)
    post.refresh_from_db()
    assert push_values(post, "en")["category"] == "post"
    assert push_values(post, "te")["category"] == "పోస్ట్"
    assert render("post_published", "en", **push_values(post, "en")).endswith(": new post")
