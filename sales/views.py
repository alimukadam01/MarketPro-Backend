from calendar import monthrange
from collections import defaultdict
from datetime import datetime, timedelta

from django.db import transaction
from django.db.models import Avg, Count, F, Sum
from django.db.models.functions import Length, TruncDate
from django.utils import timezone

from rest_framework import exceptions, status
from rest_framework.viewsets import GenericViewSet, ModelViewSet, ViewSet
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.filters import SearchFilter
from django_filters.rest_framework import DjangoFilterBackend

from root.serializers import CaptureCustomerSerializer
from root.periods import (
    TREND_PERIODS, PeriodFilterMixin, daily_trend, hourly_trend,
    in_period, is_filtered, period_from_params, period_payload,
)
from root.utils import get_active_business
from inventory.models import InventoryItem
from accounts.models import PartyPayment, Transaction
from accounts.money import (
    money_trend_rows, owed_to_suppliers, person_payments_onto, purchase_money, sales_money,
)
from accounts.khaata.types import RECEIVABLE
from accounts.settlement import attach_settlement
from accounts.utils import month_bounds
from .filters import (
    PurchaseInvoiceFilter, PurchaseQuotationFilter, ReturnedItemFilter, SalesInvoiceFilter,
)
from .models import InvoiceImage, PurchaseInvoice, PurchaseInvoiceItem, PurchaseQuotation, PurchaseQuotationItem, PurchaseReceipt, ReturnedItem, SalesInvoice, SalesInvoiceItem, SalesReceipt
from .utils import build_whatsapp_payload, invoice_room, overpaid_by, restockOnCancel, returns_follow_customer, sync_charge_expenses, updateInventoryOnSale
from .deletes import (
    StockDeleteRefused, delete_purchase_invoices, delete_returns, delete_sales_invoices,
    keep_requested, preview_purchase_invoices, preview_returns, preview_sales_invoices,
)
from .serializers import (
    PaymentReceiptSerializer,
    PurchaseInvoiceAndItemsCreateSerializer,
    PurchaseInvoiceAndItemsUpdateSerializer,
    PurchaseInvoiceCreateSerializer,
    PurchaseInvoiceItemCreateSerializer,
    PurchaseInvoiceItemSerializer,
    PurchaseInvoiceItemUpdateSerializer,
    PurchaseInvoiceUpdateSerializer,
    PurchaseInvoiceSerializer,
    PurchaseQuotationAndItemsCreateSerializer,
    PurchaseQuotationAndItemsUpdateSerializer,
    PurchaseQuotationCreateSerializer,
    PurchaseQuotationItemCreateUpdateSerializer,
    PurchaseQuotationItemSerializer,
    PurchaseQuotationSerializer,
    PurchaseReceiptCreateSerializer,
    ReturnedItemCreateUpdateSerializer,
    SalesInvoiceAndItemsCreateSerializer,
    SalesInvoiceAndItemsUpdateSerializer,
    SalesInvoiceCreateSerializer,
    SalesInvoiceItemCreateSerializer,
    SalesInvoiceItemSerializer,
    SalesInvoiceItemUpdateSerializer,
    ReturnedItemSerializer,
    SalesInvoiceSerializer,
    SalesInvoiceUpdateSerializer,
    SalesReceiptCreateSerializer,
    SimplePurchaseInvoiceItemSerializer,
    SimplePurchaseInvoiceSerializer,
    SimplePurchaseQuotationItemSerializer,
    SimpleSalesInvoiceItemSerializer,
    SimpleSalesInvoiceSerializer,
    GenerateInvoiceSerializer,
    InvoiceImageSerializer
)
from audit.helpers import audited_update
from inventory.costing import sales_invoice_changed
from .stock_rule import return_applies

# Create your views here.



def by_date_then_number(queryset):
    """Invoices newest day first, then highest invoice number first.

    The day, not the timestamp: date_issued holds no real time - the screens
    send a date, stored as midnight (Create, backlog entry) or noon (Update) -
    so ordering by it would put every invoice last saved on Update above the
    rest of its day, whatever the numbers. TruncDate takes the day in the
    business timezone (TIME_ZONE).

    Numbers are text, and plain text order puts "10" before "9". Within one
    prefix a longer number is a bigger one, so length first, then the text:
    SAL-100 before SAL-099, 1453 before 999. Blank or missing numbers come
    last in their day, newest first.
    """
    return queryset.annotate(
        issued_day=TruncDate('date_issued'),
        number_length=Length('invoice_number'),
    ).order_by(
        F('issued_day').desc(nulls_last=True),
        F('number_length').desc(nulls_last=True),
        F('invoice_number').desc(nulls_last=True),
        '-id',
    )


# What an invoice's lines need of their product (see get_queryset below).
LINE_PRODUCT_PREFETCH = (
    'invoice_items__product__base__unit',
    'invoice_items__product__base__variants',
    'invoice_items__product__base__field_links__field',
)

class SettledInvoiceViewMixin:
    """
    What the khaata settles onto an invoice (credit-debit-notes plan, D9/D15).

    list() attaches the settlement for the whole filtered list in one khaata
    pass per party; without it every row's amount_paid would run its own.
    settlement/ is what the invoice's payments dialog reads: the khaata lines
    that settled the invoice, and the totals its "Paid in full" state and its
    payment cap are worked out from - so the dialog and the server agree.
    """

    def list(self, request, *args, **kwargs):
        invoices = list(self.filter_queryset(self.get_queryset()))
        attach_settlement(invoices)
        page = self.paginate_queryset(invoices)
        if page is not None:
            return self.get_paginated_response(
                self.get_serializer(page, many=True).data)
        return Response(self.get_serializer(invoices, many=True).data)

    @action(['GET'], detail=True, url_path='settlement', url_name='settlement')
    def settlement(self, request, pk=None):
        business = get_active_business(request)
        if not business:
            return Response(
                {'detail': 'No active business exists. Please contact admin.'},
                status=status.HTTP_400_BAD_REQUEST)
        try:
            invoice = self.get_object()
            attach_settlement([invoice])
            total = float(invoice.total or 0)
            paid = float(invoice.amount_paid or 0)
            return Response({
                'total': round(total),
                'paid_on_invoice': round(invoice.receipts_paid or 0),
                'settled_from_khaata': round(invoice.pool_applied or 0),
                'paid': round(paid),
                'still_owed': round(max(total - paid, 0)),
                # What one more payment naming this invoice may be. Less than
                # still_owed while a pending cheque holds part of it.
                'room': round(invoice_room(invoice)),
                'settled_by': invoice._settlement.settled_by(invoice.id),
                # Paid for more than it bills (the khaata's overpayment). The
                # dialog works out from this whether an edit it is showing
                # would create a refund, and how much.
                'overpaid': round(overpaid_by(invoice), 2),
                # What the saved invoice bills: its total, or 0 for a draft or
                # a cancelled invoice. The refund preview compares the edited
                # total against this, as refund_new_overpayment will.
                'billed': round(
                    0 if invoice.status in (invoice.CANCELLED_STATUSES
                                            + invoice.DRAFT_STATUSES)
                    else float(invoice.total or 0), 2),
                'refunds': self._refunds(invoice),
            }, status=status.HTTP_200_OK)
        except Exception as error:
            print(error)
            return Response({'detail': 'Internal Server Error.'},
                            status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @staticmethod
    def _refund_rows(invoice):
        """The automatic refunds recorded for this invoice."""
        field = ('sales_invoice' if isinstance(invoice, SalesInvoice)
                 else 'purchase_invoice')
        return (PartyPayment.objects
                .filter(**{field: invoice})
                .select_related('transaction__account')
                .order_by('transaction__date', 'transaction__id'))

    def _refunds(self, invoice):
        return [
            {
                'id': row.transaction_id,
                'amount': row.transaction.amount,
                'date': row.transaction.date,
                'status': row.transaction.status,
                'account': ({'id': row.transaction.account_id,
                             'name': row.transaction.account.name,
                             'type': row.transaction.account.type}
                            if row.transaction.account_id else None),
            }
            for row in self._refund_rows(invoice)
        ]

    @action(['POST'], detail=True, url_path='delete-refund', url_name='delete-refund')
    def delete_refund(self, request, pk=None):
        """
        Delete one of this invoice's automatic refunds.

        The excess it paid back then stays with the party, as credit on their
        khaata. Only a refund recorded for THIS invoice can be deleted here,
        so an id from another invoice or business is a 404.
        """
        business = get_active_business(request)
        if not business:
            return Response(
                {'detail': 'No active business exists. Please contact admin.'},
                status=status.HTTP_400_BAD_REQUEST)

        transaction_id = request.data.get('transaction_id')
        if not transaction_id:
            return Response({'detail': 'Bad Request.'},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            invoice = self.get_object()
            row = self._refund_rows(invoice).filter(
                transaction_id=transaction_id).first()
            if row is None:
                return Response({'detail': 'Not Found.'},
                                status=status.HTTP_404_NOT_FOUND)
            # The transaction owns the PartyPayment (CASCADE), so this removes
            # both.
            row.transaction.delete()
            return Response({'detail': 'Success.'}, status=status.HTTP_200_OK)
        except Exception as error:
            print(error)
            return Response({'detail': 'Internal Server Error.'},
                            status=status.HTTP_500_INTERNAL_SERVER_ERROR)



def stock_delete_response(delete, business_id, ids, request, ok_status=status.HTTP_200_OK):
    """Run a stock-moving delete (sales/deletes.py) and answer for it: a
    refusal (an item would go below 0) is a 400 that names the items."""
    try:
        delete(business_id, ids, keep=keep_requested(request))
    except StockDeleteRefused as refused:
        return Response({
            'detail': str(refused), 'below_zero': refused.below_zero,
        }, status=status.HTTP_400_BAD_REQUEST)
    except Exception as error:
        print(error)
        return Response({
            'detail': 'Internal Server Error.'
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
    if ok_status == status.HTTP_204_NO_CONTENT:
        return Response(status=ok_status)
    return Response({
        'detail': 'Success.'
    }, status=ok_status)


class PurchaseInvoiceViewSet(PeriodFilterMixin, SettledInvoiceViewMixin, ModelViewSet):

    filter_backends = [SearchFilter, DjangoFilterBackend]
    # A FilterSet rather than filterset_fields, so payment_status can be
    # filtered at all: it is a derived property, so there is no column for
    # DjangoFilterBackend to match and the parameter used to be ignored.
    # The column-backed fields are unchanged, declared in its Meta.
    filterset_class = PurchaseInvoiceFilter
    search_fields = [
        'id', 'invoice_number', 'supplier__person__name', 'status',
        'sub_total', 'total', 'goods_received', 'delivery', 'notes',
        # A line's extra-field answers find its invoice.
        'invoice_items__extra_fields',
    ]

    def get_queryset(self):
        business = get_active_business(self.request)
        if not business:
            return []

        queryset = by_date_then_number(PurchaseInvoice.objects.filter(
            business_id=business.id
        ).select_related('supplier__person').prefetch_related(
            'payment_receipts__transaction_record', 'invoice_items', 'projects'
        ))
        if self.action == 'retrieve':
            # The detail lists every line with its product, the product's unit
            # and variants, and the extra fields it asks for: fetched once for
            # all the lines, not once per line.
            queryset = queryset.prefetch_related(*LINE_PRODUCT_PREFETCH)
        return queryset

    # The page's period switch narrows the table on the invoice date.
    period_lookup = 'date_issued__date'

    @action(['GET'], detail=False, url_path='summary', url_name='summary')
    def summary(self, request):
        """
        The Purchases cards, worked out from the rows the table shows: its
        search, its filters and the period. The dashboard calls it with a
        period alone.
        """
        business = get_active_business(request)
        if not business:
            return Response({
                'detail': 'No active business exists. Please contact admin.'
            }, status=status.HTTP_400_BAD_REQUEST)

        period, start, end = period_from_params(request.query_params)
        # A draft is not a purchase yet (owner, 19 Dec 2026).
        live = self.filter_queryset(self.get_queryset()).exclude(
            status__in=PurchaseInvoice.CANCELLED_STATUSES + PurchaseInvoice.DRAFT_STATUSES)
        figures = live.aggregate(invoiced=Sum('total'), count=Count('id'))
        money = self._money_paid(request, business, start, end)

        return Response({
            'purchases_invoiced': round(figures['invoiced'] or 0),
            'invoices_raised': figures['count'],
            'payments_made': money['money'],
            'advances_paid': money['advances'],
            'filtered': is_filtered(request),
            'period': period_payload(period, start, end),
        }, status=status.HTTP_200_OK)

    def _money_paid(self, request, business, start, end):
        # Unfiltered: money paid in the period, split by what it settled
        # (accounts.money). A Payment Made that has settled no purchase yet is
        # an advance; loans are shown on the Book of Business. A search or
        # a filter selects invoices, so then the money is what was paid on the
        # matching ones in the period: payments that name them, and person
        # payments the khaata settled onto them (owner, 19 Dec 2026). An
        # advance or a loan names no invoice, so those two are left out.
        if not is_filtered(request):
            return purchase_money(business.id, start, end).as_dict()
        return {'money': round(self._money_paid_on_matches(business, start, end)),
                'advances': None, 'loans': None}

    def _money_paid_on_matches(self, business, start, end):
        matched = self.filter_queryset_without_period(self.get_queryset())
        money = Transaction.objects.filter(
            business_id=business.id,
            purchase_receipt__purchase_invoice__in=matched,
        ).cleared()
        named = in_period(money, 'date', start, end).aggregate(
            total=Sum('amount'))['total'] or 0
        return named + person_payments_onto(
            business.id, 'purchase_invoice', matched.values_list('pk', flat=True), start, end)

    def get_serializer_class(self):
        method = self.request.method

        if self.action == 'create_invoice_and_items' and method == 'POST':
            return PurchaseInvoiceAndItemsCreateSerializer
        if self.action == 'update_invoice_and_items' and method == 'POST':
            return PurchaseInvoiceAndItemsUpdateSerializer
        if method == 'POST':
            return PurchaseInvoiceCreateSerializer
        elif method in ('PUT', 'PATCH'):
            return PurchaseInvoiceUpdateSerializer
        elif self.action == 'list':
            return SimplePurchaseInvoiceSerializer

        return PurchaseInvoiceSerializer

    def get_serializer_context(self):

        business = get_active_business(self.request)
        if not business:
            return {}
        if self.action == 'detail':
            return {
                'business_id': business.id,
                'purchase_invoice_id': self.kwargs['pk']
            }

        return {
            'business_id': business.id,
            'user_id': self.request.user.id
        }

    @action(['POST'], detail=False, url_path='create-with-items', url_name='create-with-items')
    def create_invoice_and_items(self, request):
        try:
            business = get_active_business(request)
            if not business:
                return Response({
                    'detail': 'No active business exists. Please contact admin.'
                }, status=status.HTTP_400_BAD_REQUEST)

            serializer = PurchaseInvoiceAndItemsCreateSerializer(
                data=request.data,
                context={
                    'business_id': business.id,
                    'user_id': self.request.user.id,
                })
            serializer.is_valid(raise_exception=True)
            purchase_invoice = serializer.save()

            if not purchase_invoice:
                return Response({
                    'detail': 'Bad Request.'
                }, status=status.HTTP_400_BAD_REQUEST)

            res_serializer = PurchaseInvoiceSerializer(purchase_invoice)
            return Response(res_serializer.data, status=status.HTTP_201_CREATED)

        except exceptions.APIException:
            # A validation error goes out as the 400 it is, with its reason -
            # as on the sales create and on the purchase update. Caught below
            # it became a bare 500.
            raise

        except Exception as error:
            print(error)
            return Response({
                'detail': 'Internal Server Error.'
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(['POST'], detail=False, url_path='bulk-delete', url_name='bulk-delete')
    def bulk_delete(self, request):
        ids = request.data.get('invoice_ids', [])
        business = get_active_business(request)
        if not ids or not business:
            return Response({
                'detail': 'Bad Request.'
            }, status=status.HTTP_400_BAD_REQUEST)
        # Only the active business's, and their stock moves back
        # (sales/deletes.py, plans/stock-count-fixes.md Phase B).
        return stock_delete_response(delete_purchase_invoices, business.id, ids, request)

    @action(['POST'], detail=False, url_path='delete-preview', url_name='delete-preview')
    def delete_preview(self, request):
        """What deleting these purchase invoices does to stock, for the warning."""
        ids = request.data.get('invoice_ids', [])
        business = get_active_business(request)
        if not ids or not business:
            return Response({
                'detail': 'Bad Request.'
            }, status=status.HTTP_400_BAD_REQUEST)
        return Response(preview_purchase_invoices(business.id, ids), status=status.HTTP_200_OK)

    def destroy(self, request, *args, **kwargs):
        business = get_active_business(request)
        if not business:
            return Response({
                'detail': 'No active business exists. Please contact admin.'
            }, status=status.HTTP_400_BAD_REQUEST)
        instance = self.get_object()
        return stock_delete_response(delete_purchase_invoices, business.id, [instance.pk], request, status.HTTP_204_NO_CONTENT)

    @action(['POST'], detail=True, url_path='update-with-items', url_name='update-with-items')
    def update_invoice_and_items(self, request, pk=None):
        try:
            business = get_active_business(self.request)
            if not business:
                return Response({
                    'detail': 'Not Found.'
                }, status=status.HTTP_404_NOT_FOUND)

            instance = self.get_object()
            serializer = PurchaseInvoiceAndItemsUpdateSerializer(
                instance=instance,
                data=request.data,
                context={
                    'business_id': business.id,
                    'user_id': self.request.user.id
                }
            )
            serializer.is_valid(raise_exception=True)
            updated_purchase_invoice = serializer.save()

            if not updated_purchase_invoice:
                return Response({
                    'detail': 'Bad Request.'
                }, status=status.HTTP_400_BAD_REQUEST)

            res_serializer = PurchaseInvoiceSerializer(updated_purchase_invoice)
            return Response(res_serializer.data, status=status.HTTP_200_OK)

        except exceptions.APIException:
            # A validation error goes out as the 400 it is, with its reason,
            # as the sales update does.
            raise

        except Exception as error:
            print(error)
            return Response({
                'detail': 'Internal Server Error.'
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class PurchaseInvoiceItemViewSet(ModelViewSet):

    # No DELETE: removing a line here moved no stock and skipped the stock
    # rules (plans/stock-count-fixes.md 4.2). Lines go with an invoice edit.
    http_method_names = ['get', 'post', 'put', 'patch', 'head', 'options']

    filter_backends = [SearchFilter, DjangoFilterBackend]
    filterset_fields = [
        'purchase_invoice__id', 'purchase_invoice__invoice_number', 'is_restocked', 'is_partially_restocked',
        'product__name', 'product__base__name', 'track_code', 'unit_cost', 'quantity_received',
    ]
    search_fields = [
        'id', 'purchase_invoice__id', 'purchase_invoice__invoice_number', 'product__name',
        'product__base__name', 'track_code', 'notes', 'unit_cost', 'quantity_received',
        'extra_fields',
    ]

    def get_serializer_class(self):

        if self.action == 'list':
            return SimplePurchaseInvoiceItemSerializer

        if self.request.method == 'POST':
            return PurchaseInvoiceItemCreateSerializer

        if self.request.method in ('PUT', 'PATCH'):
            return PurchaseInvoiceItemUpdateSerializer

        return PurchaseInvoiceItemSerializer

    def get_queryset(self):
        return (PurchaseInvoiceItem.objects
                .filter(purchase_invoice_id=self.kwargs['purchase_invoice_pk'])
                .select_related('business', 'product__base__unit')
                .prefetch_related('product__base__variants', 'product__base__field_links__field'))

    def get_serializer_context(self):

        business = get_active_business(self.request)
        if not business:
            return {}
        return {
            'purchase_invoice_id': self.kwargs['purchase_invoice_pk'],
            'business_id': business.id
        }


class PurchaseReceiptsViewSet(ModelViewSet):

    def get_queryset(self):
        return PurchaseReceipt.objects.filter(purchase_invoice_id = self.kwargs['purchase_invoice_pk'])
    
    def get_serializer_class(self):
        
        if self.request.method == 'POST':
            return PurchaseReceiptCreateSerializer

        return PaymentReceiptSerializer
    
    def get_serializer_context(self):
        return {
            # request is what turns a payment's image into an absolute URL.
            # A context without it replaces DRF's default, which is how every
            # transaction image once came back as a bare /media/... path.
            'request': self.request,
            "purchase_invoice_id": self.kwargs['purchase_invoice_pk']
        }


class PurchasesKPIViewSet(GenericViewSet):

    # MONTHLY METRICS
    @action(['GET'], detail=False, url_name='monthly-total-purchases', url_path='monthly-total-purchases')
    def monthly_total_purchases(self, request):

        if request.method == 'GET':

            business = get_active_business(request)
            if not business:
                return Response({
                    'detail': 'No active business exists. Please contact admin.'
                }, status=status.HTTP_400_BAD_REQUEST)

            month_start, month_end = month_bounds()
            total_purchases = purchase_money(business.id, month_start, month_end).money
            return Response({
                "total_purchases": total_purchases
            }, status=status.HTTP_200_OK)

        return Response({
            "detail": "Method not allowed"
        }, status=status.HTTP_405_METHOD_NOT_ALLOWED)

    @action(['GET'], detail=False, url_name='monthly-total-purchase-invoices', url_path='monthly-total-purchase-invoices')
    def monthly_total_invoices(self, request):
        if request.method == 'GET':

            business = get_active_business(request)
            if not business:
                return Response({
                    'detail': 'No active business exists. Please contact admin.'
                }, status=status.HTTP_400_BAD_REQUEST)

            # The calendar month, dated on the invoice.
            #
            # This read `total_invoices(business.id, today.day)`, which was
            # wrong twice over. in_period() counts days back from now against
            # created_at - when the row was typed, not when the purchase
            # happened - so every invoice entered in a migration or a catch-up
            # session counted as this month's whatever its date. And today.day
            # is the day of the month, used as a number of days: a rolling
            # window that is one day long on the 1st and reaches into the
            # previous month on the 31st, so it was never the current month.
            #
            # purchase_invoice_count already dates on date_issued and leaves
            # out cancelled invoices, which is what purchase_value does for
            # the money figure beside this one.
            start, end = month_bounds()
            total_invoices = PurchaseInvoice.objects.purchase_invoice_count(
                business.id, start, end)
            return Response({
                "total_invoices": total_invoices
            }, status=status.HTTP_200_OK)

        return Response({
            "detail": "Method not allowed"
        }, status=status.HTTP_405_METHOD_NOT_ALLOWED)

    # All TIME METRICS
    @action(['GET'], detail=False, url_name='total-purchases', url_path='total-purchases')
    def total_purchases(self, request):
        if request.method == 'GET':
            business = get_active_business(request)
            if not business:
                return Response({
                    'detail': 'No active business exists. Please contact admin.'
                }, status=status.HTTP_400_BAD_REQUEST)

            total_purchases = purchase_money(business.id).money
            return Response({
                "total_purchases": total_purchases
            }, status=status.HTTP_200_OK)

        return Response({
            "detail": "Method not allowed"
        }, status=status.HTTP_405_METHOD_NOT_ALLOWED)

    @action(['GET'], detail=False, url_name='total-pending-invoices', url_path='total-pending-invoices')
    def total_pending_invoices(self, request):
        if request.method == 'GET':

            business = get_active_business(request)
            if not business:
                return Response({
                    'detail': 'No active business exists. Please contact admin.'
                }, status=status.HTTP_400_BAD_REQUEST)

            total_invoices = PurchaseInvoice.objects.total_pending_invoices(
                business.id)
            return Response({
                "total_invoices": total_invoices
            }, status=status.HTTP_200_OK)

        return Response({
            "detail": "Method not allowed"
        }, status=status.HTTP_405_METHOD_NOT_ALLOWED)

    @action(['GET'], detail=False, url_name='total-pending-payment', url_path='total-pending-payment')
    def total_pending_paymnet(self, request):
        if request.method == 'GET':

            business = get_active_business(request)
            if not business:
                return Response({
                    'detail': 'No active business exists. Please contact admin.'
                }, status=status.HTTP_400_BAD_REQUEST)

            # What suppliers are owed, without loans (owner, 20 Dec 2026). The
            # Ledgers Payable also has loans and customers' advances.
            total_payment = round(owed_to_suppliers(business.id))
            return Response({
                "total_payment": total_payment
            }, status=status.HTTP_200_OK)

        return Response({
            "detail": "Method not allowed"
        }, status=status.HTTP_405_METHOD_NOT_ALLOWED)


class SalesInvoiceViewSet(PeriodFilterMixin, SettledInvoiceViewMixin, ModelViewSet):

    filter_backends = [SearchFilter, DjangoFilterBackend]
    # A FilterSet rather than filterset_fields, so payment_status can be
    # filtered at all: it is a derived property, so there is no column for
    # DjangoFilterBackend to match and the parameter used to be ignored.
    # The column-backed fields are unchanged, declared in its Meta.
    filterset_class = SalesInvoiceFilter
    # 'status' is deliberately absent. Search is an icontains across every
    # field at once, and the column holds one-letter codes - so searching for
    # anything with a "c" in it matched every completed invoice, and a search
    # for a customer called Dawood matched every draft.
    search_fields = [
        'id', 'invoice_number', 'customer__person__name', 'sub_total', 'total', 'discount', 'tax', 'notes', 'created_by__email',
        # A line's extra-field answers - the colour code - find its invoice.
        'invoice_items__extra_fields',
    ]

    def get_queryset(self):
        business = get_active_business(self.request)
        if not business:
            return []

        queryset = by_date_then_number(SalesInvoice.objects.filter(
            business_id=business.id
        ).select_related('customer__person__city').prefetch_related(
            # A line's returns give its units not yet returned (fix plan 6.3).
            'payment_receipts__transaction_record', 'invoice_items',
            'invoice_items__returns', 'projects'
        ))
        if self.action == 'retrieve':
            # The detail lists every line with its product, the product's unit
            # and variants, and the extra fields it asks for: fetched once for
            # all the lines, not once per line.
            queryset = queryset.prefetch_related(*LINE_PRODUCT_PREFETCH)
        return queryset

    # The page's period switch narrows the table on the invoice date.
    period_lookup = 'date_issued__date'

    @action(['GET'], detail=False, url_path='summary', url_name='summary')
    def summary(self, request):
        """
        The Sales cards, worked out from the rows the table shows: its search,
        its filters and the period. The dashboard calls it with a period
        alone.

        Sales invoiced is what was billed; payments received is the money that
        came in. They differ by everything sold on credit and every old debt
        paid off, which is why they are two cards.
        """
        business = get_active_business(request)
        if not business:
            return Response({
                'detail': 'No active business exists. Please contact admin.'
            }, status=status.HTTP_400_BAD_REQUEST)

        period, start, end = period_from_params(request.query_params)
        # A draft is not a sale yet (owner, 19 Dec 2026).
        live = self.filter_queryset(self.get_queryset()).exclude(
            status__in=SalesInvoice.CANCELLED_STATUSES + SalesInvoice.DRAFT_STATUSES)
        figures = live.aggregate(
            invoiced=Sum('total'), average=Avg('total'), count=Count('id'))
        items = SalesInvoiceItem.objects.filter(sales_invoice__in=live).aggregate(
            sold=Sum(F('quantity') - F('returned_quantity')))['sold']

        return Response({
            'sales_invoiced': round(figures['invoiced'] or 0),
            'invoices_raised': figures['count'],
            'items_sold': items or 0,
            'average_order_value': round(figures['average'] or 0),
            **self._money_received(request, business, start, end),
            'filtered': is_filtered(request),
            'period': period_payload(period, start, end),
        }, status=status.HTTP_200_OK)

    def _money_received(self, request, business, start, end):
        # Unfiltered: money received in the period, split by what it settled
        # (accounts.money). A Payment Received that has settled no sale yet is
        # an advance; loans are shown on the Book of Business. A search or
        # a filter selects invoices, so then the money is what was paid on the
        # matching ones in the period: payments that name them, and person
        # payments the khaata settled onto them (owner, 19 Dec 2026). An
        # advance or a loan names no invoice, so those two are left out.
        if not is_filtered(request):
            money = sales_money(business.id, start, end).as_dict()
            return {'payments_received': money['money'],
                    'advances_received': money['advances']}
        return {'payments_received': round(self._money_received_on_matches(business, start, end)),
                'advances_received': None}

    def _money_received_on_matches(self, business, start, end):
        matched = self.filter_queryset_without_period(self.get_queryset())
        money = Transaction.objects.filter(
            business_id=business.id,
            sales_receipt__sales_invoice__in=matched,
        ).cleared()
        named = in_period(money, 'date', start, end).aggregate(
            total=Sum('amount'))['total'] or 0
        return named + person_payments_onto(
            business.id, 'sales_invoice', matched.values_list('pk', flat=True), start, end)

    def get_serializer_class(self):
        method = self.request.method

        if self.action == 'create_invoice_and_items' and method == 'POST':
            return SalesInvoiceAndItemsCreateSerializer
        if self.action == 'update_invoice_and_items' and method == 'POST':
            return SalesInvoiceAndItemsUpdateSerializer
        if method == 'POST':
            return SalesInvoiceCreateSerializer
        elif method in ('PUT', 'PATCH'):
            return SalesInvoiceUpdateSerializer
        elif self.action == 'list':
            return SimpleSalesInvoiceSerializer

        return SalesInvoiceSerializer

    def get_serializer_context(self):
        business = get_active_business(self.request)
        if not business:
            return {}
        return {
            'business_id': business.id,
            'user_id': self.request.user.id
        }

    @action(['POST'], detail=False, url_path='create-with-items', url_name='create-with-items')
    def create_invoice_and_items(self, request):
        if request.method == 'POST':
            try:
                business = get_active_business(request)
                if not business:
                    return Response({
                        'detail': 'No active business exists. Please contact admin.'
                    }, status=status.HTTP_400_BAD_REQUEST)

                serializer = SalesInvoiceAndItemsCreateSerializer(data=request.data, context={
                    'business_id': business.id,
                    'user_id': self.request.user.id,
                })
                serializer.is_valid(raise_exception=True)
                sales_invoice = serializer.save()

                if not sales_invoice:
                    return Response({
                        'detail': 'Bad Request.'
                    }, status=status.HTTP_400_BAD_REQUEST)

                res_serializer = SalesInvoiceSerializer(sales_invoice)
                return Response(res_serializer.data, status=status.HTTP_201_CREATED)

            except exceptions.APIException:
                # Let a validation error through. is_valid(raise_exception=True)
                # raises one, and the blanket handler below was turning it into
                # a 500 with no message - so every reason a payload was
                # rejected, down to which extra charge was wrong, was lost.
                raise

            except Exception as error:
                print(error)
                return Response({
                    'detail': 'Internal Server Error.'
                }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(['POST'], detail=False, url_path='bulk-delete', url_name='bulk-delete')
    def bulk_delete(self, request):
        ids = request.data.get('invoice_ids', [])
        business = get_active_business(request)
        if not ids or not business:
            return Response({
                'detail': 'Bad Request.'
            }, status=status.HTTP_400_BAD_REQUEST)
        # Only the active business's, and their stock moves back
        # (sales/deletes.py, plans/stock-count-fixes.md Phase B).
        return stock_delete_response(delete_sales_invoices, business.id, ids, request)

    @action(['POST'], detail=False, url_path='delete-preview', url_name='delete-preview')
    def delete_preview(self, request):
        """What deleting these sales invoices does to stock, for the warning."""
        ids = request.data.get('invoice_ids', [])
        business = get_active_business(request)
        if not ids or not business:
            return Response({
                'detail': 'Bad Request.'
            }, status=status.HTTP_400_BAD_REQUEST)
        return Response(preview_sales_invoices(business.id, ids), status=status.HTTP_200_OK)

    def destroy(self, request, *args, **kwargs):
        business = get_active_business(request)
        if not business:
            return Response({
                'detail': 'No active business exists. Please contact admin.'
            }, status=status.HTTP_400_BAD_REQUEST)
        instance = self.get_object()
        return stock_delete_response(delete_sales_invoices, business.id, [instance.pk], request, status.HTTP_204_NO_CONTENT)

    @action(['POST'], detail=True, url_path='update-with-items', url_name='update-with-items')
    def update_invoice_and_items(self, request, pk=None):
        if request.method == 'POST':
            try:
                business = get_active_business(request)
                if not business:
                    return Response({
                        'detail': 'No active business exists. Please contact admin.'
                    }, status=status.HTTP_400_BAD_REQUEST)

                instance = self.get_object()
                if not instance:
                    return Response({
                        'detail': 'Not Found.'
                    }, status=status.HTTP_404_NOT_FOUND)

                serializer = SalesInvoiceAndItemsUpdateSerializer(instance, data=request.data, context={
                    'business_id': business.id,
                    'user_id': self.request.user.id,
                })
                serializer.is_valid(raise_exception=True)
                sales_invoice = serializer.save()

                if not sales_invoice:
                    return Response({
                        'detail': 'Bad Request.'
                    }, status=status.HTTP_400_BAD_REQUEST)

                res_serializer = SalesInvoiceSerializer(sales_invoice)
                return Response(res_serializer.data, status=status.HTTP_200_OK)

            except exceptions.APIException:
                # Let a validation error through. is_valid(raise_exception=True)
                # raises one, and the blanket handler below was turning it into
                # a 500 with no message - so every reason a payload was
                # rejected, down to which extra charge was wrong, was lost.
                raise

            except Exception as error:
                print(error)
                return Response({
                    'detail': 'Internal Server Error.'
                }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(['GET'], detail=True, url_path='print-invoice', url_name='print-invoice')
    def print_invoice(self, request, pk=None):
        if request.method == "GET":
            sales_invoice = self.get_object()
            serializer = GenerateInvoiceSerializer(sales_invoice)

            return Response(serializer.data, status=status.HTTP_200_OK)

    ### the message the shopkeeper sends the customer along with the invoice
    @action(['GET'], detail=True, url_path='whatsapp-message', url_name='whatsapp-message')
    def whatsapp_message(self, request, pk=None):

        payload = build_whatsapp_payload(self.get_object())

        if not payload:
            return Response({
                'detail': 'This customer has no phone number saved.'
            }, status=status.HTTP_400_BAD_REQUEST)

        return Response(payload, status=status.HTTP_200_OK)

    ### a counter sale gets a name when it is printed
    @action(['POST'], detail=True, url_path='cancel', url_name='cancel')
    def cancel(self, request, pk=None):
        """
        Cancel an invoice and return its goods to stock.

        The one status transition a person makes: every other value is derived
        from the invoice's contents, so cancelling is an action rather than a
        field. A cancelled invoice is not a debt, so it also leaves the party's
        khaata.
        """
        business = get_active_business(request)
        if not business:
            return Response(
                {'detail': 'No active business exists. Please contact admin.'},
                status=status.HTTP_400_BAD_REQUEST)

        try:
            invoice = self.get_object()
            if invoice.status in SalesInvoice.CANCELLED_STATUSES:
                return Response({'detail': 'This invoice is already cancelled.'},
                                status=status.HTTP_400_BAD_REQUEST)

            with transaction.atomic():
                # Stock first: restockOnCancel reads the deduction ledger, and
                # it is cleared here so un-cancelling deducts exactly once more.
                restockOnCancel(invoice)
                invoice.status = 'X'
                audited_update(SalesInvoice.objects.filter(pk=invoice.pk), status='X')
                # A cancelled sale has no cost (fix plan 5.4).
                sales_invoice_changed(invoice)
                # A cancelled sale paid out no charges: their expenses go too.
                sync_charge_expenses(invoice)

            invoice.refresh_from_db()
            return Response(SalesInvoiceSerializer(invoice).data,
                            status=status.HTTP_200_OK)
        except Exception as error:
            print(error)
            return Response({'detail': 'Internal Server Error.'},
                            status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(['POST'], detail=True, url_path='uncancel', url_name='uncancel')
    def uncancel(self, request, pk=None):
        """
        Reinstate a cancelled invoice: the status goes back to being derived
        from its lines, and the goods leave stock again.
        """
        business = get_active_business(request)
        if not business:
            return Response(
                {'detail': 'No active business exists. Please contact admin.'},
                status=status.HTTP_400_BAD_REQUEST)

        try:
            invoice = self.get_object()
            if invoice.status not in SalesInvoice.CANCELLED_STATUSES:
                return Response({'detail': 'This invoice is not cancelled.'},
                                status=status.HTTP_400_BAD_REQUEST)

            with transaction.atomic():
                # Out of the manual state first, so recalculate_status stops
                # treating it as sticky and can derive from the lines again.
                invoice.status = 'D'
                audited_update(SalesInvoice.objects.filter(pk=invoice.pk), status='D')
                sales_invoice_changed(invoice)
                invoice.recalculate_status()
                updateInventoryOnSale(invoice)
                # And the charge expenses come back, if it has been paid.
                sync_charge_expenses(invoice)

            invoice.refresh_from_db()
            return Response(SalesInvoiceSerializer(invoice).data,
                            status=status.HTTP_200_OK)
        except Exception as error:
            print(error)
            return Response({'detail': 'Internal Server Error.'},
                            status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(['POST'], detail=True, url_path='capture-customer', url_name='capture-customer')
    def capture_customer(self, request, pk=None):
        """
        Turn a walk-in invoice into a named one.

        The invoice was raised against the business's placeholder customer
        because the buyer was not known at the till. They are captured here,
        when the invoice is printed, and both writes land together — the client
        can never be left holding a customer that no invoice points at.
        """
        business = get_active_business(request)
        if not business:
            return Response({
                'detail': 'No active business exists. Please contact admin.'
            }, status=status.HTTP_400_BAD_REQUEST)

        invoice = self.get_object()

        serializer = CaptureCustomerSerializer(
            data=request.data, context={'business_id': business.id})
        serializer.is_valid(raise_exception=True)

        try:
            with transaction.atomic():
                customer = serializer.save()
                # .update() rather than invoice.save(): a one-column write, and
                # nothing else should be touched by a change of buyer. It used
                # to be here to dodge a post_save receiver that ran a stock
                # deduction pass on any invoice save; that receiver is gone.
                audited_update(SalesInvoice.objects.filter(pk=invoice.pk), customer=customer)
                invoice.refresh_from_db()
                # Its returns credit the new customer's khaata (fix plan 6.1).
                returns_follow_customer(invoice)

            invoice.refresh_from_db()

            return Response({
                'invoice': GenerateInvoiceSerializer(invoice).data,
                # Built after the commit, and never raises — a message that
                # will not format is no reason to undo a correct reassignment.
                'whatsapp': build_whatsapp_payload(invoice),
            }, status=status.HTTP_200_OK)

        except Exception as error:
            print(error)
            return Response({
                'detail': 'Internal Server Error.'
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class SalesInvoiceItemViewSet(ModelViewSet):

    # No DELETE: removing a line here moved no stock and skipped the stock
    # rules (plans/stock-count-fixes.md 4.2). Lines go with an invoice edit.
    http_method_names = ['get', 'post', 'put', 'patch', 'head', 'options']

    filter_backends = [SearchFilter, DjangoFilterBackend]
    filterset_fields = [
        'sales_invoice__id', 'sales_invoice__invoice_number', 'is_deducted',
        'product__name', 'product__base__name', 'track_code', 'unit_price', 'quantity_received'
    ]
    search_fields = [
        'id', 'sales_invoice__id', 'sales_invoice__invoice_number', 'product__name', 'product__base__name', 'track_code', 'quantity_received', 'unit_price', 'discount',
        'extra_fields',
    ]

    def get_queryset(self):
        business = get_active_business(self.request)
        if not business:
            return []

        return (SalesInvoiceItem.objects
                .filter(business_id=business.id, sales_invoice_id=self.kwargs['sales_invoice_pk'])
                .select_related('product__base__unit')
                .prefetch_related('product__base__variants', 'product__base__field_links__field',
                                  'returns'))

    def get_serializer_class(self):
        method = self.request.method

        if self.action == 'return_item':
            return ReturnedItemCreateUpdateSerializer

        if self.action == 'list':
            return SimpleSalesInvoiceItemSerializer

        if method == 'POST':
            return SalesInvoiceItemCreateSerializer

        if method in ('PUT', 'PATCH'):
            return SalesInvoiceItemUpdateSerializer

        return SalesInvoiceItemSerializer

    def get_serializer_context(self):

        business = get_active_business(self.request)
        if not business:
            return {}
        return {
            'business_id': business.id,
            'sales_invoice_id': self.kwargs['sales_invoice_pk'],
            'inventory_id': business.inventory_glance.id
        }

    @action(['POST'], detail=True, url_path='return', url_name='return')
    def return_item(self, request, pk=None, sales_invoice_pk=None):
        if request.method == 'POST':
            business = get_active_business(request)
            if not business:
                return Response({
                    'detail': 'No active business exists. Please contact admin.'
                }, status=status.HTTP_400_BAD_REQUEST)

            # The line of THIS invoice (the queryset is the invoice's lines).
            line = self.get_object()
            # The popup has no cash back (fix plan 6.3): only the Create form.
            data = {key: value for key, value in request.data.items()
                    if key in ('quantity', 'return_date', 'reason', 'is_damaged')}
            serializer = ReturnedItemCreateUpdateSerializer(data=data, context={
                'business_id': business.id,
                'invoice_item_id': line.pk,
                'request': request,
            })
            # Outside the try: a refused return is a 400 that says why, not a
            # 500.
            serializer.is_valid(raise_exception=True)

            try:
                returned_item = serializer.save()

                if not returned_item:
                    return Response({
                        'detail': 'Bad Request.'
                    }, status=status.HTTP_400_BAD_REQUEST)

                return Response({
                    'detail': 'OK'
                }, status=status.HTTP_200_OK)

            except Exception as error:
                print(error)
                return Response({
                    'detail': 'Internal Server Error'
                }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class SalesReceiptsViewSet(ModelViewSet):

    def get_queryset(self):
        return SalesReceipt.objects.filter(sales_invoice_id = self.kwargs['sales_invoice_pk'])
    
    def get_serializer_class(self):
        if self.request.method == 'POST':
            return SalesReceiptCreateSerializer
        
        return PaymentReceiptSerializer
    
    def get_serializer_context(self):
        return {
            # See PurchaseReceiptsViewSet: without request, a payment's image
            # is a host-less path the frontend cannot load.
            'request': self.request,
            "sales_invoice_id": self.kwargs['sales_invoice_pk']
        }


class SalesKPIViewSet(GenericViewSet):

    queryset = []
    serializer_class = None

    # DAILY METRICS
    @action(['GET'], detail=False, url_name='daily-total-sales', url_path='daily-total-sales')
    def daily_total_sales(self, request):
        if request.method == 'GET':

            business = get_active_business(request)
            if not business:
                return Response({
                    'detail': 'No active business exists. Please contact admin.'
                }, status=status.HTTP_400_BAD_REQUEST)

            today = timezone.localdate()
            total_sales = sales_money(business.id, today, today).money
            return Response({
                "total_daily_sales": total_sales
            }, status=status.HTTP_200_OK)

        return Response({
            "detail": "Method not allowed"
        }, status=status.HTTP_405_METHOD_NOT_ALLOWED)

    @action(['GET'], detail=False, url_name='daily-total-sales-invoices', url_path='daily-total-sales-invoices')
    def daily_total_invoices(self, request):
        if request.method == 'GET':

            business = get_active_business(request)
            if not business:
                return Response({
                    'detail': 'No active business exists. Please contact admin.'
                }, status=status.HTTP_400_BAD_REQUEST)

            # Dated on the invoice, not on created_at. total_invoices() went
            # through BaseQuerySet.in_period, which filters created_at over a
            # rolling 24 hours, so an invoice backdated to yesterday was
            # counted today and a late-entered one was counted on the wrong
            # day. invoice_count() filters date_issued and drops cancelled
            # invoices - the same fix daily-total-items and
            # monthly-total-purchase-invoices already carry.
            today = timezone.localdate()
            total_invoices = SalesInvoice.objects.invoice_count(
                business.id, today, today)
            return Response({
                "total_invoices": total_invoices
            }, status=status.HTTP_200_OK)

        return Response({
            "detail": "Method not allowed"
        }, status=status.HTTP_405_METHOD_NOT_ALLOWED)

    @action(['GET'], detail=False, url_name='recent-sales', url_path='recent-sales')
    def recent_sales(self, request):
        business = get_active_business(request)
        if not business:
            return Response({
                'detail': 'No active business exists. Please contact admin.'
            }, status=status.HTTP_400_BAD_REQUEST)

        recent_sales = SalesInvoice.objects.recent_sales(business.id)
        return Response({
            "recent_sales": recent_sales
        }, status=status.HTTP_200_OK)

    @action(methods=['GET'], detail=False, url_name='daily-total-items', url_path='daily-total-items')
    def daily_total_items(self, request):
        if request.method == "GET":
            business = get_active_business(request)
            if not business:
                return Response({
                    'detail': 'No active business exists. Please contact admin.'
                }, status=status.HTTP_400_BAD_REQUEST)

            # Today's calendar day, dated on the invoice.
            #
            # This read total_items_sold(business.id, 1), which was wrong four
            # ways. in_period(1) is a rolling 24 hours against the ITEM's own
            # created_at, so "sold today" meant "typed in since this time
            # yesterday" - every line of a migration counted, and a sale made
            # this morning did not. It also summed gross quantity, so a
            # returned unit still counted as sold, and it counted lines on
            # cancelled invoices.
            #
            # net_items_sold answers the question the card asks: it dates on
            # sales_invoice__date_issued, leaves out cancelled invoices, and
            # subtracts returned_quantity in SQL.
            today = timezone.localdate()
            total_items = SalesInvoiceItem.objects.net_items_sold(
                business.id, today, today)
            return Response({
                "total_items": total_items
            }, status=status.HTTP_200_OK)

        return Response({
            "detail": "Method not allowed"
        }, status=status.HTTP_405_METHOD_NOT_ALLOWED)

    # MONTHLY METRICS
    @action(['GET'], detail=False, url_name='monthly-total-sales', url_path='monthly-total-sales')
    def monthly_total_sales(self, request):

        if request.method == 'GET':

            business = get_active_business(request)
            if not business:
                return Response({
                    'detail': 'No active business exists. Please contact admin.'
                }, status=status.HTTP_400_BAD_REQUEST)

            month_start, month_end = month_bounds()
            total_sales = sales_money(business.id, month_start, month_end).money
            return Response({
                "total_monthly_sales": total_sales
            }, status=status.HTTP_200_OK)

        return Response({
            "detail": "Method not allowed"
        }, status=status.HTTP_405_METHOD_NOT_ALLOWED)

    @action(['GET'], detail=False, url_name='monthly-sales-trend', url_path='monthly-sales-trend')
    def monthly_sales_trend(self, request):

        if request.method == 'GET':

            business = get_active_business(request)
            if not business:
                return Response({
                    'detail': 'No active business exists. Please contact admin.'
                }, status=status.HTTP_400_BAD_REQUEST)

            # Day by day over this month: sales money only (accounts.money).
            month_start, today = month_bounds()
            month_end = month_start.replace(
                day=monthrange(month_start.year, month_start.month)[1])
            by_day = defaultdict(float)
            for day, amount in money_trend_rows(
                    business.id, RECEIVABLE, month_start, month_end):
                by_day[day] += float(amount or 0)
            total_sales = [
                {'day': day.isoformat(),
                 'value': 0.0 if day > today else round(by_day.get(day, 0.0), 2)}
                for day in (month_start + timedelta(days=n)
                            for n in range((month_end - month_start).days + 1))
            ]
            return Response({
                "monthly_sales_trend": total_sales
            }, status=status.HTTP_200_OK)

        return Response({
            "detail": "Method not allowed"
        }, status=status.HTTP_405_METHOD_NOT_ALLOWED)

    @action(['GET'], detail=False, url_name='sales-trend', url_path='sales-trend')
    def sales_trend(self, request):
        """
        Sales invoiced over the dashboard chart's period (owner, 19 Dec 2026),
        the Sales Invoiced card's figure: by hour today, by day for a week or
        a month, by week for a quarter, by month for a year.

        date_issued holds no real time (by_date_then_number), so today's
        hours go by when each invoice was entered; one entered on an earlier
        day is put at the first hour, so the chart still adds up to the card.
        """
        business = get_active_business(request)
        if not business:
            return Response({
                'detail': 'No active business exists. Please contact admin.'
            }, status=status.HTTP_400_BAD_REQUEST)

        period, start, end = period_from_params(
            request.query_params, default='month', allowed=TREND_PERIODS)
        invoices = in_period(
            SalesInvoice.objects.filter(business_id=business.id).exclude(
                status__in=SalesInvoice.CANCELLED_STATUSES + SalesInvoice.DRAFT_STATUSES),
            'date_issued__date', start, end)
        if period == 'today':
            midnight = timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)
            trend = hourly_trend(
                (max(created, midnight), total)
                for created, total in invoices.values_list('created_at', 'total'))
        else:
            trend = daily_trend(
                invoices.values_list('date_issued', 'total'), period, start, end)
        return Response({
            'trend': trend,
            'period': period_payload(period, start, end),
        }, status=status.HTTP_200_OK)

    # YEARLY METRICS

    # ALL TIME METRICS

    @action(['GET'], detail=False, url_name='average-order-value', url_path='average-order-value')
    def avg_order_value(self, request):
        if request.method == 'GET':
            business = get_active_business(request)

            if not business:
                return Response({
                    'detail': 'No active business exists. Please contact admin.'
                }, status=status.HTTP_400_BAD_REQUEST)

            avg_order_value = SalesInvoice.objects.average_order_value(
                business.id)
            return Response({
                "avg_order_value": avg_order_value
            }, status=status.HTTP_200_OK)

        return Response({
            "detail": "Method not allowed"
        }, status=status.HTTP_405_METHOD_NOT_ALLOWED)


class ReturnedItemsViewSet(PeriodFilterMixin, ModelViewSet):

    filter_backends = [SearchFilter, DjangoFilterBackend]
    filterset_class = ReturnedItemFilter
    # By the return's own product and customer, so returns with no invoice
    # are found too (fix plan 6.2).
    search_fields = [
        'id', 'invoice_item__sales_invoice__id', 'invoice_item__sales_invoice__invoice_number',
        'product__name', 'product__base__name', 'customer__person__name', 'reason',
    ]

    def get_queryset(self):
        business = get_active_business(self.request)
        if not business:
            return []

        return (ReturnedItem.objects.filter(business_id=business.id)
                .select_related('product__base__unit', 'customer__person', 'money_entry',
                                'invoice_item__sales_invoice__customer__person',
                                'invoice_item__product__base__unit')
                .prefetch_related('invoice_item__returns', 'product__base__variants',
                                  'product__base__field_links__field',
                                  'invoice_item__product__base__variants',
                                  'invoice_item__product__base__field_links__field')
                .order_by('-return_date', '-id'))

    # The month a return happened (fix plan 6.1): its return date.
    period_lookup = 'return_date__date'

    @action(['GET'], detail=False, url_path='summary', url_name='summary')
    def summary(self, request):
        business = get_active_business(request)
        if not business:
            return Response({
                'detail': 'No active business exists. Please contact admin.'
            }, status=status.HTTP_400_BAD_REQUEST)

        period, start, end = period_from_params(request.query_params)
        figures = self.filter_queryset(self.get_queryset()).aggregate(
            count=Count('id'), quantity=Sum('quantity'))
        return Response({
            'returned_items': figures['count'],
            'returned_quantity': figures['quantity'] or 0,
            'filtered': is_filtered(request),
            'period': period_payload(period, start, end),
        }, status=status.HTTP_200_OK)

    def get_serializer_class(self):
        if self.request.method in ('POST', 'PUT', 'PATCH'):
            return ReturnedItemCreateUpdateSerializer
        return ReturnedItemSerializer

    def get_serializer_context(self):
        business = get_active_business(self.request)
        if not business:
            return {}
        return {
            'business_id': business.id,
            'request': self.request,
        }

    @action(['POST'], detail=False, url_path='bulk-delete', url_name='bulk-delete')
    def bulk_delete(self, request):
        ids = request.data.get('returned_item_ids', [])
        business = get_active_business(request)
        if not ids or not business:
            return Response({
                'detail': 'Bad Request.'
            }, status=status.HTTP_400_BAD_REQUEST)
        # Only the active business's, and their stock moves back
        # (sales/deletes.py, plans/stock-count-fixes.md Phase B).
        return stock_delete_response(delete_returns, business.id, ids, request)

    @action(['POST'], detail=False, url_path='delete-preview', url_name='delete-preview')
    def delete_preview(self, request):
        """What deleting these returns does to stock, for the warning."""
        ids = request.data.get('returned_item_ids', [])
        business = get_active_business(request)
        if not ids or not business:
            return Response({
                'detail': 'Bad Request.'
            }, status=status.HTTP_400_BAD_REQUEST)
        return Response(preview_returns(business.id, ids), status=status.HTTP_200_OK)

    def destroy(self, request, *args, **kwargs):
        business = get_active_business(request)
        if not business:
            return Response({
                'detail': 'No active business exists. Please contact admin.'
            }, status=status.HTTP_400_BAD_REQUEST)
        instance = self.get_object()
        return stock_delete_response(delete_returns, business.id, [instance.pk], request, status.HTTP_204_NO_CONTENT)

    @action(['POST'], detail=True, url_path='sales-invoice-return', url_name='sales-invoice-return')
    def sales_invoice_return(self, request, pk=None):
        try:
            instance: ReturnedItem = self.get_object()

            if instance.is_returned:
                return Response({
                    "detail": "Item already returned"
                }, status=status.HTTP_400_BAD_REQUEST)

            invoice_item: SalesInvoiceItem = instance.invoice_item
            if invoice_item is None:
                return Response({
                    "detail": "This return has no invoice to add it back to."
                }, status=status.HTTP_400_BAD_REQUEST)

            instance.return_type = 'to_invoice'

            with transaction.atomic():
                instance.save()
                if instance.lowers_invoice:
                    # The old rule: the invoice total rises again.
                    invoice_item.returned_quantity -= instance.quantity
                    invoice_item.save(update_fields=['returned_quantity'])
                # A newer return just stops counting (owner, 4 Dec): its khaata
                # Credit and its revenue drop out, and its units can be
                # returned again. The invoice total never moved. Any cash given
                # back stays, as money that moved.

            return Response({
                "detail": "OK"
            }, status=status.HTTP_200_OK)
        except Exception as error:
            print(error)
            return Response({
                "detail": "Internal Server Error"
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    # Implement properly, discussed with GPT in MarketPro 04. Search Keyword: You adjust quantities.
    @action(['POST'], detail=True, url_path='inventory-return', url_name='inventory-return')
    def inventory_return(self, request, pk=None):
        try:
            instance: ReturnedItem = self.get_object()

            if instance.is_returned:
                return Response({
                    "detail": "Item already returned"
                }, status=status.HTTP_400_BAD_REQUEST)

            instance.return_type = 'to_inventory'

            # Recorded on or before the product's stock count: the counted
            # figure already has it back (sales/stock_rule.py).
            if not return_applies(instance):
                instance.save()
                return Response({"detail": "OK"}, status=status.HTTP_200_OK)

            inventory_item = InventoryItem.objects.filter(
                business_id=instance.business_id, product_id=instance.product_id).first()
            if inventory_item is None:
                return Response({
                    "detail": "This product has no stock row to restock."
                }, status=status.HTTP_400_BAD_REQUEST)
            inventory_item.quantity += instance.quantity
            inventory_item.quantity_on_hand += instance.quantity

            with transaction.atomic():
                instance.save()
                inventory_item.save()

            return Response({
                "detail": "OK"
            }, status=status.HTTP_200_OK)
        except Exception as error:
            print(error)
            return Response({
                "detail": "Internal Server Error"
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class ReturnedItemsKPIViewSet(GenericViewSet):

    serializer_class = None

    @action(['GET'], detail=False, url_name='total-returned-items', url_path='total-returned-items')
    def total_returned_items(self, request):
        if request.method == 'GET':
            business = get_active_business(request)

            if not business:
                return Response({
                    'detail': 'No active business exists. Please contact admin.'
                }, status=status.HTTP_400_BAD_REQUEST)

            total_returned_items = ReturnedItem.objects.total_returned_items(
                business.id)
            return Response({
                "total_returned_items": total_returned_items
            }, status=status.HTTP_200_OK)

        return Response({
            "detail": "Method not allowed"
        }, status=status.HTTP_405_METHOD_NOT_ALLOWED)


class PurchaseQuotationViewSet(ModelViewSet):

    filter_backends = [SearchFilter, DjangoFilterBackend]
    filterset_class = PurchaseQuotationFilter
    # 'status' and 'created_at' are out: an icontains on one-letter codes and
    # on a timestamp matched almost everything. Status is a filter instead.
    search_fields = [
        'id', 'quotation_no', 'notes', 'items__product__name',
        'items__product__base__name', 'items__supplier__person__name',
    ]

    def get_queryset(self):

        business = get_active_business(self.request)
        return (PurchaseQuotation.objects.filter(business_id=business.id)
                .select_related('created_by')
                .prefetch_related('items__supplier', 'items__product__base__unit',
                                  'items__product__base__variants',
                                  'items__product__base__field_links__field'))

    def get_serializer_class(self):

        if self.action == 'create_quotation_and_items':
            return PurchaseQuotationAndItemsCreateSerializer

        if self.request.method == 'POST':
            return PurchaseQuotationCreateSerializer

        return PurchaseQuotationSerializer

    def get_serializer_context(self):

        business = get_active_business(self.request)
        if not business:
            return {}

        return {
            'business_id': business.id,
            'user_id': self.request.user.id
        }

    @action(['POST'], detail=False, url_path='bulk-delete', url_name='bulk-delete')
    def bulk_delete(self, request):
        purchase_quotation_ids = request.data.get('purchase_quotation_ids', [])
        if not purchase_quotation_ids:
            return Response({
                'detail': 'Bad Request.'
            }, status=status.HTTP_400_BAD_REQUEST)

        try:
            PurchaseQuotation.objects.filter(
                id__in=purchase_quotation_ids).delete()
            return Response({
                'detail': 'Success.'
            }, status=status.HTTP_200_OK)

        except Exception as error:
            print(error)
            return Response({
                'detail': 'Internal Server Error.'
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(['POST'], detail=False, url_path='create-with-items', url_name='create-with-items')
    def create_quotation_and_items(self, request):
        if request.method == 'POST':
            try:
                business = get_active_business(request)
                if not business:
                    return Response({
                        'detail': 'No active business exists. Please contact admin.'
                    }, status=status.HTTP_400_BAD_REQUEST)

                serializer = PurchaseQuotationAndItemsCreateSerializer(data=request.data, context={
                    'business_id': business.id,
                    'user_id': self.request.user.id,
                })
                serializer.is_valid(raise_exception=True)
                quotation = serializer.save()

                if not quotation:
                    return Response({
                        'detail': 'Bad Request.'
                    }, status=status.HTTP_400_BAD_REQUEST)

                res_serializer = PurchaseQuotationSerializer(quotation)
                return Response(res_serializer.data, status=status.HTTP_201_CREATED)

            except Exception as error:
                print(error)
                return Response({
                    'detail': 'Internal Server Error.'
                }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(['POST'], detail=True, url_path='update-with-items', url_name='update-with-items')
    def update_quotation_with_items(self, request, pk=None):
        try:
            business = get_active_business(request)
            if not business:
                return Response({
                    'detail': 'No active business exists. Please contact admin.'
                }, status=status.HTTP_400_BAD_REQUEST)

            instance = self.get_object()
            if not instance:
                return Response({
                    'detail': 'Not Found.'
                }, status=status.HTTP_404_NOT_FOUND)

            serializer = PurchaseQuotationAndItemsUpdateSerializer(
                instance, data=request.data, 
                context={
                'business_id': business.id,
            })
            serializer.is_valid(raise_exception=True)
            sales_invoice = serializer.save()

            if not sales_invoice:
                return Response({
                    'detail': 'Bad Request.'
                }, status=status.HTTP_400_BAD_REQUEST)

            res_serializer = SalesInvoiceSerializer(sales_invoice)
            return Response(res_serializer.data, status=status.HTTP_200_OK)

        except Exception as error:
            print(error)
            return Response({
                'detail': 'Internal Server Error.'
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class PurchaseQuotationItemViewSet(ModelViewSet):
    filter_backends = [SearchFilter, DjangoFilterBackend]
    # These were a copy of the sales invoice items' (sales_invoice__...),
    # parked in a string; these are the quotation item's own.
    filterset_fields = ['supplier', 'is_fulfilled', 'product']
    search_fields = [
        'id', 'product__name', 'product__base__name', 'supplier__person__name', 'track_code', 'notes',
    ]

    def get_queryset(self):
        return PurchaseQuotationItem.objects.filter(purchase_quotation_id=self.kwargs['purchase_quotation_pk'])

    def get_serializer_class(self):
        method = self.request.method

        if self.action == 'list':
            return SimplePurchaseQuotationItemSerializer

        if method in ('POST', 'PUT', 'PATCH'):
            return PurchaseQuotationItemCreateUpdateSerializer

        return PurchaseQuotationItemSerializer

    def get_serializer_context(self):

        business = get_active_business(self.request)
        if not business:
            return {}
        return {
            'business_id': business.id,
            'purchase_quotation_id': self.kwargs['purchase_quotation_pk'],
        }

    @action(methods=['GET'], detail=True, url_path='toggle-fulfillment', url_name='toggle-fulfillment')
    def toggle_fulfillment(self, request, purchase_quotation_pk=None, pk=None):

        try:
            object = self.get_object()
            object.is_fulfilled = not object.is_fulfilled
            object.save()

            return Response({
                "detail": "OK"
            }, status=status.HTTP_200_OK)
        except Exception as error:
            print(error)
            return Response({
                "detail": "Internal Server Error"
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class InvoiceImageViewSet(ModelViewSet):
    """
    The photos on one invoice: list them, upload one, delete one.

    Base class for the two nested routes below. Which invoice is read from the
    URL and scoped to the active business - not taken from the payload - so a
    photo cannot be attached to another business's invoice by sending its id.

    DRF's default parsers already accept multipart, so no parser_classes are
    needed for the upload.
    """

    serializer_class = InvoiceImageSerializer

    # Set by the two subclasses: the FK column on InvoiceImage, and the URL
    # kwarg the nested router supplies.
    invoice_field = None
    url_kwarg = None
    invoice_model = None

    def get_invoice(self):
        """The parent invoice, or None if it is not this business's."""
        business = get_active_business(self.request)
        if not business:
            return None
        return self.invoice_model.objects.filter(
            id=self.kwargs[self.url_kwarg], business_id=business.id
        ).first()

    def get_queryset(self):
        invoice = self.get_invoice()
        if not invoice:
            return InvoiceImage.objects.none()
        return InvoiceImage.objects.filter(**{self.invoice_field: invoice.id})

    def get_serializer_context(self):
        # request is what turns the stored path into an absolute URL. A context
        # without it replaces DRF's default and every image comes back as a
        # bare /media/... path the frontend cannot load.
        return {'request': self.request}

    def create(self, request, *args, **kwargs):
        invoice = self.get_invoice()
        if not invoice:
            return Response({'detail': 'Not Found.'},
                            status=status.HTTP_404_NOT_FOUND)

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            serializer.save(**{
                self.invoice_field: invoice,
                'uploaded_by': request.user,
            })
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        except Exception as error:
            print(error)
            return Response({'detail': 'Internal Server Error.'},
                            status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    def perform_destroy(self, instance):
        # The file goes with the row. Django stopped deleting files on
        # delete() in 1.3, so an untouched default leaves the storage filling
        # up with photos no invoice references any more.
        stored = instance.image
        instance.delete()
        if stored:
            stored.delete(save=False)


class SalesInvoiceImageViewSet(InvoiceImageViewSet):

    invoice_field = 'sales_invoice'
    url_kwarg = 'sales_invoice_pk'
    invoice_model = SalesInvoice


class PurchaseInvoiceImageViewSet(InvoiceImageViewSet):

    invoice_field = 'purchase_invoice'
    url_kwarg = 'purchase_invoice_pk'
    invoice_model = PurchaseInvoice
