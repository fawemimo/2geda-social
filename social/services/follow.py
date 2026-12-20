import logging
from django.db import transaction
from django.utils import timezone
from accounts.services.exceptions import ConflictError, NotFoundError, ValidationError
from django.db.models import Q

from accounts.models import Follow, User
from notifications.services.dto import CreateNotificationDTO
from notifications.tasks import dispatch_notification
from social.event_broadcaster import broadcast_presence_event
from utils.enum import FollowStatus, NotificationPriority, NotificationType
from notifications.services.notification_services import NotificationService as NotificationCreator
logger = logging.getLogger(__name__)


class FollowService:

    @staticmethod
    @transaction.atomic
    def follow(follower: User, following_id: str) -> Follow:
        if str(follower.id) == str(following_id):
            raise ValidationError("You cannot follow yourself.")

        try:
            following = User.objects.get(pk=following_id, is_active=True, is_deleted=False)
        except User.DoesNotExist:
            raise NotFoundError("User not found.")

        if BlockService.is_blocked_between(follower.id, following.id):
            # Same message either way, so a blocked user can't tell who blocked whom.
            raise ValidationError("You cannot follow this user.")

        existing = Follow.objects.filter(follower=follower, following=following).first()
        if existing:
            if existing.status == FollowStatus.ACCEPTED.value:
                raise ConflictError("You are already following this user.")
            existing.delete()

        follow = Follow.objects.create(
            follower=follower,
            following=following,
            status=FollowStatus.ACCEPTED.value,
            accepted_at=timezone.now(),
        )

        FollowService._dispatch_follow_notification(follower, following, follow)

        broadcast_presence_event(str(following.id), {
            "event": "presence.follow",
            "follower_id": str(follower.id),
            "follower_username": follower.username,
        })

        return follow

    @staticmethod
    @transaction.atomic
    def unfollow(follower: User, following_id: str) -> None:
        try:
            following = User.objects.get(pk=following_id)
        except User.DoesNotExist:
            raise NotFoundError("User not found.")

        deleted, _ = (
            Follow.objects.filter(follower=follower, following=following)
            .exclude(status=FollowStatus.BLOCKED.value)
            .delete()
        )
        if not deleted:
            raise ValidationError("You are not following this user.")

        broadcast_presence_event(str(following.id), {
            "event": "presence.unfollow",
            "follower_id": str(follower.id),
            "follower_username": follower.username,
        })

    @staticmethod
    def _dispatch_follow_notification(follower: User, following: User, follow: Follow) -> None:
        title = f"@{follower.username} started following you"
        try:
            dto = CreateNotificationDTO(
                recipient_id=str(following.id),
                notification_type=NotificationType.NEW_FOLLOWER.value,
                title=title,
                body=title,
                actor_id=str(follower.id),
                source_model=Follow,
                source_id=str(follow.id),
                priority=NotificationPriority.NORMAL.value,
            )
            notification = NotificationCreator.create(dto)
            dispatch_notification.delay(str(notification.id))
        except Exception:
            logger.exception("Failed to dispatch follow notification")


class BlockService:
    """Blocking is a Follow edge blocker -> blocked with status BLOCKED.

    Blocking removes any follow between the two users in both directions; the
    Follow post_delete signal keeps the follower/following counters right.
    """

    @staticmethod
    def is_blocked_between(user_a_id, user_b_id) -> bool:
        return Follow.objects.filter(
            Q(follower_id=user_a_id, following_id=user_b_id)
            | Q(follower_id=user_b_id, following_id=user_a_id),
            status=FollowStatus.BLOCKED.value,
        ).exists()

    @staticmethod
    @transaction.atomic
    def block(blocker: User, blocked_id: str) -> tuple[Follow, bool]:
        if str(blocker.id) == str(blocked_id):
            raise ValidationError("You cannot block yourself.")
        try:
            blocked = User.objects.get(pk=blocked_id, is_deleted=False)
        except User.DoesNotExist:
            raise NotFoundError("User not found.")

        existing = Follow.objects.filter(
            follower=blocker, following=blocked, status=FollowStatus.BLOCKED.value,
        ).first()
        if existing is not None:
            return existing, False

        # Iterating deletes so post_delete fires per row and counters update.
        for edge in Follow.objects.filter(
            Q(follower=blocker, following=blocked) | Q(follower=blocked, following=blocker)
        ).exclude(status=FollowStatus.BLOCKED.value):
            edge.delete()

        block = Follow.objects.create(
            follower=blocker, following=blocked, status=FollowStatus.BLOCKED.value,
        )
        return block, True

    @staticmethod
    @transaction.atomic
    def unblock(blocker: User, blocked_id: str) -> None:
        deleted, _ = Follow.objects.filter(
            follower=blocker, following_id=blocked_id, status=FollowStatus.BLOCKED.value,
        ).delete()
        if not deleted:
            raise NotFoundError("You have not blocked this user.")

    @staticmethod
    def blocked_users(blocker: User):
        return (
            Follow.objects.filter(follower=blocker, status=FollowStatus.BLOCKED.value)
            .select_related("following__profile__avatar")
            .order_by("-created_at")
        )
