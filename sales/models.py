from calendar import monthrange
from datetime import datetime
from typing import Dict, List
from django.db import models
from django.db.models import Avg, Sum, F, Q
from django.core.exceptions import ValidationError
from django.conf import settings
from django.utils import timezone
from root.utils import generateTransactionId, local_date
from root.models import Business, BusinessConfig, Customer, BaseItem, Supplier, Location, BaseQuerySet
from root.moments import IssuedMomentField, MomentField, local_day
from audit.helpers import audited_update
from audit.context import automatic
from inventory.costing import money2
from .lines import line_tax as _line_tax, line_total as _line_total, no_discount, no_tax

# A database default of {} for a JSON column, for the code still live during a
# deploy: it inserts lines without the column and would otherwise hit NOT NULL
# (backlog/0006 learnt this). Value({}, JSONField()) adapts to jsonb on
# PostgreSQL and to text on SQLite.
EMPTY_JSON = models.Value({}, output_field=models.JSONField())
# The same for a line's discount: never empty, 0% when there is none.
NO_DISCOUNT_JSON = models.Value(no_discount(), output_field=models.JSONField())
NO_TAX_JSON = models.Value(no_tax(), output_field=models.JSONField())


# Create your models here.

class SalesConfig(models.Model):
    business_config = models.OneToOneField(
        BusinessConfig, on_delete=models.CASCADE, related_name="sales_config")
    on_sale_auto_update_inventory = models.BooleanField(default=True)
    on_purchase_auto_update_inventory = models.BooleanField(default=True)
    is_returned_items_enabled = models.BooleanField(default=False)


class BaseRestock(models.Model):

    quantity = models.PositiveIntegerField(default=0)
    # auto_now_add would use the server's OS date rather than TIME_ZONE.
    received_at = models.DateField(
        default=timezone.localdate, null=True, blank=True)
    # Optional link to external txn
    notes = models.TextField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True
        ordering = ['-created_at']


class PaymentReceipt(models.Model):

    amount = models.FloatField(default=0.0)
    desc = models.CharField(max_length=512, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class SettledInvoiceMixin:
    """
    What an invoice has been paid, shared by sales and purchase invoices.

    Two layers, always in this order (credit-debit-notes plan, section 4):

    1. receipts_paid - payments recorded against THIS invoice. Stored; the
       owner chose them.
    2. pool_applied - the share of the party's unnamed money (credit notes,
       on-account payments, overpayments, a credit opening balance) that the
       khaata settles onto this invoice, opening balance first and then
       oldest-first. Computed by accounts.settlement, never stored.

    amount_paid is the sum, so every reader that means "how much of this
    invoice is settled" - status, pending balance, the WhatsApp message -
    agrees with the khaata.
    """

    @property
    def receipts_paid(self):
        # Python-side sum so prefetched receipts are reused on list views.
        # Only money that has actually cleared pays the invoice down — a
        # pending or bounced cheque is recorded against it but settles
        # nothing until it clears. The settlement engine reads THIS, never
        # amount_paid, which would recurse into it.
        total = 0
        for receipt in self.payment_receipts.all():
            transaction = getattr(receipt, 'transaction_record', None)
            if transaction and transaction.status != 'C':
                continue
            total += receipt.amount or 0
        return total

    @property
    def receipts_live(self):
        """
        receipts_paid plus what pending cheques have claimed on this invoice.
        The same rule as sales.utils.LIVE_RECEIPT, summed in Python so the
        prefetched receipts are reused: a bounced cheque frees its share.
        """
        total = 0
        for receipt in self.payment_receipts.all():
            transaction = getattr(receipt, 'transaction_record', None)
            if transaction and transaction.status not in ('C', 'PEN'):
                continue
            total += receipt.amount or 0
        return total

    @property
    def reserved_pool_applied(self):
        """
        pool_applied as it will be once every pending on-account cheque
        clears. Only invoice_room reads it: a cheque that has not cleared
        settles nothing, but the invoices it will settle must not be offered
        for payment again meanwhile.
        """
        cached = getattr(self, '_reserved_pool_applied', None)
        if cached is None:
            from accounts.settlement import attach_settlement
            attach_settlement([self], include_pending=True)
            cached = self._reserved_pool_applied
        return cached

    @property
    def pool_applied(self):
        """
        Cached on the instance: accounts.settlement.attach_settlement sets it
        for a whole page of invoices in one pass per party. A lone invoice
        computes its party's khaata on first use.
        """
        cached = getattr(self, '_pool_applied', None)
        if cached is None:
            # Function-level import: accounts imports this module at load
            # time, so importing accounts back at module level would make a
            # cycle on startup.
            from accounts.settlement import attach_settlement
            attach_settlement([self])
            cached = self._pool_applied
        return cached

    @property
    def returns_credited(self):
        """What returns pay off on this invoice; a sales invoice overrides it."""
        return 0

    @property
    def amount_paid(self):
        return self.receipts_paid + self.returns_credited + self.pool_applied

    @property
    def payment_status(self):
        """
        Always derived - from the invoice's own payments plus what the khaata
        settles onto it. Never stored, never set by hand.
        """
        paid = self.amount_paid
        invoice_total = self.total or 0

        if invoice_total > 0 and paid >= invoice_total:
            return 'P'
        if paid > 0:
            return 'PP'
        return 'PEN'


# Extra charges are part of every sales figure: `total` carries them, and
# revenue, the dashboard sales total, the monthly trend and profit all sum
# `total`. They used to be subtracted again from all four. That stopped when
# each charge started being recorded as an expense (sync_charge_expenses in
# sales/utils.py): the charge counts as revenue, the expense takes it back
# out, and profit nets them. Subtracting the charge as well would count it
# out twice.


class SalesInvoiceQuerySet(BaseQuerySet):

    pass


class SalesInvoiceManager(models.Manager):

    def get_queryset(self):
        return SalesInvoiceQuerySet(self.model)

    def total_sales(self, business_id, num_days=None):
        queryset = self.get_queryset().for_business(business_id)

        if num_days:
            queryset = queryset.in_period(num_days)

        return queryset.aggregate(total=Sum("total"))["total"] or 0

    def monthly_sales_trend(self, business_id):
        return self.get_queryset().monthly_trend(business_id, 'total')

    def recent_sales(self, business_id):
        queryset = (self.get_queryset().for_business(business_id)
                    .prefetch_related('invoice_items__product__base')
                    .order_by('-created_at')[:4])

        res = []
        for sale in queryset:
            invoice_items = sale.invoice_items.all()
            for item in invoice_items:
                res.append({
                    "id": sale.id,
                    "product": f"{item.product.base.name} ({item.product.name})",
                    "quantity": item.quantity,
                    "price": item.unit_price
                })

        return res[:6]

    def average_order_value(self, business_id):
        # `total` is nullable and stays NULL until adjust_totals runs, which only
        # happens when an invoice has line items - so a saved invoice with none
        # crashed the Python-level sum this used to do. SQL AVG is also the right
        # semantic, not just the safe one: it drops NULL rows from the numerator
        # AND the denominator, so an itemless shell no longer counts as a zero
        # value order and drags the average down, while an invoice that really
        # totals 0.0 still counts. Returns 0 for a business with no invoices,
        # matching total_sales above. A cancelled invoice was never an order,
        # so it stays out of the average as it does out of every other figure.
        queryset = self.get_queryset().for_business(business_id).exclude(
            status__in=self.model.CANCELLED_STATUSES)

        return int(queryset.aggregate(avg=Avg("total"))["avg"] or 0)

    ### The two below are the absolute-window siblings of total_sales and
    ### total_invoices, written for the targets module. They differ from those
    ### deliberately: an explicit date range instead of a relative one, the
    ### invoice date instead of created_at, cancelled invoices excluded, and
    ### optional filters. The originals are left as they are because existing
    ### dashboards depend on them.

    def revenue(self, business_id, date_from, date_to,
                customer_id=None, created_by_id=None, status=None):
        """
        Invoiced sales value over an absolute window, dated on the invoice.

        Cancelled invoices and drafts never count: a draft isn't a sale yet,
        the same rule as the khaata and profit_estimate (fix plan 1.2).

        Extra charges included: see the note above SalesInvoiceQuerySet.
        Sales tax left out, as profit leaves it out (fix plan 5.1): it is
        collected for the government, not earned. Sales targets read this.
        """
        sales = (
            self.get_queryset()
            .for_business(business_id)
            .exclude(status__in=self.model.CANCELLED_STATUSES + self.model.DRAFT_STATUSES)
            .in_range('date_issued__date', date_from, date_to)
            .filter_optional(
                customer_id=customer_id,
                created_by_id=created_by_id,
                status=status,
            )
            .aggregate(value=Sum('total'), tax=Sum('tax_total'))
        )
        return (sales['value'] or 0) - (sales['tax'] or 0)

    def invoice_count(self, business_id, date_from, date_to,
                      customer_id=None, created_by_id=None, status=None):
        """How many invoices revenue() would have summed."""
        return (
            self.get_queryset()
            .for_business(business_id)
            .exclude(status__in=self.model.CANCELLED_STATUSES + self.model.DRAFT_STATUSES)
            .in_range('date_issued__date', date_from, date_to)
            .filter_optional(
                customer_id=customer_id,
                created_by_id=created_by_id,
                status=status,
            )
            .count()
        )


class SalesInvoice(SettledInvoiceMixin, models.Model):

    # Status is derived, not chosen. An invoice is a Draft until it carries a
    # line, Completed once it does, and Overdue while it is unpaid past its due
    # date. Cancelling is the one transition a person makes, and it sticks.
    #
    #   ("S",  "SENT")                 removed - no client used it
    #   ("PC", "PARTIALLY_COMPLETED")  removed - it was never a document state,
    #                                  only a copy of how much stock had moved,
    #                                  and writing it over the user's choice is
    #                                  what made an edited invoice unfixable.
    SALES_INVOICE_STATUS_CHOICES = [
        ("D", "DRAFT"),
        ("O", "OVERDUE"),
        ("X", "CANCELLED"),
        ("C", "COMPLETED"),
    ]

    # Which states mean the sale never happened. Kept here rather than imported
    # from accounts, which imports this module and cannot be imported back.
    # Note 'C' means COMPLETED here and CANCELLED on a purchase invoice.
    CANCELLED_STATUSES = ["X"]
    # Not confirmed yet, so not a debt: left out of the khaata with cancelled.
    DRAFT_STATUSES = ["D"]
    # Set by a person and never recalculated away.
    MANUAL_STATUSES = ["X"]
    # Worked out on every read and never stored: whether an invoice is overdue
    # depends on what it has been paid, and the khaata settles that on read
    # (accounts/settlement.py stores nothing). It also changes when the date
    # rolls over, with no write to the invoice at all, so a stored value would
    # be wrong by construction and there is no scheduler here to refresh it.
    DERIVED_ONLY_STATUSES = ["O"]

    PAYMENT_STATUS_CHOICES = [
        ("P", "PAID"),
        ("PP", "PARTIALLY_PAID"),
        ("PEN", "PENDING"),
        ("RF", "REFUNDED"),
        ("C", "CANCELLED"),
    ]

    invoice_number = models.CharField(max_length=256, null=True, blank=True)
    business = models.ForeignKey(Business, models.CASCADE)
    customer = models.ForeignKey(
        Customer, models.CASCADE, related_name='sale_invoices')
    # Editable, so a sale entered a day late can carry the day it happened.
    # The screens send a date; the time follows the owner's rule
    # (root/moments.py): now for today, 15:00 for another day, its first
    # time kept when the date is edited.
    date_issued = IssuedMomentField(default=timezone.now)
    date_due = models.DateField(null=True, blank=True)
    # 'D' as a plain string. This read SALES_INVOICE_STATUS_CHOICES[2], which
    # is the whole ("O", "OVERDUE") tuple rather than a code - and once SENT
    # and PARTIALLY_COMPLETED were removed, index 2 became CANCELLED, which
    # would have quietly dropped every defaulted invoice out of the khaata.
    status = models.CharField(
        max_length=256, choices=SALES_INVOICE_STATUS_CHOICES, default='D')
    sub_total = models.FloatField(null=True, blank=True)
    tax = models.JSONField(
        null=True,
        blank=True,
        default=dict,
        help_text='e.g., {"value": 10.0, "type": "percentage" or "amount"}'
    )
    discount = models.JSONField(
        null=True,
        blank=True,
        default=dict,
        help_text='e.g., {"value": 10.0, "type": "percentage" or "amount"}'
    )
    # The tax this invoice charges, in rupees, as adjust_totals worked it out
    # (fix plan 5.1). Sales tax is collected for the government, not earned,
    # so profit takes it out of revenue.
    tax_total = models.FloatField(default=0)
    # A percentage tax is charged on the price after the invoice's discount
    # (fix plan 5.3). Invoices made before that rule keep the old one, tax on
    # the price before the discount, so no total a customer was given moves.
    tax_after_discount = models.BooleanField(default=True)
    # Named charges added after tax - delivery, labour, a cutting fee. A list
    # rather than a column per charge, because which ones a shop adds is its
    # own business and they differ per invoice.
    extra_charges = models.JSONField(
        null=True,
        blank=True,
        default=list,
        help_text='e.g., [{"label": "Delivery", "amount": 500.0}]'
    )
    # Denormalised from extra_charges by adjust_totals, and written nowhere
    # else. It is what keeps "revenue excluding charges" a plain subtraction in
    # SQL: summing inside a JSON column is not portable between the SQLite used
    # in development and the PostgreSQL used in production. sub_total is
    # already exactly this kind of stored derivation.
    extra_charges_total = models.FloatField(default=0.0)
    total = models.FloatField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, models.CASCADE, 'created_sales_invoices'
    )
    created_at = models.DateTimeField(auto_now_add=True)
    notes = models.TextField(null=True, blank=True)
    is_deducted = models.BooleanField(default=False)

    objects = SalesInvoiceManager()

    def update_deduction_flags(self):
        """
        Whether every line has left stock. A stock fact only - it no longer
        touches `status`, which is what made an invoice stick on PARTIALLY
        COMPLETED for ever once a line was added during an update.
        """
        items = self.invoice_items.all()
        self.is_deducted = bool(items) and all(
            item.is_deducted for item in items)

    @property
    def amount_due(self):
        """
        What is still owed: the total less its own receipts AND whatever the
        party's khaata settles onto it. Never negative-by-rounding.
        """
        return round(float(self.total or 0) - float(self.amount_paid or 0), 2)

    @property
    def is_overdue(self):
        # The same epsilon accounts/settlement.py uses, so a rounding tail
        # cannot make a settled invoice look overdue.
        return bool(
            self.date_due
            and self.date_due < timezone.localdate()
            and self.amount_due > 0.005
        )

    @property
    def display_status(self):
        """
        The status a person should see. The single definition of the rule:
        the serializers, the list filter and recalculate_status all read it,
        so they cannot drift apart.
        """
        if self.status in self.MANUAL_STATUSES:
            return self.status
        # len() rather than .exists(): the list view prefetches invoice_items,
        # and len() reuses that cache while .exists() costs a query per row.
        if not len(self.invoice_items.all()):
            return 'D'
        if self.is_overdue:
            return 'O'
        return 'C'

    @property
    def stored_status(self):
        """display_status with Overdue folded back into Completed."""
        derived = self.display_status
        return 'C' if derived in self.DERIVED_ONLY_STATUSES else derived

    @automatic('signal:recalculate_status')
    def recalculate_status(self):
        """
        Bring the stored status back in line with the invoice's contents.

        Written with a queryset update rather than self.save(): that fires no
        signals, so a status write can never re-enter the item/invoice save
        cycle that adjust_totals already runs inside. The in-memory value is
        set too, so the response serialises the new status without a refetch.
        """
        new_status = self.stored_status
        if new_status == self.status:
            return False
        self.status = new_status
        audited_update(SalesInvoice.objects.filter(pk=self.pk), status=new_status)
        # A draft that became a sale now takes a cost, and back (5.4).
        from inventory.costing import sales_invoice_changed
        sales_invoice_changed(self)
        return True

    def __str__(self):
        return f"{self.id}-{self.invoice_number}-{self.total}-{self.status}"

    @property
    def returns_credited(self):
        """
        What this invoice's returns have paid off on it (fix plan 6.1): the
        value of its counting returns. A return pays its own invoice first,
        like a payment that names it, so payment status, what is still owed
        and invoice_room all take it off. accounts.settlement sets
        `_returns_credited` for a whole page in one query.
        """
        cached = getattr(self, '_returns_credited', None)
        if cached is None:
            cached = ReturnedItem.objects.counting().filter(
                invoice_item__sales_invoice_id=self.pk).value()
            self._returns_credited = cached
        return cached

    def discount_share(self):
        """
        The part of sub_total the invoice's own discount takes off, 0 to 1:
        what a return gives back of each line after the line's discount.
        """
        subtotal = float(self.sub_total or 0)
        if not self.discount or subtotal <= 0:
            return 0.0
        if self.discount.get('type') == 'percentage':
            share = float(self.discount.get('value') or 0) / 100
        elif self.discount.get('type') == 'amount':
            share = float(self.discount.get('value') or 0) / subtotal
        else:
            share = 0.0
        return min(max(share, 0.0), 1.0)

    def extra_charges_sum(self):
        """
        This invoice's named charges, totalled.

        Tolerant of a malformed row rather than raising: adjust_totals runs
        from a signal on every item save, and an exception there would fail a
        write the serializer has already accepted. The serializer is what
        rejects a bad charge, at the point a person can still be told about it.
        """
        total = 0.0
        for charge in (self.extra_charges or []):
            try:
                total += float(charge.get('amount') or 0)
            except (AttributeError, TypeError, ValueError):
                continue
        return round(total, 2)

    @automatic('signal:adjust_totals')
    def adjust_totals(self):
        items = self.invoice_items.exclude(returned_quantity = F("quantity"))
        if not items:
            # An invoice with no lines keeps a NULL total, which
            # average_order_value relies on to drop it from the average rather
            # than counting it as an order worth nothing. Its charges are left
            # on the record but are not a total on their own: a delivery fee
            # with nothing being delivered is an invoice still being written.
            return

        # Each line after its own discount (sales/lines.py: line_total). So
        # sub_total is after line discounts, and the invoice's discount and tax
        # below work on it - Invoice.jsx recomputes them from sub_total too.
        #
        # This replaces a line-discount loop that never worked: it only ran
        # when the invoice had no discount at all (the screens always send one,
        # even 0), took a percentage off one unit rather than the line, and
        # read item.tax - which a line does not have - for an amount.
        subtotal = sum(item.line_total for item in items)

        # The invoice's own discount, on top of the lines'.
        discount = 0
        if self.discount:
            if self.discount["type"] == "percentage":
                discount += self.discount["value"]/100 * subtotal

            elif self.discount["type"] == "amount":
                discount += self.discount["value"]

            else:
                raise Exception("incorrect value")

        # Tax on the invoice. A percentage is charged on the price after the
        # invoice's discount, or before it on an invoice made under the old
        # rule (tax_after_discount).
        tax = 0
        if self.tax:
            if self.tax['type'] == "percentage":
                taxable = subtotal - discount if self.tax_after_discount else subtotal
                tax = taxable * (self.tax['value']/100)

            elif self.tax['type'] == "amount":
                tax += self.tax['value']

            else:
                raise Exception("incorrect value")

        # Charges are added after tax and are not part of sub_total.
        #
        # Both matter. Invoice.jsx recomputes a percentage tax and discount
        # from sub_total to print them, so folding the charges in would have it
        # charge tax on the delivery fee; and adding them before tax would
        # charge real tax on it here. A charge is a pass-through, so it is
        # taxed by neither.
        charges = self.extra_charges_sum()

        self.sub_total = subtotal
        self.extra_charges_total = charges
        self.tax_total = tax
        self.total = subtotal + tax - discount + charges
        self.save(update_fields=["sub_total", "total", "extra_charges_total", "tax_total"])

    # is_fulfilled() stood here and was dead: nothing called it, and it
    # assigned self.is_restocked / self.is_partially_restocked, which are
    # PurchaseInvoice fields that SalesInvoice does not have - so it would
    # have raised had anything ever reached it. It also set status = 'C',
    # which is now derived. Removed with the rest of the status overload.

    def items_by_product(self) -> Dict[int, List['SalesInvoiceItem']]:
        """
        This invoice's lines grouped by product - a LIST per product, because
        one product may now appear on several lines at different prices.

        It used to be {product_id: item}, which silently kept only the last
        line, so stock for every earlier line of the same product was never
        deducted. The purchase side keeps its one-item map: its lines are
        still unique per product.
        """
        grouped: Dict[int, List['SalesInvoiceItem']] = {}
        for item in self.invoice_items.all():
            grouped.setdefault(item.product_id, []).append(item)
        return grouped


class SalesInvoiceItemQuerySet(BaseQuerySet):
    pass


class SalesInvoiceItemManager(models.Manager):

    def get_queryset(self):
        return SalesInvoiceItemQuerySet(self.model)
    
    def total_items_sold(self, business_id, num_days):
        queryset = self.get_queryset().for_business(business_id).in_period(num_days)
        total_items = 0

        for item in queryset:
            total_items += item.quantity

        return total_items

    def net_items_sold(self, business_id, date_from, date_to,
                       customer_id=None, product_id=None,
                       product_variant_id=None, created_by_id=None):
        """
        Quantity sold less quantity returned, over an absolute window.

        The subtraction is done in SQL with F(): net_quantity is a Python
        property and cannot be used in an aggregate. A fully returned line
        nets to zero on its own, so do not reach for adjust_totals's
        .exclude(returned_quantity=F('quantity')) — that drops whole rows,
        which is wrong when summing a difference.

        Tenancy goes through the invoice rather than the item's own
        business_id: the invoice is the authority, and it is the path
        profit_estimate already uses.

        product_id filters the Product while product_variant_id filters the
        variant, because BaseItem.product points at ProductVariant. It reads
        backwards; it is not a mistake.
        """
        return (
            self.get_queryset()
            .filter(sales_invoice__business_id=business_id)
            .exclude(sales_invoice__status__in=SalesInvoice.CANCELLED_STATUSES)
            .in_range('sales_invoice__date_issued__date', date_from, date_to)
            .filter_optional(
                sales_invoice__customer_id=customer_id,
                product__base_id=product_id,
                product_id=product_variant_id,
                sales_invoice__created_by_id=created_by_id,
            )
            .aggregate(value=Sum(F('quantity') - F('returned_quantity')))['value'] or 0
        )


class SalesInvoiceItem(BaseItem):
    sales_invoice = models.ForeignKey(
        SalesInvoice, models.CASCADE, related_name='invoice_items'
    )
    unit_price = models.FloatField(null=True, blank=True)
    # What one unit cost the business on the sale's date: the product's
    # weighted-average cost then (fix plan 5.4, inventory/costing.py). Profit
    # reads it, so a later purchase never reprices a past sale. Set by the
    # cost rebuild only; None on a draft or cancelled invoice, and for a
    # product nothing has priced.
    unit_cost_at_sale = models.FloatField(null=True, blank=True)
    # Off this line: {"type": "percentage" | "amount", "value": n}, an amount
    # being off the whole line. Canonical (sales/lines.py), and 0% - never
    # empty or NULL - for none, because it is part of the UNIQUE key below: the same
    # product at the same price with another discount is another line.
    discount = models.JSONField(
        # blank: a form may leave it out and get the 0% default. Never NULL
        # or empty in the table (sales/lines.py).
        blank=True,
        default=no_discount,
        db_default=NO_DISCOUNT_JSON,
        help_text='e.g., {"type": "percentage" or "amount", "value": 10.0}; '
                  '{"type": "percentage", "value": 0} for none'
    )
    quantity_received = models.IntegerField(default=0)
    returned_quantity = models.PositiveIntegerField(default=0)
    is_deducted = models.BooleanField(default=False)
    # Dated on or before its product's stock count, so the count already
    # includes it: marked done without moving stock (sales/stock_rule.py).
    stock_skipped = models.BooleanField(default=False)
    # The answers to the product's extra fields, {"<field id>": value} - the
    # colour code. Written only in the canonical form of sales/lines.py, and
    # {} rather than NULL, because it is part of the UNIQUE key below.
    # db_default so the code still live during a deploy can insert lines.
    extra_fields = models.JSONField(default=dict, db_default=EMPTY_JSON, blank=True)

    objects = SalesInvoiceItemManager()

    @property
    def net_quantity(self):
        return self.quantity - self.returned_quantity

    @property
    def line_total(self):
        """What this line bills: its net quantity at its price, less its
        discount (sales/lines.py: line_total)."""
        return _line_total(self.unit_price, self.quantity, self.net_quantity, self.discount)

    @property
    def is_returned(self):
        return self.quantity == self.returned_quantity
    
    @property
    def is_partially_returned(self):
        return self.returned_quantity > 0 and not self.is_returned

    @property
    def returnable_quantity(self):
        """
        The units not yet returned, which caps a new return (fix plan 6.3).
        returned_quantity holds only the returns saved before the release
        (less those added back); the newer ones are counted here, so the
        line's own figures and the invoice total stay as they are.
        """
        newer = sum(r.quantity for r in self.returns.all()
                    if not r.lowers_invoice and r.return_type != 'to_invoice')
        return max(self.quantity - self.returned_quantity - newer, 0)

    def unit_value(self):
        """
        One unit's worth to a return, without tax (owner, 4 Dec): the price
        after the line's discount and the invoice's, 2 dp.
        """
        if not self.quantity:
            return 0.0
        after_line = _line_total(self.unit_price, self.quantity, self.quantity,
                                 self.discount) / self.quantity
        share = self.sales_invoice.discount_share()
        return money2(after_line * (1 - share))

    def compute_restock_delta(self) -> int:
        """
        Sum up all past restocks to find out how many units remain to add.
        """
        agg = self.restocks.aggregate(total=models.Sum('quantity'))
        prev = agg.get('total') or 0
        return getattr(self, 'quantity') - prev

    def update_restock_flags(self, deducted=None):
        """
        Whether this line has fully left stock.

        Read from the deduction ledger, not from quantity_received. The two
        disagree: compute_restock_delta() above measures what is left to
        deduct as quantity minus the logged deductions, while this used to
        compare quantity_received - a field the sales update path never set.
        So a line could be fully deducted in the ledger and still be flagged
        partial for ever, which is exactly what pinned an edited invoice to
        PARTIALLY COMPLETED.

        Only ever called right after a deduction is logged, so the ledger is
        current when it runs. Pass `deducted` when the caller knows the
        ledger's total already.
        """
        if deducted is None:
            deducted = self.restocks.aggregate(
                total=models.Sum('quantity'))['total'] or 0
        self.is_deducted = deducted >= self.quantity
        self.save(update_fields=['is_deducted'])
    
    def __str__(self):
        return f'{self.id}_{self.product.base.name} ({self.product.name})_{self.sales_invoice.id}_{self.sales_invoice.invoice_number}'
    
    class Meta:
        # unit_price is part of the key: a shop bills the same product at
        # different prices on one invoice - four paint colours off one base
        # product, an old price beside a new one - and that was a 500 while
        # the key was (invoice, product) alone. Billing it twice at the SAME
        # price is still refused, because that is a double-entered line: the
        # invoice screen merges it into the existing row's quantity instead.
        # extra_fields and discount join the key: a gallon in colour 1453 and
        # one in 5674, or one at 10% off, at the same price are separate
        # lines (sales/lines.py).
        unique_together = [('sales_invoice', 'product', 'unit_price', 'extra_fields', 'discount')]


class SalesReceipt(PaymentReceipt):

    sales_invoice = models.ForeignKey(SalesInvoice, on_delete=models.CASCADE, related_name='payment_receipts')


class PurchaseInvoiceQuerySet(BaseQuerySet):
    pass


class PurchaseInvoiceManager(models.Manager):

    def get_queryset(self):
        return PurchaseInvoiceQuerySet(self.model)

    def total_purchases(self, business_id, num_days=None):
        queryset = self.get_queryset().for_business(business_id)

        if num_days:
            queryset = queryset.in_period(num_days)

        return queryset.aggregate(total=Sum("total"))["total"] or 0

    def purchase_value(self, business_id, date_from, date_to,
                       supplier_id=None, created_by_id=None, status=None):
        """
        Invoiced purchase value over an absolute window, dated on the invoice.

        Net of line discounts: it adds up invoice totals, and a purchase
        line's discount comes off its line (sales/lines.py). A purchase invoice
        has no discount of its own, only its lines do.
        """
        return (
            self.get_queryset()
            .for_business(business_id)
            .exclude(status__in=self.model.CANCELLED_STATUSES)
            .in_range('date_issued__date', date_from, date_to)
            .filter_optional(
                supplier_id=supplier_id,
                created_by_id=created_by_id,
                status=status,
            )
            .aggregate(value=Sum('total'))['value'] or 0
        )

    def purchase_invoice_count(self, business_id, date_from, date_to,
                               supplier_id=None, created_by_id=None, status=None):
        """How many invoices purchase_value() would have summed."""
        return (
            self.get_queryset()
            .for_business(business_id)
            .exclude(status__in=self.model.CANCELLED_STATUSES)
            .in_range('date_issued__date', date_from, date_to)
            .filter_optional(
                supplier_id=supplier_id,
                created_by_id=created_by_id,
                status=status,
            )
            .count()
        )

    def total_pending_invoices(self, business_id):
        """
        Invoices not yet paid in full - by their own payments AND what the
        supplier's khaata settles onto them, the same payment_status the
        purchases table shows. Drafts and cancelled invoices are not debts,
        so they are not pending either.

        This used to count every invoice whose own receipts fell short,
        cancelled ones included, so an invoice the khaata had settled stayed
        "pending" here for ever.
        """
        # Function-level import: accounts imports this module at load time.
        from accounts.settlement import attach_settlement

        model = self.model
        invoices = list(
            self.get_queryset()
            .for_business(business_id)
            .exclude(status__in=model.CANCELLED_STATUSES + model.DRAFT_STATUSES)
            .prefetch_related('payment_receipts__transaction_record')
        )
        attach_settlement(invoices)
        return sum(1 for invoice in invoices if invoice.payment_status != 'P')


class PurchaseInvoice(SettledInvoiceMixin, models.Model):

    PURCHASE_INVOICE_STATUS_CHOICES = [
        ("D", "DRAFT"),
        ("R", "RECEIVED"),
        ("PR", "PARTIALLY_RECEIVED"),
        ("C", "CANCELLED"),
        ("O", "OVERDUE"),
    ]

    # 'C' is CANCELLED on a purchase invoice and COMPLETED on a sales one.
    # Always reach for this constant; a literal here is the likeliest way to
    # get a purchase figure wrong.
    CANCELLED_STATUSES = ["C"]
    # Not confirmed yet, so not a debt: left out of the khaata with cancelled.
    DRAFT_STATUSES = ["D"]

    PAYMENT_STATUS_CHOICES = [
        ("P", "PAID"),
        ("PP", "PARTIALLY_PAID"),
        ("PEN", "PENDING"),
        ("RF", "REFUNDED"),
        ("C", "CANCELLED")
    ]

    invoice_number = models.CharField(max_length=256, null=True, blank=True)
    business = models.ForeignKey(
        Business, models.CASCADE, related_name='purchase_invoices')
    # CASCADE, as for sales invoices: a supplier role is never deleted on its
    # own, and deleting the person removes everything about them, after the
    # user has seen the list (People, register S1).
    supplier = models.ForeignKey(
        Supplier, models.CASCADE, related_name='purchase_invoices')
    # Editable, so a purchase entered a day late can carry the day it happened.
    # created_at cannot do this job: it is auto_now_add, so a quarterly purchase
    # target would count a late-entered invoice in the wrong quarter for good.
    # Its time follows the owner's rule, as a sale's does (root/moments.py).
    date_issued = IssuedMomentField(default=timezone.now)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    date_due = models.DateField(null=True, blank=True)
    tax = models.JSONField(
        null=True,
        blank=True,
        default=dict,
        help_text='e.g., {"value": 10.0, "type": "percentage" or "amount"}'
    )
    status = models.CharField(
        max_length=256, choices=PURCHASE_INVOICE_STATUS_CHOICES, default=PURCHASE_INVOICE_STATUS_CHOICES[1])
    sub_total = models.FloatField(null=True, blank=True)
    total = models.FloatField(null=True, blank=True)
    goods_received = models.IntegerField(null=True, blank=True)
    # When the goods arrived (root/moments.py); the stock rule judges the
    # purchase by it when there is one.
    delivery = MomentField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, models.DO_NOTHING, related_name='created_purchase_invoices')
    notes = models.TextField(null=True, blank=True)
    is_restocked = models.BooleanField(default=False)
    is_partially_restocked = models.BooleanField(default=False)

    objects = PurchaseInvoiceManager()

    def __str__(self):
        return f"{self.id}-{self.invoice_number}-{self.total}-{self.status}"

    def computed_totals(self):
        """
        (sub_total, total) as the stored lines make them. Writes nothing.

        Shared by adjust_totals and the recompute_purchase_totals command, so
        a repair can never disagree with the figure a save would produce.

        Read from the database, never from self.invoice_items.all(). The
        viewset fetches invoices with prefetch_related('invoice_items'), so on
        an instance from get_object() .all() returns the item list cached
        before the update - and the total was being worked out from the old
        items and saved, while the update page (which adds up in the browser)
        showed the right figure. A total is a write; it has to see what is
        actually stored. The sales twin already queries, through its
        .exclude().
        """
        subtotal, line_taxes, tax = self.total_parts()
        return subtotal, subtotal + line_taxes + tax

    def total_parts(self):
        """
        (sub_total, line taxes, invoice tax) as the stored lines make them,
        read fresh for the reason computed_totals gives. The total is their
        sum; stock cost (sales/utils.py: stock_unit_cost) needs them apart.
        """
        items = list(PurchaseInvoiceItem.objects.filter(purchase_invoice_id=self.pk))
        # Each line after its own discount (sales/lines.py: line_total).
        subtotal = sum(item.line_total for item in items)
        # Each line's own tax, on the line before its discount (line_tax).
        # Not part of sub_total, so the invoice's tax below is never charged
        # on it.
        line_taxes = sum(item.line_tax for item in items)

        # The tax on the whole invoice, on the sub_total as before.
        tax = 0
        if self.tax:
            if self.tax["type"] == "percentage":
                tax = subtotal * (self.tax['value']/100)

            elif self.tax['type'] == "amount":
                tax += self.tax['value']

            else:
                raise Exception("incorrect value")

        return subtotal, line_taxes, tax

    @automatic('signal:adjust_totals')
    def adjust_totals(self):
        self.sub_total, self.total = self.computed_totals()
        self.save(update_fields=["sub_total", "total"])

    def is_fulfilled(self):
        for item in self.invoice_items.all():
            if not item.is_restocked:
                self.is_restocked = False
                self.is_partially_restocked = True
                return

        self.is_restocked = True
        self.is_partially_restocked = False
        self.status = 'R'

    def map_to_products(self) -> Dict[int, 'PurchaseInvoiceItem']:
        # Fresh, not self.invoice_items.all(): see computed_totals.
        lines = PurchaseInvoiceItem.objects.filter(purchase_invoice_id=self.pk)
        return {item.product_id: item for item in lines}

    def update_restock_flags(self):

        items = list(PurchaseInvoiceItem.objects.filter(purchase_invoice_id=self.pk))
        if len(items) == 0:
            return

        restocked = 0
        for obj in items:
            if obj.is_partially_restocked:
                self.is_partially_restocked = True

            if obj.is_restocked:
                restocked += 1

        if restocked == len(items):
            self.is_partially_restocked = False
            self.is_restocked = True
            self.status = 'R'


class PurchaseInvoiceItemQuerySet(BaseQuerySet):

    pass


class PurchaseInvoiceItemManager(models.Manager):

    def get_queryset(self):
        return PurchaseInvoiceItemQuerySet(self.model, using=self._db)

    def units_purchased(self, business_id, date_from, date_to,
                        supplier_id=None, product_id=None,
                        product_variant_id=None):
        """
        Units bought over an absolute window, dated on the invoice.

        Gross, and it can only be gross: PurchaseInvoiceItem has no
        returned_quantity, and ReturnedItem points only at SalesInvoiceItem,
        so a purchase return is not recorded anywhere in the system. The
        catalogue entry states this in words so the card can too.

        As with the sales item, product_id filters the Product and
        product_variant_id the variant, because BaseItem.product is a
        ProductVariant.
        """
        return (
            self.get_queryset()
            .filter(purchase_invoice__business_id=business_id)
            .exclude(purchase_invoice__status__in=PurchaseInvoice.CANCELLED_STATUSES)
            .in_range('purchase_invoice__date_issued__date', date_from, date_to)
            .filter_optional(
                purchase_invoice__supplier_id=supplier_id,
                product__base_id=product_id,
                product_id=product_variant_id,
            )
            .aggregate(value=Sum('quantity'))['value'] or 0
        )


class PurchaseInvoiceItem(BaseItem):
    purchase_invoice = models.ForeignKey(
        PurchaseInvoice, models.CASCADE, related_name='invoice_items')
    unit_cost = models.FloatField()
    quantity_received = models.IntegerField(default=0)
    is_restocked = models.BooleanField(default=False)
    # See SalesInvoiceItem.stock_skipped.
    stock_skipped = models.BooleanField(default=False)
    is_partially_restocked = models.BooleanField(default=False)
    # See SalesInvoiceItem.extra_fields.
    extra_fields = models.JSONField(default=dict, db_default=EMPTY_JSON, blank=True)
    # See SalesInvoiceItem.discount. It lowers what the stock cost: morph()
    # sends the cost per unit after it.
    discount = models.JSONField(
        # blank: a form may leave it out and get the 0% default. Never NULL
        # or empty in the table (sales/lines.py).
        blank=True,
        default=no_discount,
        db_default=NO_DISCOUNT_JSON,
        help_text='e.g., {"type": "percentage" or "amount", "value": 10.0}; '
                  '{"type": "percentage", "value": 0} for none'
    )
    # The tax the supplier's bill charges on this line (sales/lines.py). A
    # percentage is on quantity x unit cost before the discount. It adds to
    # the invoice total and what is owed; stock cost does not include it.
    tax = models.JSONField(
        blank=True,
        default=no_tax,
        db_default=NO_TAX_JSON,
        help_text='e.g., {"type": "percentage" or "amount", "value": 18}; '
                  '{"type": "percentage", "value": 0} for none'
    )

    objects = PurchaseInvoiceItemManager()

    @property
    def line_total(self):
        """What this line costs: quantity at unit cost, less its discount.
        A purchase line has no returns, so its net quantity is its quantity."""
        return _line_total(self.unit_cost, self.quantity, self.quantity, self.discount)

    @property
    def line_tax(self):
        """What this line's own tax charges (sales/lines.py: line_tax)."""
        return _line_tax(self.unit_cost, self.quantity, self.tax)

    @property
    def net_unit_cost(self):
        """The cost of one unit after the line's discount: what the stock is
        worth, and so what profit's cost of goods uses."""
        # No discount (0%): the unit cost exactly as it was entered, so a
        # line without one moves stock at the very figure it always did -
        # dividing back out would round a cost like 33.333333.
        if not self.quantity or not (self.discount or {}).get('value'):
            return self.unit_cost
        return round(self.line_total / self.quantity, 4)

    def clean(self):
        super().clean()
        if self.is_restocked and self.is_partially_restocked:
            raise ValidationError(
                "Either 'is_restocked' or 'is_partially_restocked' must be True, but not both.")

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    def morph(self):
        
        '''
        converts purchase invoice item into inventory item
        '''

        return {
            "business_id": self.business.id,
            "inventory_id": self.business.inventory_glance.id,
            "product_id": self.product.id,
            "quantity": self.quantity,
            "track_code": self.track_code,
            "notes": self.notes,
            "last_transaction": generateTransactionId(self),
            # After the line's discount: a discount on the purchase lowers
            # what the stock cost.
            "unit_cost": self.net_unit_cost,
            "quantity_received": self.quantity_received
        }

    def compute_restock_delta(self) -> int:
        """
        Sum up all past restocks to find out how many units remain to add.
        """
        agg = self.restocks.aggregate(total=models.Sum('quantity'))
        prev = agg.get('total') or 0
        return getattr(self, 'quantity') - prev

    def update_restock_flags(self):
        """
        Exactly one of is_restocked / is_partially_restocked should be True.
        """

        full = (self.quantity_received >= self.quantity)
        self.is_restocked = full
        self.is_partially_restocked = not full
        self.save(update_fields=['is_restocked', 'is_partially_restocked'])

    class Meta:
        # As on SalesInvoiceItem, with unit_cost too: the screens merge lines
        # on product and cost, and a key of product alone refused a second
        # line at another cost only when it reached the database.
        # The line's tax too: the same product at the same cost and discount
        # but another tax is another line (sales/lines.py).
        unique_together = [('purchase_invoice', 'product', 'unit_cost', 'extra_fields', 'discount', 'tax')]
        # constraints = [
            
        #     models.CheckConstraint(
        #         check=~(models.Q(is_restocked=True) &
        #                 models.Q(is_partially_restocked=True)),
        #         name='is_restocked_and_is_partially_restocked_mutually_exclusive_pii'
        #     )
            
        # ]


class PurchaseReceipt(PaymentReceipt):
    
    purchase_invoice = models.ForeignKey(PurchaseInvoice, on_delete=models.CASCADE, related_name='payment_receipts')
    desc = models.CharField(max_length=512, null=True, blank=True)


class PurchaseInvoiceItemRestock(BaseRestock):
    purchase_invoice = models.ForeignKey(
        PurchaseInvoice, models.CASCADE, related_name='restocks')
    purchase_invoice_item = models.ForeignKey(
        PurchaseInvoiceItem, models.CASCADE, related_name='restocks')

    def __str__(self):
        return f"{self.purchase_invoice.id}: {self.purchase_invoice_item.product.base.name} ({self.purchase_invoice_item.product.name}) x {self.quantity}"


class SalesInvoiceItemDeduction(BaseRestock):
    sales_invoice = models.ForeignKey(
        SalesInvoice, models.CASCADE, related_name='restocks')
    sales_invoice_item = models.ForeignKey(
        SalesInvoiceItem, models.CASCADE, related_name='restocks')

    def __str__(self):
        return f"{self.sales_invoice.id}: {self.sales_invoice_item.product.base.name} ({self.sales_invoice_item.product.name}) x {self.quantity}"


# Dead. Nothing creates a SalesReservation anywhere, and nothing reads one:
# it was meant to hold stock for an invoice that had not completed yet, which
# the derived status made unnecessary - an invoice with lines is complete and
# its stock has left. The table is kept rather than dropped because a migration
# to remove it would have to be reversed by hand if reserving is ever wanted,
# and an empty table costs nothing. The `deductions` accessors it defines are
# the confusing part: the real deduction ledger is SalesInvoiceItemDeduction,
# reached through `restocks`.
class SalesReservation(BaseRestock):
    sales_invoice = models.ForeignKey(
        SalesInvoice, models.CASCADE, related_name='deductions')
    sales_invoice_item = models.ForeignKey(
        SalesInvoiceItem, models.CASCADE, related_name='deductions')

    def __str__(self):
        return f"{self.sales_invoice.id}: {self.sales_invoice_item.product.base.name} ({self.sales_invoice_item.product.name}) x {self.quantity}"


class PurchaseQuotation(models.Model):

    PQ_STATUSES = [
        ("D", "Draft"),
        ("S", "Sent"),
        ("A", "Accepted"),
        ("R", "Rejected"),
        ("X", "Cancelled"),
    ]

    business = models.ForeignKey(
        Business, on_delete=models.CASCADE, related_name='purchase_quotations')
    quotation_no = models.CharField(max_length=256, null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    status = models.CharField(max_length=256, choices=PQ_STATUSES, default="D")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    notes = models.TextField(null=True, blank=True)


class PurchaseQuotationItem(BaseItem):
    purchase_quotation = models.ForeignKey(
        PurchaseQuotation, on_delete=models.CASCADE, related_name='items'
    )
    supplier = models.ForeignKey(Supplier, models.CASCADE, related_name='quotation_items')
    unit_price = models.FloatField(null=True, blank=True)
    is_fulfilled = models.BooleanField(default=False)


# SalesQuotation*
# Payment*
# Inter Account Transfer
# Bank Reconciliations
# Witholding Tax
# Debit Notes
# Inventory Write Offs
# Production Orders
# Employees
# Employee Payslips
# Master Account Functionality
# Folders
# Financial Reports


class ReturnedItemsQuerySet(BaseQuerySet):

    def counting(self):
        """
        The returns that count on their own date (fix plan 6.1): saved after
        the release, not added back to their invoice, and not from a draft or
        cancelled invoice - a sale that does not count has no return that
        does. Each one credits its customer's khaata and comes off revenue in
        its own month.
        """
        return (self.filter(lowers_invoice=False)
                .exclude(return_type='to_invoice')
                .exclude(Q(invoice_item__isnull=False)
                         & Q(invoice_item__sales_invoice__status__in=(
                             SalesInvoice.CANCELLED_STATUSES + SalesInvoice.DRAFT_STATUSES))))

    def with_value(self):
        """`amount`: quantity x unit_price, the return's worth without tax."""
        return self.annotate(amount=models.ExpressionWrapper(
            F('quantity') * F('unit_price'), output_field=models.FloatField()))

    def value(self):
        return self.with_value().aggregate(total=Sum('amount'))['total'] or 0


class ReturnedItemManager(models.Manager.from_queryset(ReturnedItemsQuerySet)):
    # From the queryset, so ReturnedItem.objects.counting() works directly.

    def get_queryset(self):
        return ReturnedItemsQuerySet(self.model, using=self._db)

    def total_returned_items(self, business_id, num_days=None):
        queryset = self.get_queryset().for_business(business_id)

        if num_days:
            queryset = queryset.in_period(num_days)

        return queryset.count()


class ReturnedItem(models.Model):

    RETURN_TYPES = [
        ("to_invoice", "To Invoice"),
        ("to_inventory", "To Inventory"),
    ]

    business = models.ForeignKey(
        Business, 
        on_delete=models.CASCADE, 
        related_name='returned_items'
    )
    # The sale line it came back from. Empty on a return entered with no
    # invoice (fix plan 6.2).
    invoice_item = models.ForeignKey(
        SalesInvoiceItem,
        on_delete=models.CASCADE,
        related_name='returns',
        null=True, blank=True,
    )
    # What came back: the line's product, or the one picked when there is no
    # invoice. One return is one product.
    product = models.ForeignKey(
        'root.ProductVariant', models.CASCADE,
        related_name='returns', null=True, blank=True)
    # Whose khaata it credits: the invoice's customer (kept in step with it,
    # sales.signals), the one picked, or nobody.
    customer = models.ForeignKey(
        Customer, models.CASCADE,
        related_name='returns', null=True, blank=True)
    # When the goods came back (root/moments.py). The khaata, profit and the
    # cost walk all read it; created_at is only when it was typed.
    return_date = MomentField(default=timezone.now)
    # Per unit, without tax (owner, 4 Dec): the line's price after its own
    # and the invoice's discount, or the price entered for a return with no
    # invoice. 2 dp. Empty on a return saved before the release, whose value
    # is already out of its invoice's total.
    unit_price = models.FloatField(null=True, blank=True)
    # Per unit, what the units went back into stock at: the line's cost at
    # sale, or the average on the return date with no invoice. Set by the
    # cost walk (inventory/costing.py) once restocked; cost of goods sold
    # falls by quantity x unit_cost then.
    unit_cost = models.FloatField(null=True, blank=True)
    # Saved before the release (fix plan 6.1): the old rule, under which the
    # return lowers its invoice through the line's returned_quantity. Set by
    # migration 0040 on every return that existed; never on a new one.
    lowers_invoice = models.BooleanField(default=False)
    # The cash given back: a Sales Return Refund on the customer's khaata, or
    # a cash adjustment when there is no customer. Deleted with the return.
    money_entry = models.ForeignKey(
        'accounts.Transaction', models.SET_NULL,
        related_name='sales_returns', null=True, blank=True)
    # The popup's Description and the Create form's Notes.
    reason = models.TextField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    quantity = models.IntegerField(default=0)
    return_type = models.CharField(
        max_length=256, choices=RETURN_TYPES,
        null=True, blank=True
    )
    is_damaged = models.BooleanField(default=False)
    objects = ReturnedItemManager()

    @property
    def is_returned(self):
        if self.return_type == None:
            return False

        return True

    @property
    def value(self):
        """What the return is worth, without tax; None under the old rule."""
        if self.unit_price is None:
            return None
        return money2(self.quantity * self.unit_price)

    def __str__(self):
        product = self.product or (self.invoice_item.product if self.invoice_item else None)
        name = f"{product.base.name} ({product.name})" if product else "a product"
        source = (f" from Invoice {self.invoice_item.sales_invoice.invoice_number}"
                  if self.invoice_item else "")
        return f"Return for {name}{source} on {local_day(self.return_date)}"



class InvoiceImage(models.Model):
    """
    A photo attached to a sales or a purchase invoice. Several per invoice: a
    shop photographs the signed delivery note, the goods as they arrived and
    the supplier's own bill, and all three belong to the same invoice.

    Two nullable foreign keys rather than one generic relation. It is how
    "one of these two" is already modelled here - PartyPayment and the source
    links on Transaction both do it - and it keeps the database able to say
    what an image belongs to: a generic key is an opaque (type, id) pair that
    no join and no `on_delete` understands.

    Exactly one of the two is set, which `clean` and the CheckConstraint below
    both insist on. A payment image is a different thing and is not stored
    here: a payment carries at most one, on the transaction it is mirrored
    into, which needs no table of its own.
    """

    sales_invoice = models.ForeignKey(
        SalesInvoice, models.CASCADE, related_name='images',
        null=True, blank=True)
    purchase_invoice = models.ForeignKey(
        PurchaseInvoice, models.CASCADE, related_name='images',
        null=True, blank=True)
    image = models.ImageField(upload_to='invoices')
    caption = models.CharField(max_length=256, null=True, blank=True)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, models.SET_NULL,
        related_name='uploaded_invoice_images', null=True, blank=True)
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        # Newest first: the last photo taken is the one being looked for.
        ordering = ['-uploaded_at', '-id']
        constraints = [
            models.CheckConstraint(
                check=(
                    Q(sales_invoice__isnull=False,
                      purchase_invoice__isnull=True)
                    | Q(sales_invoice__isnull=True,
                        purchase_invoice__isnull=False)
                ),
                name='invoice_image_belongs_to_exactly_one_invoice',
            ),
        ]

    def clean(self):
        # The constraint is the guarantee; this is what turns a violation into
        # a readable error in the admin instead of an IntegrityError.
        if bool(self.sales_invoice_id) == bool(self.purchase_invoice_id):
            raise ValidationError(
                'An invoice image belongs to exactly one invoice - either a '
                'sales invoice or a purchase invoice, not both and not '
                'neither.'
            )

    @property
    def invoice(self):
        """Whichever invoice this image is attached to."""
        return self.sales_invoice or self.purchase_invoice

    def __str__(self):
        return f"Image for invoice {self.invoice_id_label} ({self.image.name})"

    @property
    def invoice_id_label(self):
        invoice = self.invoice
        if not invoice:
            return 'unattached'
        return invoice.invoice_number or invoice.id
