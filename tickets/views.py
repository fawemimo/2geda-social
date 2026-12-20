import logging

from django.http import StreamingHttpResponse
from django.shortcuts import get_object_or_404
from rest_framework import status, viewsets
from rest_framework.decorators import action, api_view, permission_classes
from rest_framework.permissions import AllowAny, IsAdminUser, IsAuthenticated
from rest_framework.views import APIView

from tickets.models import (
    Dispute,
    Event,
    EventCategory,
    Payout,
    PaymentTransaction,
    SellerProfile,
    Ticket,
)
from tickets.serializers import (
    BuyerPurchaseHistorySerializer,
    DisputeCreateSerializer,
    DisputeResolveSerializer,
    DisputeSerializer,
    EventCategorySerializer,
    EventListSerializer,
    EventSerializer,
    PayoutActionSerializer,
    PayoutRequestSerializer,
    PayoutSerializer,
    PaymentTransactionSerializer,
    PriceTierReadSerializer,
    SellerApprovalSerializer,
    SellerApplicationSerializer,
    SellerProfileSerializer,
    SellerPurchaseInsightSerializer,
    TicketPurchaseInitializeSerializer,
    TicketPurchaseVerifySerializer,
    TicketSerializer,
)
from tickets.services.dispute_service import DisputeService
from tickets.services.event_service import EventService
from tickets.services.exceptions import (
    DisputeAlreadyResolved,
    InsufficientTickets,
    InvalidEventStatus,
    PaymentVerificationFailed,
    PricingMismatch,
    SellerNotApproved,
    SellerSuspended,
    ServiceError,
)
from tickets.services.payment_service import PaymentService
from tickets.services.report_service import ReportService
from tickets.services.seller_service import SellerService
from tickets.services.ticket_service import TicketService
from utils.enum import EventStatus, TicketStatus
from utils.pagination import StandardPagination
from utils.responses import APIResponse

logger = logging.getLogger(__name__)


class PaginatedAPIMixin:
    pagination_class = StandardPagination
    pagination_message = "Items fetched successfully."

    @property
    def paginator(self):
        if not hasattr(self, "_paginator"):
            self._paginator = self.pagination_class()
        return self._paginator

    def paginate_queryset(self, queryset):
        return self.paginator.paginate_queryset(queryset, self.request, view=self)

    def get_paginated_response(self, data):
        return self.paginator.get_paginated_response(data)


class EventCategoryViewSet(viewsets.ModelViewSet):
    queryset = EventCategory.objects.filter(is_deleted=False, is_active=True).order_by("name")
    serializer_class = EventCategorySerializer
    permission_classes = [AllowAny]
    pagination_class = StandardPagination

    def perform_create(self, serializer):
        serializer.save()


class SellerApplyView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        serializer = SellerApplicationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            profile = SellerService.apply(
                user=request.user,
                **serializer.validated_data,
            )
            return APIResponse.success(
                message="Seller application submitted successfully.",
                data=SellerProfileSerializer(profile).data,
                status_code=status.HTTP_201_CREATED,
            )
        except Exception as e:
            return APIResponse.error(message=str(e))


class SellerProfileView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        profile = SellerService.get_for_user(request.user)
        if not profile:
            return APIResponse.error(
                message="Seller profile not found.",
                status_code=status.HTTP_404_NOT_FOUND,
            )
        return APIResponse.success(
            data=SellerProfileSerializer(profile).data
        )

    def patch(self, request):
        profile = SellerService.get_for_user(request.user)
        if not profile:
            return APIResponse.error(
                message="Seller profile not found.",
                status_code=status.HTTP_404_NOT_FOUND,
            )
        serializer = SellerProfileSerializer(
            profile, data=request.data, partial=True
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return APIResponse.success(
            message="Profile updated.",
            data=SellerProfileSerializer(profile).data,
        )


class SellerApprovalView(APIView):
    permission_classes = [IsAdminUser]

    def post(self, request, pk):
        profile = get_object_or_404(SellerProfile, id=pk, is_deleted=False)
        serializer = SellerApprovalSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        action = serializer.validated_data["action"]
        try:
            if action == "approve":
                SellerService.approve(profile, request.user)
                msg = "Seller approved successfully."
            else:
                reason = serializer.validated_data.get("rejection_reason", "")
                SellerService.reject(profile, request.user, reason)
                msg = "Seller rejected."
            return APIResponse.success(
                message=msg,
                data=SellerProfileSerializer(profile).data,
            )
        except Exception as e:
            return APIResponse.error(message=str(e))


class EventViewSet(viewsets.ModelViewSet):
    serializer_class = EventSerializer
    pagination_class = StandardPagination

    def get_permissions(self):
        if self.action in ("public", "by_link", "price_tiers", "list", "retrieve"):
            return [AllowAny()]
        return [IsAuthenticated()]

    def get_queryset(self):
        user = getattr(self.request, "user", None)
        if user and user.is_authenticated:
            profile = SellerService.get_for_user(user)
            if profile:
                return Event.objects.filter(
                    seller=profile, is_deleted=False
                ).select_related("seller", "category")
        return Event.objects.filter(
            status=EventStatus.PUBLISHED.value,
            is_deleted=False,
        ).select_related("seller", "category")

    def get_serializer_class(self):
        if self.action == "list":
            return EventListSerializer
        return EventSerializer

    def retrieve(self, request, *args, **kwargs):
        instance = self.get_object()
        serializer = self.get_serializer(instance)
        return APIResponse.success(data=serializer.data)

    def perform_create(self, serializer):
        pass

    def _get_event_or_404(self, pk):
        try:
            event = Event.objects.get(id=pk, is_deleted=False)
        except Event.DoesNotExist:
            return None
        return event

    def _check_owner(self, request, event):
        profile = SellerService.get_for_user(request.user)
        if not profile or event.seller_id != profile.id:
            return None
        return profile

    def create(self, request, *args, **kwargs):
        # No approval step: any user can create events (and their tickets).
        profile = SellerService.get_or_create_for_user(request.user)
        try:
            SellerService.require_can_create_events(profile)
        except (SellerNotApproved, SellerSuspended) as e:
            return APIResponse.error(
                message=e.message,
                code=e.code,
                status_code=e.status_code,
            )
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        event_data = dict(serializer.validated_data)
        price_tiers = request.data.get("price_tiers", [])
        if price_tiers:
            event_data["price_tiers"] = price_tiers
        try:
            event = EventService.create(profile, **event_data)
            return APIResponse.success(
                message="Event created.",
                data=EventSerializer(event).data,
                status_code=status.HTTP_201_CREATED,
            )
        except Exception as e:
            return APIResponse.error(message=str(e))

    @action(detail=True, methods=["post"])
    def publish(self, request, pk=None):
        event = self._get_event_or_404(pk)
        if not event:
            return APIResponse.error(
                message="Event not found.",
                status_code=status.HTTP_404_NOT_FOUND,
            )
        profile = self._check_owner(request, event)
        if not profile:
            return APIResponse.error(
                message="You do not own this event.",
                status_code=status.HTTP_403_FORBIDDEN,
            )
        try:
            event = EventService.publish(event, profile)
            return APIResponse.success(
                message="Event published.",
                data=EventSerializer(event).data,
            )
        except InvalidEventStatus as e:
            return APIResponse.error(message=e.message, code=e.code, status_code=e.status_code)

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        event = self._get_event_or_404(pk)
        if not event:
            return APIResponse.error(
                message="Event not found.",
                status_code=status.HTTP_404_NOT_FOUND,
            )
        profile = self._check_owner(request, event)
        if not profile:
            return APIResponse.error(
                message="You do not own this event.",
                status_code=status.HTTP_403_FORBIDDEN,
            )
        try:
            event = EventService.cancel(event, profile)
            return APIResponse.success(
                message="Event cancelled.",
                data=EventSerializer(event).data,
            )
        except InvalidEventStatus as e:
            return APIResponse.error(message=e.message, code=e.code, status_code=e.status_code)

    def update(self, request, *args, **kwargs):
        partial = kwargs.pop("partial", False)
        event = self._get_event_or_404(kwargs.get("pk"))
        if not event:
            return APIResponse.error(
                message="Event not found.",
                status_code=status.HTTP_404_NOT_FOUND,
            )
        profile = self._check_owner(request, event)
        if not profile:
            return APIResponse.error(
                message="You do not own this event.",
                status_code=status.HTTP_403_FORBIDDEN,
            )
        serializer = self.get_serializer(event, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        try:
            self.perform_update(serializer)
            return APIResponse.success(
                message="Event updated.",
                data=EventSerializer(serializer.instance).data,
            )
        except InvalidEventStatus as e:
            return APIResponse.error(message=e.message, code=e.code, status_code=e.status_code)

    def perform_update(self, serializer):
        serializer.save()

    def destroy(self, request, *args, **kwargs):
        event = self._get_event_or_404(kwargs.get("pk"))
        if not event:
            return APIResponse.error(
                message="Event not found.",
                status_code=status.HTTP_404_NOT_FOUND,
            )
        profile = self._check_owner(request, event)
        if not profile:
            return APIResponse.error(
                message="You do not own this event.",
                status_code=status.HTTP_403_FORBIDDEN,
            )
        event.delete()
        return APIResponse.success(message="Event deleted.")

    @action(detail=False, methods=["get"])
    def public(self, request):
        events = EventService.get_public_events()
        page = self.paginate_queryset(events)
        if page is not None:
            serializer = EventListSerializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        serializer = EventListSerializer(events, many=True)
        return APIResponse.success(data=serializer.data)

    @action(detail=False, methods=["get"])
    def by_link(self, request):
        link = request.query_params.get("link")
        if not link:
            return APIResponse.error(message="link query parameter is required.")
        event = EventService.get_by_link(link)
        if not event:
            return APIResponse.error(
                message="Event not found.",
                status_code=status.HTTP_404_NOT_FOUND,
            )
        return APIResponse.success(data=EventSerializer(event).data)

    @action(detail=True, methods=["get"])
    def price_tiers(self, request, pk=None):
        event = self._get_event_or_404(pk)
        if not event:
            return APIResponse.error(
                message="Event not found.",
                status_code=status.HTTP_404_NOT_FOUND,
            )
        tiers = event.price_tiers.filter(is_active=True)
        serializer = PriceTierReadSerializer(tiers, many=True)
        return APIResponse.success(data=serializer.data)


class TicketPurchaseInitView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        serializer = TicketPurchaseInitializeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        event = get_object_or_404(
            Event,
            id=serializer.validated_data["event_id"],
            status=EventStatus.PUBLISHED.value,
            is_deleted=False,
        )

        try:
            result = TicketService.initialize_purchase(
                buyer=request.user,
                event=event,
                price_tier_id=str(serializer.validated_data["price_tier_id"]),
                quantity=serializer.validated_data["quantity"],
            )
            return APIResponse.success(
                message="Purchase initialized. Redirect to Paystack.",
                data=result,
                status_code=status.HTTP_201_CREATED,
            )
        except (InsufficientTickets, PricingMismatch) as e:
            return APIResponse.error(
                message=e.message,
                code=e.code,
                status_code=e.status_code,
            )


class TicketPurchaseVerifyView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = TicketPurchaseVerifySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            result = TicketService.verify_purchase(
                serializer.validated_data["reference"]
            )
            return APIResponse.success(
                message="Purchase verified successfully.",
                data=result,
            )
        except PaymentVerificationFailed as e:
            return APIResponse.error(
                message=e.message,
                code=e.code,
                status_code=e.status_code,
            )


class PurchasePaymentStatusView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from tickets.models import TicketPurchase

        reference = request.query_params.get("reference")
        if not reference:
            return APIResponse.error(
                message="reference query parameter is required.",
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        purchase = TicketPurchase.objects.filter(
            transaction_ref=reference,
            buyer=request.user,
        ).select_related("event").first()

        if not purchase:
            return APIResponse.error(
                message="Purchase not found.",
                status_code=status.HTTP_404_NOT_FOUND,
            )

        tickets_data = []
        if purchase.payment_status == "successful":
            tickets_data = list(
                purchase.tickets.values("id", "ticket_code", "qr_code_data")
            )

        return APIResponse.success(
            message="Payment status fetched.",
            data={
                "reference": purchase.transaction_ref,
                "status": purchase.payment_status,
                "purchase_id": str(purchase.id),
                "event_id": str(purchase.event_id),
                "event_title": purchase.event.title,
                "quantity": purchase.quantity,
                "total_amount": float(purchase.total_amount),
                "tickets": tickets_data,
            },
        )


class MyTicketsView(PaginatedAPIMixin, APIView):
    permission_classes = [IsAuthenticated]
    pagination_message = "Tickets fetched successfully."

    def get(self, request):
        tickets = TicketService.get_buyer_tickets(request.user)
        page = self.paginate_queryset(tickets)
        if page is not None:
            serializer = TicketSerializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        serializer = TicketSerializer(tickets, many=True)
        return APIResponse.success(data=serializer.data)


class BuyerTransactionHistoryView(PaginatedAPIMixin, APIView):
    permission_classes = [IsAuthenticated]
    pagination_message = "Transactions fetched successfully."

    def get(self, request):
        from tickets.models import TicketPurchase

        purchases = (
            TicketPurchase.objects.filter(buyer=request.user)
            .select_related("event", "event__seller")
            .prefetch_related("tickets")
            .order_by("-created_at")
        )
        page = self.paginate_queryset(purchases)
        if page is not None:
            serializer = BuyerPurchaseHistorySerializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        serializer = BuyerPurchaseHistorySerializer(purchases, many=True)
        return APIResponse.success(data=serializer.data)


class DisputeViewSet(viewsets.ModelViewSet):
    permission_classes = [IsAuthenticated]
    serializer_class = DisputeSerializer
    pagination_class = StandardPagination

    def get_queryset(self):
        user = self.request.user
        if user.is_staff:
            return Dispute.objects.filter(is_deleted=False).select_related(
                "ticket", "event", "buyer", "seller", "assigned_moderator"
            )
        profile = SellerService.get_for_user(user)
        if profile:
            return Dispute.objects.filter(
                seller=profile, is_deleted=False
            ).select_related("ticket", "event", "buyer")
        return Dispute.objects.filter(
            buyer=user, is_deleted=False
        ).select_related("ticket", "event", "seller")

    def create(self, request, *args, **kwargs):
        serializer = DisputeCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        ticket = get_object_or_404(
            Ticket,
            id=serializer.validated_data["ticket_id"],
            buyer=request.user,
            status=TicketStatus.SOLD.value,
            is_deleted=False,
        )

        try:
            dispute = DisputeService.open_dispute(
                buyer=request.user,
                ticket=ticket,
                reason=serializer.validated_data["reason"],
                description=serializer.validated_data["description"],
            )
            return APIResponse.success(
                message="Dispute opened.",
                data=DisputeSerializer(dispute).data,
                status_code=status.HTTP_201_CREATED,
            )
        except Exception as e:
            return APIResponse.error(message=str(e))

    @action(detail=True, methods=["post"])
    def assign_moderator(self, request, pk=None):
        if not request.user.is_staff:
            return APIResponse.error(
                message="Only admins can assign moderators.",
                status_code=status.HTTP_403_FORBIDDEN,
            )
        dispute = self.get_object()
        try:
            dispute = DisputeService.assign_moderator(dispute, request.user)
            return APIResponse.success(
                message="Moderator assigned.",
                data=DisputeSerializer(dispute).data,
            )
        except DisputeAlreadyResolved as e:
            return APIResponse.error(
                message=e.message, code=e.code, status_code=e.status_code
            )

    @action(detail=True, methods=["post"])
    def resolve(self, request, pk=None):
        if not request.user.is_staff:
            return APIResponse.error(
                message="Only admins can resolve disputes.",
                status_code=status.HTTP_403_FORBIDDEN,
            )
        dispute = self.get_object()
        serializer = DisputeResolveSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            dispute = DisputeService.resolve(
                dispute=dispute,
                moderator=request.user,
                resolution=serializer.validated_data["resolution"],
                notes=serializer.validated_data.get("notes", ""),
            )
            return APIResponse.success(
                message="Dispute resolved.",
                data=DisputeSerializer(dispute).data,
            )
        except DisputeAlreadyResolved as e:
            return APIResponse.error(
                message=e.message, code=e.code, status_code=e.status_code
            )


class EventReportView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        event = get_object_or_404(Event, id=pk, is_deleted=False)
        profile = SellerService.get_for_user(request.user)
        if not profile or event.seller_id != profile.id:
            if not request.user.is_staff:
                return APIResponse.error(
                    message="You do not have access to this report.",
                    status_code=status.HTTP_403_FORBIDDEN,
                )
        report = ReportService.event_sales_report(event)
        return APIResponse.success(data=report)


class EventReportDownloadView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        event = get_object_or_404(Event, id=pk, is_deleted=False)
        profile = SellerService.get_for_user(request.user)
        if not profile or event.seller_id != profile.id:
            if not request.user.is_staff:
                return APIResponse.error(
                    message="You do not have access.",
                    status_code=status.HTTP_403_FORBIDDEN,
                )
        csv_file = ReportService.download_event_csv(event)
        response = StreamingHttpResponse(
            csv_file,
            content_type="text/csv",
        )
        response["Content-Disposition"] = (
            f'attachment; filename="event_{event.id}_report.csv"'
        )
        return response


class SellerReportView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        profile = SellerService.get_for_user(request.user)
        if not profile:
            return APIResponse.error(
                message="Seller profile not found.",
                status_code=status.HTTP_404_NOT_FOUND,
            )
        report = ReportService.seller_aggregate_report(profile)
        return APIResponse.success(data=report)


class SellerReportDownloadView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        profile = SellerService.get_for_user(request.user)
        if not profile:
            return APIResponse.error(
                message="Seller profile not found.",
                status_code=status.HTTP_404_NOT_FOUND,
            )
        csv_file = ReportService.download_full_transaction_report(profile)
        response = StreamingHttpResponse(
            csv_file,
            content_type="text/csv",
        )
        response["Content-Disposition"] = (
            f'attachment; filename="seller_{profile.id}_transactions.csv"'
        )
        return response



class SellerFinancialInsightsView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        profile = SellerService.get_for_user(request.user)
        if not profile:
            return APIResponse.error(
                message="Seller profile not found.",
                status_code=status.HTTP_404_NOT_FOUND,
            )
        insights = ReportService.seller_financial_insights(profile)
        return APIResponse.success(
            message="Financial insights fetched successfully.",
            data=insights,
        )


class SellerPurchaseInsightsView(PaginatedAPIMixin, APIView):
    permission_classes = [IsAuthenticated]
    pagination_message = "Purchase insights fetched successfully."

    def get(self, request):
        from tickets.models import TicketPurchase
        from utils.enum import PaymentStatus

        profile = SellerService.get_for_user(request.user)
        if not profile:
            return APIResponse.error(
                message="Seller profile not found.",
                status_code=status.HTTP_404_NOT_FOUND,
            )

        purchases = TicketPurchase.objects.filter(
            event__seller=profile,
            payment_status=PaymentStatus.SUCCESSFUL.value,
        ).select_related(
            "buyer", "event",
        ).prefetch_related(
            "tickets__price_tier",
        ).order_by("-created_at")

        event_id = request.query_params.get("event_id")
        if event_id:
            purchases = purchases.filter(event_id=event_id)

        payment_status_filter = request.query_params.get("status")
        if payment_status_filter:
            purchases = purchases.filter(payment_status=payment_status_filter)

        page = self.paginate_queryset(purchases)
        ctx = {"commission_rate": profile.commission_rate}
        if page is not None:
            serializer = SellerPurchaseInsightSerializer(page, many=True, context=ctx)
            return self.get_paginated_response(serializer.data)
        serializer = SellerPurchaseInsightSerializer(purchases, many=True, context=ctx)
        return APIResponse.success(data=serializer.data)


class SellerTransactionView(PaginatedAPIMixin, APIView):
    permission_classes = [IsAuthenticated]
    pagination_message = "Transactions fetched successfully."

    def get(self, request):
        profile = SellerService.get_for_user(request.user)
        if not profile:
            return APIResponse.success(data=[])
        transactions = PaymentTransaction.objects.filter(
            seller=profile,
        ).select_related("event", "buyer").order_by("-created_at")
        page = self.paginate_queryset(transactions)
        if page is not None:
            serializer = PaymentTransactionSerializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        serializer = PaymentTransactionSerializer(transactions, many=True)
        return APIResponse.success(data=serializer.data)


class SellerPayoutView(PaginatedAPIMixin, APIView):
    permission_classes = [IsAuthenticated]
    pagination_message = "Payouts fetched successfully."

    def get(self, request):
        profile = SellerService.get_for_user(request.user)
        if not profile:
            return APIResponse.success(data=[])
        payouts = Payout.objects.filter(
            seller=profile,
        ).select_related("event", "processed_by").order_by("-created_at")
        page = self.paginate_queryset(payouts)
        if page is not None:
            serializer = PayoutSerializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        serializer = PayoutSerializer(payouts, many=True)
        return APIResponse.success(data=serializer.data)


class PayoutRequestView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        from tickets.services.payout_service import PayoutService

        profile = SellerService.get_for_user(request.user)
        if not profile:
            return APIResponse.error(
                message="Seller profile not found.",
                status_code=status.HTTP_404_NOT_FOUND,
            )
        try:
            SellerService.require_approved(profile)
        except (SellerNotApproved, SellerSuspended) as e:
            return APIResponse.error(
                message=e.message, code=e.code, status_code=e.status_code,
            )

        serializer = PayoutRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        event = get_object_or_404(
            Event, id=serializer.validated_data["event_id"], is_deleted=False,
        )

        try:
            payout = PayoutService.request_payout(
                seller=profile,
                event=event,
                bank_name=serializer.validated_data["bank_name"],
                account_number=serializer.validated_data["account_number"],
                account_name=serializer.validated_data["account_name"],
            )
            return APIResponse.success(
                message="Payout request submitted. You will be notified once it is processed.",
                data=PayoutSerializer(payout).data,
                status_code=status.HTTP_201_CREATED,
            )
        except ServiceError as e:
            return APIResponse.error(
                message=e.message, code=e.code, status_code=e.status_code,
            )


class AdminPayoutView(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request):
        payouts = Payout.objects.select_related(
            "seller", "seller__user", "event", "processed_by",
        ).order_by("-created_at")

        status_filter = request.query_params.get("status")
        if status_filter:
            payouts = payouts.filter(status=status_filter)

        paginator = StandardPagination()
        page = paginator.paginate_queryset(payouts, request, view=self)
        if page is not None:
            serializer = PayoutSerializer(page, many=True)
            return paginator.get_paginated_response(serializer.data)
        serializer = PayoutSerializer(payouts, many=True)
        return APIResponse.success(data=serializer.data)


class AdminPayoutActionView(APIView):
    permission_classes = [IsAdminUser]

    def post(self, request, pk, action_type):
        from tickets.services.payout_service import PayoutService

        payout = get_object_or_404(Payout, id=pk)
        serializer = PayoutActionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            if action_type == "paid":
                payout = PayoutService.mark_paid(
                    payout=payout,
                    admin=request.user,
                    notes=serializer.validated_data.get("notes", ""),
                )
                msg = "Payout marked as paid. Seller has been notified."
            elif action_type == "reject":
                payout = PayoutService.reject_payout(
                    payout=payout,
                    admin=request.user,
                    notes=serializer.validated_data.get("notes", ""),
                )
                msg = "Payout rejected. Seller has been notified."
            else:
                return APIResponse.error(
                    message="Invalid action. Use 'paid' or 'reject'.",
                    status_code=status.HTTP_400_BAD_REQUEST,
                )
            return APIResponse.success(
                message=msg,
                data=PayoutSerializer(payout).data,
            )
        except ServiceError as e:
            return APIResponse.error(
                message=e.message, code=e.code, status_code=e.status_code,
            )


@api_view(["POST"])
@permission_classes([AllowAny])
def payment_webhook(request):
    from clients.payments import InvalidWebhookSignature, PaymentError

    try:
        event = PaymentService.parse_webhook(request.body, request.headers)
    except InvalidWebhookSignature:
        return APIResponse.error(
            message="Invalid signature.",
            status_code=status.HTTP_401_UNAUTHORIZED,
        )
    except PaymentError as exc:
        logger.warning("Rejected malformed payment webhook: %s", exc)
        return APIResponse.error(
            message="Invalid payload.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    try:
        PaymentService.handle_webhook(event)
    except Exception:
        # Returning 5xx asks the gateway to redeliver rather than dropping a
        # paid order on a transient database error.
        logger.exception(
            "Payment webhook handling failed (provider=%s reference=%s)",
            event.provider, event.reference,
        )
        return APIResponse.error(
            message="Webhook processing failed.",
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )

    return APIResponse.success(message="Webhook received.")


#: Legacy name — the URL is still routed for existing gateway configuration.
paystack_webhook = payment_webhook



@api_view(["GET"])
@permission_classes([AllowAny])
def verify_ticket_code(request, code):
    ticket = TicketService.verify_ticket_code(code)
    if not ticket:
        return APIResponse.error(
            message="Ticket not found.",
            status_code=status.HTTP_404_NOT_FOUND,
        )
    return APIResponse.success(
        data={
            "ticket_code": ticket.ticket_code,
            "status": ticket.status,
            "event_title": ticket.event.title,
            "event_date": ticket.event.starts_at.isoformat(),
            "buyer_username": ticket.buyer.username,
            "is_verified": ticket.is_verified,
            "price_paid": str(ticket.price_paid),
            "purchased_at": ticket.purchased_at.isoformat() if ticket.purchased_at else None,
        }
    )
