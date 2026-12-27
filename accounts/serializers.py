import json

from django.db import transaction as db_transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import serializers

from core.serializers import SimpleUserSerializer
from root.models import Customer, Expense, Person, Supplier
from root.serializers import SimpleCustomerSerializer, SimpleSupplierSerializer
# accounts -> sales only. accounts/utils.py and accounts/signals.py already
# import sales, and nothing under sales/ imports accounts, so there is no
# cycle. Adding a sales -> accounts import would break startup here first.
from sales.models import (
    PurchaseInvoice, PurchaseReceipt, SalesInvoice, SalesReceipt
)
from sales.utils import apply_money_details, invoice_room, payment_date_error
from .khaata.sources import role_on
from .khaata.types import TYPES
from .loans import (
    LOAN_TYPES, ON_ACCOUNT as LOAN_ON_ACCOUNT, REPAYMENT_LABEL, REPAYMENT_TYPES,
    loan_edit_error, move_repayments, repaid_on, repayment_error,
)
from .models import (
    MoneyAccount, PartyOpeningBalance, PartyPayment, Transaction
)
# payments.py imports TransactionCreateSerializer lazily, inside the function
# that needs it, so this direction is safe.
from .payments import INVOICE, LOAN, allocate, settleable_items
from .settlement import settlement_for_transaction

# Pool credit: the types whose `settles` list means something.
SETTLING_TYPES = Transaction.khaata_types(effect='settles')


def role_label(txn_type, person):
    """
    The role foreign keys a person-named PartyPayment carries. A person
    payment keeps the person's role on its side, when they have one, so a
    Role column can show it later (plan, schema); the khaata reads only the
    person. Loans and set-offs name only the person.
    """
    from root.people import role_of

    label = {'customer': None, 'supplier': None}
    if txn_type in Transaction.PERSON_PAYMENT_TYPES:
        for kind in role_on(TYPES[txn_type].side):
            # PartyPayment has a link for these two roles only; a worker
            # is reached through the person.
            if kind in label:
                label[kind] = role_of(person, kind)
    return label


# ── MoneyAccount ──────────────────────────────────────────────────────────────

class SystemAccountMixin(serializers.Serializer):
    """
    Flags the account the business was created with. The lookup is cached per
    serializer instance so a list does not repeat it for every row.

    A Serializer, so DRF collects the field below. As a plain mixin it was
    never declared: 'is_system' in Meta.fields fell through to the model
    property, which looks the system account up again for every row.
    """

    is_system = serializers.SerializerMethodField()

    def get_is_system(self, account):
        if not hasattr(self, '_system_account_id'):
            self._system_account_id = MoneyAccount.objects.system_account_id(
                account.business_id)
        return account.id == self._system_account_id


class SimpleMoneyAccountSerializer(SystemAccountMixin, serializers.ModelSerializer):

    balance = serializers.SerializerMethodField()

    class Meta:
        model = MoneyAccount
        fields = [
            'id', 'name', 'type', 'opening_balance',
            'is_default', 'is_active', 'is_system', 'balance',
        ]

    def get_balance(self, account):
        # The list annotates every balance in its one query.
        if hasattr(account, 'balance_value'):
            return account.balance_value
        return account.balance()


class MoneyAccountSerializer(SystemAccountMixin, serializers.ModelSerializer):

    business = serializers.PrimaryKeyRelatedField(read_only=True)
    balance = serializers.SerializerMethodField()
    has_transactions = serializers.SerializerMethodField()

    class Meta:
        model = MoneyAccount
        fields = [
            'id', 'business', 'name', 'type', 'opening_balance',
            'opening_date', 'is_default', 'is_active', 'is_system', 'balance',
            'has_transactions', 'created_at', 'updated_at',
        ]

    def get_balance(self, account):
        return account.balance()

    def get_has_transactions(self, account):
        return account.has_transactions()


class MoneyAccountCreateSerializer(serializers.ModelSerializer):

    # is_default and is_active are not writable here — they are changed
    # through the set-default and toggle-active actions, which keep the
    # "exactly one active default" rule intact.
    class Meta:
        model = MoneyAccount
        fields = ['name', 'type', 'opening_balance']

    def save(self, **kwargs):
        business_id = self.context['business_id']
        validated_data = dict(self.validated_data)

        # The first account a business ever gets becomes its default.
        has_default = MoneyAccount.objects.filter(
            business_id=business_id, is_default=True).exists()
        if not has_default:
            validated_data['is_default'] = True

        return MoneyAccount.objects.create(
            business_id=business_id,
            **validated_data
        )


class MoneyAccountUpdateSerializer(serializers.ModelSerializer):

    # is_default and is_active are not writable here — they are changed
    # through the set-default and toggle-active actions, which keep the
    # "exactly one active default" rule intact.
    class Meta:
        model = MoneyAccount
        fields = ['name', 'type', 'opening_balance']

    def update(self, instance, validated_data):
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()
        return instance


# ── Transaction ───────────────────────────────────────────────────────────────

class SimplePartyPaymentSerializer(serializers.ModelSerializer):

    customer = SimpleCustomerSerializer(read_only=True)
    supplier = SimpleSupplierSerializer(read_only=True)
    # The person always; for a loan or a set-off, the only party named.
    person = serializers.SerializerMethodField()

    class Meta:
        model = PartyPayment
        fields = ['id', 'customer', 'supplier', 'person', 'loan']

    def get_person(self, party_payment):
        person = party_payment.person
        return {'id': person.id, 'name': person.name} if person else None


class LoanRepaidMixin(serializers.Serializer):
    """
    `loan_repaid` on a loan: what the recoveries / repayments naming it have
    taken, pending cheques included (accounts/loans.py). The screens use it
    for a loan's room (K3) and to lock a repaid loan's type (K8b). None on
    every other type, so only loan rows cost a query.
    """
    loan_repaid = serializers.SerializerMethodField()
    # Who a loan is with, so a recovery can be picked by its loan alone.
    loan_person = serializers.SerializerMethodField()

    def get_loan_repaid(self, transaction):
        if transaction.type not in LOAN_TYPES:
            return None
        return repaid_on(transaction)

    def get_loan_person(self, transaction):
        if transaction.type not in LOAN_TYPES:
            return None
        person = getattr(getattr(transaction, 'party_payment', None), 'person', None)
        return {'id': person.id, 'name': person.name} if person else None


class SimpleTransactionSerializer(LoanRepaidMixin, serializers.ModelSerializer):

    account_name = serializers.CharField(source='account.name', read_only=True)
    direction = serializers.CharField(read_only=True)
    is_source_linked = serializers.BooleanField(read_only=True)

    class Meta:
        model = Transaction
        fields = [
            'id', 'type', 'amount', 'date', 'account', 'account_name',
            'payment_method', 'status', 'reference', 'direction',
            'is_source_linked', 'cheque_number', 'cheque_due_date',
            'payment_group', 'created_at', 'loan_repaid', 'loan_person',
        ]


class TransactionSerializer(LoanRepaidMixin, serializers.ModelSerializer):

    account = SimpleMoneyAccountSerializer(read_only=True)
    transfer_account = SimpleMoneyAccountSerializer(read_only=True)
    party_payment = SimplePartyPaymentSerializer(read_only=True)
    created_by = SimpleUserSerializer(read_only=True)
    direction = serializers.CharField(read_only=True)
    is_source_linked = serializers.BooleanField(read_only=True)
    source = serializers.SerializerMethodField()
    settles = serializers.SerializerMethodField()

    def get_settles(self, transaction):
        """
        What this note or person payment settled on its side of the
        person's khaata, oldest first. Computed on read (accounts/settlement.py), so it changes
        when the khaata does - a backdated invoice, a deleted note.
        Empty for anything that is not pool credit.
        """
        if transaction.type not in SETTLING_TYPES:
            return []
        settlement = settlement_for_transaction(transaction)
        return settlement.settles(transaction.id) if settlement else []

    def get_source(self, transaction):
        """
        What produced this row, for the locked banner on the update screen.
        The three source FKs are bare ids on the wire, which cannot tell a
        user which invoice they are looking at.
        """
        receipt = transaction.sales_receipt
        if receipt is not None:
            invoice = receipt.sales_invoice
            return {
                'kind': 'sales_invoice',
                'id': invoice.id,
                'label': invoice.invoice_number or str(invoice.id),
            }

        receipt = transaction.purchase_receipt
        if receipt is not None:
            invoice = receipt.purchase_invoice
            return {
                'kind': 'purchase_invoice',
                'id': invoice.id,
                'label': invoice.invoice_number or str(invoice.id),
            }

        expense = transaction.expense
        if expense is not None:
            return {
                'kind': 'expense',
                'id': expense.id,
                'label': expense.name,
            }

        return None

    class Meta:
        model = Transaction
        fields = [
            'id', 'business', 'type', 'amount', 'date', 'account',
            'transfer_account', 'payment_method', 'status', 'reference',
            'notes', 'image', 'cheque_number', 'cheque_due_date',
            'payment_group', 'created_by', 'party_payment', 'direction',
            'is_source_linked', 'sales_receipt', 'purchase_receipt',
            'expense', 'source', 'settles', 'created_at', 'updated_at',
            'loan_repaid', 'loan_person',
        ]


class BaseTransactionWriteSerializer(serializers.ModelSerializer):
    """
    Shared validation for creating and updating a transaction.
    """

    # Not required at the field: a note has no account. validate() requires it
    # for every other type, which is what the field used to enforce.
    account = serializers.PrimaryKeyRelatedField(
        queryset=MoneyAccount.objects.none(), required=False, allow_null=True)
    transfer_account = serializers.PrimaryKeyRelatedField(
        queryset=MoneyAccount.objects.none(), required=False, allow_null=True)
    customer = serializers.PrimaryKeyRelatedField(
        queryset=Customer.objects.none(), required=False,
        allow_null=True, write_only=True)
    supplier = serializers.PrimaryKeyRelatedField(
        queryset=Supplier.objects.none(), required=False,
        allow_null=True, write_only=True)
    # A loan names the person, whatever roles they have (register #28).
    # Optional here; the screens require it for new loans and on edit (R16, S9).
    person = serializers.PrimaryKeyRelatedField(
        queryset=Person.objects.none(), required=False,
        allow_null=True, write_only=True)
    # On a repayment: the loan it repays (R18).
    loan = serializers.PrimaryKeyRelatedField(
        queryset=Transaction.objects.none(), required=False,
        allow_null=True, write_only=True)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        business_id = self.context.get('business_id')
        if business_id:
            # New money only goes to active accounts. An account already on
            # this transaction stays selectable so history remains editable.
            selectable = Q(business_id=business_id, is_active=True)

            if self.instance:
                linked = [
                    self.instance.account_id,
                    self.instance.transfer_account_id,
                ]
                linked = [pk for pk in linked if pk]
                if linked:
                    selectable |= Q(id__in=linked)

            accounts = MoneyAccount.objects.filter(selectable)
            self.fields['account'].queryset = accounts
            self.fields['transfer_account'].queryset = accounts
            self.fields['customer'].queryset = Customer.objects.filter(
                business_id=business_id)
            self.fields['supplier'].queryset = Supplier.objects.filter(
                business_id=business_id)
            self.fields['person'].queryset = Person.objects.filter(
                business_id=business_id)
            self.fields['loan'].queryset = Transaction.objects.filter(
                business_id=business_id, type__in=list(Transaction.LOAN_REPAID_BY))

            # Source pickers, present only on the create serializer. Scoped
            # here so a foreign business's invoice is a 400, not a leak.
            # Each model's own CANCELLED_STATUSES, never a literal: 'C' means
            # COMPLETED on a sales invoice and CANCELLED on a purchase one.
            if 'sales_invoice' in self.fields:
                self.fields['sales_invoice'].queryset = (
                    SalesInvoice.objects
                    .filter(business_id=business_id)
                    .exclude(status__in=SalesInvoice.CANCELLED_STATUSES)
                )
            if 'purchase_invoice' in self.fields:
                self.fields['purchase_invoice'].queryset = (
                    PurchaseInvoice.objects
                    .filter(business_id=business_id)
                    .exclude(status__in=PurchaseInvoice.CANCELLED_STATUSES)
                )

    # Fields that describe money moving. A note moves none, so it may carry
    # none of them.
    MONEY_ONLY_FIELDS = (
        'account', 'transfer_account', 'payment_method',
        'cheque_number', 'cheque_due_date',
    )

    def _validate_note(self, attrs, txn_type):
        """
        A note names exactly one party of its own kind and nothing about money.
        It is cleared the moment it exists: there is no cheque to wait on.
        """
        for field in self.MONEY_ONLY_FIELDS:
            if attrs.get(field):
                raise serializers.ValidationError({
                    field: 'A credit or debit note moves no money, so it has '
                           'no account, payment method or cheque.'
                })

        party_kind = Transaction.NOTE_PARTY[txn_type]
        other_kind = 'supplier' if party_kind == 'customer' else 'customer'
        if attrs.get(other_kind):
            raise serializers.ValidationError({
                other_kind: f'This note is for a {party_kind}, not a {other_kind}.'
            })

        party = attrs.get(party_kind)
        if party is None and self.instance is not None:
            # An update that leaves the party alone keeps the one on file.
            existing = getattr(self.instance, 'party_payment', None)
            party = getattr(existing, party_kind, None) if existing else None
            if party is not None:
                attrs[party_kind] = party
        if party is None:
            raise serializers.ValidationError({
                party_kind: f'A {party_kind} note must name the {party_kind}.'
            })

        for field in self.MONEY_ONLY_FIELDS:
            attrs[field] = None
        attrs['status'] = 'C'
        return attrs

    def validate(self, attrs):
        txn_type = attrs.get('type') or getattr(self.instance, 'type', None)
        amount = attrs.get('amount', getattr(self.instance, 'amount', 0))

        if txn_type in Transaction.SET_OFF_TYPES:
            raise serializers.ValidationError({
                'type': "Record a set-off from the person's page: it settles "
                        'both sides at once.'
            })

        if txn_type in Transaction.NOTE_TYPES:
            if amount is not None and amount <= 0:
                raise serializers.ValidationError({
                    'amount': 'Amount must be greater than zero.'
                })
            customer = attrs.get('customer')
            supplier = attrs.get('supplier')
            if customer and supplier:
                raise serializers.ValidationError({
                    'customer': 'Name either a customer or a supplier, not both.'
                })
            return self._validate_note(attrs, txn_type)

        # Every type except a note moves money through an account.
        account = attrs.get('account', getattr(self.instance, 'account', None))
        if account is None:
            raise serializers.ValidationError({
                'account': 'This field is required.'
            })
        method = attrs.get(
            'payment_method', getattr(self.instance, 'payment_method', None))
        if not method:
            # The column is nullable only for notes. A money transaction sent
            # without a method - or one that used to be a note - gets the same
            # default the field always had.
            attrs['payment_method'] = method = 'cash'

        # Whole rupees only; negatives are meaningful for adjustments alone.
        if txn_type != 'cash_adjustment' and amount is not None and amount <= 0:
            raise serializers.ValidationError({
                'amount': 'Amount must be greater than zero.'
            })

        if txn_type == 'cash_adjustment' and amount == 0:
            raise serializers.ValidationError({
                'amount': 'A cash adjustment cannot be zero.'
            })

        if txn_type == 'transfer':
            destination = attrs.get(
                'transfer_account',
                getattr(self.instance, 'transfer_account', None))
            source = attrs.get(
                'account', getattr(self.instance, 'account', None))

            if not destination:
                raise serializers.ValidationError({
                    'transfer_account': 'A transfer needs a destination account.'
                })
            if source and destination and source.id == destination.id:
                raise serializers.ValidationError({
                    'transfer_account':
                        'Destination must differ from the source account.'
                })

        if method == 'cheque':
            cheque_number = attrs.get(
                'cheque_number', getattr(self.instance, 'cheque_number', None))
            if not cheque_number:
                raise serializers.ValidationError({
                    'cheque_number': 'A cheque payment needs a cheque number.'
                })

        customer = attrs.get('customer')
        supplier = attrs.get('supplier')
        if customer and supplier:
            raise serializers.ValidationError({
                'customer': 'Name either a customer or a supplier, not both.'
            })

        self._validate_person(attrs, txn_type)

        # Money on a khaata must name who it is for. It used to be optional,
        # and the create screen listed only parties with an opening balance,
        # so a payment to anyone else was saved with no party at all: it
        # lowered no khaata and the update screen had nothing to show.
        existing = getattr(self.instance, 'party_payment', None) \
            if self.instance is not None else None
        party_kind = self.ON_ACCOUNT_PARTY.get(txn_type)
        if party_kind and not attrs.get(party_kind):
            if not getattr(existing, f'{party_kind}_id', None):
                raise serializers.ValidationError({
                    party_kind: f'Select the {party_kind} this money is for.'
                })
        if txn_type in Transaction.PERSON_PAYMENT_TYPES and not attrs.get('person'):
            if not getattr(existing, 'person_id', None):
                raise serializers.ValidationError({
                    'person': 'Select the person this money is for.'
                })

        self._validate_loan_rules(attrs, txn_type, amount)
        return attrs

    def _validate_loan_rules(self, attrs, txn_type, amount):
        """
        A loan and what repays it (accounts/loans.py, K3-K5, K8b): a
        repayment fits its loan's room and dates; a loan already repaid keeps
        its type, and can't drop below or move past its repayments.
        """
        if txn_type in REPAYMENT_TYPES and attrs.get('loan') is not None:
            day = attrs.get('date') or getattr(self.instance, 'date', None) \
                or timezone.localdate()
            error = repayment_error(
                txn_type, attrs['loan'], amount, day,
                exclude_id=getattr(self.instance, 'id', None))
            if error:
                raise serializers.ValidationError(error)
        if self.instance is not None and self.instance.type in LOAN_TYPES:
            error = loan_edit_error(
                self.instance, attrs.get('type'), attrs.get('amount'), attrs.get('date'))
            if error:
                raise serializers.ValidationError(error)

    def _validate_person(self, attrs, txn_type):
        """
        A person payment or a loan names a person, not a customer or supplier
        (plan R3, register #28). A recovery or repayment names the loan it
        pays back (K2) and takes its person from the loan: the person is
        chosen when the loan is given or received, so a recovery is entered
        against the loan, not against a person.
        """
        person = attrs.get('person')
        loan = attrs.get('loan')
        if txn_type not in Transaction.PERSON_TYPES:
            if person or loan:
                raise serializers.ValidationError({
                    'person': 'This type names a customer or supplier, not a person.'
                })
            return
        if attrs.get('customer') or attrs.get('supplier'):
            raise serializers.ValidationError({
                'person': 'This type names the person, not a customer or supplier.'
            })
        if txn_type in REPAYMENT_TYPES and 'loan' not in attrs and self.instance is not None:
            # An edit that leaves the loan alone keeps the one on file.
            existing = getattr(self.instance, 'party_payment', None)
            loan = attrs['loan'] = getattr(existing, 'loan', None)
        if loan is None:
            if txn_type in REPAYMENT_TYPES:
                # K2: a recovery or repayment names the loan it pays back.
                raise serializers.ValidationError({
                    'loan': f'Select the loan this {REPAYMENT_LABEL[txn_type]} '
                            f'is for. Money that is not for a loan is a '
                            f'{LOAN_ON_ACCOUNT[txn_type]}.'
                })
            return
        if txn_type not in Transaction.LOAN_REPAID_BY.values():
            raise serializers.ValidationError({
                'loan': 'Only a loan repayment or recovery names a loan.'
            })
        if Transaction.LOAN_REPAID_BY.get(loan.type) != txn_type:
            raise serializers.ValidationError({
                'loan': 'That loan is not repaid by this type.'
            })
        loan_person = getattr(getattr(loan, 'party_payment', None), 'person', None)
        if loan_person is None:
            # An old loan saved before a loan named its person (register R16).
            raise serializers.ValidationError({
                'loan': 'That loan has no person. Open the loan and select '
                        'its person first.'
            })
        if person is not None and person.id != loan_person.id:
            raise serializers.ValidationError({
                'loan': 'That loan is not with this person.'
            })
        attrs['person'] = loan_person

    # Which role each role-owned money type names (the refunds). Notes are
    # checked in _validate_note; person payments and loans name a person
    # (_validate_person).
    ON_ACCOUNT_PARTY = {
        t: TYPES[t].owner
        for t in Transaction.khaata_types(money_only=True)
        if t in Transaction.ROLE_TYPES
    }


class TransactionCreateSerializer(BaseTransactionWriteSerializer):
    """
    Creates a transaction, and for the three source-backed types creates the
    record that owns it instead.

    A sale payment IS a receipt against an invoice; an expense IS a row on the
    expenses ledger. Writing a bare Transaction for either leaves the books
    disagreeing with themselves - an invoice-less sale payment is counted by
    daily_summary but invisible to the party ledger, and an Expense-less
    expense transaction is invisible to profit_estimate and to expense targets.
    So those branches create the source and let the existing signal mint the
    transaction, then patch the money details onto it.
    """

    # Source pickers. Write-only and not model fields; querysets are scoped in
    # BaseTransactionWriteSerializer.__init__.
    sales_invoice = serializers.PrimaryKeyRelatedField(
        queryset=SalesInvoice.objects.none(), required=False,
        allow_null=True, write_only=True)
    purchase_invoice = serializers.PrimaryKeyRelatedField(
        queryset=PurchaseInvoice.objects.none(), required=False,
        allow_null=True, write_only=True)
    expense_name = serializers.CharField(
        max_length=256, required=False, allow_null=True,
        allow_blank=True, write_only=True)
    # Every category but the invoice-extra-charge one, which only the invoice
    # records (sales.utils.sync_charge_expenses).
    expense_category = serializers.ChoiceField(
        choices=[choice for choice in Expense.CATEGORY_CHOICES
                 if choice[0] != Expense.INVOICE_CHARGE_CATEGORY],
        required=False, allow_null=True, allow_blank=True, write_only=True)

    # Which type is backed by which source. The party types are absent on
    # purpose: they are on-account money with no invoice behind them.
    SOURCE_TYPES = {
        'sale_payment': 'sales_invoice',
        'purchase_payment': 'purchase_invoice',
        'expense': 'expense_name',
    }

    class Meta:
        model = Transaction
        fields = [
            'type', 'amount', 'date', 'account', 'transfer_account',
            'payment_method', 'status', 'reference', 'notes', 'image',
            'cheque_number', 'cheque_due_date', 'customer', 'supplier',
            'person', 'loan',
            'sales_invoice', 'purchase_invoice',
            'expense_name', 'expense_category',
        ]

    def validate(self, attrs):
        attrs = super().validate(attrs)

        txn_type = attrs.get('type')
        amount = float(attrs.get('amount') or 0)

        # A note never names an invoice: it settles the party's khaata, oldest
        # debt first (accounts/settlement.py). Naming one here would suggest a
        # link the system does not make.
        if txn_type in Transaction.NOTE_TYPES:
            for field in ('sales_invoice', 'purchase_invoice', 'expense_name'):
                if attrs.get(field):
                    raise serializers.ValidationError({
                        field: 'A credit or debit note settles the khaata, '
                               'not a single invoice or expense.'
                    })
            return attrs

        # A sale or purchase payment settles an invoice, so it must name one.
        # Without this the screen can manufacture revenue that no customer is
        # ever credited for: daily_summary counts it, party_ledger does not.
        # On-account money is a person payment (Payment Received / Made).
        if txn_type == 'sale_payment' and not attrs.get('sales_invoice'):
            raise serializers.ValidationError({
                'sales_invoice':
                    'A sale payment settles an invoice, so it must name one. '
                    'For money on account, use Payment Received.'
            })

        if txn_type == 'purchase_payment' and not attrs.get('purchase_invoice'):
            raise serializers.ValidationError({
                'purchase_invoice':
                    'A purchase payment settles an invoice, so it must name '
                    'one. For money on account, use Payment Made.'
            })

        if txn_type == 'expense' and not (attrs.get('expense_name') or '').strip():
            raise serializers.ValidationError({
                'expense_name': 'An expense needs a name.'
            })

        # Same room rule the payments dialog uses, from the same helper, so the
        # two screens can never disagree about what an invoice can still take.
        invoice = attrs.get('sales_invoice') or attrs.get('purchase_invoice')
        if invoice is not None:
            date_error = payment_date_error(invoice, attrs.get('date'))
            if date_error:
                raise serializers.ValidationError({'date': date_error})
            room = invoice_room(invoice)
            if amount > room:
                raise serializers.ValidationError({
                    'amount': f'This invoice can take at most PKR {room:,.0f} '
                              'more.'
                })

        return attrs

    def create(self, validated_data):
        """
        create(), not save().

        This used to override save() and wrap the whole write in
        `except Exception: print(error); return None`. Two things followed from
        that, and together they were a silent data-loss bug:

        1. Overriding save() meant self.instance was never assigned, because it
           is ModelSerializer.save() that does `self.instance = self.create(...)`.
        2. With self.instance still None and no errors recorded, DRF's
           Serializer.data falls back to to_representation(self.validated_data)
           - it renders the SUBMITTED PAYLOAD back. CreateModelMixin then
           answered 201 Created for a write that never happened.

        So any failure at all - an unwritable MEDIA_ROOT on the image, a
        constraint, anything - was reported to the user as success. Letting the
        exception propagate is the fix; DRF turns it into a 500, and a 500 is
        the truth.
        """
        data = dict(validated_data)
        sales_invoice = data.pop('sales_invoice', None)
        purchase_invoice = data.pop('purchase_invoice', None)
        expense_name = (data.pop('expense_name', None) or '').strip()
        expense_category = data.pop('expense_category', None) or None

        txn_type = data.get('type')

        # Exactly one branch runs, and every branch returns a Transaction.
        # Writing both a plain transaction and a source record would double
        # every figure it touches - balance(), money_in, daily_summary.
        with db_transaction.atomic():
            if txn_type == 'sale_payment' and sales_invoice is not None:
                return self._via_receipt(
                    SalesReceipt, {'sales_invoice': sales_invoice}, data)

            if txn_type == 'purchase_payment' and purchase_invoice is not None:
                return self._via_receipt(
                    PurchaseReceipt,
                    {'purchase_invoice': purchase_invoice}, data)

            if txn_type == 'expense' and expense_name:
                return self._via_expense(expense_name, expense_category, data)

            return self._plain(data)

    # ── branches ─────────────────────────────────────────────────────────────

    def _money_details(self, data):
        """
        What the signal does not know: which account the money actually moved
        through, how, when, and the photo of the slip.

        status is deliberately absent. The signal defaults it to cleared, and
        apply_money_details flips it to PEN for a cheque - letting this pass a
        status too would give one field two owners.

        amount is absent for the same reason: the signal takes it from the
        source record, so writing it here could let the two drift apart.
        """
        details = {
            'account_id': data['account'].id,
            'payment_method': data.get('payment_method') or 'cash',
            'created_by_id': self.context.get('user_id'),
        }
        for field in ('date', 'cheque_number', 'cheque_due_date',
                      'reference', 'image'):
            value = data.get(field)
            if value:
                details[field] = value
        return details

    def _via_receipt(self, model, link, data):
        """
        The money is a payment against an invoice, so record the payment and
        let the existing signal mirror it. This is the same path the invoice
        screen uses, which is the point: the invoice's paid amount and status
        move, and the party ledger sees it.
        """
        receipt = model.objects.create(
            amount=data.get('amount') or 0,
            # The signal copies desc onto the transaction's notes, so notes
            # travel as the receipt's desc rather than as a later patch -
            # otherwise the payments dialog row would render blank.
            desc=data.get('notes'),
            **link
        )
        # refresh_from_db so transaction_record is resolved after the signal.
        receipt.refresh_from_db()
        return apply_money_details(receipt, self._money_details(data))

    def _via_expense(self, name, category, data):
        """
        An expense transaction with no Expense row is invisible to
        profit_estimate and to every expense target, while still being counted
        by the day book. Minting the Expense keeps the two in step.
        """
        expense = Expense.objects.create(
            business_id=self.context['business_id'],
            name=name,
            category=category,
            desc=data.get('notes'),
            amount=data.get('amount') or 0,
        )
        expense.refresh_from_db()
        return apply_money_details(expense, self._money_details(data))

    def _plain(self, data):
        """
        Everything with no source record behind it: the party types, transfers,
        adjustments, capital, loans, salaries, drawings, other income/payment.
        """
        customer = data.pop('customer', None)
        supplier = data.pop('supplier', None)
        person = data.pop('person', None)
        loan = data.pop('loan', None)

        # A cheque is pending until it clears, so it stays financially inert.
        if data.get('payment_method') == 'cheque' and not data.get('status'):
            data['status'] = 'PEN'

        business_id = self.context['business_id']

        instance = Transaction.objects.create(
            business_id=business_id,
            created_by_id=self.context.get('user_id'),
            **data
        )

        # Only KHAATA_TYPES get a PartyPayment. sale_payment and
        # purchase_payment must NEVER be added to that list: customer_balance
        # sums invoice receipts and on-account payments independently, so a row
        # in both would credit the party twice for the same money.
        if instance.type in Transaction.PERSON_TYPES:
            if person:
                PartyPayment.objects.create(
                    business_id=business_id, person=person, loan=loan,
                    transaction=instance, **role_label(instance.type, person),
                )
        elif (customer or supplier) and instance.type in Transaction.KHAATA_TYPES:
            PartyPayment.objects.create(
                business_id=business_id,
                customer=customer,
                supplier=supplier,
                transaction=instance,
            )

        return instance


class TransactionUpdateSerializer(BaseTransactionWriteSerializer):

    class Meta:
        model = Transaction
        fields = [
            'type', 'amount', 'date', 'account', 'transfer_account',
            'payment_method', 'status', 'reference', 'notes', 'image',
            'cheque_number', 'cheque_due_date', 'customer', 'supplier',
            'person', 'loan',
        ]
        extra_kwargs = {'image': {'required': False}}

    def validate(self, attrs):
        # A receipt- or expense-backed transaction mirrors its source; editing
        # it here lets the two disagree (the receipt says 50,000, the
        # transaction says 40,000). The update screen already locks these
        # fields, but only in the browser - this is the server-side lock.
        if self.instance is not None and self.instance.is_source_linked:
            raise serializers.ValidationError({
                'detail': 'This transaction came from an invoice payment or '
                          'an expense. Edit it from that record instead.'
            })
        return super().validate(attrs)

    # Atomic: a loan's repayments move with it (K7) in the same write.
    @db_transaction.atomic
    def update(self, instance, validated_data):
        customer = validated_data.pop('customer', None)
        supplier = validated_data.pop('supplier', None)
        person = validated_data.pop('person', None)
        loan = validated_data.pop('loan', None)

        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()

        if instance.type not in Transaction.KHAATA_TYPES:
            # Changing to a type that names no party used to leave the old
            # PartyPayment behind, because the branch below only ever ran when
            # a party was supplied - there was no way to clear one.
            PartyPayment.objects.filter(transaction=instance).delete()
        elif instance.type in Transaction.PERSON_TYPES:
            existing = getattr(instance, 'party_payment', None)
            person = person or getattr(existing, 'person', None)
            if person:
                PartyPayment.objects.update_or_create(
                    transaction=instance,
                    defaults={
                        'business_id': instance.business_id,
                        'person': person, 'loan': loan,
                        **role_label(instance.type, person),
                    },
                )
                if instance.type in LOAN_TYPES:
                    # K7: a loan's repayments follow it to its new person.
                    move_repayments(instance, person)
        elif customer or supplier:
            PartyPayment.objects.update_or_create(
                transaction=instance,
                defaults={
                    'business_id': instance.business_id,
                    'customer': customer,
                    'supplier': supplier,
                },
            )

        return instance


# ── PartyOpeningBalance ───────────────────────────────────────────────────────

class PartyOpeningBalanceSerializer(serializers.ModelSerializer):
    """
    One side of a person's opening balance. `pool_side`, the side whose debts
    it nets against, is worked out when it is first saved
    (PartyOpeningBalance.opening_pool_side) and then kept.
    """

    business = serializers.PrimaryKeyRelatedField(read_only=True)
    person = serializers.PrimaryKeyRelatedField(queryset=Person.objects.none())
    amount = serializers.IntegerField(min_value=0)

    class Meta:
        model = PartyOpeningBalance
        fields = [
            'id', 'business', 'person', 'side', 'pool_side',
            'amount', 'as_of_date', 'created_at',
        ]
        read_only_fields = ['pool_side']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        business_id = self.context.get('business_id')
        if business_id:
            self.fields['person'].queryset = Person.objects.filter(business_id=business_id)

    def validate(self, attrs):
        person = attrs.get('person', getattr(self.instance, 'person', None))
        side = attrs.get('side', getattr(self.instance, 'side', None))
        clash = PartyOpeningBalance.objects.filter(person=person, side=side)
        if self.instance is not None:
            clash = clash.exclude(pk=self.instance.pk)
        if clash.exists():
            raise serializers.ValidationError(
                {'side': f'{person.name} already has a {side} opening balance.'})
        return attrs

    def create(self, validated_data):
        validated_data['pool_side'] = PartyOpeningBalance.opening_pool_side(
            validated_data['person'], validated_data['side'])
        return PartyOpeningBalance.objects.create(
            business_id=self.context['business_id'],
            **validated_data
        )

    def update(self, instance, validated_data):
        if ('person' in validated_data and validated_data['person'] != instance.person) or (
                'side' in validated_data and validated_data['side'] != instance.side):
            validated_data['pool_side'] = PartyOpeningBalance.opening_pool_side(
                validated_data.get('person', instance.person),
                validated_data.get('side', instance.side))
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()
        return instance


class RecordPartyPaymentSerializer(serializers.Serializer):
    """
    One amount, any number of ticked invoices (none is fine), one atomic
    write. What the ticked invoices do not take goes on account
    (accounts/payments.py).

    Validates the whole payload up front so a bad account or date is a clean
    400 on the request rather than an error raised mid-allocation. The per-item
    rules stay where they already live: TransactionCreateSerializer re-checks
    each payload it is handed, including the invoice-room rule.
    """

    customer = serializers.PrimaryKeyRelatedField(
        queryset=Customer.objects.none(), required=False, allow_null=True)
    supplier = serializers.PrimaryKeyRelatedField(
        queryset=Supplier.objects.none(), required=False, allow_null=True)
    # Or the person and which way the money goes, for someone without the
    # role on that side: they can still be paid back an advance on the other.
    person = serializers.PrimaryKeyRelatedField(
        queryset=Person.objects.none(), required=False, allow_null=True)
    direction = serializers.ChoiceField(
        choices=['in', 'out'], required=False, allow_null=True)

    amount = serializers.IntegerField(min_value=1)
    items = serializers.JSONField(required=False, default=list)
    order = serializers.ChoiceField(
        choices=['oldest', 'newest'], required=False, default='oldest')

    account = serializers.PrimaryKeyRelatedField(
        queryset=MoneyAccount.objects.none())
    date = serializers.DateField()
    payment_method = serializers.ChoiceField(
        choices=Transaction.PAYMENT_METHOD_CHOICES, required=False,
        default='cash')
    reference = serializers.CharField(
        max_length=256, required=False, allow_null=True, allow_blank=True)
    notes = serializers.CharField(
        required=False, allow_null=True, allow_blank=True)
    image = serializers.ImageField(required=False, allow_null=True)
    cheque_number = serializers.CharField(
        max_length=256, required=False, allow_null=True, allow_blank=True)
    cheque_due_date = serializers.DateField(required=False, allow_null=True)

    MONEY_FIELDS = [
        'account', 'date', 'payment_method', 'reference', 'notes', 'image',
        'cheque_number', 'cheque_due_date',
    ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        business_id = self.context.get('business_id')
        if business_id:
            self.fields['account'].queryset = MoneyAccount.objects.filter(
                business_id=business_id, is_active=True)
            self.fields['customer'].queryset = Customer.objects.filter(
                business_id=business_id)
            self.fields['supplier'].queryset = Supplier.objects.filter(
                business_id=business_id)
            self.fields['person'].queryset = Person.objects.filter(
                business_id=business_id)

    def validate_items(self, value):
        """
        A multipart request carries `items` as a JSON string; a JSON request
        carries it as a real list. Accept both. An empty list is valid: the
        whole amount then goes on account.

        Invoices and loans can be ticked (register #21). The opening
        balance is settled by the on-account part, which reaches it first.
        """
        if isinstance(value, str):
            try:
                value = json.loads(value) if value.strip() else []
            except (TypeError, ValueError):
                raise serializers.ValidationError(
                    'items must be a JSON list of {kind, id}.')

        if value is None:
            value = []
        if not isinstance(value, list):
            raise serializers.ValidationError(
                'items must be a JSON list of {kind, id}.')

        cleaned = []
        for entry in value:
            if not isinstance(entry, dict):
                raise serializers.ValidationError(
                    'Each item must be an object of {kind, id}.')

            kind = entry.get('kind')
            if kind not in (INVOICE, LOAN):
                raise serializers.ValidationError(
                    f'Unknown item kind: {kind}. Only invoices and loans can '
                    'be selected; the rest of the payment goes on account.')

            try:
                item_id = int(entry.get('id'))
            except (TypeError, ValueError):
                raise serializers.ValidationError('Each item needs an id.')

            cleaned.append({'kind': kind, 'id': item_id})

        keys = {(entry['kind'], entry['id']) for entry in cleaned}
        if len(keys) != len(cleaned):
            raise serializers.ValidationError(
                'The same item was selected twice.')

        return cleaned

    def validate(self, attrs):
        from root.people import role_of

        customer = attrs.get('customer')
        supplier = attrs.get('supplier')
        person = attrs.get('person')
        direction = attrs.get('direction')

        if customer and supplier:
            raise serializers.ValidationError({
                'customer': 'Name either a customer or a supplier, not both.'
            })
        if not customer and not supplier and not (person and direction):
            raise serializers.ValidationError({
                'customer': 'Name a customer, a supplier, or a person and a direction.'
            })
        if direction and (customer and direction != 'in' or supplier and direction != 'out'):
            raise serializers.ValidationError({
                'direction': 'A customer pays in; a supplier is paid out.'
            })

        if attrs.get('payment_method') == 'cheque' and not (
                attrs.get('cheque_number') or '').strip():
            raise serializers.ValidationError({
                'cheque_number': 'A cheque payment needs a cheque number.'
            })

        if customer or supplier:
            party = 'customer' if customer else 'supplier'
            party_id = (customer or supplier).id
            person = (customer or supplier).person
        else:
            party = 'customer' if direction == 'in' else 'supplier'
            role = role_of(person, party)
            party_id = role.id if role else None
        business_id = self.context['business_id']

        if party_id is None and attrs['items']:
            # Without the role there are no documents to tick; the money still
            # goes on account as a person payment (plan R3).
            raise serializers.ValidationError({
                'items': f'{person.name} has no {party} role, so there is nothing to tick.'
            })

        available = ({
            (item['kind'], item['id']): item
            for item in settleable_items(business_id, party, party_id)
        } if party_id is not None else {})

        chosen = []
        for ref in attrs['items']:
            item = available.get((ref['kind'], ref['id']))
            if item is None:
                raise serializers.ValidationError({
                    'items':
                        'One of the selected items is no longer settleable. '
                        'Reopen the dialog to see the current amounts.'
                })
            chosen.append(item)

        applied_rows, _ = allocate(chosen, attrs['amount'], attrs['order'])

        # Whatever the ticked invoices do not take is not an error: it goes on
        # account (record_party_payment).

        # An item that would receive nothing is not a valid selection: the
        # dialog stops it being ticked, and dropping it silently here would
        # return fewer payments than the caller asked for.
        if len(applied_rows) != len(chosen):
            raise serializers.ValidationError({
                'items':
                    'The amount ran out before every selected item was '
                    'reached. Deselect the items it cannot cover.'
            })

        attrs['party'] = party
        attrs['party_id'] = party_id
        attrs['person'] = person
        return attrs

    def money_details(self):
        """
        The shared money fields as raw values, ready to hand to
        TransactionCreateSerializer, which resolves the ids itself.
        """
        data = self.validated_data
        details = {}

        for field in self.MONEY_FIELDS:
            if field not in data:
                continue
            value = data[field]
            details[field] = value.pk if field == 'account' else value

        return details
