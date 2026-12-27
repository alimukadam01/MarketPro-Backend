from django.db import transaction as db_transaction
from django.utils import timezone
from django.utils.dateparse import parse_date
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.filters import SearchFilter
from rest_framework.response import Response
from rest_framework.viewsets import ModelViewSet

from accounts.settlement import attach_settlement
from audit.helpers import audited_update
from inventory import costing
from inventory.models import InventoryItem
from root.moments import moved_moment, new_moment
from root.periods import PeriodFilterMixin, period_from_params, period_payload
from root.utils import get_active_business
from sales.filters import filter_by_payment_status
from accounts.models import PartyPayment
from sales.serializers import PaymentReceiptSerializer
from sales.views import SettledInvoiceViewMixin

from .costing import preview as cost_preview
from .deletion import JobDeleteError, delete_job, delete_preview as job_delete_preview
from .models import (
    Job, ServiceInvoice, ServicePurchaseInvoice, ServicePurchaseLine, ServicePurchaseReceipt, WorkerRate,
)
from .permissions import HasServicesAccess
from .serializers import (
    JobSerializer, JobWriteSerializer, ServicePurchaseInvoiceSerializer,
    ServicePurchaseInvoiceWriteSerializer, ServicePurchaseReceiptCreateSerializer,
    SimpleServicePurchaseInvoiceSerializer, WorkerRateCreateSerializer, WorkerRateSerializer,
    stock_row_payload,
)

NO_BUSINESS = {'detail': 'No active business exists. Please contact admin.'}


class BusinessContextMixin:

    def get_serializer_context(self):
        context = super().get_serializer_context()
        business = get_active_business(self.request)
        if business:
            context.update(business_id=business.id, user_id=self.request.user.id)
        return context


# ── jobs ──────────────────────────────────────────────────────────────────────

class JobViewSet(BusinessContextMixin, ModelViewSet):
    permission_classes = [HasServicesAccess]
    filter_backends = [SearchFilter, DjangoFilterBackend]
    filterset_fields = ['is_active', 'unit']
    search_fields = ['id', 'name', 'description', 'unit__name']

    def get_queryset(self):
        business = get_active_business(self.request)
        if not business:
            return Job.objects.none()
        return Job.objects.filter(business_id=business.id).select_related('unit')

    def get_serializer_class(self):
        if self.request.method in ('POST', 'PUT', 'PATCH'):
            return JobWriteSerializer
        return JobSerializer

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        job = serializer.save()
        return Response(JobSerializer(job).data, status=status.HTTP_201_CREATED)

    def update(self, request, *args, **kwargs):
        partial = kwargs.pop('partial', False)
        serializer = self.get_serializer(self.get_object(), data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        job = serializer.save()
        return Response(JobSerializer(job).data, status=status.HTTP_200_OK)

    def destroy(self, request, *args, **kwargs):
        """Deletes the job with its rates and its invoice lines. On invoices it
        needs {"confirm_name": "<the job's name>"}; the screen shows
        delete-preview first."""
        business = get_active_business(request)
        if not business:
            return Response(NO_BUSINESS, status=status.HTTP_400_BAD_REQUEST)
        job = self.get_object()
        confirm = request.data.get('confirm_name') or request.query_params.get('confirm_name')
        try:
            rows = delete_job(job, confirm)
        except JobDeleteError as error:
            return Response({'detail': str(error)}, status=status.HTTP_400_BAD_REQUEST)
        rebuild_now(business.id, rows)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(['GET'], detail=True, url_path='delete-preview', url_name='delete-preview')
    def delete_preview(self, request, pk=None):
        """What deleting this job removes, for the confirmation."""
        if not get_active_business(request):
            return Response(NO_BUSINESS, status=status.HTTP_400_BAD_REQUEST)
        try:
            return Response(job_delete_preview(self.get_object()), status=status.HTTP_200_OK)
        except Exception as error:
            print(error)
            return Response({'detail': 'Internal Server Error.'},
                            status=status.HTTP_500_INTERNAL_SERVER_ERROR)


# ── worker rates ──────────────────────────────────────────────────────────────

class WorkerRateViewSet(BusinessContextMixin, ModelViewSet):
    """Added and listed, never edited: a new rate is a new row (P7). A rate
    typed by mistake can be deleted."""

    permission_classes = [HasServicesAccess]
    http_method_names = ['get', 'post', 'delete', 'head', 'options']
    filter_backends = [DjangoFilterBackend]
    filterset_fields = ['job', 'worker']

    def get_queryset(self):
        business = get_active_business(self.request)
        if not business:
            return WorkerRate.objects.none()
        return (WorkerRate.objects.filter(business_id=business.id)
                .select_related('job__unit', 'worker__person', 'created_by'))

    def get_serializer_class(self):
        if self.request.method == 'POST':
            return WorkerRateCreateSerializer
        return WorkerRateSerializer

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        rate = serializer.save()
        return Response(WorkerRateSerializer(rate).data, status=status.HTTP_201_CREATED)

    @action(['GET'], detail=False, url_path='rate-on', url_name='rate-on')
    def rate_on(self, request):
        """The rate in force for ?worker=&job= on ?date= (today without one),
        which the line's rate is filled with. {"rate": null} when none."""
        business = get_active_business(request)
        if not business:
            return Response(NO_BUSINESS, status=status.HTTP_400_BAD_REQUEST)
        params = request.query_params
        if not params.get('worker') or not params.get('job'):
            return Response({'detail': 'Bad Request.'}, status=status.HTTP_400_BAD_REQUEST)
        day = parse_date(params.get('date') or '') or timezone.localdate()
        found = self.get_queryset().in_force(params['worker'], params['job'], day)
        return Response({
            'rate': found.rate if found else None,
            'effective_from': found.effective_from.isoformat() if found else None,
        }, status=status.HTTP_200_OK)


# ── service invoices purchased ────────────────────────────────────────────────

def rebuild_now(business_id, inventory_item_ids):
    """
    Work these stock rows' costs out before the response is written, so the
    invoice that comes back already says what each line added. (A purchase
    leaves it to the end of the request; the screen reloads it anyway.)
    """
    ids = {pk for pk in inventory_item_ids if pk}
    if not ids:
        return
    products = InventoryItem.objects.filter(pk__in=ids).values_list('product_id', flat=True)
    costing.rebuild({(business_id, product_id) for product_id in products})


class ServicePurchaseInvoiceViewSet(BusinessContextMixin, PeriodFilterMixin, SettledInvoiceViewMixin,
                                    ModelViewSet):
    """
    list() and settlement/ come from SettledInvoiceViewMixin, as for purchase
    invoices, so the payments dialog works the same on both.
    """

    permission_classes = [HasServicesAccess]
    filter_backends = [SearchFilter, DjangoFilterBackend]
    # status is filtered in filter_queryset: Overdue is never stored.
    filterset_fields = {
        'worker': ['exact'],
        'lines__job': ['exact'],
        'date_issued': ['date__gte', 'date__lte'],
        'date_due': ['gte', 'lte'],
    }
    search_fields = ['id', 'invoice_number', 'worker__person__name', 'notes',
                     'lines__job__name', 'total']
    period_lookup = 'date_issued__date'

    def get_queryset(self):
        business = get_active_business(self.request)
        if not business:
            return ServicePurchaseInvoice.objects.none()
        return (ServicePurchaseInvoice.objects.filter(business_id=business.id)
                .select_related('worker__person')
                .prefetch_related('payment_receipts__transaction_record', 'lines__job__unit',
                                  'lines__inventory_item__product__base')
                .distinct())

    def filter_queryset(self, queryset):
        queryset = super().filter_queryset(queryset)
        queryset = self._filter_status(queryset, self.request.query_params.get('status'))
        payment_status = self.request.query_params.get('payment_status')
        if payment_status in ('P', 'PP', 'PEN'):
            queryset = filter_by_payment_status(queryset, payment_status)
        return queryset

    @staticmethod
    def _filter_status(queryset, value):
        """As the sales list's (sales/filters.py): Overdue is a Completed
        invoice unpaid past its due date, so it is worked out, and Completed
        leaves those out."""
        if value in (ServiceInvoice.DRAFT, ServiceInvoice.CANCELLED):
            return queryset.filter(status=value)
        if value not in (ServiceInvoice.COMPLETED, ServiceInvoice.OVERDUE):
            return queryset
        candidates = list(queryset.filter(
            status=ServiceInvoice.COMPLETED, date_due__lt=timezone.localdate()))
        attach_settlement(candidates)
        overdue = [invoice.id for invoice in candidates if invoice.is_overdue]
        if value == ServiceInvoice.OVERDUE:
            return queryset.filter(id__in=overdue)
        return queryset.filter(status=ServiceInvoice.COMPLETED).exclude(id__in=overdue)

    def get_serializer_class(self):
        if self.action == 'list':
            return SimpleServicePurchaseInvoiceSerializer
        if self.request.method in ('POST', 'PUT', 'PATCH'):
            return ServicePurchaseInvoiceWriteSerializer
        return ServicePurchaseInvoiceSerializer

    @staticmethod
    def _refund_rows(invoice):
        # A service invoice paid past its total keeps the excess on the
        # worker's khaata, as credit for the next one: no automatic refunds
        # in Phase I.
        return PartyPayment.objects.none()

    def _respond(self, invoice, code):
        invoice = self.get_queryset().get(pk=invoice.pk)
        return Response(ServicePurchaseInvoiceSerializer(
            invoice, context=self.get_serializer_context()).data, status=code)

    def create(self, request, *args, **kwargs):
        business = get_active_business(request)
        if not business:
            return Response(NO_BUSINESS, status=status.HTTP_400_BAD_REQUEST)
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        invoice = serializer.save()
        rebuild_now(business.id, invoice.lines.values_list('inventory_item_id', flat=True))
        return self._respond(invoice, status.HTTP_201_CREATED)

    def update(self, request, *args, **kwargs):
        business = get_active_business(request)
        if not business:
            return Response(NO_BUSINESS, status=status.HTTP_400_BAD_REQUEST)
        invoice = self.get_object()
        # The rows its lines named before: an edit can take the cost off them.
        before = set(invoice.lines.values_list('inventory_item_id', flat=True))
        serializer = self.get_serializer(invoice, data=request.data)
        serializer.is_valid(raise_exception=True)
        invoice = serializer.save()
        after = set(invoice.lines.values_list('inventory_item_id', flat=True))
        rebuild_now(business.id, before | after)
        return self._respond(invoice, status.HTTP_200_OK)

    def partial_update(self, request, *args, **kwargs):
        return Response({'detail': 'Send the whole invoice.'},
                        status=status.HTTP_405_METHOD_NOT_ALLOWED)

    def destroy(self, request, *args, **kwargs):
        invoice = self.get_object()
        # The stock rows are rebuilt by the delete signal (services/signals.py)
        # once the request is done.
        invoice.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    def _set_cancelled(self, request, cancel):
        business = get_active_business(request)
        if not business:
            return Response(NO_BUSINESS, status=status.HTTP_400_BAD_REQUEST)
        invoice = self.get_object()
        is_cancelled = invoice.status in ServiceInvoice.CANCELLED_STATUSES
        if cancel and is_cancelled:
            return Response({'detail': 'This invoice is already cancelled.'},
                            status=status.HTTP_400_BAD_REQUEST)
        if not cancel and not is_cancelled:
            return Response({'detail': 'This invoice is not cancelled.'},
                            status=status.HTTP_400_BAD_REQUEST)
        with db_transaction.atomic():
            # Reinstating goes back to Draft first, so the status can be
            # derived from the invoice again.
            invoice.status = ServiceInvoice.CANCELLED if cancel else ServiceInvoice.DRAFT
            audited_update(ServicePurchaseInvoice.objects.filter(pk=invoice.pk), status=invoice.status)
            if not cancel:
                invoice.refresh_status()
        # A cancelled invoice adds no cost: its stock rows are worked out again.
        rebuild_now(business.id, invoice.lines.values_list('inventory_item_id', flat=True))
        return self._respond(invoice, status.HTTP_200_OK)

    @action(['POST'], detail=True, url_path='cancel', url_name='cancel')
    def cancel(self, request, pk=None):
        """Cancel the invoice: the one status a person sets. It leaves the
        worker's khaata and takes its cost off stock."""
        return self._set_cancelled(request, cancel=True)

    @action(['POST'], detail=True, url_path='uncancel', url_name='uncancel')
    def uncancel(self, request, pk=None):
        """Reinstate a cancelled invoice: its status is derived again."""
        return self._set_cancelled(request, cancel=False)

    @action(['POST'], detail=False, url_path='bulk-delete', url_name='bulk-delete')
    def bulk_delete(self, request):
        ids = request.data.get('invoice_ids', [])
        business = get_active_business(request)
        if not ids or not business:
            return Response({'detail': 'Bad Request.'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            with db_transaction.atomic():
                for invoice in ServicePurchaseInvoice.objects.filter(
                        business_id=business.id, id__in=ids):
                    invoice.delete()
            return Response({'detail': 'Success.'}, status=status.HTTP_200_OK)
        except Exception as error:
            print(error)
            return Response({'detail': 'Internal Server Error.'},
                            status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(['POST'], detail=False, url_path='delete-preview', url_name='delete-preview')
    def delete_preview(self, request):
        """The stock rows whose cost changes when these invoices go, for the
        confirmation: each with what the invoices added to it."""
        ids = request.data.get('invoice_ids', [])
        business = get_active_business(request)
        if not ids or not business:
            return Response({'detail': 'Bad Request.'}, status=status.HTTP_400_BAD_REQUEST)
        rows = {}
        lines = (ServicePurchaseLine.objects
                 .filter(invoice__business_id=business.id, invoice_id__in=ids,
                         inventory_item__isnull=False)
                 .select_related('inventory_item__product__base'))
        for line in lines:
            row = rows.setdefault(line.inventory_item_id, {
                **stock_row_payload(line.inventory_item), 'cost_added': 0})
            row['cost_added'] += line.cost_added or 0
        return Response({'stock_rows': list(rows.values())}, status=status.HTTP_200_OK)

    @action(['GET'], detail=False, url_path='summary', url_name='summary')
    def summary(self, request):
        """
        The list's cards, from the rows the table shows (its search, filters
        and period): the Completed invoices' total, and what is still to pay on
        them once the khaata has settled what it can. Completed includes
        Overdue.
        """
        business = get_active_business(request)
        if not business:
            return Response(NO_BUSINESS, status=status.HTTP_400_BAD_REQUEST)
        period, start, end = period_from_params(request.query_params)
        final = [invoice for invoice in self.filter_queryset(self.get_queryset())
                 if invoice.status == ServiceInvoice.COMPLETED]
        attach_settlement(final)
        return Response({
            'total': round(sum(invoice.total or 0 for invoice in final)),
            'invoices': len(final),
            'pending_payment': round(sum(
                max((invoice.total or 0) - invoice.amount_paid, 0) for invoice in final)),
            'period': period_payload(period, start, end),
        }, status=status.HTTP_200_OK)

    @action(['GET'], detail=False, url_path='cost-preview', url_name='cost-preview')
    def cost_preview(self, request):
        """
        What a line's cost would do to its stock row on the invoice date:
        ?inventory_item=&date=&amount=, and ?invoice= when editing one.
        {in_stock, average_before, average_after, applies}.
        """
        business = get_active_business(request)
        if not business:
            return Response(NO_BUSINESS, status=status.HTTP_400_BAD_REQUEST)
        params = request.query_params
        item = InventoryItem.objects.filter(
            pk=params.get('inventory_item'), business_id=business.id).first()
        if item is None:
            return Response({'detail': 'Not Found'}, status=status.HTTP_404_NOT_FOUND)
        try:
            amount = float(params.get('amount') or 0)
        except ValueError:
            return Response({'detail': 'Bad Request.'}, status=status.HTTP_400_BAD_REQUEST)
        day = parse_date(params.get('date') or '') or timezone.localdate()
        invoice = None
        if params.get('invoice'):
            invoice = ServicePurchaseInvoice.objects.filter(
                pk=params['invoice'], business_id=business.id).first()
        # The time the invoice would get on that day (root/moments.py).
        moment = moved_moment(day, invoice.date_issued) if invoice else new_moment(day)
        result = cost_preview(item, moment, amount, invoice.pk if invoice else None)
        result['date'] = day.isoformat()
        return Response(result, status=status.HTTP_200_OK)


class ServicePurchaseReceiptViewSet(ModelViewSet):
    """The payments on one service invoice, as a purchase invoice's."""

    permission_classes = [HasServicesAccess]
    http_method_names = ['get', 'post', 'delete', 'head', 'options']

    def _invoice(self):
        business = get_active_business(self.request)
        if not business:
            return None
        return ServicePurchaseInvoice.objects.filter(
            pk=self.kwargs['service_purchase_invoice_pk'], business_id=business.id).first()

    def get_queryset(self):
        invoice = self._invoice()
        if invoice is None:
            return ServicePurchaseReceipt.objects.none()
        return invoice.payment_receipts.select_related('transaction_record__account')

    def get_serializer_class(self):
        if self.request.method == 'POST':
            return ServicePurchaseReceiptCreateSerializer
        return PaymentReceiptSerializer

    def get_serializer_context(self):
        return {
            # request turns a payment's image into an absolute URL
            # (PurchaseReceiptsViewSet says why).
            'request': self.request,
            'invoice_id': self.kwargs['service_purchase_invoice_pk'],
        }

    def create(self, request, *args, **kwargs):
        if self._invoice() is None:
            return Response({'detail': 'Not Found'}, status=status.HTTP_404_NOT_FOUND)
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        receipt = serializer.save()
        return Response(PaymentReceiptSerializer(
            receipt, context=self.get_serializer_context()).data, status=status.HTTP_201_CREATED)
