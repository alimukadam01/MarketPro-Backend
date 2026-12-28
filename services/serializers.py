from django.db import transaction as db_transaction
from rest_framework import serializers

from inventory.models import InventoryItem
from root.models import Unit, Worker
from root.moments import IssuedField
from sales.lines import clean_line_discount, clean_line_tax
from sales.serializers import PaymentReceiptCreateSerializer
from sales.utils import invoice_room, payment_date_error

from .models import (
    Job, ServiceInvoice, ServicePurchaseInvoice, ServicePurchaseLine, ServicePurchaseReceipt,
    WorkerRate,
)


def _in_business(model, pk, business_id, label):
    found = model.objects.filter(pk=pk, business_id=business_id).first()
    if found is None:
        raise serializers.ValidationError(f'{label} not found.')
    return found


def worker_payload(worker):
    if worker is None:
        return None
    return {'id': worker.id, 'person': worker.person_id, 'name': worker.person.name,
            'is_active': worker.is_active}


def stock_row_payload(item):
    if item is None:
        return None
    product = item.product
    name = product.base.name if product and product.base_id else ''
    if product and product.name and product.name != name:
        name = f'{name} ({product.name})'
    return {'id': item.id, 'name': name, 'quantity': item.quantity, 'unit_cost': item.unit_cost}


# ── jobs ──────────────────────────────────────────────────────────────────────

class JobSerializer(serializers.ModelSerializer):
    unit = serializers.SerializerMethodField()
    rated_by = serializers.ReadOnlyField()

    class Meta:
        model = Job
        fields = ['id', 'name', 'unit', 'rated_by', 'description', 'is_active',
                  'adds_to_cost', 'stock_row_required', 'created_at', 'updated_at']

    def get_unit(self, job):
        unit = job.unit
        return {'id': unit.id, 'name': unit.name, 'abv': unit.abv} if unit else None


class JobWriteSerializer(serializers.ModelSerializer):
    # None is Per job.
    unit = serializers.PrimaryKeyRelatedField(
        queryset=Unit.objects.all(), allow_null=True, required=False)

    class Meta:
        model = Job
        fields = ['name', 'unit', 'description', 'is_active', 'adds_to_cost', 'stock_row_required']

    def validate_name(self, value):
        value = (value or '').strip()
        if not value:
            raise serializers.ValidationError('Give the job a name.')
        return value

    def validate(self, attrs):
        # Required only means something while the job adds to stock.
        adds = attrs.get('adds_to_cost', self.instance.adds_to_cost if self.instance else False)
        if not adds:
            attrs['stock_row_required'] = False
        return attrs

    def create(self, validated_data):
        return Job.objects.create(
            business_id=self.context['business_id'],
            created_by_id=self.context['user_id'],
            **validated_data)


# ── worker rates ──────────────────────────────────────────────────────────────

class WorkerRateSerializer(serializers.ModelSerializer):
    job = serializers.SerializerMethodField()
    worker = serializers.SerializerMethodField()
    by = serializers.SerializerMethodField()

    class Meta:
        model = WorkerRate
        fields = ['id', 'job', 'worker', 'rate', 'effective_from', 'by', 'created_at']

    def get_job(self, rate):
        return {'id': rate.job_id, 'name': rate.job.name, 'rated_by': rate.job.rated_by}

    def get_worker(self, rate):
        return worker_payload(rate.worker)

    def get_by(self, rate):
        user = rate.created_by
        return (user.get_full_name() or user.username) if user else None


class WorkerRateCreateSerializer(serializers.Serializer):
    job = serializers.IntegerField()
    worker = serializers.IntegerField()
    rate = serializers.FloatField(min_value=0)
    effective_from = serializers.DateField()

    def validate(self, attrs):
        business_id = self.context['business_id']
        attrs['job'] = _in_business(Job, attrs['job'], business_id, 'Job')
        attrs['worker'] = _in_business(Worker, attrs['worker'], business_id, 'Worker')
        return attrs

    def create(self, validated_data):
        return WorkerRate.objects.create(
            business_id=self.context['business_id'],
            created_by_id=self.context['user_id'],
            **validated_data)


# ── service invoices purchased ────────────────────────────────────────────────

class ServicePurchaseLineSerializer(serializers.ModelSerializer):
    job = serializers.SerializerMethodField()
    inventory_item = serializers.SerializerMethodField()
    line_total = serializers.ReadOnlyField()
    line_tax = serializers.ReadOnlyField()
    amount = serializers.ReadOnlyField()
    cost_status = serializers.SerializerMethodField()

    class Meta:
        model = ServicePurchaseLine
        fields = ['id', 'job', 'inventory_item', 'quantity', 'rate', 'discount', 'tax',
                  'line_total', 'line_tax', 'amount', 'cost_added', 'cost_status']

    def get_job(self, line):
        job = line.job
        return {'id': job.id, 'name': job.name, 'rated_by': job.rated_by,
                'adds_to_cost': job.adds_to_cost, 'stock_row_required': job.stock_row_required}

    def get_inventory_item(self, line):
        return stock_row_payload(line.inventory_item)

    def get_cost_status(self, line):
        """
        expense      no stock row: a service expense, off profit
        added        its cost is on the stock row
        not_applied  nothing was in stock on the day to add it to
        not_counted  the invoice is a draft or cancelled
        """
        if line.invoice.status != ServiceInvoice.COMPLETED:
            return 'not_counted'
        if not line.inventory_item_id:
            return 'expense'
        return 'added' if line.cost_added is not None else 'not_applied'


class SimpleServicePurchaseInvoiceSerializer(serializers.ModelSerializer):
    worker = serializers.SerializerMethodField()
    date_issued = IssuedField()
    # Overdue folded in, as a sales invoice shows it.
    status = serializers.ReadOnlyField(source='display_status')
    amount_paid = serializers.ReadOnlyField()
    payment_status = serializers.ReadOnlyField()
    jobs = serializers.SerializerMethodField()
    jobs_count = serializers.SerializerMethodField()

    class Meta:
        model = ServicePurchaseInvoice
        fields = ['id', 'invoice_number', 'worker', 'date_issued', 'date_due', 'status', 'sub_total',
                  'total', 'amount_paid', 'payment_status', 'jobs', 'jobs_count', 'notes',
                  'created_at']

    def get_jobs_count(self, invoice):
        return len(invoice.lines.all())

    def get_worker(self, invoice):
        return worker_payload(invoice.worker)

    def get_jobs(self, invoice):
        """The jobs on it, for the table: "Polish, Carpentry"."""
        names = []
        for line in invoice.lines.all():
            if line.job.name not in names:
                names.append(line.job.name)
        return ', '.join(names)


class ServicePurchaseInvoiceSerializer(SimpleServicePurchaseInvoiceSerializer):
    lines = ServicePurchaseLineSerializer(many=True, read_only=True)

    class Meta(SimpleServicePurchaseInvoiceSerializer.Meta):
        fields = SimpleServicePurchaseInvoiceSerializer.Meta.fields + ['tax', 'lines', 'updated_at']


class ServicePurchaseLineWriteSerializer(serializers.Serializer):
    id = serializers.IntegerField(required=False, allow_null=True)
    job = serializers.IntegerField()
    inventory_item = serializers.IntegerField(required=False, allow_null=True)
    quantity = serializers.FloatField()
    rate = serializers.FloatField(min_value=0)
    discount = serializers.JSONField(required=False, allow_null=True)
    tax = serializers.JSONField(required=False, allow_null=True)

    def validate(self, attrs):
        if attrs['quantity'] <= 0:
            raise serializers.ValidationError({'quantity': 'The quantity must be more than 0.'})
        attrs['discount'] = clean_line_discount(
            attrs.get('discount'), attrs['quantity'] * attrs['rate'])
        attrs['tax'] = clean_line_tax(attrs.get('tax'))
        return attrs


class ServicePurchaseInvoiceWriteSerializer(serializers.Serializer):
    """
    Create, and update in place: the invoice and all its lines in one write.
    On update a line sent with its id is changed, one without is added, and
    a saved line not sent is removed.

    Status is not written: it follows from the invoice (derived_status).
    Without a worker or a job the invoice saves as a Draft.
    """

    worker = serializers.IntegerField(required=False, allow_null=True)
    invoice_number = serializers.CharField(
        required=False, allow_null=True, allow_blank=True, max_length=256)
    date_issued = IssuedField(required=False)
    date_due = serializers.DateField(required=False, allow_null=True)
    tax = serializers.JSONField(required=False, allow_null=True)
    notes = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    lines = ServicePurchaseLineWriteSerializer(many=True, required=False)

    def validate_tax(self, value):
        return clean_line_tax(value)

    def validate(self, attrs):
        business_id = self.context['business_id']
        worker = None
        if attrs.get('worker'):
            worker = _in_business(Worker, attrs['worker'], business_id, 'Worker')
            changing_worker = self.instance is None or self.instance.worker_id != worker.id
            if changing_worker and not worker.is_active:
                raise serializers.ValidationError(
                    {'worker': f'{worker.person.name} is not an active worker.'})
        elif self.instance is not None and self.instance.payment_receipts.exists():
            # Its payments are on the worker's khaata: they need a worker.
            raise serializers.ValidationError(
                {'worker': 'This invoice has payments. Delete them before removing the worker.'})
        attrs['worker'] = worker

        attrs['lines'] = attrs.get('lines') or []
        saved = ({line.pk: line for line in self.instance.lines.all()}
                 if self.instance else {})
        for line in attrs['lines']:
            if line.get('id') is not None and line['id'] not in saved:
                raise serializers.ValidationError({'lines': 'A line is not on this invoice.'})
            old = saved.get(line.get('id'))
            job = _in_business(Job, line['job'], business_id, 'Job')
            same_job = old is not None and old.job_id == job.id
            # A job turned off can stay on the lines that have it.
            if not job.is_active and not same_job:
                raise serializers.ValidationError({'lines': f'{job.name} is turned off.'})
            line['job'] = job
            item = None
            if line.get('inventory_item'):
                item = _in_business(InventoryItem, line['inventory_item'], business_id, 'Stock item')
            line['inventory_item'] = item
            # Only a job that adds to stock is given a stock row. A line saved
            # before the job stopped adding keeps the row it has (Job says why).
            kept_row = same_job and item is not None and old.inventory_item_id == item.id
            if item is not None and not job.adds_to_cost and not kept_row:
                raise serializers.ValidationError(
                    {'lines': f'{job.name} does not add its cost to stock.'})
            if item is None and job.adds_to_cost and job.stock_row_required and not same_job:
                raise serializers.ValidationError(
                    {'lines': f'Pick the stock row {job.name} adds its cost to.'})
        return attrs

    def _write_lines(self, invoice, lines):
        saved = {line.pk: line for line in invoice.lines.all()} if self.instance else {}
        kept = set()
        for data in lines:
            line_id = data.pop('id', None)
            if line_id is not None:
                line = saved[line_id]
                for field, value in data.items():
                    setattr(line, field, value)
                line.save()
                kept.add(line_id)
            else:
                ServicePurchaseLine.objects.create(
                    business_id=invoice.business_id, invoice=invoice, **data)
        for line_id, line in saved.items():
            if line_id not in kept:
                line.delete()

    def create(self, validated_data):
        lines = validated_data.pop('lines')
        with db_transaction.atomic():
            invoice = ServicePurchaseInvoice.objects.create(
                business_id=self.context['business_id'],
                created_by_id=self.context['user_id'],
                **validated_data)
            self._write_lines(invoice, lines)
            invoice.adjust_totals()
            invoice.refresh_status()
        return invoice

    def update(self, invoice, validated_data):
        lines = validated_data.pop('lines')
        with db_transaction.atomic():
            for field, value in validated_data.items():
                setattr(invoice, field, value)
            invoice.save()
            self._write_lines(invoice, lines)
            invoice.adjust_totals()
            invoice.refresh_status()
        return invoice


class ServicePurchaseReceiptCreateSerializer(PaymentReceiptCreateSerializer):
    """A payment on a service invoice, checked as one on a purchase invoice:
    never more than it can still take, never dated before it."""

    def validate(self, attrs):
        attrs = super().validate(attrs)
        invoice = ServicePurchaseInvoice.objects.get(id=self.context['invoice_id'])
        # Only a Completed one is owed: a draft may have no worker to pay.
        if invoice.status != ServiceInvoice.COMPLETED:
            raise serializers.ValidationError(
                {'detail': 'Only a completed service invoice takes payments.'})
        date_error = payment_date_error(invoice, attrs.get('date'))
        if date_error:
            raise serializers.ValidationError({'date': date_error})
        room = invoice_room(invoice)
        if float(attrs.get('amount') or 0) > room:
            raise serializers.ValidationError(
                {'amount': f'This invoice can take at most PKR {room:,.0f} more.'})
        return attrs

    def save(self, **kwargs):
        money_details = self.pop_money_details()
        receipt = ServicePurchaseReceipt.objects.create(
            invoice_id=self.context['invoice_id'], **self.validated_data)
        return self.apply_money_details(receipt, money_details)
