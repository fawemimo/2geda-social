from rest_framework import serializers

from accounts.models import User
from chats.models import ConversationMember
from tickets.models import (
    Dispute,
    Event,
    EventCategory,
    Payout,
    PaymentTransaction,
    PriceTier,
    SellerProfile,
    Ticket,
    TicketPurchase,
)
from tickets.services.seller_service import SellerService
from utils.enum import PriceTag


class EventCategorySerializer(serializers.ModelSerializer):
    class Meta:
        model = EventCategory
        fields = "__all__"
        read_only_fields = ["id", "created_at", "updated_at", "is_deleted", "deleted_at"]


class PriceTierSerializer(serializers.ModelSerializer):
    class Meta:
        model = PriceTier
        fields = [
            "id", "event", "price_tag", "price", "quantity",
            "quantity_sold", "quantity_reserved", "created_at", "updated_at",
        ]
        read_only_fields = [
            "id", "event", "created_at", "updated_at", "quantity_sold", "quantity_reserved"
        ]

    def validate(self, attrs):
        quantity = attrs.get("quantity", 0)
        if quantity < 0:
            raise serializers.ValidationError("Quantity must be non-negative.")
        price = attrs.get("price", 0)
        if price < 0:
            raise serializers.ValidationError("Price must be non-negative.")
        return attrs


class PriceTierNestedSerializer(serializers.Serializer):
    price_tag = serializers.ChoiceField(choices=PriceTag.choices())
    price = serializers.DecimalField(max_digits=12, decimal_places=2)
    quantity = serializers.IntegerField(min_value=1)


class PriceTierReadSerializer(serializers.ModelSerializer):
    available = serializers.IntegerField(read_only=True)

    class Meta:
        model = PriceTier
        fields = "__all__"


class SellerProfileSerializer(serializers.ModelSerializer):
    user_email = serializers.EmailField(source="user.email", read_only=True)
    user_username = serializers.CharField(source="user.username", read_only=True)

    class Meta:
        model = SellerProfile
        fields = [
            "id",
            "user",
            "user_email",
            "user_username",
            "business_name",
            "business_email",
            "business_phone",
            "business_address",
            "status",
            "commission_rate",
            "total_events_created",
            "total_revenue",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "user",
            "status",
            "commission_rate",
            "total_events_created",
            "total_revenue",
            "created_at",
            "updated_at",
        ]


class SellerApplicationSerializer(serializers.ModelSerializer):
    class Meta:
        model = SellerProfile
        fields = [
            "business_name",
            "business_email",
            "business_phone",
            "business_address",
        ]


class SellerApprovalSerializer(serializers.Serializer):
    action = serializers.ChoiceField(choices=["approve", "reject"])
    rejection_reason = serializers.CharField(required=False, allow_blank=True)


class EventSerializer(serializers.ModelSerializer):
    price_tiers = PriceTierNestedSerializer(many=True, required=False)
    seller_name = serializers.CharField(
        source="seller.business_name", read_only=True
    )
    category_name = serializers.CharField(
        source="category.name", read_only=True, allow_null=True
    )

    class Meta:
        model = Event
        fields = [
            "id",
            "seller",
            "seller_name",
            "category",
            "category_name",
            "title",
            "description",
            "cover_image",
            "platform_name",
            "website_url",
            "location",
            "starts_at",
            "ends_at",
            "visibility",
            "fee_bearer",
            "pricing_mode",
            "price_tiers",
            "event_link",
            "is_verified",
            "status",
            "total_tickets_sold",
            "total_revenue",
            "tickets_available",
            "tickets_reserved",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "seller",
            "event_link",
            "is_verified",
            "status",
            "total_tickets_sold",
            "total_revenue",
            "tickets_available",
            "tickets_reserved",
            "created_at",
            "updated_at",
        ]

    def create(self, validated_data):
        price_tiers_data = validated_data.pop("price_tiers", [])
        from tickets.services.event_service import EventService
        from tickets.services.seller_service import SellerService
        seller = SellerService.get_or_create_for_user(self.context["request"].user)
        event_data = {
            **validated_data,
            "price_tiers": price_tiers_data,
        }
        return EventService.create(seller, **event_data)

    def update(self, instance, validated_data):
        price_tiers_data = validated_data.pop("price_tiers", None)
        from tickets.services.event_service import EventService
        from tickets.services.seller_service import SellerService
        seller = SellerService.get_or_create_for_user(self.context["request"].user)
        update_data = {**validated_data}
        if price_tiers_data is not None:
            update_data["price_tiers"] = price_tiers_data
        return EventService.update(instance, seller, **update_data)


class EventListSerializer(serializers.ModelSerializer):
    seller_name = serializers.CharField(
        source="seller.business_name", read_only=True
    )
    category_name = serializers.CharField(
        source="category.name", read_only=True, allow_null=True
    )

    class Meta:
        model = Event
        fields = [
            "id",
            "title",
            "seller_name",
            "category_name",
            "platform_name",
            "starts_at",
            "visibility",
            "pricing_mode",
            "event_link",
            "is_verified",
            "status",
            "total_tickets_sold",
            "tickets_available",
            "cover_image",
        ]


class TicketSerializer(serializers.ModelSerializer):
    event_title = serializers.CharField(source="event.title", read_only=True)
    buyer_username = serializers.CharField(source="buyer.username", read_only=True)

    class Meta:
        model = Ticket
        fields = [
            "id",
            "event",
            "event_title",
            "buyer",
            "buyer_username",
            "price_tier",
            "ticket_code",
            "qr_code_data",
            "status",
            "price_paid",
            "fees_paid",
            "is_verified",
            "purchased_at",
            "created_at",
        ]
        read_only_fields = [
            "id", "ticket_code", "qr_code_data", "status",
            "purchased_at", "created_at",
        ]


class BuyerPurchaseHistorySerializer(serializers.ModelSerializer):
    event_title = serializers.CharField(source="event.title", read_only=True)
    event_id = serializers.UUIDField(source="event.id", read_only=True)
    seller_name = serializers.CharField(
        source="event.seller.business_name", read_only=True, allow_null=True
    )
    tickets_count = serializers.SerializerMethodField()

    class Meta:
        model = TicketPurchase
        fields = [
            "id",
            "event_id",
            "event_title",
            "seller_name",
            "quantity",
            "total_amount",
            "fees_amount",
            "currency",
            "payment_status",
            "transaction_ref",
            "reserved_until",
            "tickets_count",
            "created_at",
        ]
        read_only_fields = fields

    def get_tickets_count(self, obj):
        return obj.tickets.filter(status="sold").count()


class TicketPurchaseInitializeSerializer(serializers.Serializer):
    event_id = serializers.UUIDField()
    price_tier_id = serializers.UUIDField()
    quantity = serializers.IntegerField(min_value=1, max_value=100)


class TicketPurchaseVerifySerializer(serializers.Serializer):
    reference = serializers.CharField()


class DisputeSerializer(serializers.ModelSerializer):
    buyer_username = serializers.CharField(source="buyer.username", read_only=True)
    seller_name = serializers.CharField(
        source="seller.business_name", read_only=True
    )
    ticket_code = serializers.CharField(
        source="ticket.ticket_code", read_only=True
    )
    event_title = serializers.CharField(source="event.title", read_only=True)
    moderator_username = serializers.CharField(
        source="assigned_moderator.username", read_only=True, allow_null=True
    )
    conversation_id = serializers.UUIDField(
        source="conversation.id", read_only=True, allow_null=True
    )

    class Meta:
        model = Dispute
        fields = [
            "id",
            "ticket",
            "ticket_code",
            "buyer",
            "buyer_username",
            "seller_name",
            "event",
            "event_title",
            "reason",
            "description",
            "status",
            "assigned_moderator",
            "moderator_username",
            "resolution_notes",
            "resolved_at",
            "conversation_id",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "buyer",
            "seller",
            "status",
            "assigned_moderator",
            "resolution_notes",
            "resolved_at",
            "conversation",
            "created_at",
            "updated_at",
        ]


class DisputeCreateSerializer(serializers.Serializer):
    ticket_id = serializers.UUIDField()
    reason = serializers.ChoiceField(
        choices=[
            "ticket_not_delivered",
            "event_cancelled",
            "wrong_description",
            "refund_request",
            "other",
        ]
    )
    description = serializers.CharField()


class DisputeResolveSerializer(serializers.Serializer):
    resolution = serializers.ChoiceField(
        choices=["resolved_buyer", "resolved_seller", "closed"]
    )
    notes = serializers.CharField(required=False, allow_blank=True)


class PaymentTransactionSerializer(serializers.ModelSerializer):
    event_title = serializers.CharField(
        source="event.title", read_only=True, allow_null=True
    )
    buyer_username = serializers.CharField(
        source="buyer.username", read_only=True, allow_null=True
    )

    class Meta:
        model = PaymentTransaction
        fields = [
            "id",
            "seller",
            "event",
            "event_title",
            "buyer",
            "buyer_username",
            "transaction_type",
            "amount",
            "fees",
            "currency",
            "reference",
            "status",
            "notes",
            "created_at",
        ]
        read_only_fields = [
            "id", "created_at", "updated_at",
        ]


class PayoutSerializer(serializers.ModelSerializer):
    event_title = serializers.CharField(
        source="event.title", read_only=True, allow_null=True
    )
    processed_by_username = serializers.CharField(
        source="processed_by.username", read_only=True, allow_null=True
    )

    class Meta:
        model = Payout
        fields = [
            "id",
            "seller",
            "event",
            "event_title",
            "amount",
            "fees_deducted",
            "currency",
            "status",
            "payout_ref",
            "bank_name",
            "account_number",
            "account_name",
            "requested_at",
            "paid_at",
            "processed_by",
            "processed_by_username",
            "admin_notes",
            "created_at",
        ]
        read_only_fields = [
            "id", "payout_ref", "amount", "fees_deducted", "status",
            "requested_at", "paid_at", "processed_by", "admin_notes",
            "created_at",
        ]


class PayoutRequestSerializer(serializers.Serializer):
    event_id = serializers.UUIDField()
    bank_name = serializers.CharField(max_length=200)
    account_number = serializers.CharField(max_length=30)
    account_name = serializers.CharField(max_length=200)


class PayoutActionSerializer(serializers.Serializer):
    notes = serializers.CharField(required=False, allow_blank=True, default="")


class SellerPurchaseInsightSerializer(serializers.ModelSerializer):
    buyer_username = serializers.CharField(source="buyer.username", read_only=True)
    buyer_email = serializers.EmailField(source="buyer.email", read_only=True)
    event_id = serializers.UUIDField(source="event.id", read_only=True)
    event_title = serializers.CharField(source="event.title", read_only=True)
    price_tier = serializers.SerializerMethodField()
    commission_rate = serializers.SerializerMethodField()
    commission_amount = serializers.SerializerMethodField()
    settlement_amount = serializers.SerializerMethodField()

    class Meta:
        model = TicketPurchase
        fields = [
            "id",
            "buyer",
            "buyer_username",
            "buyer_email",
            "event_id",
            "event_title",
            "price_tier",
            "quantity",
            "total_amount",
            "fees_amount",
            "currency",
            "payment_status",
            "transaction_ref",
            "commission_rate",
            "commission_amount",
            "settlement_amount",
            "created_at",
        ]
        read_only_fields = fields

    def get_price_tier(self, obj):
        ticket = obj.tickets.first()
        if ticket and ticket.price_tier:
            return {
                "tag": ticket.price_tier.price_tag,
                "unit_price": float(ticket.price_tier.price),
            }
        return None

    def get_commission_rate(self, obj):
        from decimal import Decimal
        return float(self.context.get("commission_rate", Decimal("0")))

    def get_commission_amount(self, obj):
        from decimal import Decimal
        rate = self.context.get("commission_rate", Decimal("0"))
        return float(obj.total_amount * rate / Decimal("100"))

    def get_settlement_amount(self, obj):
        from decimal import Decimal
        rate = self.context.get("commission_rate", Decimal("0"))
        commission = obj.total_amount * rate / Decimal("100")
        return float(obj.total_amount - commission)


class TicketVerifySerializer(serializers.Serializer):
    code = serializers.CharField()
