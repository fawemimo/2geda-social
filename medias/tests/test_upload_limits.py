"""Upload size limits are enforced before the file is queued."""
from __future__ import annotations

from unittest.mock import patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework.test import APIClient

from accounts.models import User
from clients.storage.classification import AUDIO_MAX_SIZE, MEDIA_TYPE_SIZE_LIMITS
from medias.models import Media

pytestmark = pytest.mark.django_db

UPLOAD_URL = "/api/v2/medias/upload/"


@pytest.fixture
def client():
    user = User.objects.create_user(email="up@t.com", username="uploader", password="p", is_active=True)
    c = APIClient()
    c.force_authenticate(user=user)
    return c


def test_audio_limit_fits_long_music():
    assert AUDIO_MAX_SIZE == MEDIA_TYPE_SIZE_LIMITS["audio"] == 100 * 1024 * 1024


@patch("medias.views._queue_media_upload")
def test_oversized_file_rejected_before_queueing(queue, client):
    tiny_limits = {**MEDIA_TYPE_SIZE_LIMITS, "audio": 10}
    with patch.dict("clients.storage.classification.MEDIA_TYPE_SIZE_LIMITS", tiny_limits):
        resp = client.post(
            UPLOAD_URL,
            {"file": SimpleUploadedFile("song.mp3", b"x" * 11, content_type="audio/mpeg")},
            format="multipart",
        )
    assert resp.status_code == 400
    assert "limit" in str(resp.data).lower()
    assert Media.objects.count() == 0
    queue.assert_not_called()


@patch("medias.views._queue_media_upload")
def test_file_within_limit_is_accepted(queue, client):
    resp = client.post(
        UPLOAD_URL,
        {"file": SimpleUploadedFile("note.m4a", b"x" * 1024, content_type="audio/mp4")},
        format="multipart",
    )
    assert resp.status_code == 201, resp.data
    assert Media.objects.get().media_type == "audio"


def test_upload_task_has_long_time_limit():
    from medias.tasks import process_media_upload

    assert process_media_upload.time_limit >= 30 * 60
