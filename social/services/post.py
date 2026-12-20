import logging
from datetime import datetime

from django.db import transaction
from django.utils import timezone

from accounts.models import User
from accounts.services.exceptions import NotFoundError, ValidationError
from social.event_broadcaster import broadcast_post_event
from social.models import Post, Reshare
from social.services.location import SocialLocationService
from social.tasks import broadcast_post_to_followers, notify_followers, notify_post_mentions, process_post_media
from utils.enum import NotificationType

logger = logging.getLogger(__name__)


class PostService:

    @staticmethod
    @transaction.atomic
    def create(*, author: User, validated_data: dict) -> Post:
        body = validated_data.get("body", "")
        visibility = validated_data.get("visibility", "public")
        reshare_of_id = validated_data.get("reshare_of")
        reshare_comment = validated_data.get("reshare_comment", "")
        media_ids = validated_data.get("media_ids", [])
        mention_usernames = validated_data.get("mentions", [])
        location = SocialLocationService.capture(
            latitude=validated_data.get("latitude"),
            longitude=validated_data.get("longitude"),
            label=validated_data.get("location_label", ""),
        )

        publish_at = validated_data.get("publish_at")
        scheduled = publish_at is not None and publish_at > timezone.now()
        if scheduled and reshare_of_id:
            raise ValidationError("Reshares cannot be scheduled.")
        if reshare_of_id and not Post.objects.published().filter(
            pk=reshare_of_id, is_deleted=False
        ).exists():
            raise NotFoundError("Original post not found.")

        post = Post.objects.create(
            author=author,
            body=body,
            visibility=visibility,
            reshare_of_id=reshare_of_id,
            reshare_comment=reshare_comment,
            location=location,
            is_published=not scheduled,
            publish_at=publish_at if scheduled else None,
        )

        if mention_usernames:
            post.mentions.set(User.objects.filter(username__in=mention_usernames))

        if media_ids:
            media_id_strs = [str(m) for m in media_ids]
            transaction.on_commit(
                lambda ids=media_id_strs: process_post_media.delay(str(post.id), ids)
            )

        if reshare_of_id:
            try:
                Reshare.objects.create(
                    user=author,
                    original_post_id=reshare_of_id,
                    reshare_post=post,
                )
            except Exception:
                logger.exception("Failed to create reshare record for post %s", post.id)

        # Scheduled posts announce themselves when they publish, not now.
        if post.is_published:
            PostService._announce(post)

        return post

    @staticmethod
    def _announce(post: Post) -> None:
        """Mentions, follower notifications and the live feed push.

        Queued on commit so workers never see a post that isn't saved yet.
        """
        author = post.author
        post_id, author_id = str(post.id), str(author.id)
        body = post.body or ""
        mentioned_ids = [
            str(uid) for uid in post.mentions.values_list("id", flat=True) if uid != author.id
        ]

        if mentioned_ids:
            transaction.on_commit(
                lambda: notify_post_mentions.delay(
                    post_id=post_id,
                    author_id=author_id,
                    author_username=author.username,
                    mentioned_user_ids=mentioned_ids,
                    body_preview=body[:200],
                )
            )

        transaction.on_commit(lambda: notify_followers.delay(
            actor_id=author_id,
            notification_type=NotificationType.POST_COMMENTED.value,
            title=f"@{author.username} created a new post",
            body=body[:200],
            source_model="Post",
            source_id=post_id,
        ))

        transaction.on_commit(lambda: broadcast_post_to_followers.delay(
            post_id=post_id,
            author_id=author_id,
            event={
                "event": "post.new",
                "post_id": post_id,
                "author_id": author_id,
                "author_username": author.username,
                "body": body[:500],
                "visibility": post.visibility,
            },
        ))

    @staticmethod
    @transaction.atomic
    def publish(post_id: str) -> Post | None:
        """Publish a scheduled post now. Safe to call twice or concurrently."""
        post = (
            Post.objects.select_for_update()
            .select_related("author")
            .filter(pk=post_id, is_published=False, is_deleted=False)
            .first()
        )
        if post is None:
            return None  # already published, deleted, or never scheduled

        post.is_published = True
        # Feeds order by created_at, so the post must surface at publish time,
        # not at the moment it was drafted.
        post.created_at = timezone.now()
        post.save(update_fields=["is_published", "created_at", "updated_at"])
        PostService._announce(post)
        return post

    @staticmethod
    @transaction.atomic
    def reschedule(*, instance: Post, publish_at: datetime | None) -> Post:
        if instance.is_published:
            raise ValidationError("This post is already published.")
        if publish_at is None or publish_at <= timezone.now():
            return PostService.publish(str(instance.pk)) or instance
        instance.publish_at = publish_at
        instance.save(update_fields=["publish_at", "updated_at"])
        return instance

    @staticmethod
    @transaction.atomic
    def update(*, instance: Post, validated_data: dict) -> Post:
        if "publish_at" in validated_data and instance.is_published:
            raise ValidationError("This post is already published.")

        for field in ("body", "visibility", "reshare_comment"):
            if field in validated_data:
                setattr(instance, field, validated_data[field])

        # Re-tag only when the caller sends new coordinates.
        if validated_data.get("latitude") is not None:
            instance.location = SocialLocationService.capture(
                latitude=validated_data.get("latitude"),
                longitude=validated_data.get("longitude"),
                label=validated_data.get("location_label", ""),
            )

        media_ids = validated_data.get("media_ids")
        if media_ids is not None:
            old_ids = {str(pk) for pk in instance.attachments.values_list("media_id", flat=True)}
            new_ids = [str(m) for m in media_ids]
            if set(new_ids) != old_ids:                
                instance.attachments.all().delete()
                transaction.on_commit(
                    lambda ids=new_ids: process_post_media.delay(str(instance.id), ids)
                )

        instance.save()

        # After the edits, so a "publish now" announces the new text.
        if "publish_at" in validated_data:
            instance = PostService.reschedule(
                instance=instance, publish_at=validated_data["publish_at"],
            )
            if instance.is_published:
                return instance  # publish() already sent post.new

        if not instance.is_published:
            return instance

        broadcast_post_event(str(instance.id), {
            "event": "post.updated",
            "post_id": str(instance.id),
            "author_id": str(instance.author_id),
            "body": instance.body[:500] if instance.body else "",
            "visibility": instance.visibility,
        })

        return instance

    @staticmethod
    @transaction.atomic
    def delete(*, instance: Post) -> None:
        post_id = str(instance.id)
        instance.delete()
        broadcast_post_event(post_id, {
            "event": "post.deleted",
            "post_id": post_id,
        })
