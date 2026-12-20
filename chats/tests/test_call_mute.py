"""Mic mute/unmute during a call is relayed to the other party.

The handler is driven directly with a fake channel layer: the WebSocket test
harness can't open sockets against the in-memory SQLite test DB.
"""
from __future__ import annotations

import asyncio
import uuid
from unittest.mock import AsyncMock

import pytest

from accounts.models import User
from chats.consumers import DirectChatConsumer, users_share_conversation
from chats.models import Conversation, ConversationMember

pytestmark = pytest.mark.django_db


def _consumer(user, *, shares=True):
    consumer = DirectChatConsumer.__new__(DirectChatConsumer)
    consumer.user = user
    consumer.channel_layer = AsyncMock()
    consumer.send_json = AsyncMock()
    consumer._shares_conversation = AsyncMock(return_value=shares)
    return consumer


def _user(name):
    return User.objects.create_user(email=f"{name}@t.com", username=name, password="p")


@pytest.mark.parametrize("muted", [True, False])
def test_mute_state_relayed_to_peer(muted):
    me = _user(f"mute1{muted}")
    peer_id = str(uuid.uuid4())
    consumer = _consumer(me)

    asyncio.run(consumer.receive_json(
        {"type": "call.mute_toggle", "peer_id": peer_id, "muted": muted, "call_id": "c-1"}
    ))

    consumer.channel_layer.group_send.assert_awaited_once_with(
        f"user_{peer_id}",
        {"type": "mute_toggle", "user_id": str(me.id), "muted": muted, "call_id": "c-1"},
    )


@pytest.mark.parametrize("payload", [
    {"peer_id": "p"},                    # no muted
    {"muted": True},                     # no peer
    {"peer_id": "p", "muted": "yes"},    # not a bool
])
def test_missing_or_bad_params(payload):
    consumer = _consumer(_user(f"mute2{len(payload)}{payload.get('muted')}"))
    asyncio.run(consumer.receive_json({"type": "call.mute_toggle", **payload}))
    consumer.channel_layer.group_send.assert_not_awaited()
    sent = consumer.send_json.await_args.args[0]
    assert sent["type"] == "error" and sent["code"] == "missing_call_params"


def test_not_relayed_to_a_stranger():
    consumer = _consumer(_user("mute3"), shares=False)
    asyncio.run(consumer.receive_json(
        {"type": "call.mute_toggle", "peer_id": str(uuid.uuid4()), "muted": True}
    ))
    consumer.channel_layer.group_send.assert_not_awaited()
    assert consumer.send_json.await_args.args[0]["code"] == "not_allowed"


def test_peer_receives_event_as_is():
    consumer = _consumer(_user("mute4"))
    event = {"type": "mute_toggle", "user_id": "u", "muted": True, "call_id": None}
    asyncio.run(consumer.mute_toggle(event))
    consumer.send_json.assert_awaited_once_with(event)


class TestSharesConversation:
    """The real membership check."""

    def test_true_for_conversation_partners(self):
        a, b = _user("sc1a"), _user("sc1b")
        conv = Conversation.objects.create(created_by=a)
        ConversationMember.objects.create(conversation=conv, user=a)
        ConversationMember.objects.create(conversation=conv, user=b)
        assert users_share_conversation(a.pk, str(b.pk)) is True

    def test_false_for_strangers_and_former_members(self):
        a, b, c = _user("sc2a"), _user("sc2b"), _user("sc2c")
        conv = Conversation.objects.create(created_by=a)
        ConversationMember.objects.create(conversation=conv, user=a)
        from django.utils import timezone
        ConversationMember.objects.create(conversation=conv, user=b, left_at=timezone.now())
        assert users_share_conversation(a.pk, str(b.pk)) is False
        assert users_share_conversation(a.pk, str(c.pk)) is False

    def test_false_for_non_uuid(self):
        assert users_share_conversation(_user("sc3").pk, "peer-1") is False
