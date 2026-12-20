
from django.contrib.contenttypes.fields import GenericForeignKey, GenericRelation
from django.contrib.contenttypes.models import ContentType
from django.contrib.postgres.indexes import BrinIndex, GinIndex
from django.contrib.postgres.search import SearchVectorField
from django.db import models
from django.utils.translation import gettext_lazy as _

from decimal import Decimal

from utils.enum import LocationStatus, NotificationType, PostVisibility
from utils.models import BaseModel, TimestampMixin, UUIDPrimaryKeyMixin
from accounts.models import User
from medias.models import Media

# Central location snapshot shared by every social object.

class SocialLocation(UUIDPrimaryKeyMixin, TimestampMixin):
    latitude = models.DecimalField(max_digits=9, decimal_places=6)
    longitude = models.DecimalField(max_digits=9, decimal_places=6)
    # Coordinates rounded to ~11m, used to reuse an already geocoded place.
    cell_key = models.CharField(max_length=32, db_index=True)
    # User-typed caption for the spot, e.g. "Eko Hotel".
    label = models.CharField(max_length=120, blank=True)

    formatted_address = models.CharField(max_length=255, blank=True)
    city = models.CharField(max_length=100, blank=True)
    state = models.CharField(max_length=100, blank=True)
    country = models.CharField(max_length=100, blank=True)

    status = models.CharField(
        max_length=10,
        choices=LocationStatus.choices(),
        default=LocationStatus.PENDING.value,
        db_index=True,
    )
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "social_location"
        ordering = ["-created_at"]
        indexes = [
            # Finds an already resolved place at the same coordinates.
            models.Index(fields=["cell_key", "status"], name="social_loc_cell_idx"),
        ]

    def __str__(self) -> str:
        return self.formatted_address or self.label or self.cell_key

    # Rounds coordinates into a reuse key; 4dp is roughly an 11 metre cell.
    @staticmethod
    def build_cell_key(latitude, longitude) -> str:
        return f"{Decimal(str(latitude)):.4f},{Decimal(str(longitude)):.4f}"

    @property
    def is_resolved(self) -> bool:
        return self.status == LocationStatus.RESOLVED.value


# The core content unit.

class PostQuerySet(models.QuerySet):
    def published(self):
        """Posts everyone may see. Scheduled posts stay hidden until published."""
        return self.filter(is_published=True)

    def published_or_by(self, user):
        """Published posts, plus the user's own scheduled ones."""
        if user is None or not getattr(user, "is_authenticated", False):
            return self.published()
        return self.filter(models.Q(is_published=True) | models.Q(author_id=user.pk))

    def due_for_publishing(self, now):
        return self.filter(is_published=False, is_deleted=False, publish_at__lte=now)


class Post(BaseModel):
    objects = PostQuerySet.as_manager()

    author = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="posts",
        db_index=True,
    )
    body = models.TextField(blank=True, max_length=2000)
    reaction_type = models.CharField(max_length=20, blank=True, null=True)
    visibility = models.CharField(
        max_length=10,
        choices=PostVisibility.choices,
        default=PostVisibility.PUBLIC.value,
        db_index=True,
    )

    # ---- Reshare ----
    reshare_of = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="reshares",
        db_index=True,
    )
    reshare_comment = models.TextField(
        blank=True,
        max_length=500,
        help_text=_("Quote comment when resharing. Empty = silent reshare."),
    )

    # ---- Counters (denormalised) ----
    likes_count = models.PositiveIntegerField(default=0)
    comments_count = models.PositiveIntegerField(default=0)
    reshares_count = models.PositiveIntegerField(default=0)

    # ----Mentions ----
    mentions = models.ManyToManyField(
        User,
        blank=True,
        related_name="mentioned_in_posts",
        help_text=_("Users mentioned in this post"),
    )
    # ---- Location snapshot (optional) ----
    # Shared snapshot; resolved to an address by a Celery task.
    location = models.ForeignKey(
        "social.SocialLocation",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="%(class)s_set",
    )

    # ---- Scheduling ----
    # A scheduled post is saved with is_published=False and a future publish_at;
    # social.tasks.publish_scheduled_posts flips it when the time comes.
    is_published = models.BooleanField(default=True, db_index=True)
    publish_at = models.DateTimeField(null=True, blank=True)

    # ---- Search ----
    search_vector = SearchVectorField(null=True, blank=True)

    # GenericRelation so Like objects are deleted with the post
    likes = GenericRelation("Like", related_query_name="post")

    class Meta:
        db_table = "social_post"
        verbose_name = _("post")
        ordering = ["-created_at"]
        indexes = [
            # Feed: author's posts newest first
            models.Index(fields=["author", "-created_at"], name="post_author_feed_idx"),
            # Discovery: public posts newest first
            models.Index(
                fields=["-created_at"],
                condition=models.Q(visibility="public", is_deleted=False),
                name="post_public_feed_idx",
            ),
            GinIndex(fields=["search_vector"], name="post_search_gin_idx"),
            BrinIndex(fields=["created_at"], name="post_created_brin_idx"),
            models.Index(fields=["reshare_of"], name="post_reshare_of_idx"),
            # Beat sweep: "scheduled posts that are due".
            models.Index(
                fields=["publish_at"],
                condition=models.Q(is_published=False, is_deleted=False),
                name="post_scheduled_due_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"Post({self.author.username}, {self.created_at:%Y-%m-%d})"

# Ordered attachment of a Media asset to a Post.

class PostMedia(UUIDPrimaryKeyMixin):
    post = models.ForeignKey(Post, on_delete=models.CASCADE, related_name="attachments")
    media = models.ForeignKey(Media, on_delete=models.CASCADE, related_name="post_attachments")
    position = models.PositiveSmallIntegerField(default=0)

    class Meta:
        db_table = "social_post_media"
        unique_together = [("post", "media")]
        ordering = ["position"]
        indexes = [
            models.Index(fields=["post", "position"], name="postmedia_order_idx"),
        ]

# Ordered attachment of a Media asset to a Comment.

class CommentMedia(UUIDPrimaryKeyMixin):
    comment = models.ForeignKey(
        "social.Comment",
        on_delete=models.CASCADE,
        related_name="attachments",
    )
    media = models.ForeignKey(
        Media,
        on_delete=models.CASCADE,
        related_name="comment_attachments",
    )
    position = models.PositiveSmallIntegerField(default=0)

    class Meta:
        db_table = "social_comment_media"
        unique_together = [("comment", "media")]
        ordering = ["position"]
        indexes = [
            models.Index(fields=["comment", "position"], name="commentmedia_order_idx"),
        ]


# A user's like on any likeable object (Post, Comment).

class Like(UUIDPrimaryKeyMixin, TimestampMixin):
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="likes",
        db_index=True,
    )

    # Generic FK target
    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE)
    object_id = models.UUIDField(db_index=True)
    content_object = GenericForeignKey("content_type", "object_id")

    # Shared snapshot; resolved to an address by a Celery task.
    location = models.ForeignKey(
        "social.SocialLocation",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="like_set",
    )

    class Meta:
        db_table = "social_like"
        verbose_name = _("like")
        unique_together = [("user", "content_type", "object_id")]
        indexes = [
            # "How many likes does object X have?" — sorted newest first
            models.Index(
                fields=["content_type", "object_id", "-created_at"],
                name="like_object_idx",
            ),
            # "What has user X liked?"
            models.Index(fields=["user", "-created_at"], name="like_user_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.user.username} ♥ {self.content_type.model}:{self.object_id}"


# Comment on a Post, optionally replying to another Comment (one level deep).

class Comment(BaseModel):
    post = models.ForeignKey(
        Post,
        on_delete=models.CASCADE,
        related_name="comments",
        db_index=True,
    )
    author = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="comments",
        db_index=True,
    )
    parent = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="replies",
        db_index=True,
        help_text=_("Null = top-level comment; set = reply to another comment."),
    )
    body = models.TextField(max_length=1000)
    reaction_type = models.CharField(max_length=20, blank=True, null=True)

    # ---- Full-text ----
    # Maintained by a PostgreSQL trigger (social.0005_search_triggers).
    search_vector = SearchVectorField(null=True, blank=True)

    # ---- Counters ----
    likes_count = models.PositiveIntegerField(default=0)
    replies_count = models.PositiveIntegerField(default=0)

    # GenericRelation for cascade
    likes = GenericRelation(Like, related_query_name="comment")

    # ---- Location snapshot (optional) ----
    # Shared snapshot; resolved to an address by a Celery task.
    location = models.ForeignKey(
        "social.SocialLocation",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="%(class)s_set",
    )

    class Meta:
        db_table = "social_comment"
        verbose_name = _("comment")
        ordering = ["created_at"]
        indexes = [
            # Top-level comments on a post, oldest first
            models.Index(
                fields=["post", "created_at"],
                condition=models.Q(parent__isnull=True, is_deleted=False),
                name="comment_toplevel_idx",
            ),
            # Replies to a comment
            models.Index(fields=["parent", "created_at"], name="comment_replies_idx"),
            # Author's comment history
            models.Index(fields=["author", "-created_at"], name="comment_author_idx"),
            # Full-text search over comment bodies
            GinIndex(fields=["search_vector"], name="comment_search_gin_idx"),
        ]

    def __str__(self) -> str:
        return f"Comment({self.author.username} on Post:{self.post_id})"


# Explicit reshare record.

class Reshare(UUIDPrimaryKeyMixin, TimestampMixin):
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="reshared",
        db_index=True,
    )
    original_post = models.ForeignKey(
        Post,
        on_delete=models.CASCADE,
        related_name="reshare_records",
        db_index=True,
    )
    # The new Post object created for this reshare (null for silent reshare)
    reshare_post = models.OneToOneField(
        Post,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="as_reshare",
    )
# ---- Location snapshot (optional) ----
    # Shared snapshot; resolved to an address by a Celery task.
    location = models.ForeignKey(
        "social.SocialLocation",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="%(class)s_set",
    )

    class Meta:
        db_table = "social_reshare"
        unique_together = [("user", "original_post")]
        indexes = [
            models.Index(fields=["original_post"], name="reshare_original_idx"),
            models.Index(fields=["user"], name="reshare_user_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.user.username} reshared Post:{self.original_post_id}"

