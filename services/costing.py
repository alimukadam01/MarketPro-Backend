"""
A service invoice line's cost on its stock row (Services plan, P2).

Plugged into the stock cost walk (inventory/costing.py) as the 'service'
value event, from ServicesConfig.ready(). On the invoice date, after that
moment's purchases and returns and before its sales, the line's whole cost
is added to the row's value, spread over every unit then in stock:

    20 tables at 20,000.00, polish bill 43,000
    new average = (20 x 20,000 + 43,000) / 20 = 22,150.00

The line's own quantity does not matter: polishing 25 tables when 20 are in
stock still adds the full 43,000 to those 20. With none in stock the cost is
not applied - there is nothing to add it to - and the line says so; the
invoice still saves and the worker is still owed.

Only Completed invoices count. Each rebuild writes back what every line added
(ServicePurchaseLine.cost_added).
"""
from collections import defaultdict

from inventory import costing
from inventory.costing import LIVE, ValueEvent, costs_changed, register_value_event

KIND = 'service'


def gather(item):
    """The Completed service lines on this stock row, as value events."""
    from .models import ServicePurchaseInvoice, ServicePurchaseLine

    lines = list(ServicePurchaseLine.objects
                 .filter(inventory_item_id=item.pk, invoice__status=ServicePurchaseInvoice.COMPLETED)
                 .select_related('invoice'))
    by_invoice = defaultdict(list)
    for line in lines:
        by_invoice[line.invoice_id].append(line)

    events = []
    for lines_of_invoice in by_invoice.values():
        invoice = lines_of_invoice[0].invoice
        costs = invoice.line_costs()
        for line in lines_of_invoice:
            events.append(ValueEvent(
                moment=invoice.date_issued, line_id=line.pk, amount=costs.get(line.pk, 0.0),
                reference=invoice.invoice_number or f'Service invoice #{invoice.pk}',
                source_id=invoice.pk))
    return events


def write_back(item, applied):
    """Every line on this stock row gets what it added, or None."""
    from .models import ServicePurchaseLine

    changed = []
    for line in ServicePurchaseLine.objects.filter(inventory_item_id=item.pk).only('id', 'cost_added'):
        cost = applied.get(line.pk)
        if line.cost_added != cost:
            line.cost_added = cost
            changed.append(line)
    if changed:
        ServicePurchaseLine.objects.bulk_update(changed, ['cost_added'], batch_size=500)


def register():
    # After a moment's purchases and returns, before its sales (P2).
    register_value_event(KIND, after='return', gather=gather, write_back=write_back)


# ── when to rebuild ──────────────────────────────────────────────────────────

def stock_rows_changed(business_id, inventory_item_ids):
    """These stock rows' costs need working out again."""
    from inventory.models import InventoryItem

    ids = {pk for pk in inventory_item_ids if pk}
    if not ids:
        return
    costs_changed(business_id, InventoryItem.objects.filter(pk__in=ids)
                  .values_list('product_id', flat=True))


def invoice_changed(invoice, also=()):
    """Rebuild the stock rows this invoice's lines name, and `also` - the
    rows its lines named before an edit or a delete."""
    from .models import ServicePurchaseLine

    rows = set(ServicePurchaseLine.objects.filter(invoice_id=invoice.pk)
               .values_list('inventory_item_id', flat=True))
    stock_rows_changed(invoice.business_id, rows | set(also))


# ── the preview on the line ──────────────────────────────────────────────────

def preview(item, moment, amount, invoice_id=None):
    """
    What adding `amount` to this stock row at `moment` would do, as the form
    shows it: "20 in stock on 08 Dec; average 20,000.00 -> 22,150.00".

    The walk is run with this invoice's own saved lines left out and the
    line being typed put in, so editing an invoice previews against the
    stock as it would be without it.
    """
    events = [e for e in costing.gather_events(LIVE, item)
              if not (e[1] == KIND and e[2].source_id == invoice_id and invoice_id)]
    events.append((moment, KIND, ValueEvent(moment, 0, float(amount or 0), '', None), 0))
    rows = costing.walk(LIVE, item, events=events)[0]
    for kind, data, quantity_after, average_after in rows:
        if kind == KIND and data.get('_line') == 0 and data.get('source_id') is None:
            return {
                'in_stock': quantity_after,
                'average_before': data['previous_cost'],
                'average_after': costing.money2(average_after),
                'applies': data['unit_cost'] is not None,
            }
    return {'in_stock': 0, 'average_before': None, 'average_after': None, 'applies': False}
