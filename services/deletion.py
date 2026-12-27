"""
Deleting a job (owner, 27 Dec 2026): it goes with everything tied to it.

Its worker rates go, and so do its lines on service invoices. Each invoice
keeps its other lines: its totals are worked out again, it turns Draft when
no line is left, and its payments stay (on a Draft they are paid in advance
on the worker's khaata). The cost those lines added comes off the stock rows
they named. When the job is on invoices the screen asks for its name first.
"""

from collections import OrderedDict

from django.db import transaction

from .models import ServicePurchaseInvoice, ServicePurchaseLine
from .serializers import stock_row_payload


class JobDeleteError(Exception):
    pass


def _lines(job):
    return (ServicePurchaseLine.objects.filter(job_id=job.pk)
            .select_related('invoice__worker__person', 'inventory_item__product__base'))


def delete_preview(job):
    """What deleting this job removes: its rates, its lines on each invoice,
    and the cost they added to each stock row."""
    invoices = OrderedDict()
    rows = OrderedDict()
    for line in _lines(job).order_by('invoice__date_issued', 'invoice_id', 'id'):
        invoice = line.invoice
        entry = invoices.setdefault(invoice.pk, {
            'id': invoice.pk,
            'invoice_number': invoice.invoice_number,
            'date_issued': invoice.date_issued,
            'worker': invoice.worker.person.name if invoice.worker_id else None,
            'status': invoice.display_status,
            'lines': 0,
            'amount': 0,
        })
        entry['lines'] += 1
        entry['amount'] += line.amount
        if line.inventory_item_id:
            row = rows.setdefault(line.inventory_item_id, {
                **stock_row_payload(line.inventory_item), 'cost_added': 0})
            row['cost_added'] += line.cost_added or 0

    # An invoice whose every line is this job's has none left: it turns Draft.
    left = set(ServicePurchaseLine.objects
               .filter(invoice_id__in=list(invoices))
               .exclude(job_id=job.pk)
               .values_list('invoice_id', flat=True))
    for invoice_id, entry in invoices.items():
        entry['becomes_draft'] = invoice_id not in left and entry['status'] != ServicePurchaseInvoice.CANCELLED

    return {
        'id': job.pk,
        'name': job.name,
        'rates': job.rates.count(),
        'invoices': list(invoices.values()),
        'stock_rows': list(rows.values()),
        'needs_name': bool(invoices),
    }


def delete_job(job, confirm_name=None):
    """
    Delete the job, its rates and its invoice lines, in one database
    transaction. Returns the stock rows whose cost is to be worked out again.
    When it is on invoices, `confirm_name` must be its name (case and
    surrounding spaces do not matter).
    """
    lines = _lines(job)
    invoice_ids = set(lines.values_list('invoice_id', flat=True))
    if invoice_ids and (confirm_name or '').strip().casefold() != job.name.strip().casefold():
        raise JobDeleteError(f'{job.name} is on service invoices. Type its name to confirm the delete.')

    with transaction.atomic():
        # Every row the invoices name, not just this job's: the invoice's tax
        # is shared across its lines, so the others' cost moves too.
        rows = set(ServicePurchaseLine.objects.filter(invoice_id__in=invoice_ids)
                   .values_list('inventory_item_id', flat=True))
        job.delete()   # its rates and lines go with it (CASCADE)
        for invoice in ServicePurchaseInvoice.objects.filter(pk__in=invoice_ids):
            invoice.adjust_totals()
            invoice.refresh_status()
    return {pk for pk in rows if pk}
