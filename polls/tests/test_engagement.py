"""Poll likes, share links, and voice-note media."""
from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from clients.storage import classify
from medias.models import Media
from polls.models import Poll

pytestmark = pytest.mark.django_db

API_ROOT = "/api/v2/polls/"


def _client(user=None):
    client = APIClient()
    if user is not None:
        client.force_authenticate(user=user)
    return client


@pytest.fixture(autouse=True)
def quiet_side_effects():
    with patch("polls.services.broadcaster.sync_broadcast_to_group") as broadcast, patch(
        "polls.services.poll_service.PollService._notify_like"
    ) as notify:
        yield {"broadcast": broadcast, "notify": notify}


class TestPollLikes:
    def test_like_then_unlike(self, poll, other_user, quiet_side_effects):
        client = _client(other_user)
        with TestCase.captureOnCommitCallbacks(execute=True):
            resp = client.post(f"{API_ROOT}{poll.pk}/like/")
        assert resp.status_code == 200
        assert resp.data["data"] == {"liked": True, "likes_count": 1}
        quiet_side_effects["notify"].assert_called_once()
        quiet_side_effects["broadcast"].assert_called_once()
        assert quiet_side_effects["broadcast"].call_args.args[1]["event"] == "poll.like_update"

        resp = client.post(f"{API_ROOT}{poll.pk}/like/")
        assert resp.data["data"] == {"liked": False, "likes_count": 0}
        poll.refresh_from_db()
        assert poll.likes_count == 0

    def test_counts_and_is_liked_in_poll_payload(self, poll, other_user, voter):
        _client(other_user).post(f"{API_ROOT}{poll.pk}/like/")
        _client(voter).post(f"{API_ROOT}{poll.pk}/like/")

        mine = _client(other_user).get(f"{API_ROOT}{poll.pk}/").data["data"]
        assert mine["likes_count"] == 2 and mine["is_liked"] is True

        listed = _client(other_user).get(API_ROOT).data
        items = listed.get("data", listed)
        items = items["results"] if isinstance(items, dict) and "results" in items else items
        assert next(p for p in items if p["id"] == str(poll.pk))["is_liked"] is True

        anon = _client().get(f"{API_ROOT}{poll.pk}/").data["data"]
        assert anon["is_liked"] is False and anon["likes_count"] == 2

    def test_likers_list(self, poll, other_user):
        _client(other_user).post(f"{API_ROOT}{poll.pk}/like/")
        resp = _client().get(f"{API_ROOT}{poll.pk}/likes/")
        assert resp.status_code == 200
        body = resp.data.get("data", resp.data)
        items = body["results"] if isinstance(body, dict) and "results" in body else body
        assert [i["user"]["username"] for i in items] == [other_user.username]

    def test_author_liking_own_poll_does_not_notify(self, poll, user, quiet_side_effects):
        with TestCase.captureOnCommitCallbacks(execute=True):
            _client(user).post(f"{API_ROOT}{poll.pk}/like/")
        quiet_side_effects["notify"].assert_not_called()

    def test_requires_login(self, poll):
        assert _client().post(f"{API_ROOT}{poll.pk}/like/").status_code == 401


class TestPollShare:
    def test_share_url_in_payload(self, poll):
        data = _client().get(f"{API_ROOT}{poll.pk}/").data["data"]
        assert data["share_url"] == f"https://2geda.net/polls/{poll.pk}"
        assert data["shares_count"] == 0

    def test_share_records_and_returns_link(self, poll, other_user):
        client = _client(other_user)
        client.post(f"{API_ROOT}{poll.pk}/share/")
        resp = client.post(f"{API_ROOT}{poll.pk}/share/")
        assert resp.status_code == 200
        assert resp.data["data"] == {
            "share_url": f"https://2geda.net/polls/{poll.pk}", "shares_count": 2,
        }

    @override_settings(SHARE_BASE_URL="https://app.example/", POLL_SHARE_PATH="/p/{id}")
    def test_share_url_is_configurable(self, poll):
        data = _client().get(f"{API_ROOT}{poll.pk}/").data["data"]
        assert data["share_url"] == f"https://app.example/p/{poll.pk}"


class TestVoiceNotes:
    @pytest.mark.parametrize("name", [
        "note.m4a", "note.aac", "note.amr", "note.3gpp", "note.caf", "note.weba", "note.opus",
    ])
    def test_voice_note_formats_are_audio(self, name):
        assert classify(name)["media_type"] == "audio"

    def test_poll_with_audio_media(self, user):
        audio = Media.objects.create(
            owner=user, media_type="audio", mime_type="audio/mp4",
            storage_key=f"audio/{uuid.uuid4()}.m4a", cdn_url="https://cdn.test/v.m4a",
            duration_seconds=12.5,
        )
        resp = _client(user).post(
            API_ROOT,
            {"question": "Which song?", "options": ["A", "B"], "media_id": str(audio.id)},
            format="json",
        )
        assert resp.status_code == 201, resp.data
        data = resp.data["data"]
        assert data["media_type"] == "audio"
        assert data["media_id"] == str(audio.id)
        assert data["media_mime_type"] == "audio/mp4"
        assert data["media_duration_seconds"] == 12.5
        assert Poll.objects.get(pk=data["id"]).media_id == audio.id

    def test_deleted_media_rejected(self, user):
        audio = Media.objects.create(
            owner=user, media_type="audio", storage_key="audio/x.m4a",
        )
        audio.delete()
        resp = _client(user).post(
            API_ROOT,
            {"question": "Q?", "options": ["A", "B"], "media_id": str(audio.id)},
            format="json",
        )
        assert resp.status_code == 400
