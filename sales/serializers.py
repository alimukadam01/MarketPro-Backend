import math

from django.db import transaction
from django.utils import timezone
from django.db.models import Q, Sum
from rest_framework import serializers

from projects.models import ProjectPurchaseInvoice, ProjectSalesInvoice
from core.serializers import SimpleUserSerializer
from accounts.models import MoneyAccount
from root.utils import local_date
from inventory.costing import money2
from root.models import Customer, Location, ProductVariant
from root.serializers import (
    BusinessSerializer, ProductVariantSerializer, SimpleBusinessSerializer,
    SimpleCustomerSerializer, SimpleSupplierSerializer,
    SupplierSerializer, BaseItemSerializer
)
from inventory.models import InventoryItem
from .models import InvoiceImage, PurchaseInvoice, PurchaseInvoiceItem, PurchaseQuotation, PurchaseQuotationItem, PurchaseReceipt, SalesInvoice, SalesInvoiceItem, ReturnedItem, SalesReceipt
from .utils import (
    CHARGE_EXPENSED,
    apply_money_details,
    charge_is_expensed,
    checkPurchaseInvoiceItemFields,
    checkPurchaseInvoiceCreateFields,
    checkSalesInvoiceItemCreateFields,
    invoice_room,
    invoice_date_error,
    payment_date_error,
    follow_return_cash,
    overpaid_by,
    receive_into_stock,
    record_return_cash,
    refund_new_overpayment,
    restock_held,
    restock_purchase,
    return_removed_sales_line,
    RECEIVED_PURCHASE_STATUSES,
    sync_charge_expenses,
    take_back_from_stock,
    units_in_stock,
    updateInventoryOnSale
)
from audit.helpers import audited_bulk_create, audited_bulk_update
# The audit events of a whole save in one INSERT, inside its transaction.
from audit.recorder import batched as audit_batched
from .stock_rule import reconcile_purchase_invoice, reconcile_sales_invoice, stock_dates
from .lines import (
    PURCHASE, SALE, clean_extra_fields, clean_line_discount, clean_line_tax, clean_payload_lines,
    display_extra_fields, field_labels,
)


class LineDisplayMixin:
    """For a serializer of invoice lines: extra_fields_display and line_total,
    declared as SerializerMethodFields on each serializer that uses it.

    The field names are looked up once per business per response, and only
    if some line has answers, so a list of lines adds no query per line."""

    def _field_labels(self, line):
        root = self.root
        cache = getattr(root, '_extra_field_labels', None)
        if cache is None:
            cache = {}
            root._extra_field_labels = cache
        if line.business_id not in cache:
            cache[line.business_id] = field_labels(line.business_id)
        return cache[line.business_id]

    def get_extra_fields_display(self, line):
        if not line.extra_fields:
            return []
        return display_extra_fields(line.extra_fields, self._field_labels(line))

    def get_line_total(self, line):
        return round(line.line_total, 2)

    def get_line_tax(self, line):
        """A purchase line's own tax in rupees; only purchase serializers
        declare the field."""
        return round(line.line_tax, 2)


MAX_EXTRA_CHARGES = 20
MAX_EXTRA_CHARGE_LABEL = 64


class InvoiceDateAfterPaymentsMixin:
    """
    A saved invoice can't be re-dated later than any of its payments (K10,
    owner 13 Dec 2026), the other half of the rule that a payment can't be
    dated before its invoice (sales.utils.payment_date_error).
    """

    def validate_date_issued(self, value):
        # Only a move is checked. An edit that keeps the date - every save
        # of the form sends it - goes through even on an invoice already
        # dated after a payment, so old data stays editable until fixed.
        saved = getattr(self.instance, 'date_issued', None)
        if saved and value and local_date(saved) == local_date(value):
            return value
        error = invoice_date_error(self.instance, value)
        if error:
            raise serializers.ValidationError(error)
        return value


class ExtraChargesValidationMixin:
    """
    Validates the `extra_charges` list a sales invoice carries.

    The column is a JSONField, which accepts any shape at all, and
    SalesInvoice.extra_charges_sum() is deliberately forgiving because it runs
    from a signal where raising would fail an already-accepted write. So this
    is the only place a bad charge can be refused while there is still someone
    to tell about it.

    What it refuses, and why each one matters:

    - an unknown key. A typo'd "ammount" would otherwise print as a charge on
      the invoice and count as zero in the total, which is the worst possible
      outcome: a figure that is wrong and looks deliberate.
    - a negative amount. That is a discount, and because charges are subtracted
      from revenue a negative one would add to it - money appearing in the
      sales figures that nobody was billed.
    - a blank label, a very long one (the PDF column is narrow), or a
      non-finite amount, which no arithmetic survives.

    Duplicate labels are allowed: two separate deliveries on one invoice is an
    ordinary thing. Zero-amount rows are dropped rather than refused, since an
    empty row left behind on the form is a slip, not an error.
    """

    def validate_extra_charges(self, value):
        if value in (None, ''):
            return []

        if not isinstance(value, list):
            raise serializers.ValidationError(
                'Extra charges must be a list of {"label": ..., "amount": ...} '
                'objects.'
            )

        if len(value) > MAX_EXTRA_CHARGES:
            raise serializers.ValidationError(
                f'An invoice can carry at most {MAX_EXTRA_CHARGES} extra '
                f'charges.'
            )

        cleaned = []
        for position, charge in enumerate(value, start=1):
            if not isinstance(charge, dict):
                raise serializers.ValidationError(
                    f'Extra charge {position} must be an object with a label '
                    f'and an amount.'
                )

            unknown = sorted(set(charge) - {'label', 'amount', CHARGE_EXPENSED})
            if unknown:
                raise serializers.ValidationError(
                    f'Extra charge {position} has unexpected '
                    f'{"keys" if len(unknown) > 1 else "key"} '
                    f'{", ".join(unknown)}. Only label and amount are allowed.'
                )
            kept = charge.get(CHARGE_EXPENSED, True)
            if not isinstance(kept, bool):
                raise serializers.ValidationError(
                    f'Extra charge {position}: "{CHARGE_EXPENSED}" must be '
                    f'true or false.'
                )

            label = str(charge.get('label') or '').strip()
            if not label:
                raise serializers.ValidationError(
                    f'Extra charge {position} needs a label.'
                )
            if len(label) > MAX_EXTRA_CHARGE_LABEL:
                raise serializers.ValidationError(
                    f'The label on extra charge {position} is longer than '
                    f'{MAX_EXTRA_CHARGE_LABEL} characters.'
                )

            try:
                amount = float(charge.get('amount'))
            except (TypeError, ValueError):
                raise serializers.ValidationError(
                    f'The amount on extra charge {position} is not a number.'
                )
            if not math.isfinite(amount):
                raise serializers.ValidationError(
                    f'The amount on extra charge {position} is not a finite '
                    f'number.'
                )
            if amount < 0:
                raise serializers.ValidationError(
                    f'The amount on extra charge {position} cannot be '
                    f'negative. Use the discount field instead.'
                )

            amount = round(amount, 2)
            if amount == 0:
                continue

            entry = {'label': label, 'amount': amount}
            if CHARGE_EXPENSED in charge:
                entry[CHARGE_EXPENSED] = kept
            cleaned.append(entry)

        return self._carry_kept_charges(cleaned)

    def _carry_kept_charges(self, cleaned):
        """
        A charge whose expense was deleted stays kept through an invoice edit.
        The invoice form sends only label and amount, so the mark is carried
        from the saved charges: each kept one marks one unmarked incoming
        charge with the same label and amount. A charge whose label or amount
        changed is a different charge, and gets its expense again.
        """
        instance = getattr(self, 'instance', None)
        if instance is None:
            return cleaned
        kept = []
        for charge in instance.extra_charges or []:
            if isinstance(charge, dict) and not charge_is_expensed(charge):
                try:
                    kept.append((str(charge.get('label') or '').strip(),
                                 round(float(charge.get('amount') or 0), 2)))
                except (TypeError, ValueError):
                    continue
        for charge in cleaned:
            key = (charge['label'], charge['amount'])
            if CHARGE_EXPENSED not in charge and key in kept:
                charge[CHARGE_EXPENSED] = False
                kept.remove(key)
        return cleaned


class InvoiceImageSerializer(serializers.ModelSerializer):
    """
    One photo on an invoice, for reading and for uploading.

    `image` is left as the ModelSerializer's own ImageField rather than a
    method field, so DRF builds an absolute URL from the request in the
    context - which is why the viewset puts it there. A presigned S3 link is
    already absolute and comes through unchanged.

    Which invoice it belongs to comes from the URL, not the payload: these are
    nested routes under an invoice the viewset has already scoped to the
    active business, so accepting an invoice id in the body would be a way to
    attach a photo to someone else's invoice.
    """

    uploaded_by = SimpleUserSerializer(read_only=True)

    class Meta:
        model = InvoiceImage
        fields = ['id', 'image', 'caption', 'uploaded_by', 'uploaded_at']
        read_only_fields = ['id', 'uploaded_by', 'uploaded_at']


class SimpleInvoiceImageSerializer(serializers.ModelSerializer):
    """The same photo, as it is listed inline on an invoice."""

    class Meta:
        model = InvoiceImage
        fields = ['id', 'image', 'caption', 'uploaded_at']


class PaymentReceiptSerializer(serializers.Serializer):

    id = serializers.IntegerField(read_only=True)
    amount = serializers.FloatField()
    desc = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    account = serializers.SerializerMethodField()
    payment_method = serializers.SerializerMethodField()
    status = serializers.SerializerMethodField()
    date = serializers.SerializerMethodField()
    image = serializers.SerializerMethodField()
    created_at = serializers.DateTimeField(read_only=True)
    updated_at = serializers.DateTimeField(read_only=True)

    def get_date(self, receipt):
        """
        The day the money moved, which is what the payments dialog shows.

        created_at is the day the row was typed, and backdating is
        unrestricted, so the two differ whenever a payment is entered late.
        The date itself lives on the mirrored transaction, like the account
        and the method below.

        Imported inside the method on purpose: accounts imports sales at load
        time, so a module-level import here would be a cycle. Same convention
        as SalesInvoice.pool_applied.
        """
        from accounts.utils import receipt_date
        return receipt_date(receipt)

    def get_image(self, receipt):
        """
        The photo of the slip, cheque or receipt, on the mirrored transaction
        like everything else about the money.

        Absolute, because the page that shows it is served from another
        origin. A presigned S3 URL is already absolute and comes back
        unchanged; a local one is a bare /media/... path that only works once
        the host is on the front. Without `request` in the serializer context
        there is no host to add, which is why both receipt viewsets put it
        there - the same omission broke every transaction image once.
        """
        transaction = getattr(receipt, 'transaction_record', None)
        image = getattr(transaction, 'image', None) if transaction else None
        if not image:
            return None

        request = self.context.get('request')
        return request.build_absolute_uri(image.url) if request else image.url

    def get_account(self, receipt):
        """
        The receipt carries the context; the account lives on the transaction
        the accounts module mirrors it into.
        """
        transaction = getattr(receipt, 'transaction_record', None)
        if not transaction or not transaction.account_id:
            return None

        return {
            'id': transaction.account_id,
            'name': transaction.account.name,
            'type': transaction.account.type,
        }

    def get_payment_method(self, receipt):
        transaction = getattr(receipt, 'transaction_record', None)
        return transaction.payment_method if transaction else None

    def get_status(self, receipt):
        # Cleared, pending or bounced. Only cleared money pays the invoice.
        transaction = getattr(receipt, 'transaction_record', None)
        return transaction.status if transaction else None


class PaymentReceiptCreateSerializer(PaymentReceiptSerializer):
    """
    Adds the money details a receipt does not itself store. A signal mirrors
    every receipt into a Transaction; these fields refine that record.
    """

    account = serializers.IntegerField(required=False, allow_null=True)
    payment_method = serializers.CharField(required=False, allow_null=True)
    date = serializers.DateField(required=False, allow_null=True)
    cheque_number = serializers.CharField(
        required=False, allow_null=True, allow_blank=True)
    cheque_due_date = serializers.DateField(required=False, allow_null=True)
    # Declared writable here, where the read serializer has it as a method
    # field: a payment carries at most one photo, and it is stored on the
    # transaction the receipt is mirrored into, so this needs no new column.
    image = serializers.ImageField(required=False, allow_null=True)

    MONEY_FIELDS = [
        'account', 'payment_method', 'date', 'cheque_number',
        'cheque_due_date', 'image'
    ]

    def pop_money_details(self):
        details = {}
        for field in self.MONEY_FIELDS:
            value = self.validated_data.pop(field, None)
            if value:
                details['account_id' if field == 'account' else field] = value
        return details

    def apply_money_details(self, receipt, money_details):
        # Delegates to the shared helper so the transaction dispatcher in
        # accounts/ patches a mirrored transaction exactly the way this does.
        apply_money_details(receipt, money_details)
        return receipt


class PurchaseInvoiceItemSerializer(LineDisplayMixin, BaseItemSerializer):

    purchase_invoice = serializers.PrimaryKeyRelatedField(read_only=True)
    product = ProductVariantSerializer()
    unit_cost = serializers.FloatField()
    quantity_received = serializers.IntegerField(default=True)
    is_restocked = serializers.BooleanField(read_only=True)
    is_partially_restocked = serializers.BooleanField(read_only=True)
    # Set when the line is created, never edited here (sales/lines.py).
    extra_fields = serializers.JSONField(read_only=True)
    discount = serializers.JSONField(read_only=True)
    tax = serializers.JSONField(read_only=True)
    extra_fields_display = serializers.SerializerMethodField()
    line_total = serializers.SerializerMethodField()
    line_tax = serializers.SerializerMethodField()

    def update(self, instance, validated_data):

        for attr, value in validated_data.items():
            setattr(instance, attr, value)

        instance.save()
        return instance


class PurchaseInvoiceItemCreateSerializer(BaseItemSerializer):
    unit_cost = serializers.FloatField()
    quantity_received = serializers.IntegerField(default=True)
    extra_fields = serializers.JSONField(required=False)
    discount = serializers.JSONField(required=False)
    tax = serializers.JSONField(required=False)

    def validate(self, attrs):
        checkPurchaseInvoiceItemFields(attrs, self.context)
        # The same rules as a line in a whole invoice (sales/lines.py).
        attrs['extra_fields'] = clean_extra_fields(
            attrs.get('product'), attrs.get('extra_fields'), PURCHASE)
        attrs['discount'] = clean_line_discount(
            attrs.get('discount'), (attrs.get('quantity') or 0) * (attrs.get('unit_cost') or 0))
        attrs['tax'] = clean_line_tax(attrs.get('tax'))
        return super().validate(attrs)

    def create(self, validated_data):
        try:
            item = PurchaseInvoiceItem.objects.get(
                purchase_invoice_id=self.context['purchase_invoice_id'],
                business_id=self.context['business_id']
            )
            item.quantity += validated_data['quantity']
            item.unit_cost = validated_data['unit_cost']
            item.quantity_received += validated_data['quantity_received']
            item.save()

            return item

        except PurchaseInvoiceItem.DoesNotExist:
            return PurchaseInvoiceItem.objects.create(
                purchase_invoice_id=self.context['purchase_invoice_id'],
                business_id=self.context['business_id'],
                **validated_data
            )


class PurchaseInvoiceItemUpdateSerializer(serializers.Serializer):
    purchase_invoice = serializers.PrimaryKeyRelatedField(read_only=True)
    quantity = serializers.IntegerField()
    unit_cost = serializers.FloatField()
    quantity_received = serializers.IntegerField(default=True)

    def validate(self, attrs):
        checkPurchaseInvoiceItemFields(attrs, self.context)
        return super().validate(attrs)

    def update(self, instance, validated_data):

        for attr, value in self.validated_data.items():
            setattr(instance, attr, value)

        instance.save()
        return instance


class SimplePurchaseInvoiceItemSerializer(LineDisplayMixin, serializers.ModelSerializer):

    product = ProductVariantSerializer(read_only=True)
    extra_fields_display = serializers.SerializerMethodField()
    line_total = serializers.SerializerMethodField()
    line_tax = serializers.SerializerMethodField()

    class Meta:
        model = PurchaseInvoiceItem
        fields = [
            'id', 'purchase_invoice', 'product', 'unit_cost', 'quantity', 'track_code',
            'notes', 'quantity_received', 'is_restocked', 'is_partially_restocked',
            'discount', 'tax', 'extra_fields', 'extra_fields_display', 'line_total', 'line_tax',
        ]
        read_only_fields = ['discount', 'tax', 'extra_fields']


class ProjectPurchaseInvoiceLinker(serializers.ModelSerializer):

    class Meta:
        model = ProjectSalesInvoice
        fields = ['id', 'project']


class PurchaseInvoiceSerializer(serializers.ModelSerializer):

    invoice_items = SimplePurchaseInvoiceItemSerializer(
        many=True, read_only=True)
    created_by = SimpleUserSerializer(read_only=True)
    projects = ProjectPurchaseInvoiceLinker(many=True)
    payment_receipts = PaymentReceiptSerializer(many=True, read_only=True)
    images = SimpleInvoiceImageSerializer(many=True, read_only=True)

    class Meta:
        model = PurchaseInvoice
        fields = [
            'id', 'invoice_number', 'business', 'supplier',
            'date_issued', 'created_at', 'updated_at', 'date_due', 'status', 'payment_status',
            'sub_total', 'tax',  'amount_paid', 'total', 'delivery', 'created_by',
            'notes', 'invoice_items', 'is_restocked', 'is_partially_restocked',
            'projects', 'payment_receipts', 'images'
        ]


class SimplePurchaseInvoiceSerializer(serializers.ModelSerializer):

    supplier = SimpleSupplierSerializer(read_only=True, required=False)
    total_items = serializers.SerializerMethodField()
    amount_paid = serializers.SerializerMethodField()
    projects = ProjectPurchaseInvoiceLinker(many=True)

    def get_total_items(self, obj):
        """
        How many items are on the invoice - the quantities, not the rows.

        .count() answered a different question: it counted distinct product
        variants, so a purchase of twelve of one product reported 1.

        Plain quantity, with no net_quantity equivalent to apply: returns live
        on sales lines only, so a purchase line has nothing deducted from it.

        Summed in Python deliberately: the view prefetches invoice_items, so
        this touches the database not at all, while .count() ignored that
        prefetch and issued a COUNT per row of the list.
        """
        if type(obj) == PurchaseInvoice:
            items = obj.invoice_items.all()
        elif type(obj) == ProjectPurchaseInvoice:
            items = obj.purchase_invoice.invoice_items.all()
        else:
            return None

        return sum(item.quantity for item in items)

    def get_amount_paid(self, obj):
        # transformPurchaseInvoice in the client already reads amount_paid;
        # this serializer had never sent it.
        if type(obj) == ProjectPurchaseInvoice:
            return obj.purchase_invoice.amount_paid
        return obj.amount_paid

    class Meta:
        model = PurchaseInvoice
        fields = [
            'id', 'invoice_number', 'supplier',
            'date_issued', 'created_at', 'date_due', 'status',
            'payment_status', 'sub_total', 'tax', 'total',
            'amount_paid', 'delivery', 'total_items', 'projects'
        ]


class PurchaseInvoiceCreateSerializer(serializers.ModelSerializer):

    business = SimpleBusinessSerializer(read_only=True)

    class Meta:
        model = PurchaseInvoice
        fields = [
            'id', 'invoice_number', 'business', 'supplier',
            'date_issued', 'created_at', 'updated_at', 'date_due', 'status',
            'payment_status', 'tax', 'delivery', 'notes'
        ]

    def validate(self, attrs):
        checkPurchaseInvoiceCreateFields(attrs)
        return super().validate(attrs)

    def save(self, **kwargs):
        return PurchaseInvoice.objects.create(
            business_id=self.context['business_id'],
            created_by_id=self.context['user_id'],
            **self.validated_data
        )


class PurchaseInvoiceUpdateSerializer(InvoiceDateAfterPaymentsMixin,
                                      serializers.ModelSerializer):

    class Meta:
        model = PurchaseInvoice
        fields = [
            'id', 'invoice_number', 'supplier', 'date_issued', 'date_due',
            'status', 'payment_status', 'sub_total', 'tax', 'total', 'delivery', 'notes',
        ]

    def update(self, instance, validated_data):
        dated_before = stock_dates(instance)
        for attr, value in validated_data.items():
            setattr(instance, attr, value)

        instance.save()
        instance.adjust_totals()
        # A new delivery or invoice date can cross a stock count.
        if stock_dates(instance) != dated_before and reconcile_purchase_invoice(instance):
            restock_purchase(instance)
        return instance


class PurchaseInvoiceAndItemsCreateSerializer(serializers.ModelSerializer):
    items = serializers.ListField()
    project = serializers.IntegerField(required=False, allow_null=True)
    amount_paid = serializers.FloatField(
        required=False, allow_null=True, write_only=True)

    def validate_items(self, items):
        # Each line's extra fields and discount, and no line twice
        # (sales/lines.py). A 400 here rather than a 500 at the UNIQUE key.
        return clean_payload_lines(items, self.context['business_id'], PURCHASE, 'unit_cost')

    def save(self, **kwargs):
        items = self.validated_data.pop('items')
        project_id = self.validated_data.pop('project', None)
        project_id = int(project_id) if project_id else project_id
        amount_paid = self.validated_data.pop('amount_paid', None)

        try:
            with transaction.atomic(), audit_batched():
                purchase_invoice = PurchaseInvoice.objects.create(
                    business_id=self.context['business_id'],
                    created_by_id=self.context['user_id'],
                    **self.validated_data
                )

                invoice_items = [PurchaseInvoiceItem(
                    business_id=self.context['business_id'],
                    purchase_invoice_id=purchase_invoice.id,
                    product_id=item['product_id'],
                    quantity=item['quantity'],
                    unit_cost=item['unit_cost'],
                    extra_fields=item['extra_fields'],
                    discount=item['discount'],
                    tax=item['tax'],
                ) for item in items]
                invoice_items = audited_bulk_create(
                    PurchaseInvoiceItem, invoice_items)

                if project_id:
                    ProjectPurchaseInvoice.objects.create(
                        project_id=project_id,
                        purchase_invoice=purchase_invoice
                    )

                # Inside the transaction: totals, the restock they trigger for a
                # received purchase (restock_purchase) and any payment go with
                # the invoice or not at all.
                purchase_invoice.adjust_totals()

                # Money paid at the time of purchase becomes a payment record;
                # the accounts signal mirrors it into a transaction and
                # payment_status derives from it.
                if amount_paid and float(amount_paid) > 0:
                    PurchaseReceipt.objects.create(
                        purchase_invoice_id=purchase_invoice.id,
                        amount=min(
                            float(amount_paid),
                            purchase_invoice.total or float(amount_paid)
                        ),
                    )

            return purchase_invoice

        except Exception as error:
            # Re-raised, not swallowed: returning None here turned a
            # failed write into a misleading 400 at the view.
            print(error)
            raise

    class Meta:
        model = PurchaseInvoice
        fields = [
            'invoice_number',
            'supplier',
            'date_issued',
            'notes',
            'amount_paid',
            'date_due',
            'status',
            'payment_status',
            'tax',
            'delivery',
            'items',
            'project'
        ]


class PurchaseInvoiceAndItemsUpdateSerializer(InvoiceDateAfterPaymentsMixin,
                                              serializers.ModelSerializer):
    items = serializers.ListField()
    project = serializers.IntegerField(required=False, allow_null=True)

    def validate_items(self, items):
        # No line twice - product, cost, extra fields and discount, the UNIQUE
        # key - and each new line's extra fields and discount checked
        # (sales/lines.py). A saved line keeps the ones it has.
        saved = {line.id: line for line in PurchaseInvoiceItem.objects.filter(
            purchase_invoice_id=self.instance.id)} if self.instance else {}
        return clean_payload_lines(items, self.context['business_id'], PURCHASE, 'unit_cost', saved)

    def save(self, **kwargs):
        items = self.validated_data.pop('items')
        project_id = self.validated_data.pop('project', None)
        project_id = int(project_id) if project_id else project_id
        # Measured before anything changes, so only the overpayment this
        # Update creates is refunded (refund_new_overpayment).
        overpaid_before = overpaid_by(self.instance)
        dated_before = stock_dates(self.instance)

        try:
            # All of it in one transaction, totals and refund included: a
            # failure part-way used to keep the lines and lose the rest, and
            # the page, told the update failed, never sent its held payments.
            with transaction.atomic(), audit_batched():
                # Stock moves line by line below; the invoice's own restock
                # pass waits until the lines are final.
                with restock_held(self.instance.pk):
                    for attr, value in self.validated_data.items():
                        setattr(self.instance, attr, value)

                    self.instance.save()
                    receiving = self.instance.status in RECEIVED_PURCHASE_STATUSES
                    self._apply_lines(items, receiving)
                    # The delivery or invoice date may have moved across a
                    # stock count (sales/stock_rule.py).
                    if stock_dates(self.instance) != dated_before:
                        reconcile_purchase_invoice(self.instance)
                    self.instance.adjust_totals()

                self.instance.refresh_from_db()
                # A purchase marked received in this same update stocks its
                # lines now. Ledger-driven, so the lines handled above are not
                # stocked twice.
                restock_purchase(self.instance)
                # Paid for more than it now bills: the supplier owes the excess.
                refund_new_overpayment(
                    self.instance, overpaid_before, self.context.get('user_id'))

                # Handle Projects Addition/Updation/Deletion Logic
                if not project_id:
                    ProjectPurchaseInvoice.objects.filter(
                        purchase_invoice=self.instance).delete()
                else:
                    ProjectPurchaseInvoice.objects.filter(
                        purchase_invoice=self.instance).delete()
                    ProjectPurchaseInvoice.objects.get_or_create(
                        project_id=project_id,
                        purchase_invoice=self.instance
                    )

            return self.instance

        except Exception as error:
            # Re-raised, not swallowed: returning None here turned a
            # failed write into a misleading 400 at the view.
            print(error)
            raise

    def _apply_lines(self, items, receiving):
        """Bring the saved lines in line with the page's, moving stock as
        they change. Stock only comes back out as far as a line's restock
        ledger shows it went in."""
        saved = {
            line.id: line for line in PurchaseInvoiceItem.objects.filter(
                purchase_invoice_id=self.instance.id)
        }
        sent = {item['id']: item for item in items if item.get('id') in saved}

        # Lines taken off go first - stock and all - before anything is
        # added: a product removed and added back (at a new price, say) is a
        # new line, and would otherwise be on the invoice twice for a moment.
        removed = [line for line_id, line in saved.items() if line_id not in sent]
        for line in removed:
            take_back_from_stock(line, units_in_stock(line))
        if removed:
            PurchaseInvoiceItem.objects.filter(
                id__in=[line.id for line in removed]).delete()

        kept = []
        for line_id, item in sent.items():
            line = saved[line_id]
            was_product, was_quantity = line.product_id, line.quantity
            line.product_id = item['product_id']
            line.quantity = int(item['quantity'])
            line.unit_cost = item['unit_cost']
            kept.append((line, was_product, was_quantity))
        if kept:
            audited_bulk_update(
                PurchaseInvoiceItem, [line for line, _, _ in kept], ['product', 'quantity', 'unit_cost'])

        for line, was_product, was_quantity in kept:
            in_stock = units_in_stock(line)
            if line.product_id != was_product:
                # Stocked as the old product: that comes out, and the new
                # one goes in whole.
                take_back_from_stock(line, in_stock, product_id=was_product)
                if receiving:
                    receive_into_stock(line, line.quantity, self.instance)
            elif in_stock > line.quantity:
                take_back_from_stock(line, in_stock - line.quantity)
            elif receiving and line.quantity > was_quantity:
                # A line with a ledger is topped up to its quantity. One
                # without - received before the ledger existed - only gets
                # the increase, since its old quantity is already in stock.
                units = line.quantity - in_stock if in_stock else line.quantity - was_quantity
                receive_into_stock(line, units, self.instance)

        new_lines = audited_bulk_create(PurchaseInvoiceItem, [
            PurchaseInvoiceItem(
                business_id=self.context['business_id'],
                purchase_invoice=self.instance,
                product_id=item['product_id'],
                quantity=item['quantity'],
                unit_cost=item['unit_cost'],
                extra_fields=item['extra_fields'],
                discount=item['discount'],
                tax=item['tax'],
            )
            for item in items if item.get('id') not in saved
        ])
        if receiving:
            for line in new_lines:
                receive_into_stock(line, line.quantity, self.instance)

    class Meta:
        model = PurchaseInvoice
        fields = [
            'invoice_number',
            'supplier',
            'date_issued',
            'notes',
            'date_due',
            'delivery',
            'status',
            'payment_status',
            'tax',
            'amount_paid',
            'items',
            'project'
        ]


class PurchaseReceiptCreateSerializer(PaymentReceiptCreateSerializer):

    def is_valid(self, *, raise_exception=False):
        # Let the field validation run first. The old version read
        # self.initial_data["amount"] before this, so a missing amount was a
        # KeyError and a non-numeric one a ValueError - both 500s where a 400
        # belonged. It also raised regardless of raise_exception, breaking
        # DRF's contract.
        valid = super().is_valid(raise_exception=raise_exception)
        if not valid:
            return valid

        purchase_invoice = PurchaseInvoice.objects.get(
            id=self.context["purchase_invoice_id"]
        )
        # A pending cheque still occupies its share of the invoice; a bounced
        # one does not, so its amount can be paid again.
        room = invoice_room(purchase_invoice)

        date_error = payment_date_error(
            purchase_invoice, self.validated_data.get("date"))
        if date_error:
            error = serializers.ValidationError({"date": date_error})
            if raise_exception:
                raise error
            self._errors.update(error.detail)
            return False

        if float(self.validated_data.get("amount") or 0) > room:
            error = serializers.ValidationError({
                "amount": f"This invoice can take at most PKR {room:,.0f} more."
            })
            if raise_exception:
                raise error
            self._errors.update(error.detail)
            return False

        return True

    def save(self, **kwargs):
        money_details = self.pop_money_details()
        receipt = PurchaseReceipt.objects.create(
            purchase_invoice_id=self.context['purchase_invoice_id'],
            **self.validated_data
        )
        return self.apply_money_details(receipt, money_details)


class SalesInvoiceItemSerializer(LineDisplayMixin, serializers.ModelSerializer):

    product = ProductVariantSerializer(read_only=True)
    unit_value = serializers.ReadOnlyField()
    extra_fields_display = serializers.SerializerMethodField()
    line_total = serializers.SerializerMethodField()

    class Meta:
        model = SalesInvoiceItem
        fields = [
            'id', 'sales_invoice', 'product', 'unit_price', 'quantity', 'returned_quantity', 'net_quantity',
            'track_code', 'notes', 'quantity_received', 'is_deducted', 'is_returned',
            'discount', 'extra_fields', 'extra_fields_display', 'line_total',
            'returnable_quantity', 'unit_value',
        ]
        # Set when the line is created, never edited in place (sales/lines.py).
        read_only_fields = ['discount', 'extra_fields']

    def update(self, instance, validated_data):

        for attr, value in validated_data.items():
            setattr(instance, attr, value)

        instance.save()
        return instance


class SimpleSalesInvoiceItemSerializer(LineDisplayMixin, serializers.ModelSerializer):

    product = ProductVariantSerializer(read_only=True)
    unit_value = serializers.ReadOnlyField()
    extra_fields_display = serializers.SerializerMethodField()
    line_total = serializers.SerializerMethodField()

    class Meta:
        model = SalesInvoiceItem
        fields = [
            'id', 'sales_invoice', 'product', 'unit_price', 'quantity', 'returned_quantity', 'net_quantity',
            'quantity_received', 'discount', 'is_deducted', 'is_returned',
            'extra_fields', 'extra_fields_display', 'line_total',
            # The units not yet returned: the Return Item popup's cap (6.3),
            # and the price a return from this line takes (after discounts,
            # without tax), shown on the Create Returned Item form.
            'returnable_quantity', 'unit_value',
        ]
        read_only_fields = ['discount', 'extra_fields']


class BasicSalesInvoiceItemSerializer(LineDisplayMixin, serializers.ModelSerializer):
    """The lines as the invoice PDF prints them."""
    product = ProductVariantSerializer(read_only=True)
    extra_fields_display = serializers.SerializerMethodField()
    line_total = serializers.SerializerMethodField()

    class Meta:
        model = SalesInvoiceItem
        fields = [
            'id', 'product', 'unit_price', 'quantity', 'returned_quantity', 'net_quantity',
            'discount', 'extra_fields_display', 'line_total',
        ]


class SalesInvoiceItemCreateSerializer(BaseItemSerializer):
    unit_price = serializers.FloatField()
    quantity_received = serializers.IntegerField(default=True)
    discount = serializers.JSONField(required=False)
    extra_fields = serializers.JSONField(required=False)

    def validate(self, attrs):
        checkSalesInvoiceItemCreateFields(attrs)
        # The same rules as a line in a whole invoice (sales/lines.py).
        attrs['extra_fields'] = clean_extra_fields(
            attrs.get('product'), attrs.get('extra_fields'), SALE)
        attrs['discount'] = clean_line_discount(
            attrs.get('discount'), (attrs.get('quantity') or 0) * (attrs.get('unit_price') or 0))
        return super().validate(attrs)

    def create(self, validated_data):

        return SalesInvoiceItem.objects.create(
            sales_invoice_id=self.context['sales_invoice_id'],
            business_id=self.context['business_id'],
            **validated_data
        )


class SalesInvoiceItemUpdateSerializer(serializers.Serializer):
    sales_invoice = serializers.PrimaryKeyRelatedField(read_only=True)
    quantity = serializers.IntegerField()
    unit_price = serializers.FloatField()
    quantity_received = serializers.IntegerField(default=True)

    def update(self, instance, validated_data):

        for attr, value in self.validated_data.items():
            setattr(instance, attr, value)

        instance.save()
        return instance


class ProjectSalesInvoiceLinker(serializers.ModelSerializer):

    class Meta:
        model = ProjectSalesInvoice
        fields = ['id', 'project']


class SalesInvoiceSerializer(serializers.ModelSerializer):

    invoice_items = SimpleSalesInvoiceItemSerializer(many=True, read_only=True)
    customer = SimpleCustomerSerializer(read_only=True)
    projects = ProjectSalesInvoiceLinker(many=True)
    payment_receipts = PaymentReceiptSerializer(many=True)
    images = SimpleInvoiceImageSerializer(many=True, read_only=True)
    # The column holds Draft, Completed or Cancelled; Overdue is worked out
    # here, because whether an invoice is overdue depends on what the khaata
    # has settled onto it and on today's date, neither of which writes to the
    # invoice. display_status is the one definition of the rule.
    status = serializers.SerializerMethodField()

    def get_status(self, obj):
        return obj.display_status

    class Meta:
        model = SalesInvoice
        fields = [
            'id', 'invoice_number', 'business', 'customer', 'date_issued', 'date_due', 'payment_status',
            'status', 'sub_total', 'tax', 'discount', 'extra_charges',
            'extra_charges_total', 'total', 'amount_paid' ,'created_by', 'created_at',
            'notes', 'is_deducted', 'invoice_items', 'projects',
            'payment_receipts', 'images', 'tax_total', 'tax_after_discount'
        ]
        # Derived from extra_charges by adjust_totals. A client-sent value is
        # ignored rather than trusted - it is the figure every revenue and
        # profit aggregate subtracts. The tax figures are the server's too:
        # tax_total from adjust_totals, the rule fixed when the invoice was
        # made (fix plan 5.1, 5.3).
        read_only_fields = ['extra_charges_total', 'tax_total', 'tax_after_discount']


class SimpleSalesInvoiceSerializer(serializers.ModelSerializer):

    customer = SimpleCustomerSerializer(read_only=True)
    total_items = serializers.SerializerMethodField()
    amount_paid = serializers.SerializerMethodField()
    projects = ProjectSalesInvoiceLinker(many=True)
    status = serializers.SerializerMethodField()

    def get_total_items(self, obj):
        """
        How many items are on the invoice - the quantities, not the rows.

        .count() answered a different question: it counted distinct product
        variants, so an invoice for six of one product reported 1. net_quantity
        rather than quantity so a returned unit stops counting, which is how
        sub_total is worked out too - otherwise a fully returned line would
        still be listed as sold.

        Summed in Python deliberately: the view prefetches invoice_items, so
        this touches the database not at all, while .count() ignored that
        prefetch and issued a COUNT per row of the list.
        """
        if type(obj) == SalesInvoice:
            items = obj.invoice_items.all()
        elif type(obj) == ProjectSalesInvoice:
            items = obj.sales_invoice.invoice_items.all()
        else:
            return None

        return sum(item.net_quantity for item in items)

    def get_amount_paid(self, obj):
        # payment_status was already here but the figure behind it was not, so
        # a list row could say PARTIALLY_PAID without saying how much. The view
        # prefetches payment_receipts__transaction_record, so the property's
        # loop costs no extra queries.
        if type(obj) == ProjectSalesInvoice:
            return obj.sales_invoice.amount_paid
        return obj.amount_paid

    def get_status(self, obj):
        # Overdue is derived, not stored - see SalesInvoiceSerializer above.
        # The list view attaches the settlement and prefetches the items, so
        # this costs no extra queries per row.
        invoice = obj.sales_invoice if type(obj) == ProjectSalesInvoice else obj
        return invoice.display_status

    class Meta:
        model = SalesInvoice
        fields = [
            'id', 'invoice_number', 'customer', 'date_issued', 'date_due',
            'payment_status', 'status', 'sub_total', 'tax', 'discount',
            'extra_charges', 'extra_charges_total', 'total',
            'amount_paid', 'total_items', 'projects', 'tax_total', 'tax_after_discount'
        ]
        read_only_fields = ['extra_charges_total', 'tax_total', 'tax_after_discount']


class SalesInvoiceCreateSerializer(ExtraChargesValidationMixin,
                                   serializers.ModelSerializer):

    business = SimpleBusinessSerializer(read_only=True)

    class Meta:
        model = SalesInvoice
        fields = [
            'id', 'invoice_number', 'business', 'customer', 'date_issued', 'date_due',
            'payment_status', 'tax', 'discount', 'extra_charges', 'notes'
        ]

    def validate(self, attrs):
        super().validate(attrs)

    def save(self, **kwargs):
        invoice = SalesInvoice.objects.create(
            business_id=self.context['business_id'],
            created_by_id=self.context['user_id'],
            **self.validated_data
        )
        # A bare invoice has no lines, so it is a draft and this records no
        # expense; called anyway so no write path is the one that forgot.
        sync_charge_expenses(invoice)
        return invoice


class SalesInvoiceUpdateSerializer(InvoiceDateAfterPaymentsMixin, ExtraChargesValidationMixin,
                                   serializers.ModelSerializer):

    class Meta:
        model = SalesInvoice
        fields = [
            'id', 'invoice_number', 'customer', 'date_issued', 'date_due',
            'payment_status', 'sub_total', 'tax', 'discount', 'extra_charges',
            'total', 'notes'
        ]

    def save(self, **kwargs):
        dated_before = stock_dates(self.instance)

        for attr, value in self.validated_data.items():
            setattr(self.instance, attr, value)

        self.instance.save()
        # A new invoice date can cross a stock count.
        if stock_dates(self.instance) != dated_before:
            reconcile_sales_invoice(self.instance)
            updateInventoryOnSale(self.instance)
        # The charges or the invoice date may have changed.
        sync_charge_expenses(self.instance)
        return self.instance


class CompleteSalesInvoiceItemSerializer(SimpleSalesInvoiceItemSerializer):
    sales_invoice = SimpleSalesInvoiceSerializer()


class RestockSerializer(serializers.Serializer):
    # No location: stock lands on the default location (plans/location-stock.md).

    def save(self, **kwargs):

        purchase_invoice_items = PurchaseInvoiceItem.objects.filter(
            purchase_invoice_id=self.context['purchase_invoice_id']
        )

        if not purchase_invoice_items:
            return False

        invoice_items_map = {
            item.product.id: item for item in purchase_invoice_items
        }

        product_ids = [item.product.id for item in purchase_invoice_items]
        product_ids = set(purchase_invoice_items.values_list(
            'product_id', flat=True))
        inventory_items = InventoryItem.objects.filter(
            inventory_id=self.context['inventory_id'],
            product_id__in=product_ids
        )

        existing_products = set(
            inventory_items.values_list('product_id', flat=True))
        new_inventory_products = product_ids - existing_products

        # Quantity and on hand move together here, as everywhere stock moves
        # (inventory.serializers.DERIVED_STOCK_FIELDS): these rows reserve
        # nothing, so on hand is the quantity.
        new_inventory_items = [InventoryItem(
            inventory_id=self.context['inventory_id'],
            business_id=self.context['business_id'],
            product_id=item.product.id,
            quantity=item.quantity,
            track_code=item.track_code,
            notes=item.notes,
            quantity_on_hand=item.quantity,
            unit_cost=item.unit_cost
        ) for item in purchase_invoice_items if item.product.id in new_inventory_products]

        for item in inventory_items:
            invoice_item = invoice_items_map.get(item.product.id)
            if invoice_item:
                item.quantity += invoice_item.quantity
                item.quantity_on_hand += invoice_item.quantity
                item.unit_cost = invoice_item.unit_cost
                item.notes = invoice_item.notes

        with transaction.atomic():
            audited_bulk_create(InventoryItem, new_inventory_items)
            audited_bulk_update(InventoryItem, inventory_items, [
                'quantity', 'quantity_on_hand',
                'unit_cost', 'notes'
            ])

        return True


class SalesInvoiceAndItemsCreateSerializer(ExtraChargesValidationMixin,
                                           serializers.ModelSerializer):

    items = serializers.ListField()
    project = serializers.IntegerField(required=False, allow_null=True)
    amount_paid = serializers.FloatField(
        required=False, allow_null=True, write_only=True)

    def validate_items(self, items):
        # Each line's extra fields and discount, and no line twice
        # (sales/lines.py). A 400 here rather than a 500 at the UNIQUE key.
        return clean_payload_lines(items, self.context['business_id'], SALE, 'unit_price')

    def save(self, **kwargs):
        items = self.validated_data.pop('items')
        project_id = self.validated_data.pop('project', None)
        amount_paid = self.validated_data.pop('amount_paid', None)

        try:
            with transaction.atomic(), audit_batched():
                sales_invoice = SalesInvoice.objects.create(
                    business_id=self.context['business_id'],
                    created_by_id=self.context['user_id'],
                    **self.validated_data
                )

                invoice_items = [SalesInvoiceItem(
                    business_id=self.context['business_id'],
                    sales_invoice_id=sales_invoice.id,
                    product_id=item['product_id'],
                    quantity=item['quantity'],
                    quantity_received=item['quantity'],
                    unit_price=item['unit_price'],
                    extra_fields=item['extra_fields'],
                    discount=item['discount'],
                ) for item in items]
                audited_bulk_create(SalesInvoiceItem, invoice_items)

                if project_id:
                    ProjectSalesInvoice.objects.create(
                        project_id=project_id,
                        sales_invoice=sales_invoice
                    )

                # Still inside the transaction: a failure in the stock or the
                # charges rolls the invoice back too, rather than leaving it
                # half processed.
                sales_invoice.refresh_from_db()
                sales_invoice.adjust_totals()
                # Status before stock: it is derived from the lines, and
                # updateInventoryOnSale only deducts for a COMPLETED invoice.
                sales_invoice.recalculate_status()
                updateInventoryOnSale(sales_invoice)
                # Usually a no-op here: with no payment yet there is no account to
                # pay the charges out of. The payment signal syncs again once one
                # arrives.
                sync_charge_expenses(sales_invoice)

                # Money received at the time of sale becomes a payment record;
                # the accounts signal mirrors it into a transaction and
                # payment_status derives from it.
                if amount_paid and float(amount_paid) > 0:
                    SalesReceipt.objects.create(
                        sales_invoice_id=sales_invoice.id,
                        amount=min(
                            float(amount_paid),
                            sales_invoice.total or float(amount_paid)
                        ),
                    )

            return sales_invoice

        except Exception as error:
            # Re-raised, not swallowed: returning None here turned a
            # failed write into a misleading 400 at the view.
            print(error)
            raise

    class Meta:
        model = SalesInvoice
        fields = [
            'invoice_number',
            'customer',
            'notes',
            'date_issued',
            'date_due',
            'discount',
            'tax',
            'extra_charges',
            'payment_status',
            'items',
            'project',
            'amount_paid'
        ]


class SalesInvoiceAndItemsUpdateSerializer(InvoiceDateAfterPaymentsMixin, ExtraChargesValidationMixin,
                                           serializers.ModelSerializer):

    items = serializers.ListField()
    project = serializers.IntegerField(required=False, allow_null=True)

    def validate_items(self, items):
        # As on create. A saved line keeps its extra fields and discount: a
        # line is not edited in place (sales/lines.py).
        saved = {line.id: line for line in SalesInvoiceItem.objects.filter(
            sales_invoice_id=self.instance.id)} if self.instance else {}
        return clean_payload_lines(items, self.context['business_id'], SALE, 'unit_price', saved)

    def save(self, **kwargs):
        items = self.validated_data.pop('items')
        project_id = self.validated_data.pop('project', None)
        project_id = int(project_id) if project_id else project_id
        # Measured before anything changes, so only the overpayment this
        # Update creates is refunded (refund_new_overpayment).
        overpaid_before = overpaid_by(self.instance)
        dated_before = stock_dates(self.instance)

        try:
            with transaction.atomic(), audit_batched():
                for attr, value in self.validated_data.items():
                    setattr(self.instance, attr, value)
                self.instance.save()

                existing_items = SalesInvoiceItem.objects.filter(
                    sales_invoice_id=self.instance.id
                )
                existing_items_map = {
                    item.id: item for item in existing_items
                }
                existing_item_ids = set(
                    existing_items.values_list('id', flat=True))

                new_items = []
                updated_items = []

                # Lines whose quantity went up. Adding a product already on
                # the invoice at the same price merges into that line on the
                # page (addOrMergeInvoiceItem), so a saved line can grow - and
                # this used to ignore it, silently losing the extra quantity.
                grown = []

                for item in items:
                    if item.get('id') in existing_item_ids:
                        invoice_item = existing_items_map.get(item['id'])
                        # The page shows and sends a line's NET quantity, after
                        # returns, so the returned units are added back to get
                        # the line's own quantity. Only an increase is applied:
                        # a smaller figure is a return, which has its own flow,
                        # or a page that has not caught up with one. Product
                        # and price are never changed here - a different price
                        # is a different line.
                        wanted = int(item['quantity']) + (invoice_item.returned_quantity or 0)
                        if wanted > invoice_item.quantity:
                            invoice_item.quantity = wanted
                            grown.append(invoice_item)
                        updated_items.append(invoice_item)
                    else:
                        new_items.append(SalesInvoiceItem(
                            business_id=self.context['business_id'],
                            sales_invoice=self.instance,
                            product_id=item['product_id'],
                            quantity=item['quantity'],
                            unit_price=item['unit_price'],
                            extra_fields=item['extra_fields'],
                            discount=item['discount'],
                        ))

                # Lines taken off go before new ones are created: a product
                # removed and added back at the same price is a new line, and
                # would otherwise be on the invoice twice for a moment
                # (unique_together on product and price).
                # Each gives its stock back first: deleting the line drops its
                # deduction ledger with it (return_removed_sales_line).
                removed = existing_items.exclude(id__in=[item.id for item in updated_items])
                for line in removed:
                    return_removed_sales_line(line)
                removed.delete()

                if new_items:
                    new_items = audited_bulk_create(SalesInvoiceItem, new_items)

                if grown:
                    audited_bulk_update(SalesInvoiceItem, grown, ['quantity'])
                    for line in grown:
                        # A line the system has already taken out of stock is
                        # re-flagged from its ledger: with the quantity up it is
                        # no longer fully deducted, so updateInventoryOnSale
                        # below takes out exactly the extra units. A line with
                        # an empty ledger is left alone - in particular the
                        # migrated lines flagged deducted so they never move
                        # stock, which a quantity change must not start doing.
                        if line.restocks.exists():
                            line.update_restock_flags()

                self.instance.refresh_from_db()
                self.instance.adjust_totals()
                # Deliberately here and not beside the invoice save above: the
                # lines are only final once the new ones are created and the
                # removed ones deleted, and the status is derived from them.
                self.instance.recalculate_status()
                # The date may have moved across a stock count: lines change
                # sides before the deduction pass (sales/stock_rule.py).
                if stock_dates(self.instance) != dated_before:
                    reconcile_sales_invoice(self.instance)
                updateInventoryOnSale(self.instance)
                # After the status: a draft or cancelled invoice records none.
                sync_charge_expenses(self.instance)
                # Paid for more than it now bills: the excess goes back.
                refund_new_overpayment(
                    self.instance, overpaid_before, self.context.get('user_id'))

                # Handle Projects Addition/Updation/Deletion Logic
                if not project_id:
                    ProjectSalesInvoice.objects.filter(
                        sales_invoice=self.instance).delete()
                else:
                    ProjectSalesInvoice.objects.filter(
                        sales_invoice=self.instance).exclude(project_id=project_id).delete()
                    ProjectSalesInvoice.objects.get_or_create(
                        project_id=project_id,
                        sales_invoice=self.instance
                    )

                return self.instance

        except Exception as error:
            # Re-raised, not swallowed: returning None here turned a
            # failed write into a misleading 400 at the view.
            print(error)
            raise

    class Meta:
        model = SalesInvoice
        fields = [
            'invoice_number',
            'customer',
            'notes',
            'date_issued',
            'date_due',
            'discount',
            'tax',
            'extra_charges',
            'payment_status',
            'items',
            'project'
        ]


class SalesReceiptCreateSerializer(PaymentReceiptCreateSerializer):

    def is_valid(self, *, raise_exception=False):
        # See PurchaseReceiptCreateSerializer.is_valid for why field validation
        # now runs first.
        valid = super().is_valid(raise_exception=raise_exception)
        if not valid:
            return valid

        sales_invoice = SalesInvoice.objects.get(
            id=self.context["sales_invoice_id"]
        )
        # A pending cheque still occupies its share of the invoice; a bounced
        # one does not, so its amount can be paid again.
        room = invoice_room(sales_invoice)

        date_error = payment_date_error(
            sales_invoice, self.validated_data.get("date"))
        if date_error:
            error = serializers.ValidationError({"date": date_error})
            if raise_exception:
                raise error
            self._errors.update(error.detail)
            return False

        if float(self.validated_data.get("amount") or 0) > room:
            error = serializers.ValidationError({
                "amount": f"This invoice can take at most PKR {room:,.0f} more."
            })
            if raise_exception:
                raise error
            self._errors.update(error.detail)
            return False

        return True

    def save(self, **kwargs):
        money_details = self.pop_money_details()
        receipt = SalesReceipt.objects.create(
            sales_invoice_id=self.context['sales_invoice_id'],
            **self.validated_data
        )
        return self.apply_money_details(receipt, money_details)


class ReturnedItemSerializer(serializers.ModelSerializer):
    """
    A return as the Returned Items list shows it (fix plan 6.3): both kinds,
    from an invoice or not. invoice_item is null on a return with no invoice;
    product, customer and sales_invoice are read off the return itself, so
    neither kind needs its line to be shown.
    """

    invoice_item = CompleteSalesInvoiceItemSerializer(read_only=True)
    product = ProductVariantSerializer(read_only=True)
    customer_name = serializers.SerializerMethodField()
    sales_invoice = serializers.SerializerMethodField()
    value = serializers.ReadOnlyField()
    cash_back = serializers.SerializerMethodField()

    class Meta:
        model = ReturnedItem
        fields = [
            'id', 'invoice_item', 'product', 'customer', 'customer_name',
            'sales_invoice', 'return_date', 'quantity', 'unit_price', 'value',
            'unit_cost', 'cash_back', 'money_entry', 'lowers_invoice',
            'is_damaged', 'reason', 'is_returned', 'return_type',
            'created_at', 'updated_at',
        ]

    def get_customer_name(self, instance):
        return instance.customer.name if instance.customer_id else None

    def get_sales_invoice(self, instance):
        line = instance.invoice_item
        if line is None:
            return None
        invoice = line.sales_invoice
        return {'id': invoice.id, 'invoice_number': invoice.invoice_number,
                'date_issued': invoice.date_issued}

    def get_cash_back(self, instance):
        entry = instance.money_entry
        return abs(entry.amount) if entry is not None else None


class ReturnedItemCreateUpdateSerializer(serializers.ModelSerializer):
    """
    Saves a return (fix plan 6). Two ways in:

    - the Return Item popup on an invoice line: the line comes from the URL
      (context invoice_item_id), and the popup sends quantity, return_date,
      reason and is_damaged;
    - the Create form on the Returned Items page: an invoice line, or a
      product with or without a customer, plus the cash given back.

    One return is one product (owner, 4 Dec). A return from an invoice takes
    its customer and its line's price after discounts, without tax, and is
    capped at the line's units not yet returned. Saving never touches stock:
    Restock does. Every new return counts on its own date (lowers_invoice
    False); only those saved before the release lower their invoice.
    """

    invoice_item = serializers.PrimaryKeyRelatedField(
        queryset=SalesInvoiceItem.objects.none(), required=False, allow_null=True)
    product = serializers.PrimaryKeyRelatedField(
        queryset=ProductVariant.objects.none(), required=False, allow_null=True)
    customer = serializers.PrimaryKeyRelatedField(
        queryset=Customer.objects.none(), required=False, allow_null=True)
    quantity = serializers.IntegerField(min_value=1)
    return_date = serializers.DateField(required=False)
    unit_price = serializers.FloatField(required=False, allow_null=True, min_value=0)
    # The Cash given back switch and the account the cash left.
    cash_back = serializers.BooleanField(write_only=True, required=False, default=False)
    account = serializers.PrimaryKeyRelatedField(
        queryset=MoneyAccount.objects.none(), write_only=True, required=False,
        allow_null=True)

    class Meta:
        model = ReturnedItem
        fields = [
            'id', 'invoice_item', 'product', 'customer', 'quantity', 'return_date',
            'unit_price', 'reason', 'is_damaged', 'cash_back', 'account',
        ]

    # Once restocked or added back, stock or the invoice has already moved, so
    # only these can change (owner, 4 Dec).
    AFTER_RETURNED = ('reason', 'is_damaged')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        business_id = self.context.get('business_id')
        if business_id:
            self.fields['invoice_item'].queryset = SalesInvoiceItem.objects.filter(
                business_id=business_id)
            self.fields['product'].queryset = ProductVariant.objects.filter(
                base__business_id=business_id)
            self.fields['customer'].queryset = Customer.objects.filter(
                business_id=business_id)
            self.fields['account'].queryset = MoneyAccount.objects.filter(
                business_id=business_id, is_active=True)

    def validate(self, attrs):
        if self.instance is None:
            return self._validate_new(attrs)
        return self._validate_edit(self.instance, attrs)

    def _line(self, attrs):
        line_id = self.context.get('invoice_item_id')
        if line_id is None:
            return attrs.get('invoice_item')
        line = (SalesInvoiceItem.objects
                .filter(pk=line_id, business_id=self.context.get('business_id'))
                .first())
        if line is None:
            raise serializers.ValidationError({'invoice_item': 'This invoice line was not found.'})
        return line

    @staticmethod
    def _check_date(line, day):
        issued = line.sales_invoice.date_issued
        if issued and day < local_date(issued):
            raise serializers.ValidationError({
                'return_date': 'A return cannot be dated before its invoice '
                               f'({local_date(issued):%d/%m/%Y}).'})

    @staticmethod
    def _check_quantity(line, quantity, own=0):
        room = line.returnable_quantity + own
        if quantity > room:
            raise serializers.ValidationError({
                'quantity': f'At most {room} of this line can still be returned.'})

    def _validate_new(self, attrs):
        line = self._line(attrs)
        attrs['return_date'] = attrs.get('return_date') or timezone.localdate()

        if line is not None:
            invoice = line.sales_invoice
            if invoice.status in invoice.CANCELLED_STATUSES + invoice.DRAFT_STATUSES:
                raise serializers.ValidationError({
                    'invoice_item': 'A draft or cancelled invoice has no sale to return.'})
            customer = attrs.get('customer')
            if customer is not None and customer.pk != invoice.customer_id:
                raise serializers.ValidationError({
                    'customer': 'This invoice belongs to another customer.'})
            self._check_date(line, attrs['return_date'])
            self._check_quantity(line, attrs['quantity'])
            attrs['invoice_item'] = line
            attrs['product'] = line.product
            attrs['customer'] = invoice.customer
            # The line's price after discounts, without tax; not typed.
            attrs['unit_price'] = line.unit_value()
        else:
            product = attrs.get('product')
            if product is None:
                raise serializers.ValidationError({'product': 'Pick the product that came back.'})
            if attrs.get('unit_price') is None:
                # Blank takes the stock price (owner, 27 Nov).
                stock_price = (InventoryItem.objects
                               .filter(business_id=self.context.get('business_id'),
                                       product=product)
                               .values_list('unit_price', flat=True).first())
                if stock_price is None:
                    raise serializers.ValidationError({
                        'unit_price': 'This product has no stock price. Enter a price.'})
                attrs['unit_price'] = stock_price
            attrs['unit_price'] = money2(attrs['unit_price'])

        if attrs.get('cash_back'):
            if attrs.get('account') is None:
                raise serializers.ValidationError({
                    'account': 'Pick the money account the cash was given from.'})
            if round(attrs['quantity'] * attrs['unit_price']) < 1:
                raise serializers.ValidationError({
                    'cash_back': 'This return is worth nothing, so no cash can be given back.'})
        return attrs

    def _validate_edit(self, instance, attrs):
        # Who and what it was cannot change: delete and enter it again.
        for name, current in (('invoice_item', instance.invoice_item),
                              ('product', instance.product),
                              ('customer', instance.customer)):
            if name in attrs and attrs[name] != current:
                raise serializers.ValidationError({
                    name: 'This cannot be changed. Delete the return and enter it again.'})
            attrs.pop(name, None)
        attrs.pop('cash_back', None)
        attrs.pop('account', None)

        changes = {name for name, value in attrs.items()
                   if getattr(instance, name) != value}
        if instance.is_returned:
            locked = changes - set(self.AFTER_RETURNED)
            if locked:
                raise serializers.ValidationError({
                    name: 'Only the reason and the damaged tick can change once '
                          'the return is restocked or added back.'
                    for name in sorted(locked)})

        line = instance.invoice_item
        if 'unit_price' in changes:
            if line is not None or instance.lowers_invoice:
                raise serializers.ValidationError({
                    'unit_price': "A return from an invoice takes its line's price."})
            if attrs['unit_price'] is None:
                raise serializers.ValidationError({'unit_price': 'Enter a price.'})
            attrs['unit_price'] = money2(attrs['unit_price'])
        if line is not None:
            if 'return_date' in changes:
                self._check_date(line, attrs['return_date'])
            if 'quantity' in changes:
                self._check_quantity(line, attrs['quantity'], own=instance.quantity)
        return attrs

    def create(self, validated_data):
        cash_back = validated_data.pop('cash_back', False)
        account = validated_data.pop('account', None)
        request = self.context.get('request')
        user_id = getattr(getattr(request, 'user', None), 'id', None)

        with transaction.atomic():
            returned = ReturnedItem.objects.create(
                business_id=self.context['business_id'],
                lowers_invoice=False,
                **validated_data)
            if cash_back:
                returned.money_entry = record_return_cash(returned, account, user_id)
                returned.save(update_fields=['money_entry'])
        return returned

    def update(self, instance: ReturnedItem, validated_data):
        old_quantity = instance.quantity

        for attr, value in validated_data.items():
            setattr(instance, attr, value)

        with transaction.atomic():
            instance.save()
            if instance.lowers_invoice and instance.invoice_item_id and instance.return_type != 'to_invoice':
                # The old rule: the line carries the return, and its post_save
                # recomputes the invoice total.
                line = instance.invoice_item
                line.returned_quantity += instance.quantity - old_quantity
                line.save(update_fields=['returned_quantity'])
            follow_return_cash(instance)

        return instance


class RecentSalesSerializer(serializers.ModelSerializer):

    class Meta:
        model = SalesInvoice
        fields = ['id', 'product_name']


class GenerateInvoiceSerializer(serializers.ModelSerializer):

    business = BusinessSerializer()
    customer = SimpleCustomerSerializer()
    invoice_items = BasicSalesInvoiceItemSerializer(many=True)
    amount_paid = serializers.FloatField(read_only=True)

    class Meta:
        model = SalesInvoice
        fields = [
            'id', 'created_at', 'date_issued', 'business', 'customer',
            'invoice_number', 'invoice_items', 'discount', 'tax', 'sub_total',
            'extra_charges', 'extra_charges_total', 'total', 'amount_paid'
        ]


class PurchaseQuotationItemSerializer(BaseItemSerializer):
    unit_price = serializers.FloatField()
    supplier = SupplierSerializer()
    is_fulfilled = serializers.BooleanField()


class SimplePurchaseQuotationItemSerializer(serializers.ModelSerializer):
    product = ProductVariantSerializer()
    supplier = SimpleSupplierSerializer()

    class Meta:
        model = PurchaseQuotationItem
        fields = ['id', 'purchase_quotation', 'supplier',
                  'product', 'quantity', 'unit_price', 'is_fulfilled']


class PurchaseQuotationItemCreateUpdateSerializer(serializers.ModelSerializer):

    def save(self, **kwargs):
        return PurchaseQuotationItem.objects.create(
            business_id=self.context['business_id'],
            purchase_quotation_id=self.context['purchase_quotation_id'],
            **self.validated_data
        )

    def update(self, instance, validated_data):
        return super().update(instance, validated_data)

    class Meta:
        model = PurchaseQuotationItem
        fields = ['id', 'product', 'supplier',
                  'quantity', 'unit_price', 'notes']


class PurchaseQuotationSerializer(serializers.ModelSerializer):

    created_by = SimpleUserSerializer(read_only=True)
    items = SimplePurchaseQuotationItemSerializer(many=True)

    class Meta:
        model = PurchaseQuotation
        fields = [
            'id', 'business', 'quotation_no', 'created_by',
            'created_at', 'updated_at', 'notes', 'status',
            'items'
        ]


class PurchaseQuotationCreateSerializer(serializers.ModelSerializer):

    def save(self, **kwargs):
        return PurchaseQuotation.objects.create(
            business_id=self.context['business_id'],
            created_by_id=self.context['user_id'],
            **self.validated_data
        )

    class Meta:
        model = PurchaseQuotation
        fields = ['id', 'quotation_no', 'status', 'notes']


class PurchaseQuotationAndItemsCreateSerializer(serializers.ModelSerializer):
    items = serializers.ListField()
    created_by = SimpleUserSerializer(read_only=True)

    def save(self, **kwargs):
        items = self.validated_data.pop('items')

        with transaction.atomic():
            quotation = PurchaseQuotation.objects.create(
                business_id=self.context['business_id'],
                created_by_id=self.context['user_id'],
                **self.validated_data
            )

            quotation_items = []
            for item in items:
                quotation_items.append(PurchaseQuotationItem(
                    business_id=self.context['business_id'],
                    purchase_quotation=quotation,
                    **item
                ))

            audited_bulk_create(PurchaseQuotationItem, quotation_items)

        return quotation

    class Meta:
        model = PurchaseQuotation
        fields = [
            'id', 'quotation_no', 'created_by',
            'created_at', 'updated_at', 'notes', 'status',
            'items'
        ]


class PurchaseQuotationAndItemsUpdateSerializer(serializers.ModelSerializer):

    items = serializers.ListField()

    def save(self, **kwargs):
        items = self.validated_data.pop('items')

        try:
            with transaction.atomic():
                for attr, value in self.validated_data.items():
                    setattr(self.instance, attr, value)
                self.instance.save()

                existing_items = PurchaseQuotationItem.objects.filter(
                    purchase_quotation_id=self.instance.id
                )
                existing_items_map = {
                    item.id: item for item in existing_items
                }
                existing_item_ids = set(
                    existing_items.values_list('id', flat=True))

                new_items = []
                updated_items = []

                for item in items:
                    # this block essentially does nothing as quotation items
                    # can't be updated on the frontend currently.
                    # attr updation commented as functionality not on frontend yet.

                    if item.get('id', None) in existing_item_ids:
                        quotation_item = existing_items_map.get(item['id'])
                        # invoice_item.product_id = item['product_id']
                        # invoice_item.quantity = item['quantity']
                        # invoice_item.unit_price = item['unit_price']
                        updated_items.append(quotation_item)
                    else:
                        new_items.append(PurchaseQuotationItem(
                            business_id=self.context['business_id'],
                            purchase_quotation=self.instance,
                            product_id=item['product_id'],
                            supplier_id=item['supplier_id'],
                            quantity=item['quantity'],
                            unit_price=item['unit_price']
                        ))

                if new_items:
                    new_items = audited_bulk_create(
                        PurchaseQuotationItem, new_items)

                # Items on the frontend can't be updated,
                # They can either be created or deleted.

                # if updated_items:
                #     SalesInvoiceItem.objects.bulk_update(updated_items, [
                #         'product', 'quantity', 'unit_price'
                #     ])

                updated_ids = [item.id for item in updated_items]
                new_ids = [item.id for item in new_items]
                existing_items = existing_items.exclude(
                    id__in=updated_ids+new_ids)
                existing_items.delete()

                self.instance.refresh_from_db()
                return self.instance

        except Exception as error:
            # Re-raised, not swallowed: returning None here turned a
            # failed write into a misleading 400 at the view.
            print(error)
            raise

    class Meta:
        model = PurchaseQuotation
        fields = [
            'id', 'quotation_no', 'notes', 'status', 'items'
        ]
