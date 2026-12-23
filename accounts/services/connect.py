import logging

from django.db.models import F, OuterRef, Subquery, FloatField, ExpressionWrapper
from django.db.models.functions import Cos, Sin, ASin, Sqrt, Radians, Power
from django.utils import timezone

from accounts.models import User, UserLocation, Connection
from accounts.services.discovery_cache import DiscoveryCache
from utils.enum import ConnectionStatus

logger = logging.getLogger(__name__)


class ConnectService:

    def get_discoverable_users(self, current_user: User, filters: dict):
        try:
            return self._get_discoverable_users_redis(current_user, filters)
        except Exception as exc:
            logger.warning("Redis discovery failed, falling back to Postgres: %s", exc)
            return self._get_discoverable_users_pg(current_user, filters)

    # ── Redis-backed path (fast) ──────────────────────────────────

    def _get_discoverable_users_redis(self, current_user: User, filters: dict):
        uid = str(current_user.id)

        if DiscoveryCache._redis() is None:
            raise ConnectionError("Redis not available")

        cached = DiscoveryCache.get_cached(uid, filters)
        if cached is not None:
            return self._build_user_qs(current_user, cached, filters)

        lat = None
        lon = None
        meta = DiscoveryCache.get_metadata(uid)

        if meta:
            lat = float(meta.get("lat", 0))
            lon = float(meta.get("lon", 0))

        if lat is None or lon is None:
            current_loc = (
                UserLocation.objects.filter(user=current_user)
                .order_by("-created_at")
                .first()
            )
            if current_loc and current_loc.latitude and current_loc.longitude:
                lat = float(current_loc.latitude)
                lon = float(current_loc.longitude)

        if lat is None or lon is None:
            if filters.get("distance_km"):
                qs = User.objects.none()
                return self._annotate_from_result_list(qs, [])
            qs = self._user_base_qs(current_user)
            return self._annotate_location(qs)

        max_distance = filters.get("distance_km", 300.0)
        connected = DiscoveryCache.connected_user_ids(uid)

        nearby = DiscoveryCache.nearby_user_ids(
            lat,
            lon,
            max_distance,
            exclude=connected | {uid},
        )

        if not nearby and not DiscoveryCache.geo_has_data():
            return self._get_discoverable_users_pg(current_user, filters)

        results = []
        for n_uid, dist in nearby:
            n_meta = DiscoveryCache.get_metadata(n_uid)
            city = filters.get("city")
            state = filters.get("state")
            country = filters.get("country")

            if city and n_meta:
                if city.lower() not in n_meta.get("city", "").lower():
                    continue
            if state and n_meta:
                if state.lower() not in n_meta.get("state", "").lower():
                    continue
            if country and n_meta:
                if country.lower() not in n_meta.get("country", "").lower():
                    continue

            results.append(
                {
                    "id": n_uid,
                    "distance_km": dist,
                    **{
                        k: (n_meta.get(k) if n_meta else None)
                        for k in ("city", "state")
                    },
                }
            )

        DiscoveryCache.set_cached(uid, filters, results)

        return self._build_user_qs(current_user, results, filters)

    def _build_user_qs(self, current_user: User, results: list[dict], filters: dict):
        if not results:
            return User.objects.none()
        ids = [r["id"] for r in results]
        id_to_dist = {r["id"]: r["distance_km"] for r in results}
        id_to_city = {r["id"]: r.get("city") for r in results}
        id_to_state = {r["id"]: r.get("state") for r in results}

        # The Redis connection set and cached result lists can be stale or
        # empty (Redis restart, connections made before the cache existed, the
        # 60 s result cache), so the database decides who is excluded.
        qs = self._exclude_unavailable(
            User.objects.filter(id__in=ids, is_active=True, is_deleted=False),
            current_user,
        )

        from django.db.models import Value, Case, When, FloatField, CharField
        from django.db.models.functions import Cast

        preserved = Case(
            *[When(id=uid, then=Value(dist)) for uid, dist in id_to_dist.items()],
            default=Value(0.0),
            output_field=FloatField(),
        )
        qs = qs.annotate(distance_km=preserved)

        city_case = Case(
            *[When(id=uid, then=Value(city)) for uid, city in id_to_city.items()],
            default=Value(""),
            output_field=CharField(),
        )
        state_case = Case(
            *[When(id=uid, then=Value(state)) for uid, state in id_to_state.items()],
            default=Value(""),
            output_field=CharField(),
        )

        from accounts.models import UserLocation as UL

        latest_loc_qs = UL.objects.filter(user=OuterRef("pk")).order_by("-created_at")
        qs = qs.annotate(
            loc_city=city_case,
            loc_state=state_case,
            loc_lat=Subquery(latest_loc_qs.values("latitude")[:1]),
            loc_lon=Subquery(latest_loc_qs.values("longitude")[:1]),
        )

        return qs.order_by("distance_km")

    def _annotate_from_result_list(self, qs, results):
        return qs

    # ── Postgres fallback path (original) ────────────────────────

    def _get_discoverable_users_pg(self, current_user: User, filters: dict):
        qs = self._user_base_qs(current_user)

        current_loc = (
            UserLocation.objects.filter(user=current_user)
            .order_by("-created_at")
            .first()
        )

        qs = self._annotate_location(qs)
        qs = qs.filter(loc_lat__isnull=False, loc_lon__isnull=False)

        if city := filters.get("city"):
            qs = qs.filter(loc_city__icontains=city)
        if state := filters.get("state"):
            qs = qs.filter(loc_state__icontains=state)
        if country := filters.get("country"):
            qs = qs.filter(loc_country__icontains=country)

        if current_loc and current_loc.latitude and current_loc.longitude:
            qs = self._annotate_distance(qs, current_loc)
            if max_distance := filters.get("distance_km"):
                qs = qs.filter(distance_km__lte=max_distance)
            return qs.order_by("distance_km")
        else:
            if filters.get("distance_km"):
                return qs.none()
            return qs

    def _user_base_qs(self, current_user: User):
        return self._exclude_unavailable(
            User.objects.filter(is_active=True, is_deleted=False), current_user,
        )

    @staticmethod
    def _exclude_unavailable(qs, current_user: User):
        """Drop the viewer, anyone they have a connection with (pending, accepted
        or rejected, either direction), and anyone blocked either way."""
        from accounts.models import Follow
        from utils.enum import FollowStatus

        uid = current_user.id
        sent = Connection.objects.filter(requester_id=uid).values("recipient_id")
        received = Connection.objects.filter(recipient_id=uid).values("requester_id")
        blocked = Follow.objects.filter(
            follower_id=uid, status=FollowStatus.BLOCKED.value,
        ).values("following_id")
        blocked_by = Follow.objects.filter(
            following_id=uid, status=FollowStatus.BLOCKED.value,
        ).values("follower_id")
        return (
            qs.exclude(id=uid)
            .exclude(id__in=sent)
            .exclude(id__in=received)
            .exclude(id__in=blocked)
            .exclude(id__in=blocked_by)
        )

    def _annotate_location(self, qs):
        latest_loc_qs = UserLocation.objects.filter(
            user=OuterRef("pk"),
        ).order_by("-created_at")
        return qs.annotate(
            loc_lat=Subquery(latest_loc_qs.values("latitude")[:1]),
            loc_lon=Subquery(latest_loc_qs.values("longitude")[:1]),
            loc_city=Subquery(latest_loc_qs.values("location_data__city")[:1]),
            loc_state=Subquery(latest_loc_qs.values("location_data__state")[:1]),
            loc_country=Subquery(latest_loc_qs.values("location_data__country")[:1]),
        )

    def _annotate_distance(self, qs, current_loc):
        lat1 = Radians(float(current_loc.latitude))
        lon1 = Radians(float(current_loc.longitude))
        lat2 = Radians(F("loc_lat"))
        lon2 = Radians(F("loc_lon"))

        dlon = lon2 - lon1
        dlat = lat2 - lat1

        a = Power(Sin(dlat / 2.0), 2) + Cos(lat1) * Cos(lat2) * Power(
            Sin(dlon / 2.0), 2
        )
        c = 2.0 * ASin(Sqrt(a))
        distance_expr = ExpressionWrapper(6371.0 * c, output_field=FloatField())

        return qs.annotate(distance_km=distance_expr)

    # ── Connection helpers (also warm Redis) ─────────────────────

    def send_connection_request(self, requester: User, recipient: User) -> Connection:
        from accounts.tasks import send_user_push_notification

        if requester == recipient:
            raise ValueError("You cannot connect with yourself.")

        connection, created = Connection.objects.get_or_create(
            requester=requester,
            recipient=recipient,
            defaults={"status": ConnectionStatus.PENDING.value},
        )

        DiscoveryCache.add_connection(
            str(requester.id),
            str(recipient.id),
        )

        send_user_push_notification.delay(
            user_id=str(requester.id),
            title="Connection Request Sent",
            body=f"Your connection request has been sent to @{recipient.username}. You'll be notified when they respond.",
            data={
                "type": "connection_request_sent",
                "recipient_id": str(recipient.id),
                "recipient_username": recipient.username,
                "connection_id": str(connection.id),
            },
        )

        send_user_push_notification.delay(
            user_id=str(recipient.id),
            title="New Connection Request",
            body=f"@{requester.username} would like to connect with you. Tap to view their profile and respond.",
            data={
                "type": "connection_request",
                "requester_id": str(requester.id),
                "requester_username": requester.username,
                "connection_id": str(connection.id),
            },
        )

        self._create_in_app_notification(
            recipient=recipient,
            actor=requester,
            notification_type="connection_request",
            title="New Connection Request",
            body=f"@{requester.username} would like to connect with you.",
            source_object=connection,
            action_url=f"/users/{requester.id}",
        )

        return connection

    def respond_to_connection(
        self, user: User, connection_id: str, action: str
    ) -> Connection:
        from accounts.tasks import send_user_push_notification

        try:
            connection = Connection.objects.select_related("requester").get(
                id=connection_id,
                recipient=user,
                status=ConnectionStatus.PENDING.value,
            )
        except Connection.DoesNotExist:
            raise ValueError("Connection request not found or already processed.")

        if action == "accept":
            connection.status = ConnectionStatus.ACCEPTED.value
            connection.accepted_at = timezone.now()

            DiscoveryCache.add_connection(
                str(connection.requester_id),
                str(connection.recipient_id),
            )

            send_user_push_notification.delay(
                user_id=str(connection.requester_id),
                title="Connection Accepted",
                body=f"@{user.username} accepted your connection request. You are now connected!",
                data={
                    "type": "connection_accepted",
                    "user_id": str(user.id),
                    "username": user.username,
                    "connection_id": str(connection.id),
                },
            )

            send_user_push_notification.delay(
                user_id=str(user.id),
                title="New Connection",
                body=f"You are now connected with @{connection.requester.username}.",
                data={
                    "type": "connection_established",
                    "user_id": str(connection.requester_id),
                    "username": connection.requester.username,
                    "connection_id": str(connection.id),
                },
            )

            self._create_in_app_notification(
                recipient=connection.requester,
                actor=user,
                notification_type="connection_accepted",
                title="Connection Accepted",
                body=f"@{user.username} accepted your connection request. You are now connected!",
                source_object=connection,
                action_url=f"/users/{user.id}",
            )
        elif action == "reject":
            connection.status = ConnectionStatus.REJECTED.value

            DiscoveryCache.remove_connection(
                str(connection.requester_id),
                str(connection.recipient_id),
            )

            send_user_push_notification.delay(
                user_id=str(connection.requester_id),
                title="Connection Request Declined",
                body=f"@{user.username} has declined your connection request.",
                data={
                    "type": "connection_rejected",
                    "user_id": str(user.id),
                    "username": user.username,
                    "connection_id": str(connection.id),
                },
            )

            self._create_in_app_notification(
                recipient=connection.requester,
                actor=user,
                notification_type="connection_rejected",
                title="Connection Request Declined",
                body=f"@{user.username} has declined your connection request.",
                source_object=connection,
                action_url=f"/users/{user.id}",
            )
        else:
            raise ValueError("Invalid action.")

        connection.save(
            update_fields=(
                ["status", "accepted_at"] if action == "accept" else ["status"]
            ),
        )
        return connection

    def get_pending_connections(self, user: User):
        """Return pending connection requests sent to this user."""
        return (
            Connection.objects.filter(
                recipient=user,
                status=ConnectionStatus.PENDING.value,
                requester__is_active=True,
                requester__is_deleted=False,
            )
            .select_related("requester__profile__avatar")
            .order_by("-created_at")
        )

    @staticmethod
    def _create_in_app_notification(
        *,
        recipient: User,
        actor: User,
        notification_type: str,
        title: str,
        body: str,
        source_object,
        action_url: str = "",
    ) -> None:
        from notifications.services.dto import CreateNotificationDTO
        from notifications.services.notification_services import (
            NotificationService as NotificationCreator,
        )
        from notifications.tasks import dispatch_notification

        try:
            kwargs = dict(
                recipient_id=str(recipient.id),
                notification_type=notification_type,
                title=title,
                body=body,
                actor_id=str(actor.id),
                source_model=type(source_object),
                source_id=str(source_object.pk),
                priority="normal",
            )
            if action_url:
                kwargs["action_url"] = action_url
            dto = CreateNotificationDTO(**kwargs)
            notification = NotificationCreator.create(dto)
            dispatch_notification.delay(str(notification.id))
        except Exception:
            logger.exception(
                "Failed to create in-app notification for %s", recipient.id
            )
