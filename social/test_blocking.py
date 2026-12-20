from __future__ import annotations

from unittest.mock import patch

import pytest
from rest_framework.test import APIClient

from accounts.models import Follow, User, UserProfile
from utils.enum import FollowStatus

pytestmark = pytest.mark.django_db

SOCIAL = "/api/v2/social/"
ACCOUNTS = "/api/v2/accounts/"


@pytest.fixture(autouse=True)
def _no_side_effects():
    # Follow sends notifications and presence events; neither matters here.
    with patch("social.services.follow.broadcast_presence_event"), patch(
        "social.services.follow.FollowService._dispatch_follow_notification"
    ):
        yield


def _user(name: str) -> User:
    return User.objects.create_user(
        email=f"{name}@t.com", username=name, password="p", is_active=True,
    )


def _client(user: User) -> APIClient:
    client = APIClient()
    client.force_authenticate(user=user)
    return client


def _counts(user: User) -> tuple[int, int]:
    p = UserProfile.objects.get(user=user)
    return p.followers_count, p.following_count


class TestBlock:
    def test_block_and_list(self):
        me, them = _user("blk1a"), _user("blk1b")
        resp = _client(me).post(f"{SOCIAL}block/{them.pk}/")
        assert resp.status_code == 201

        resp = _client(me).get(f"{ACCOUNTS}me/blocked/")
        assert resp.status_code == 200
        body = resp.data.get("data", resp.data)
        items = body["results"] if isinstance(body, dict) and "results" in body else body
        assert [i["username"] for i in items] == ["blk1b"]
        assert items[0]["id"] == str(them.pk)

    def test_block_is_idempotent(self):
        me, them = _user("blk2a"), _user("blk2b")
        assert _client(me).post(f"{SOCIAL}block/{them.pk}/").status_code == 201
        assert _client(me).post(f"{SOCIAL}block/{them.pk}/").status_code == 200
        assert Follow.objects.filter(follower=me, status=FollowStatus.BLOCKED.value).count() == 1

    def test_cannot_block_self_or_missing_user(self):
        me = _user("blk3a")
        assert _client(me).post(f"{SOCIAL}block/{me.pk}/").status_code == 400
        missing = "00000000-0000-0000-0000-000000000000"
        assert _client(me).post(f"{SOCIAL}block/{missing}/").status_code == 404

    def test_block_removes_follows_both_ways_and_fixes_counts(self):
        me, them = _user("blk4a"), _user("blk4b")
        assert _client(me).post(f"{SOCIAL}follow/{them.pk}/").status_code == 201
        assert _client(them).post(f"{SOCIAL}follow/{me.pk}/").status_code == 201
        assert _counts(me) == (1, 1) and _counts(them) == (1, 1)

        _client(me).post(f"{SOCIAL}block/{them.pk}/")

        assert not Follow.objects.filter(status=FollowStatus.ACCEPTED.value).filter(
            follower__in=[me, them], following__in=[me, them]
        ).exists()
        assert _counts(me) == (0, 0) and _counts(them) == (0, 0)

    def test_blocked_user_cannot_follow_blocker_and_vice_versa(self):
        me, them = _user("blk5a"), _user("blk5b")
        _client(me).post(f"{SOCIAL}block/{them.pk}/")
        assert _client(them).post(f"{SOCIAL}follow/{me.pk}/").status_code == 400
        assert _client(me).post(f"{SOCIAL}follow/{them.pk}/").status_code == 400

    def test_unfollow_does_not_remove_block(self):
        me, them = _user("blk6a"), _user("blk6b")
        _client(me).post(f"{SOCIAL}block/{them.pk}/")
        assert _client(me).post(f"{SOCIAL}unfollow/{them.pk}/").status_code == 400
        assert Follow.objects.filter(follower=me, following=them, status="blocked").exists()

    def test_list_only_shows_my_blocks(self):
        me, them, other = _user("blk7a"), _user("blk7b"), _user("blk7c")
        _client(other).post(f"{SOCIAL}block/{them.pk}/")
        _client(me).post(f"{SOCIAL}follow/{them.pk}/")
        resp = _client(me).get(f"{ACCOUNTS}me/blocked/")
        body = resp.data.get("data", resp.data)
        items = body["results"] if isinstance(body, dict) and "results" in body else body
        assert items == []

    def test_requires_auth(self):
        them = _user("blk8b")
        assert APIClient().post(f"{SOCIAL}block/{them.pk}/").status_code == 401
        assert APIClient().get(f"{ACCOUNTS}me/blocked/").status_code == 401


class TestUnblock:
    def test_unblock_then_follow_works(self):
        me, them = _user("ub1a"), _user("ub1b")
        _client(me).post(f"{SOCIAL}block/{them.pk}/")
        assert _client(me).post(f"{SOCIAL}unblock/{them.pk}/").status_code == 200
        assert _client(them).post(f"{SOCIAL}follow/{me.pk}/").status_code == 201

    def test_unblock_when_not_blocked(self):
        me, them = _user("ub2a"), _user("ub2b")
        assert _client(me).post(f"{SOCIAL}unblock/{them.pk}/").status_code == 404

    def test_unblock_does_not_remove_a_follow(self):
        me, them = _user("ub3a"), _user("ub3b")
        _client(me).post(f"{SOCIAL}follow/{them.pk}/")
        assert _client(me).post(f"{SOCIAL}unblock/{them.pk}/").status_code == 404
        assert Follow.objects.filter(follower=me, following=them, status="accepted").exists()
