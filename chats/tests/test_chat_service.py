from __future__ import annotations

import pytest

from accounts.models import User
from chats.models import ConversationMember
from chats.services import ChatService
from utils.enum import ConversationType

pytestmark = pytest.mark.django_db


def _user(name: str) -> User:
    return User.objects.create_user(email=f"{name}@t.com", username=name, password="p")


class TestGetOrCreateDirectConversation:
    def test_creates_new_direct(self):
        a, b = _user("dc1a"), _user("dc1b")
        conv, created = ChatService.get_or_create_direct_conversation(str(a.pk), str(b.pk))
        assert created is True
        assert conv.conversation_type == ConversationType.DIRECT.value
        assert set(conv.members.values_list("user_id", flat=True)) == {a.pk, b.pk}

    def test_returns_existing_direct(self):
        a, b = _user("dc2a"), _user("dc2b")
        first, _ = ChatService.get_or_create_direct_conversation(str(a.pk), str(b.pk))
        again, created = ChatService.get_or_create_direct_conversation(str(b.pk), str(a.pk))
        assert created is False
        assert again.pk == first.pk

    def test_group_members_get_private_chat_not_group(self):
        a, b, c = _user("dc3a"), _user("dc3b"), _user("dc3c")
        group = ChatService.create_group_conversation(
            creator_id=str(a.pk), name="G", member_ids=[str(b.pk), str(c.pk)],
        )

        conv, created = ChatService.get_or_create_direct_conversation(str(a.pk), str(b.pk))

        assert created is True
        assert conv.pk != group.pk
        assert conv.conversation_type == ConversationType.DIRECT.value
        assert ConversationMember.objects.filter(conversation=conv).count() == 2

        again, created = ChatService.get_or_create_direct_conversation(str(b.pk), str(a.pk))
        assert created is False
        assert again.pk == conv.pk

    def test_direct_with_third_party_not_reused(self):
        a, b, c = _user("dc4a"), _user("dc4b"), _user("dc4c")
        ab, _ = ChatService.get_or_create_direct_conversation(str(a.pk), str(b.pk))
        ac, created = ChatService.get_or_create_direct_conversation(str(a.pk), str(c.pk))
        assert created is True
        assert ac.pk != ab.pk
