"""Connected (and blocked) users never show up in connect discovery.

Covers both discovery paths. The Redis path is the important one: its own
connection set can be empty or stale, so the database must have the final say.
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from accounts.models import Connection, Follow, User, UserLocation
from accounts.services.connect import ConnectService
from accounts.services.discovery_cache import DiscoveryCache
from utils.enum import ConnectionStatus, FollowStatus

pytestmark = pytest.mark.django_db

FILTERS = {"distance_km": 50}


def _user(name, lat="48.8566", lon="2.3522"):
    user = User.objects.create_user(
        email=f"{name}@t.com", username=name, password="p", is_active=True,
    )
    UserLocation.objects.create(user=user, latitude=lat, longitude=lon)
    return user


@pytest.fixture
def people():
    me = _user("disc_me")
    friend = _user("disc_friend", "48.8584", "2.2945")
    pending_in = _user("disc_pending_in", "48.86", "2.30")
    pending_out = _user("disc_pending_out", "48.861", "2.301")
    rejected = _user("disc_rejected", "48.862", "2.302")
    blocked = _user("disc_blocked", "48.863", "2.303")
    blocker = _user("disc_blocker", "48.864", "2.304")
    stranger = _user("disc_stranger", "48.865", "2.305")

    Connection.objects.create(
        requester=me, recipient=friend, status=ConnectionStatus.ACCEPTED.value,
    )
    Connection.objects.create(requester=pending_in, recipient=me)  # pending, they asked
    Connection.objects.create(requester=me, recipient=pending_out)  # pending, I asked
    Connection.objects.create(
        requester=rejected, recipient=me, status=ConnectionStatus.REJECTED.value,
    )
    Follow.objects.create(follower=me, following=blocked, status=FollowStatus.BLOCKED.value)
    Follow.objects.create(follower=blocker, following=me, status=FollowStatus.BLOCKED.value)

    return {
        "me": me, "stranger": stranger,
        "hidden": [friend, pending_in, pending_out, rejected, blocked, blocker],
    }


def _names(qs):
    return {u.username for u in qs}


def _redis_nearby(people):
    """GEORADIUS answer listing everyone except the viewer."""
    others = [people["stranger"], *people["hidden"]]
    return [(str(u.id), 1.0 + i) for i, u in enumerate(others)]


def test_postgres_path_hides_connected_and_blocked(people):
    qs = ConnectService()._get_discoverable_users_pg(people["me"], FILTERS)
    assert _names(qs) == {"disc_stranger"}


def test_redis_path_with_empty_connection_set(people):
    with patch.object(DiscoveryCache, "_redis", return_value=MagicMock()), \
         patch.object(DiscoveryCache, "connected_user_ids", return_value=set()), \
         patch.object(DiscoveryCache, "geo_has_data", return_value=True), \
         patch.object(DiscoveryCache, "get_metadata", return_value={"lat": "48.8566", "lon": "2.3522"}), \
         patch.object(DiscoveryCache, "get_cached", return_value=None), \
         patch.object(DiscoveryCache, "set_cached"), \
         patch.object(DiscoveryCache, "nearby_user_ids", return_value=_redis_nearby(people)):
        qs = ConnectService().get_discoverable_users(people["me"], FILTERS)
        assert _names(qs) == {"disc_stranger"}


def test_redis_cached_results_from_before_connecting(people):
    """A result list cached before the connection must not resurface them."""
    cached = [
        {"id": uid, "distance_km": dist, "city": "", "state": ""}
        for uid, dist in _redis_nearby(people)
    ]
    with patch.object(DiscoveryCache, "_redis", return_value=MagicMock()), \
         patch.object(DiscoveryCache, "get_cached", return_value=cached):
        qs = ConnectService().get_discoverable_users(people["me"], FILTERS)
        assert _names(qs) == {"disc_stranger"}


def test_accepting_a_request_removes_user_from_discovery(people):
    me, stranger = people["me"], people["stranger"]
    service = ConnectService()
    assert "disc_stranger" in _names(service._get_discoverable_users_pg(me, FILTERS))

    with patch("accounts.tasks.send_user_push_notification.delay"), \
         patch.object(ConnectService, "_create_in_app_notification"):
        conn = service.send_connection_request(stranger, me)
        service.respond_to_connection(me, str(conn.id), "accept")

    assert "disc_stranger" not in _names(service._get_discoverable_users_pg(me, FILTERS))
    assert "disc_me" not in _names(service._get_discoverable_users_pg(stranger, FILTERS))
