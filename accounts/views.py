from django.db import transaction as db_transaction
from django.db.models import Q, Sum
from django.utils import timezone
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.filters import SearchFilter
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.viewsets import GenericViewSet, ModelViewSet

from root.models import Customer, Expense, Person, Supplier
from root.periods import (
    PERIODS, PeriodFilterMixin, daily_trend, hourly_trend, in_period, is_filtered,
    period_from_params, period_payload,
)
from root.utils import get_active_business, whatsapp_number
from sales.models import PurchaseReceipt, SalesInvoice, SalesReceipt
from sales.utils import stop_charge_expenses, sync_charge_expenses
from .filters import TransactionFilter
from .khaata.sources import role_side
from .khaata.types import TYPES
from .loans import with_repayments
from .models import MoneyAccount, OpeningNet, PartyOpeningBalance, PartyPayment, Transaction
from .payments import (
    other_side_advance, record_party_payment, resolve_party,
    settleable_items as party_settleable_items,
)
from .permissions import HasAccountingAccess
from .settlement import settle_person
from .set_offs import (
    SetOffError, delete_set_off, record_set_off, set_off_group, update_set_off,
)
from .serializers import (
    MoneyAccountCreateSerializer, MoneyAccountSerializer,
    MoneyAccountUpdateSerializer, PartyOpeningBalanceSerializer,
    RecordPartyPaymentSerializer, SimpleMoneyAccountSerializer,
    SimpleTransactionSerializer, TransactionCreateSerializer,
    TransactionSerializer, TransactionUpdateSerializer,
)
from .utils import (
    daily_summary, day_book, has_accounting_access, month_bounds,
    opening_balance_remaining, parse_date, party_ledger, payables, person_ledger,
    previous_month_bounds, profit_estimate, receivables,
    uncleared_opening_balances,
)
from audit.helpers import audited_update


NO_BUSINESS = {'detail': 'No active business exists. Please contact admin.'}
NO_ACCESS = {'detail': 'You do not have access to accounting.'}


class MoneyAccountViewSet(ModelViewSet):

    permission_classes = [IsAuthenticated, HasAccountingAccess]
    filter_backends = [SearchFilter, DjangoFilterBackend]
    filterset_fields = ['type', 'is_active']
    search_fields = ['id', 'name', 'type']

    def get_queryset(self):
        business = get_active_business(self.request)
        if not business:
            return MoneyAccount.objects.none()
        queryset = MoneyAccount.objects.filter(
            business_id=business.id).order_by('-is_default', 'name')
        if self.action == 'list':
            queryset = queryset.with_balance()
        return queryset

    def get_serializer_class(self):
        method = self.request.method
        if self.action == 'list':
            return SimpleMoneyAccountSerializer
        if method == 'POST':
            return MoneyAccountCreateSerializer
        if method in ('PUT', 'PATCH'):
            return MoneyAccountUpdateSerializer
        return MoneyAccountSerializer

    def get_serializer_context(self):
        business = get_active_business(self.request)
        if not business:
            return {}
        return {'business_id': business.id}

    def destroy(self, request, *args, **kwargs):
        try:
            instance = self.get_object()
            if instance.is_system:
                return Response(
                    {'detail': 'The account the business was created with cannot be deleted.'},
                    status=status.HTTP_400_BAD_REQUEST
                )
            if instance.has_transactions():
                return Response(
                    {'detail': 'Account carries transactions. Deactivate it instead.'},
                    status=status.HTTP_400_BAD_REQUEST
                )
            instance.delete()
            return Response({'detail': 'Success.'}, status=status.HTTP_200_OK)
        except Exception as error:
            print(error)
            return Response(
                {'detail': 'Internal Server Error.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

    @action(['POST'], detail=True, url_path='toggle-active', url_name='toggle-active')
    def toggle_active(self, request, pk=None):
        business = get_active_business(request)
        if not business:
            return Response(NO_BUSINESS, status=status.HTTP_400_BAD_REQUEST)
        if not has_accounting_access(request, business):
            return Response(NO_ACCESS, status=status.HTTP_403_FORBIDDEN)

        try:
            instance = self.get_object()

            if instance.is_active and instance.is_system:
                return Response(
                    {'detail': 'The account the business was created with cannot be deactivated.'},
                    status=status.HTTP_400_BAD_REQUEST
                )

            with db_transaction.atomic():
                instance.is_active = not instance.is_active
                fields = ['is_active']

                # Deactivating the default hands the role back to the account
                # the business was created with.
                if not instance.is_active and instance.is_default:
                    instance.is_default = False
                    fields.append('is_default')
                    audited_update(MoneyAccount.objects.filter(
                        id=MoneyAccount.objects.system_account_id(business.id)
                    ), is_default=True)

                instance.save(update_fields=fields)

            return Response(
                {'detail': 'OK', 'is_active': instance.is_active},
                status=status.HTTP_200_OK
            )
        except Exception as error:
            print(error)
            return Response(
                {'detail': 'Internal Server Error.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

    @action(['POST'], detail=True, url_path='set-default', url_name='set-default')
    def set_default(self, request, pk=None):
        business = get_active_business(request)
        if not business:
            return Response(NO_BUSINESS, status=status.HTTP_400_BAD_REQUEST)
        if not has_accounting_access(request, business):
            return Response(NO_ACCESS, status=status.HTTP_403_FORBIDDEN)

        try:
            instance = self.get_object()

            if not instance.is_active:
                return Response(
                    {'detail': 'A deactivated account cannot be the default.'},
                    status=status.HTTP_400_BAD_REQUEST
                )

            # Exactly one default at a time.
            with db_transaction.atomic():
                audited_update(MoneyAccount.objects.filter(
                    business_id=business.id, is_default=True
                ).exclude(id=instance.id), is_default=False)

                if not instance.is_default:
                    instance.is_default = True
                    instance.save(update_fields=['is_default'])

            return Response({'detail': 'OK'}, status=status.HTTP_200_OK)
        except Exception as error:
            print(error)
            return Response(
                {'detail': 'Internal Server Error.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

    @action(['POST'], detail=False, url_path='bulk-delete', url_name='bulk-delete')
    def bulk_delete(self, request):
        business = get_active_business(request)
        if not business:
            return Response(NO_BUSINESS, status=status.HTTP_400_BAD_REQUEST)

        account_ids = request.data.get('account_ids', [])
        if not account_ids:
            return Response(
                {'detail': 'Bad Request.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            accounts = MoneyAccount.objects.filter(
                id__in=account_ids, business_id=business.id)

            for account in accounts:
                if account.is_system:
                    return Response(
                        {'detail': 'The account the business was created with cannot be deleted.'},
                        status=status.HTTP_400_BAD_REQUEST
                    )
                if account.has_transactions():
                    return Response(
                        {'detail': 'One or more accounts carry transactions. Deactivate them instead.'},
                        status=status.HTTP_400_BAD_REQUEST
                    )

            accounts.delete()
            return Response({'detail': 'Success.'}, status=status.HTTP_200_OK)
        except Exception as error:
            print(error)
            return Response(
                {'detail': 'Internal Server Error.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )


class TransactionViewSet(PeriodFilterMixin, ModelViewSet):

    # HasAccountingAccess answers the module gate with a 403. It is listed
    # beside IsAuthenticated because permission_classes replaces the default
    # rather than adding to it.
    permission_classes = [IsAuthenticated, HasAccountingAccess]
    filter_backends = [SearchFilter, DjangoFilterBackend]
    filterset_class = TransactionFilter
    search_fields = ['id', 'reference', 'notes', 'type', 'amount']

    def get_queryset(self):
        business = get_active_business(self.request)
        if not business:
            # none(), never []: DjangoFilterBackend reads queryset.model, and a
            # list has none, which turned every no-access retrieve into a 500.
            return Transaction.objects.none()
        # Explicitly ordered. Without an order_by the database is free to
        # return rows in any order it likes, which is what made the list jump
        # around. `date` is the day the money moved and is backdatable, so it
        # leads; `created_at` is a DateTimeField with microsecond precision, so
        # it breaks same-day ties by the order things were actually entered.
        return Transaction.objects.filter(
            business_id=business.id
        ).select_related('account', 'transfer_account').order_by(
            '-date', '-created_at', '-id')

    # The page's period switch narrows the table on the day the money moved.
    period_lookup = 'date'

    @action(['GET'], detail=False, url_path='summary', url_name='summary')
    def summary(self, request):
        """
        Money in and money out across the rows the table shows - its search,
        its filters and the period. Cleared money only, as on every cash
        figure; a transfer between the shop's own accounts is neither. A cash
        adjustment is signed, and counts as in or out by its sign, as in the
        Book of Business (owner, 19 Dec 2026).
        """
        business = get_active_business(request)
        if not business:
            return Response({
                'detail': 'No active business exists. Please contact admin.'
            }, status=status.HTTP_400_BAD_REQUEST)

        period, start, end = period_from_params(request.query_params)
        cleared = self.filter_queryset(self.get_queryset()).cleared()
        adjustments = cleared.filter(type='cash_adjustment')

        def total(rows):
            return rows.aggregate(total=Sum('amount'))['total'] or 0

        money_in = (total(cleared.filter(type__in=Transaction.IN_TYPES))
                    + total(adjustments.filter(amount__gt=0)))
        money_out = (total(cleared.filter(type__in=Transaction.OUT_TYPES))
                     - total(adjustments.filter(amount__lt=0)))
        return Response({
            'money_in': round(money_in),
            'money_out': round(money_out),
            'filtered': is_filtered(request),
            'period': period_payload(period, start, end),
        }, status=status.HTTP_200_OK)

    def get_serializer_class(self):
        method = self.request.method
        if self.action == 'list':
            return SimpleTransactionSerializer
        if method == 'POST':
            return TransactionCreateSerializer
        if method in ('PUT', 'PATCH'):
            return TransactionUpdateSerializer
        return TransactionSerializer

    def get_serializer_context(self):
        business = get_active_business(self.request)
        if not business:
            return {'request': self.request}
        return {
            # request is what ImageField needs to build an absolute URL; the
            # old context replaced DRF's default and dropped it, so every
            # image came back as a bare /media/... path.
            'request': self.request,
            'business_id': business.id,
            'user_id': self.request.user.id,
        }

    def create(self, request, *args, **kwargs):
        """
        Overridden for two reasons.

        The business guard moves here, so a missing business is a 400 instead
        of a KeyError inside the serializer, which used to surface as a 500.

        And the response is rendered with the READ serializer. The create
        serializer's field list is write-only, so DRF's stock create() answered
        201 with no id and no is_source_linked - the client could not tell a
        real write from the phantom 201 this module used to return, nor whether
        the saved row had become source-linked.
        """
        business = get_active_business(request)
        if not business:
            return Response(NO_BUSINESS, status=status.HTTP_400_BAD_REQUEST)

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        instance = serializer.save()

        return Response(
            TransactionSerializer(
                instance, context=self.get_serializer_context()).data,
            status=status.HTTP_201_CREATED,
        )

    @action(['POST'], detail=False, url_path='record-payment',
            url_name='record-payment')
    def record_payment(self, request):
        """
        One amount, any ticked invoices, one atomic write; what they do not
        take goes on account.

        Lives here rather than on CustomerViewSet because recording a payment
        is accounting: this viewset already carries HasAccountingAccess, while
        the party viewsets are gated on the customers/suppliers module, which
        is the wrong permission for moving money.

        Responds with the list of transactions actually written. A response
        body that is not the written rows is exactly how the phantom 201 used
        to hide.
        """
        business = get_active_business(request)
        if not business:
            return Response(NO_BUSINESS, status=status.HTTP_400_BAD_REQUEST)

        context = self.get_serializer_context()
        serializer = RecordPartyPaymentSerializer(
            data=request.data, context=context)
        serializer.is_valid(raise_exception=True)

        created = record_party_payment(
            business_id=business.id,
            user_id=request.user.id,
            party=serializer.validated_data['party'],
            party_id=serializer.validated_data['party_id'],
            amount=serializer.validated_data['amount'],
            item_ids=serializer.validated_data['items'],
            money_details=serializer.money_details(),
            context=context,
            order=serializer.validated_data['order'],
            person=serializer.validated_data['person'],
        )

        return Response(
            TransactionSerializer(created, many=True, context=context).data,
            status=status.HTTP_201_CREATED,
        )

    # ── Set-offs (register #20, R25-R28) ─────────────────────────────────────

    def _set_off_payload(self, halves):
        receivable, payable = halves
        return {
            'group': str(receivable.payment_group),
            'reference': receivable.set_off_reference,
            'person': {'id': receivable.party_payment.person_id,
                       'name': receivable.party_payment.person.name},
            'amount': receivable.amount,
            'date': receivable.date.isoformat(),
            'notes': receivable.notes,
            'transactions': [receivable.id, payable.id],
        }

    @action(['POST'], detail=False, url_path='set-off', url_name='set-off')
    def set_off(self, request):
        """
        {"person_id", "amount", "date", "notes"?}: settles the same amount off
        both sides of one person, oldest first, moving no money.
        """
        business = get_active_business(request)
        if not business:
            return Response(NO_BUSINESS, status=status.HTTP_400_BAD_REQUEST)
        person = Person.objects.filter(
            pk=request.data.get('person_id'), business_id=business.id).first()
        if person is None:
            return Response({'detail': 'Not Found'}, status=status.HTTP_404_NOT_FOUND)
        when = parse_date(request.data.get('date'))
        try:
            amount = int(request.data.get('amount') or 0)
        except (TypeError, ValueError):
            amount = 0
        if when is None:
            return Response({'date': ['A date is required.']}, status=status.HTTP_400_BAD_REQUEST)
        try:
            halves = record_set_off(business.id, request.user.id, person, amount,
                                    when, request.data.get('notes'))
        except SetOffError as error:
            return Response({'detail': str(error)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(self._set_off_payload(halves), status=status.HTTP_201_CREATED)

    @action(['GET', 'PATCH', 'DELETE'], detail=False,
            url_path=r'set-off/(?P<group>[0-9a-fA-F-]{32,36})', url_name='set-off-detail')
    def set_off_detail(self, request, group=None):
        """One set-off by its group: read it, change it, or delete both halves."""
        business = get_active_business(request)
        if not business:
            return Response(NO_BUSINESS, status=status.HTTP_400_BAD_REQUEST)
        try:
            if request.method == 'DELETE':
                delete_set_off(business.id, group)
                return Response({'detail': 'Success.'}, status=status.HTTP_200_OK)
            if request.method == 'PATCH':
                amount = request.data.get('amount')
                halves = update_set_off(
                    business.id, group,
                    amount=int(amount) if amount not in (None, '') else None,
                    date=parse_date(request.data.get('date')),
                    notes=request.data.get('notes'))
            else:
                halves = set_off_group(business.id, group)
                if not halves:
                    return Response({'detail': 'Not Found'}, status=status.HTTP_404_NOT_FOUND)
        except SetOffError as error:
            code = (status.HTTP_404_NOT_FOUND if 'not found' in str(error).lower()
                    else status.HTTP_400_BAD_REQUEST)
            return Response({'detail': str(error)}, status=code)
        except (TypeError, ValueError):
            return Response({'detail': 'Bad Request.'}, status=status.HTTP_400_BAD_REQUEST)
        return Response(self._set_off_payload(halves), status=status.HTTP_200_OK)

    @staticmethod
    def _with_payment_group(transactions, business_id):
        """
        Widen a selection to every sibling in the same payment_group.

        A payment allocated across several items is ONE payment that happens
        to be stored as several transactions. Deleting or clearing one of them
        on its own would leave the rest as a half-recorded payment, which is
        not a state the books should be able to reach.
        """
        groups = {txn.payment_group
                  for txn in transactions if txn.payment_group}
        ids = [txn.id for txn in transactions]

        if not groups:
            return transactions

        return (
            Transaction.objects
            .filter(Q(id__in=ids) | Q(payment_group__in=groups),
                    business_id=business_id)
            .select_related('sales_receipt', 'purchase_receipt', 'expense')
        )

    @staticmethod
    def _charge_expenses(transactions):
        """
        The invoice extra-charge expenses among these transactions. Deleting
        one marks its charge as kept by the shopkeeper instead of deleting it
        outright, which the invoice's next rebuild would undo
        (sales.utils.stop_charge_expenses).
        """
        return [txn.expense for txn in transactions
                if txn.expense_id and txn.expense.sales_invoice_id]

    @classmethod
    def _delete_with_sources(cls, transactions):
        """
        Deleting a source-backed transaction deletes the record that owns it.

        Deleting the receipt is the correct accounting outcome: an invoice's
        paid amount and payment status derive from its receipts, so removing
        one frees that share of the invoice again. The transaction goes with it
        through the FK's CASCADE.
        """
        charges = cls._charge_expenses(transactions)
        stop_charge_expenses(charges)
        charge_ids = {expense.id for expense in charges}
        for txn in transactions:
            if txn.expense_id in charge_ids:
                continue
            source = (txn.sales_receipt
                      or txn.purchase_receipt
                      or txn.expense)
            if source is not None:
                source.delete()
            else:
                txn.delete()

    def destroy(self, request, *args, **kwargs):
        """
        This used to refuse with "delete the source payment or expense
        instead", which made sense when source-linked only meant "recorded on
        the invoice screen". A sale payment, purchase payment or expense can
        now be recorded here too, so refusing left the user unable to remove a
        row from the screen that created it.
        """
        try:
            instance = self.get_object()
            members = self._with_payment_group(
                [instance], instance.business_id)
            # K6: a loan takes its recoveries / repayments with it.
            members = with_repayments(members, instance.business_id)

            with db_transaction.atomic():
                self._delete_with_sources(members)

            return Response({'detail': 'Success.'}, status=status.HTTP_200_OK)
        except Exception as error:
            print(error)
            return Response(
                {'detail': 'Internal Server Error.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

    @action(['GET'], detail=False, url_path='pending-cheques', url_name='pending-cheques')
    def pending_cheques(self, request):
        business = get_active_business(request)
        if not business:
            return Response(NO_BUSINESS, status=status.HTTP_400_BAD_REQUEST)
        if not has_accounting_access(request, business):
            return Response(NO_ACCESS, status=status.HTTP_403_FORBIDDEN)

        try:
            # Grouped: one row per physical cheque, so an allocated payment
            # is cleared once rather than once per item it settled.
            cheques = Transaction.objects.pending_cheques_grouped(business.id)
            serializer = SimpleTransactionSerializer(cheques, many=True)
            return Response(serializer.data, status=status.HTTP_200_OK)
        except Exception as error:
            print(error)
            return Response(
                {'detail': 'Internal Server Error.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

    @action(['POST'], detail=True, url_path='mark-cleared', url_name='mark-cleared')
    def mark_cleared(self, request, pk=None):
        return self._set_status(request, 'C')

    @action(['POST'], detail=True, url_path='mark-bounced', url_name='mark-bounced')
    def mark_bounced(self, request, pk=None):
        return self._set_status(request, 'B')

    def _set_status(self, request, new_status):
        """
        Clearing or bouncing applies to the CHEQUE, not to one transaction.

        A cheque allocated across several items is stored as one transaction
        per item, all sharing a payment_group. The user clears the physical
        cheque, so every leg of it moves together - otherwise two of three
        invoices would show paid from a single cheque, which is not a real
        state.

        Nothing downstream needs unwinding, because no figure is stored:
        amount_paid skips receipts whose transaction is not 'C',
        party_effect_totals filters status='C', and LIVE_RECEIPT excludes 'B'.
        So clearing settles every item at once and a bounce releases them all.
        """
        business = get_active_business(request)
        if not business:
            return Response(NO_BUSINESS, status=status.HTTP_400_BAD_REQUEST)
        if not has_accounting_access(request, business):
            return Response(NO_ACCESS, status=status.HTTP_403_FORBIDDEN)

        try:
            instance = self.get_object()

            # BUG-014: this used to write the status with no checks at all, so
            # a cash expense could be "bounced" and have its money silently
            # returned to the account, on a row that pending_cheques does not
            # even list. Only a cheque clears or bounces, and only a pending
            # cheque clears.
            if instance.payment_method != 'cheque':
                return Response(
                    {'detail': 'Only a cheque can be cleared or bounced.'},
                    status=status.HTTP_400_BAD_REQUEST)

            if instance.status == new_status:
                return Response(
                    {'detail': f'This cheque is already {new_status}.'},
                    status=status.HTTP_400_BAD_REQUEST)

            if new_status == 'C' and instance.status != 'PEN':
                return Response(
                    {'detail': 'Only a pending cheque can be cleared.'},
                    status=status.HTTP_400_BAD_REQUEST)

            with db_transaction.atomic():
                if instance.payment_group:
                    group = Transaction.objects.filter(
                        payment_group=instance.payment_group,
                        business_id=business.id,
                    )
                    updated = audited_update(group, status=new_status)
                    # A bounce can change which account an invoice's extra
                    # charges leave from. The single-transaction branch below
                    # resyncs through its save signal; a queryset update sends
                    # none, so the group's invoices are resynced here.
                    for invoice in SalesInvoice.objects.filter(
                            payment_receipts__transaction_record__in=group).distinct():
                        sync_charge_expenses(invoice)
                else:
                    instance.status = new_status
                    instance.save(update_fields=['status'])
                    updated = 1

            return Response(
                {'detail': 'OK', 'status': new_status, 'updated': updated},
                status=status.HTTP_200_OK
            )
        except Exception as error:
            print(error)
            return Response(
                {'detail': 'Internal Server Error.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

    @action(['POST'], detail=False, url_path='delete-preview', url_name='delete-preview')
    def delete_preview(self, request):
        """
        The loans deleting this selection would take, each with the
        recoveries or repayments that go with it (K6), for the warning shown
        first (owner, 19 Dec 2026). Worked out as the delete does; changes
        nothing.
        """
        business = get_active_business(request)
        if not business:
            return Response(NO_BUSINESS, status=status.HTTP_400_BAD_REQUEST)

        transaction_ids = request.data.get('transaction_ids', [])
        if not transaction_ids:
            return Response({'detail': 'Bad Request.'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            selected = Transaction.objects.filter(
                id__in=transaction_ids, business_id=business.id)
            members = self._with_payment_group(selected, business.id)
            loans = [txn for txn in members if txn.type in Transaction.LOAN_REPAID_BY]
            repayments = {}
            for row in (PartyPayment.objects
                        .filter(business_id=business.id, loan_id__in=[loan.id for loan in loans])
                        .select_related('transaction')
                        .order_by('transaction__date', 'transaction__created_at')):
                repayments.setdefault(row.loan_id, []).append(row.transaction)

            def row_of(txn):
                return {'id': txn.id, 'type': txn.type, 'amount': txn.amount,
                        'date': txn.date.isoformat(), 'reference': txn.reference,
                        'status': txn.status}

            def on_account(loan):
                # Paid off it by ordinary payments, which stay when it goes.
                person_id = getattr(getattr(loan, 'party_payment', None), 'person_id', None)
                if person_id is None:
                    return 0
                khaata = settle_person(business.id, TYPES[loan.type].side, person_id)
                return round(sum(amount for _, debt, amount in khaata.matches
                                 if debt.kind == loan.type and debt.id == loan.id))

            with_them = {txn.id for found in repayments.values() for txn in found}
            loan_ids = {loan.id for loan in loans}
            return Response({
                'loans': [{
                    **row_of(loan),
                    'person': getattr(getattr(getattr(loan, 'party_payment', None),
                                              'person', None), 'name', None),
                    'repayments': [row_of(txn) for txn in repayments.get(loan.id, [])],
                    'on_account': on_account(loan),
                } for loan in loans],
                # The rest of the selection, deleted as before.
                'others': len({txn.id for txn in members} - loan_ids - with_them),
            }, status=status.HTTP_200_OK)
        except Exception as error:
            print(error)
            return Response(
                {'detail': 'Internal Server Error.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

    @action(['POST'], detail=False, url_path='bulk-delete', url_name='bulk-delete')
    def bulk_delete(self, request):
        business = get_active_business(request)
        if not business:
            return Response(NO_BUSINESS, status=status.HTTP_400_BAD_REQUEST)

        transaction_ids = request.data.get('transaction_ids', [])
        if not transaction_ids:
            return Response(
                {'detail': 'Bad Request.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            # This used to filter source-linked rows OUT and still answer
            # "Success", so selecting a sale payment or an expense deleted
            # nothing while the UI reported it had worked. Each one now takes
            # its owning record with it, exactly as destroy() does.
            selected = Transaction.objects.filter(
                id__in=transaction_ids, business_id=business.id
            ).select_related('sales_receipt', 'purchase_receipt', 'expense')

            # Selecting one leg of an allocated payment removes all of it.
            transactions = self._with_payment_group(selected, business.id)
            # K6: a loan takes its recoveries / repayments with it.
            transactions = with_repayments(transactions, business.id)

            charges = self._charge_expenses(transactions)
            charge_ids = {expense.id for expense in charges}
            plain, receipts, purchases, expenses = [], [], [], []
            for txn in transactions:
                if txn.expense_id in charge_ids:
                    continue
                if txn.sales_receipt_id:
                    receipts.append(txn.sales_receipt_id)
                elif txn.purchase_receipt_id:
                    purchases.append(txn.purchase_receipt_id)
                elif txn.expense_id:
                    expenses.append(txn.expense_id)
                else:
                    plain.append(txn.id)

            deleted = (len(plain) + len(receipts) + len(purchases)
                       + len(expenses) + len(charges))

            with db_transaction.atomic():
                stop_charge_expenses(charges)
                # Deleting a source cascades to its transaction.
                SalesReceipt.objects.filter(id__in=receipts).delete()
                PurchaseReceipt.objects.filter(id__in=purchases).delete()
                Expense.objects.filter(id__in=expenses).delete()
                Transaction.objects.filter(id__in=plain).delete()

            # The count is what lets the caller tell a real delete from a
            # selection that matched nothing.
            return Response({'detail': 'Success.', 'deleted': deleted},
                            status=status.HTTP_200_OK)
        except Exception as error:
            print(error)
            return Response(
                {'detail': 'Internal Server Error.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )


class PartyOpeningBalanceViewSet(ModelViewSet):

    permission_classes = [IsAuthenticated, HasAccountingAccess]
    serializer_class = PartyOpeningBalanceSerializer
    filter_backends = [SearchFilter, DjangoFilterBackend]
    filterset_fields = ['person', 'side']
    search_fields = ['id', 'amount']

    def get_queryset(self):
        business = get_active_business(self.request)
        if not business:
            return PartyOpeningBalance.objects.none()
        return PartyOpeningBalance.objects.filter(
            business_id=business.id).order_by('-created_at')

    def get_serializer_context(self):
        business = get_active_business(self.request)
        if not business:
            return {}
        return {'business_id': business.id}


class AccountingKPIViewSet(GenericViewSet):

    queryset = []
    serializer_class = None

    def _guard(self, request):
        """
        Returns (business, error_response). Exactly one of the two is None.
        """
        business = get_active_business(request)
        if not business:
            return None, Response(
                NO_BUSINESS, status=status.HTTP_400_BAD_REQUEST)
        if not has_accounting_access(request, business):
            return None, Response(NO_ACCESS, status=status.HTTP_403_FORBIDDEN)
        return business, None

    @action(['GET'], detail=False, url_path='cash-in-hand', url_name='cash-in-hand')
    def cash_in_hand(self, request):
        business, guard_error = self._guard(request)
        if guard_error:
            return guard_error

        as_of = parse_date(request.query_params.get('as_of'))
        try:
            data = MoneyAccount.objects.cash_in_hand(business.id, as_of)
            return Response({'cash_in_hand': data}, status=status.HTTP_200_OK)
        except Exception as error:
            print(error)
            return Response(
                {'detail': 'Internal Server Error.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

    @action(['GET'], detail=False, url_path='receivables', url_name='receivables')
    def receivables(self, request):
        business, guard_error = self._guard(request)
        if guard_error:
            return guard_error

        try:
            return Response(
                {'receivables': receivables(business.id)},
                status=status.HTTP_200_OK
            )
        except Exception as error:
            print(error)
            return Response(
                {'detail': 'Internal Server Error.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

    @action(['GET'], detail=False, url_path='payables', url_name='payables')
    def payables(self, request):
        business, guard_error = self._guard(request)
        if guard_error:
            return guard_error

        try:
            return Response(
                {'payables': payables(business.id)},
                status=status.HTTP_200_OK
            )
        except Exception as error:
            print(error)
            return Response(
                {'detail': 'Internal Server Error.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

    @action(['GET'], detail=False, url_path='opening-balances',
            url_name='opening-balances')
    def opening_balances(self, request):
        """
        People still carrying an unsettled opening balance, with what is left
        on it. ?side=payable (default) or ?side=receivable.

        Separate from payables/receivables on purpose: those are the whole
        relationship including invoices, while an on-account payment settles
        only the balance brought across from the paper khaata.
        """
        business, guard_error = self._guard(request)
        if guard_error:
            return guard_error

        params = request.query_params
        side = params.get('side', 'payable')
        if side not in ('receivable', 'payable'):
            return Response({'detail': 'Bad Request.'},
                            status=status.HTTP_400_BAD_REQUEST)

        try:
            return Response(
                {'opening_balances': uncleared_opening_balances(
                    business.id, side)},
                status=status.HTTP_200_OK
            )
        except Exception as error:
            print(error)
            return Response(
                {'detail': 'Internal Server Error.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

    @action(['GET'], detail=False, url_path='settleable-items',
            url_name='settleable-items')
    def settleable_items(self, request):
        """
        The invoices one party's money could be named against, oldest first,
        and their opening balance. ?customer_id= or ?supplier_id=.

        The opening balance is not an item: the on-account part of a payment
        settles it first. Its `room` is what on-account money can still reach
        on it with pending cheques held back, which the payment dialog uses to
        tell what will settle dues from what will stay as credit.

        `room` here is authoritative - it comes from the same invoice_room()
        the write path validates against, so the dialog can never offer more
        than the server will accept. The client must not compute it: the
        frontend's own `invoicePending` subtracts amount_paid, which excludes
        pending cheques, and would offer money the server then refuses.
        """
        business, guard_error = self._guard(request)
        if guard_error:
            return guard_error

        # ?person_id=&direction=in|out also works for someone without the
        # role on that side: nothing to tick, but the money still goes on
        # account as a person payment.
        params = request.query_params
        person = None
        if params.get('person_id') and params.get('direction') in ('in', 'out'):
            from root.people import role_of
            person = Person.objects.filter(
                pk=params['person_id'], business_id=business.id).first()
            if person is None:
                return Response({'detail': 'Not Found'},
                                status=status.HTTP_404_NOT_FOUND)
            party = 'customer' if params['direction'] == 'in' else 'supplier'
            role = role_of(person, party)
            party_id = role.id if role else None
        else:
            party, party_id = resolve_party(
                business.id,
                customer_id=params.get('customer_id'),
                supplier_id=params.get('supplier_id'),
            )
            if not party:
                return Response({'detail': 'Not Found'},
                                status=status.HTTP_404_NOT_FOUND)
            Role = Customer if party == 'customer' else Supplier
            person = Role.objects.select_related('person').get(pk=party_id).person

        try:
            # The opening balance is the person's, on the payment's side,
            # whatever roles they hold.
            side = role_side(party)
            opening, settled, remaining = opening_balance_remaining(
                business.id, side, person.id)
            _, _, room = opening_balance_remaining(
                business.id, side, person.id, include_pending=True)

            # as_of_date rides along: the party page needs the STORED date, not
            # today. Without it the form fell back to today's date, so the card
            # misreported when the balance was taken and re-saving silently
            # moved it forward.
            row = OpeningNet.of(
                PartyOpeningBalance.objects
                .filter(business_id=business.id, person_id=person.id).on_side(side))

            return Response({
                'items': (party_settleable_items(business.id, party, party_id)
                          if party_id is not None else []),
                'opening_balance': {
                    'amount': opening,
                    'settled': settled,
                    'remaining': remaining,
                    'room': room,
                    'as_of_date': row.as_of_date.isoformat() if row else None,
                },
                # All this side still owes, loans and notes included, and the
                # other side's advance: what the payment settles, and what it
                # then brings back, for the dialog's preview.
                'owed': max(round(settle_person(business.id, side, person.id).balance), 0),
                'advance': {'room': other_side_advance(business.id, party, person)},
                'has_role': party_id is not None,
            }, status=status.HTTP_200_OK)
        except Exception as error:
            print(error)
            return Response(
                {'detail': 'Internal Server Error.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

    @action(['GET'], detail=False, url_path='party-ledger', url_name='party-ledger')
    def party_ledger(self, request):
        business, guard_error = self._guard(request)
        if guard_error:
            return guard_error

        customer_id = request.query_params.get('customer_id')
        supplier_id = request.query_params.get('supplier_id')
        person_id = request.query_params.get('person_id')

        if person_id:
            return self._person_ledger(request, business, person_id)

        if not customer_id and not supplier_id:
            return Response(
                {'detail': 'Bad Request.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            customer = supplier = None
            if customer_id:
                customer = Customer.objects.filter(
                    id=customer_id, business_id=business.id).first()
            else:
                supplier = Supplier.objects.filter(
                    id=supplier_id, business_id=business.id).first()

            if not customer and not supplier:
                return Response(
                    {'detail': 'Not Found'}, status=status.HTTP_404_NOT_FOUND)

            ledger = party_ledger(
                business.id,
                customer=customer,
                supplier=supplier,
                date_from=parse_date(request.query_params.get('date_from')),
                date_to=parse_date(request.query_params.get('date_to')),
            )
            party = customer or supplier
            ledger['party'] = {
                'id': party.id,
                'name': party.name,
                'phone': party.phone,
                # Numbers are stored as they are dialled locally, which no
                # wa.me link can use. Normalised here so the rule lives in
                # one place.
                'whatsapp': whatsapp_number(party.phone),
                'is_customer': bool(customer),
            }
            return Response({'party_ledger': ledger}, status=status.HTTP_200_OK)
        except Exception as error:
            print(error)
            return Response(
                {'detail': 'Internal Server Error.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

    def _person_ledger(self, request, business, person_id):
        """
        ?person_id=&side=both|receivable|payable (register #25, R24): one
        side with one running balance, or both sides with one each.
        """
        side = request.query_params.get('side') or 'both'
        if side not in ('both', 'receivable', 'payable'):
            return Response({'detail': 'Bad Request.'}, status=status.HTTP_400_BAD_REQUEST)
        person = Person.objects.filter(pk=person_id, business_id=business.id).first()
        if person is None:
            return Response({'detail': 'Not Found'}, status=status.HTTP_404_NOT_FOUND)
        try:
            ledger = person_ledger(
                business.id, person, side,
                date_from=parse_date(request.query_params.get('date_from')),
                date_to=parse_date(request.query_params.get('date_to')),
            )
            ledger['side'] = side
            ledger['party'] = {
                'id': person.id,
                'person_id': person.id,
                'name': person.name,
                'phone': person.phone,
                'whatsapp': whatsapp_number(person.phone),
            }
            return Response({'party_ledger': ledger}, status=status.HTTP_200_OK)
        except Exception as error:
            print(error)
            return Response(
                {'detail': 'Internal Server Error.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

    @action(['GET'], detail=False, url_path='day-book', url_name='day-book')
    def day_book(self, request):
        business, guard_error = self._guard(request)
        if guard_error:
            return guard_error

        day, date_to = self._book_range(request)
        try:
            return Response(
                {'day_book': day_book(business.id, day, date_to)},
                status=status.HTTP_200_OK
            )
        except Exception as error:
            print(error)
            return Response(
                {'detail': 'Internal Server Error.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

    @action(['GET'], detail=False, url_path='daily-summary', url_name='daily-summary')
    def daily_summary(self, request):
        business, guard_error = self._guard(request)
        if guard_error:
            return guard_error

        day, date_to = self._book_range(request)
        try:
            return Response(
                {'daily_summary': daily_summary(business.id, day, date_to)},
                status=status.HTTP_200_OK
            )
        except Exception as error:
            print(error)
            return Response(
                {'detail': 'Internal Server Error.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

    # The Book of Business periods: a book always has a first day, so there
    # is no 'all'.
    BOOK_PERIODS = ('today', 'week', 'month', 'quarter', 'year', 'custom')

    def _book_range(self, request):
        """(first day, last day) for the day book and its summary.

        ?date= is the old single-day form and still works. ?period= (with
        ?date_from= / ?date_to= for custom) is the Book of Business.
        """
        params = request.query_params
        if params.get('period') or params.get('date_from'):
            _, start, end = period_from_params(
                params, default='today', allowed=self.BOOK_PERIODS)
            return start, end
        day = parse_date(params.get('date'), timezone.localdate())
        return day, day

    @action(['GET'], detail=False, url_path='profit-estimate', url_name='profit-estimate')
    def profit_estimate(self, request):
        business, guard_error = self._guard(request)
        if guard_error:
            return guard_error

        try:
            this_from, this_to = month_bounds()
            prev_from, prev_to = previous_month_bounds()
            figures = {
                'this_month': profit_estimate(
                    business.id, this_from, this_to),
                'previous_month': profit_estimate(
                    business.id, prev_from, prev_to),
                'is_estimate': True,
            }
            # The Ledgers card has a period switch; it asks with ?period=.
            if request.query_params.get('period'):
                period, start, end = period_from_params(
                    request.query_params, default='month',
                    allowed=('today', 'week', 'month', 'quarter', 'year'))
                figures['selected'] = profit_estimate(business.id, start, end)
                figures['period'] = period_payload(period, start, end)
            return Response(
                {
                    'profit_estimate': figures
                },
                status=status.HTTP_200_OK
            )
        except Exception as error:
            print(error)
            return Response(
                {'detail': 'Internal Server Error.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

    @action(['GET'], detail=False, url_path='cash-trend', url_name='cash-trend')
    def cash_trend(self, request):
        """
        Net cash movement over the Accounting page's period (?period=, every
        one the page offers, custom and all time included): money in less
        money out, cleared money only. Today by hour; week and month by day;
        quarter by week; year by month; custom and all time as
        root.periods.trend_buckets cuts them.
        """
        business, guard_error = self._guard(request)
        if guard_error:
            return guard_error

        period, start, end = period_from_params(
            request.query_params, default='month', allowed=PERIODS)
        if period == 'all':
            # From the first day there is anything, by month.
            first = (Transaction.objects.for_business(business.id).cleared()
                     .order_by('date').values_list('date', flat=True).first())
            end = timezone.localdate()
            start = min(first, end) if first else end
        if period == 'today':
            trend = hourly_trend(Transaction.objects.cash_movement(
                business.id, start, end, by='created_at'))
        else:
            trend = daily_trend(Transaction.objects.cash_movement(business.id, start, end),
                                period, start, end)
        return Response({
            'trend': trend,
            'period': period_payload(period, start, end),
        }, status=status.HTTP_200_OK)

    # Superseded by cash-trend, which follows the page's period. Kept for
    # one release for any page still asking; nothing in this frontend does.
    @action(['GET'], detail=False, url_path='monthly-cash-trend', url_name='monthly-cash-trend')
    def monthly_cash_trend(self, request):
        business, guard_error = self._guard(request)
        if guard_error:
            return guard_error

        try:
            return Response(
                {
                    'monthly_cash_trend':
                        Transaction.objects.monthly_cash_trend(business.id)
                },
                status=status.HTTP_200_OK
            )
        except Exception as error:
            print(error)
            return Response(
                {'detail': 'Internal Server Error.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )
