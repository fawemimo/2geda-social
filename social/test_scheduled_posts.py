"""Scheduled posts: hidden until publish_at, then published by the beat task."""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User
from social.models import Post
from social.services.post import PostService
from social.tasks import publish_scheduled_posts

pytestmark = pytest.mark.django_db

POSTS = "/api/v2/social/posts/"


@pytest.fixture(autouse=True)
def announce_mocks():
    """Capture the side effects that must wait for publish time."""
    with patch("social.services.post.notify_followers.delay") as followers, patch(
        "social.services.post.broadcast_post_to_followers.delay"
    ) as broadcast, patch("social.services.post.notify_post_mentions.delay") as mentions:
        yield {"followers": followers, "broadcast": broadcast, "mentions": mentions}


def _user(name):
    return User.objects.create_user(
        email=f"{name}@t.com", username=name, password="p", is_active=True,
    )


def _client(user=None):
    client = APIClient()
    if user is not None:
        client.force_authenticate(user=user)
    return client


def _items(resp):
    body = resp.data.get("data", resp.data)
    if isinstance(body, dict) and "results" in body:
        return body["results"]
    return body


def _schedule(author, minutes=30, **extra):
    when = timezone.now() + timedelta(minutes=minutes)
    with TestCase.captureOnCommitCallbacks(execute=True):
        resp = _client(author).post(
            POSTS, {"body": "launch day", "publish_at": when.isoformat(), **extra}, format="json",
        )
    assert resp.status_code == 201, resp.data
    return Post.objects.get(pk=resp.data["data"]["id"])


def _make_due(post):
    Post.objects.filter(pk=post.pk).update(publish_at=timezone.now() - timedelta(seconds=1))


class TestCreateScheduled:
    def test_future_publish_at_creates_hidden_post(self, announce_mocks):
        author = _user("sch1")
        post = _schedule(author)
        assert post.is_published is False
        assert post.publish_at is not None
        for mock in announce_mocks.values():
            mock.assert_not_called()

    def test_without_publish_at_publishes_now(self, announce_mocks):
        author = _user("sch2")
        with TestCase.captureOnCommitCallbacks(execute=True):
            resp = _client(author).post(POSTS, {"body": "now"}, format="json")
        post = Post.objects.get(pk=resp.data["data"]["id"])
        assert post.is_published is True and post.publish_at is None
        announce_mocks["followers"].assert_called_once()
        announce_mocks["broadcast"].assert_called_once()

    @pytest.mark.parametrize("delta", [timedelta(hours=-1), timedelta(days=400)])
    def test_rejects_past_or_too_far(self, delta):
        author = _user("sch3")
        when = (timezone.now() + delta).isoformat()
        resp = _client(author).post(POSTS, {"body": "x", "publish_at": when}, format="json")
        assert resp.status_code == 400

    def test_cannot_schedule_reshare(self):
        author = _user("sch4")
        original = Post.objects.create(author=author, body="orig")
        when = (timezone.now() + timedelta(hours=1)).isoformat()
        resp = _client(author).post(
            POSTS, {"reshare_of": str(original.pk), "publish_at": when}, format="json",
        )
        assert resp.status_code == 400


class TestHiddenUntilPublished:
    def test_not_in_feed_profile_or_detail_for_others(self):
        author, viewer = _user("hid1a"), _user("hid1b")
        post = _schedule(author)

        assert str(post.pk) not in [p["id"] for p in _items(_client(viewer).get(POSTS))]
        assert str(post.pk) not in [p["id"] for p in _items(_client(author).get(POSTS))]
        profile = _client(viewer).get(f"/api/v2/social/users/{author.pk}/posts/")
        assert _items(profile) == []
        assert _client(viewer).get(f"{POSTS}{post.pk}/").status_code == 404
        assert _client().get(f"{POSTS}{post.pk}/").status_code == 404

    def test_author_can_view_and_list_scheduled(self):
        author, viewer = _user("hid2a"), _user("hid2b")
        later = _schedule(author, minutes=90)
        sooner = _schedule(author, minutes=10)

        assert _client(author).get(f"{POSTS}{later.pk}/").status_code == 200
        resp = _client(author).get(f"{POSTS}scheduled/")
        assert resp.status_code == 200
        assert [p["id"] for p in _items(resp)] == [str(sooner.pk), str(later.pk)]
        assert _items(_client(viewer).get(f"{POSTS}scheduled/")) == []
        assert _client().get(f"{POSTS}scheduled/").status_code == 401

    def test_cannot_like_comment_or_reshare(self):
        author, viewer = _user("hid3a"), _user("hid3b")
        post = _schedule(author)
        client = _client(viewer)
        assert client.post(f"{POSTS}{post.pk}/like/", {"reaction_type": "like"}, format="json").status_code == 404
        assert client.post(f"{POSTS}{post.pk}/comments/", {"body": "hi"}, format="json").status_code == 404
        assert client.post("/api/v2/social/reshares/", {"original_post_id": str(post.pk)}, format="json").status_code == 404

    def test_not_in_search(self):
        author = _user("hid4a")
        _schedule(author, body="zebracorn reveal")
        resp = _client().get("/api/v2/search/", {"q": "zebracorn", "types": "posts"})
        assert resp.data["totalItem"] == 0


class TestPublishing:
    def test_task_publishes_due_posts_only(self, announce_mocks):
        author = _user("pub1")
        due = _schedule(author)
        not_due = _schedule(author, minutes=120)
        _make_due(due)

        with TestCase.captureOnCommitCallbacks(execute=True):
            assert publish_scheduled_posts() == 1

        due.refresh_from_db()
        not_due.refresh_from_db()
        assert due.is_published is True
        assert not_due.is_published is False
        assert due.created_at >= due.publish_at  # surfaces at publish time in feeds
        announce_mocks["followers"].assert_called_once()
        announce_mocks["broadcast"].assert_called_once()

        assert str(due.pk) in [p["id"] for p in _items(_client(_user("pub1v")).get(POSTS))]

    def test_publish_is_idempotent(self, announce_mocks):
        author = _user("pub2")
        post = _schedule(author)
        _make_due(post)
        with TestCase.captureOnCommitCallbacks(execute=True):
            assert publish_scheduled_posts() == 1
            assert publish_scheduled_posts() == 0
            assert PostService.publish(str(post.pk)) is None
        announce_mocks["followers"].assert_called_once()

    def test_mentions_notified_at_publish_not_at_creation(self, announce_mocks):
        author, friend = _user("pub3a"), _user("pub3b")
        post = _schedule(author, mentions=["pub3b"])
        announce_mocks["mentions"].assert_not_called()

        _make_due(post)
        with TestCase.captureOnCommitCallbacks(execute=True):
            publish_scheduled_posts()
        kwargs = announce_mocks["mentions"].call_args.kwargs
        assert kwargs["mentioned_user_ids"] == [str(friend.pk)]

    def test_deleted_scheduled_post_never_publishes(self, announce_mocks):
        author = _user("pub4")
        post = _schedule(author)
        assert _client(author).delete(f"{POSTS}{post.pk}/").status_code == 200
        _make_due(post)
        assert publish_scheduled_posts() == 0
        announce_mocks["followers"].assert_not_called()


class TestReschedule:
    def test_reschedule_to_new_time(self):
        author = _user("rs1")
        post = _schedule(author)
        new_time = timezone.now() + timedelta(days=2)
        resp = _client(author).patch(
            f"{POSTS}{post.pk}/", {"publish_at": new_time.isoformat()}, format="json",
        )
        assert resp.status_code == 200
        post.refresh_from_db()
        assert post.is_published is False
        assert abs((post.publish_at - new_time).total_seconds()) < 1

    def test_null_publish_at_publishes_now_with_edited_body(self, announce_mocks):
        author = _user("rs2")
        post = _schedule(author)
        with TestCase.captureOnCommitCallbacks(execute=True):
            resp = _client(author).patch(
                f"{POSTS}{post.pk}/", {"publish_at": None, "body": "edited"}, format="json",
            )
        assert resp.status_code == 200
        post.refresh_from_db()
        assert post.is_published is True and post.body == "edited"
        assert announce_mocks["broadcast"].call_args.kwargs["event"]["body"] == "edited"

    def test_cannot_reschedule_published_post(self):
        author = _user("rs3")
        post = Post.objects.create(author=author, body="live")
        when = (timezone.now() + timedelta(hours=1)).isoformat()
        resp = _client(author).patch(f"{POSTS}{post.pk}/", {"publish_at": when}, format="json")
        assert resp.status_code == 400

    def test_other_user_cannot_touch_scheduled_post(self):
        author, other = _user("rs4a"), _user("rs4b")
        post = _schedule(author)
        resp = _client(other).patch(f"{POSTS}{post.pk}/", {"publish_at": None}, format="json")
        assert resp.status_code == 404
        post.refresh_from_db()
        assert post.is_published is False


def test_beat_runs_publisher_every_minute():
    from django.conf import settings

    entries = [e for e in settings.CELERY_BEAT_SCHEDULE.values()
               if e["task"] == "social.tasks.publish_scheduled_posts"]
    assert len(entries) == 1
    assert str(entries[0]["schedule"]._orig_minute) == "*"
