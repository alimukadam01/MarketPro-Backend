"""
Services (Services plan, Phase I): the services a business gets.

A Job is a kind of work - polish, carpentry - rated by one of the units or
per job. A WorkerRate is what one worker charges for one job from a date:
rates are only ever added, so the rate on any day is the latest one on or
before it.

A service invoice is what a worker sends for the work: one worker, lines of
jobs. ServiceInvoice and ServiceLine hold what every kind shares; Phase I has
one kind, ServicePurchaseInvoice - the services the business buys. Phase II
adds the services it sells beside it, on the same bases.

A job can add its cost to stock (Job.adds_to_cost), as a product can ask for
an extra field: only then does a line of it name a stock row ("Add cost to"),
and the job says whether it must. The line's cost - after its discount, plus
its tax and its share of the invoice's tax - is added to that row's value on
the invoice date (services/costing.py). A line with no stock row is a
service expense: it comes off profit on the invoice date (P1, P11).

Status is derived, as a sales invoice's: Draft until the invoice has a
worker and at least one job, Completed once it has both, Overdue while a
Completed one is unpaid past its due date. Cancelling is the one status a
person sets, and it sticks until reinstated. Only a Completed (or Overdue)
invoice counts, on the khaata and in cost, and only it takes payments; a
draft and a cancelled one count nowhere (P3).
"""
from django.conf import settings
from django.db import models
from django.utils import timezone

from audit.helpers import audited_update

from root.models import BaseQuerySet, Business, Unit, Worker
from root.moments import IssuedMomentField
from sales.lines import line_tax as _line_tax, line_total as _line_total, no_discount, no_tax
from sales.models import PaymentReceipt, SettledInvoiceMixin


# ── jobs and rates ────────────────────────────────────────────────────────────

class Job(models.Model):
    """One kind of work the business has done for it, such as Polish."""

    PER_JOB = 'Per job'

    business = models.ForeignKey(Business, models.CASCADE, related_name='jobs')
    name = models.CharField(max_length=256)
    # What its quantity counts: one of the units (sq ft, piece), or none for
    # a job charged as a whole (Per job). Hours come in Phase II (P7).
    unit = models.ForeignKey(Unit, models.SET_NULL, null=True, blank=True, related_name='+')
    description = models.TextField(null=True, blank=True)
    # Off: kept with its history, no longer offered for new lines.
    is_active = models.BooleanField(default=True)
    # On: a line of this job is asked for the stock row its cost goes on
    # ("Add cost to"); off, its lines are service expenses. Turning it off
    # leaves the lines already entered as they are, as unticking an extra
    # field on a product does.
    adds_to_cost = models.BooleanField(default=False)
    # With adds_to_cost: a line cannot be saved without its stock row.
    stock_row_required = models.BooleanField(default=False)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = BaseQuerySet.as_manager()

    class Meta:
        ordering = ['name', 'id']

    def __str__(self):
        return self.name

    @property
    def rated_by(self):
        return self.unit.name if self.unit_id else self.PER_JOB


class WorkerRateQuerySet(BaseQuerySet):

    def in_force(self, worker_id, job_id, day):
        """The rate for this worker and job on `day`, or None."""
        return (self.filter(worker_id=worker_id, job_id=job_id, effective_from__lte=day)
                .order_by('-effective_from', '-id').first())


class WorkerRate(models.Model):
    """
    What one worker charges for one job, from a date. Only added, never
    changed: a new rate is a new row, so the history stays (P7). It fills a
    line's rate, which can still be changed on the line.
    """

    business = models.ForeignKey(Business, models.CASCADE, related_name='+')
    job = models.ForeignKey(Job, models.CASCADE, related_name='rates')
    worker = models.ForeignKey(Worker, models.CASCADE, related_name='rates')
    rate = models.FloatField()
    effective_from = models.DateField()
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    objects = WorkerRateQuerySet.as_manager()

    class Meta:
        ordering = ['-effective_from', '-id']

    def __str__(self):
        return f"{self.worker_id}-{self.job_id}-{self.rate}@{self.effective_from}"


# ── service invoices: the shared bases ───────────────────────────────────────

def invoice_tax(tax, sub_total):
    """The tax on a whole invoice: a percentage of its sub_total or an
    amount, as on a purchase invoice."""
    tax = tax if isinstance(tax, dict) else {}
    value = float(tax.get('value') or 0)
    if tax.get('type') == 'percentage':
        return float(sub_total or 0) * value / 100
    if tax.get('type') == 'amount':
        return value
    return 0.0


class ServiceInvoice(SettledInvoiceMixin, models.Model):
    """
    What every service invoice shares: its number, date, status, tax and
    totals. A concrete kind adds who it is with and names its LINE_MODEL.
    """

    DRAFT = 'D'
    COMPLETED = 'C'
    # Never stored: a Completed invoice unpaid past its due date shows it.
    OVERDUE = 'O'
    CANCELLED = 'X'
    STATUS_CHOICES = [(DRAFT, 'DRAFT'), (COMPLETED, 'COMPLETED'), (OVERDUE, 'OVERDUE'),
                      (CANCELLED, 'CANCELLED')]
    # The khaata and the stock cost read these, as they do a purchase's.
    CANCELLED_STATUSES = [CANCELLED]
    DRAFT_STATUSES = [DRAFT]
    # The one a person sets (cancel); the others follow from the invoice.
    MANUAL_STATUSES = [CANCELLED]

    LINE_MODEL = None   # set by each kind

    # Typed, optional: the number on the worker's own bill (P8).
    invoice_number = models.CharField(max_length=256, null=True, blank=True)
    business = models.ForeignKey(Business, models.CASCADE, related_name='%(class)ss')
    # Its time follows the owner's rule, as an invoice's does (root/moments.py).
    date_issued = IssuedMomentField(default=timezone.now)
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default=DRAFT)
    date_due = models.DateField(null=True, blank=True)
    tax = models.JSONField(
        null=True, blank=True, default=dict,
        help_text='e.g., {"value": 10.0, "type": "percentage" or "amount"}')
    sub_total = models.FloatField(default=0)
    total = models.FloatField(default=0)
    notes = models.TextField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True

    def __str__(self):
        return f"{self.id}-{self.invoice_number}-{self.total}-{self.status}"

    @property
    def is_counting(self):
        return self.status == self.COMPLETED

    def has_party(self):
        """Whether it names who it is with: a kind says (a worker)."""
        raise NotImplementedError

    @property
    def derived_status(self):
        """The stored status its contents give it; a cancelled one stays so."""
        if self.status in self.MANUAL_STATUSES:
            return self.status
        if not self.has_party() or not self.LINE_MODEL.objects.filter(invoice_id=self.pk).exists():
            return self.DRAFT
        return self.COMPLETED

    def refresh_status(self):
        """Store derived_status. A queryset update, so no save signal runs;
        the in-memory value is set too. True if it changed."""
        new_status = self.derived_status
        if new_status == self.status:
            return False
        self.status = new_status
        audited_update(type(self).objects.filter(pk=self.pk), status=new_status)
        return True

    @property
    def amount_due(self):
        return round(float(self.total or 0) - float(self.amount_paid or 0), 2)

    @property
    def is_overdue(self):
        # The epsilon sales uses, so a rounding tail is never overdue.
        return bool(
            self.status == self.COMPLETED
            and self.date_due
            and self.date_due < timezone.localdate()
            and self.amount_due > 0.005
        )

    @property
    def display_status(self):
        """The status a person sees: Completed shows Overdue when it is."""
        return self.OVERDUE if self.is_overdue else self.status

    def stored_lines(self):
        """Read fresh, never from a prefetch: a total is a write
        (PurchaseInvoice.computed_totals says why)."""
        return list(self.LINE_MODEL.objects.filter(invoice_id=self.pk))

    def total_parts(self, lines=None):
        """(sub_total, line taxes, invoice tax). The total is their sum."""
        lines = self.stored_lines() if lines is None else lines
        subtotal = sum(line.line_total for line in lines)
        line_taxes = sum(line.line_tax for line in lines)
        return subtotal, line_taxes, invoice_tax(self.tax, subtotal)

    def computed_totals(self, lines=None):
        subtotal, line_taxes, tax = self.total_parts(lines)
        return subtotal, subtotal + line_taxes + tax

    def adjust_totals(self):
        self.sub_total, self.total = self.computed_totals()
        self.save(update_fields=['sub_total', 'total', 'updated_at'])

    def line_costs(self, lines=None):
        """
        {line id: what the line costs the business}: the line after its
        discount, plus its own tax, plus its share of the invoice's tax by
        line value - the way a purchase line's stock cost is worked out
        (sales/utils.py stock_unit_cost).
        """
        lines = self.stored_lines() if lines is None else lines
        subtotal, _, shared = self.total_parts(lines)
        costs = {}
        for line in lines:
            cost = line.line_total + line.line_tax
            if shared and subtotal:
                cost += shared * line.line_total / subtotal
            costs[line.pk] = cost
        return costs


class ServiceLine(models.Model):
    """One job on a service invoice: how much of it, at what rate."""

    business = models.ForeignKey(Business, models.CASCADE, related_name='+')
    # Deleting a job deletes its lines too (services/deletion.py).
    job = models.ForeignKey(Job, models.CASCADE, related_name='%(class)ss')
    # In the job's unit; 1 for a job charged per job. Not whole: 12.5 sq ft.
    quantity = models.FloatField(default=1)
    rate = models.FloatField(default=0)
    discount = models.JSONField(
        default=no_discount,
        help_text='e.g., {"value": 10.0, "type": "percentage" or "amount"}')
    tax = models.JSONField(
        default=no_tax,
        help_text='e.g., {"value": 10.0, "type": "percentage" or "amount"}')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True
        ordering = ['id']

    @property
    def line_total(self):
        """Quantity at rate, less the discount (sales/lines.py)."""
        return _line_total(self.rate, self.quantity, self.quantity, self.discount)

    @property
    def line_tax(self):
        return _line_tax(self.rate, self.quantity, self.tax)

    @property
    def amount(self):
        """What the line bills: after its discount, with its own tax."""
        return self.line_total + self.line_tax


# ── services purchased ───────────────────────────────────────────────────────

class ServicePurchaseInvoiceQuerySet(BaseQuerySet):

    def counting(self):
        """The Completed ones (Overdue included): what the khaata, cost and
        profit count."""
        return self.filter(status=ServiceInvoice.COMPLETED)


class ServicePurchaseInvoice(ServiceInvoice):
    """A service invoice the business receives from a worker (Phase I)."""

    # CASCADE, as a purchase invoice's supplier: a role is never deleted on
    # its own, and deleting the person shows everything that goes with them.
    # Empty on a draft not yet given its worker.
    worker = models.ForeignKey(Worker, models.CASCADE, null=True, blank=True,
                               related_name='service_purchase_invoices')

    objects = ServicePurchaseInvoiceQuerySet.as_manager()

    class Meta:
        ordering = ['-date_issued', '-id']

    def has_party(self):
        return self.worker_id is not None


class ServicePurchaseLine(ServiceLine):

    invoice = models.ForeignKey(
        ServicePurchaseInvoice, models.CASCADE, related_name='lines')
    # "Add cost to": the stock row the line's cost goes on, or none for a
    # service expense. Emptied if that stock row is deleted.
    inventory_item = models.ForeignKey(
        'inventory.InventoryItem', models.SET_NULL, null=True, blank=True,
        related_name='service_purchase_lines')
    # Written by the cost rebuild (services/costing.py): the amount added to
    # the stock row, or None when nothing was in stock on the day to add it
    # to ("Cost not applied"), or the line names no stock row, or the
    # invoice is not Completed.
    cost_added = models.FloatField(null=True, blank=True)

    def __str__(self):
        return f"{self.invoice_id}-{self.job_id}-{self.quantity}x{self.rate}"


ServicePurchaseInvoice.LINE_MODEL = ServicePurchaseLine


class ServicePurchaseReceipt(PaymentReceipt):
    """A payment made on a service invoice. A signal mirrors it into a
    Transaction (service_purchase_payment), as a purchase payment is."""

    invoice = models.ForeignKey(
        ServicePurchaseInvoice, models.CASCADE, related_name='payment_receipts')
