"""
Weighted-average cost, rebuilt from the invoices (fix plan 5.4,
plans/inventory-costing.md Revision 2).

Each stock row (one per product per business) has a cost history: a walk of
every event that moved or priced it, in time order (each is a time since
plans/stock-count-fixes.md Phase C: root/moments.py). The walk is derived
from the invoices, so it is rebuilt whenever one of them changes:

    opening   a starting cost for stock no purchase explains     (anchor)
    purchase  units in at their cost, tax included               (derived)
    return    units back to stock from a sale                     (derived)
              - saved after the release (fix plan 6): at its line's
                cost at sale, or the average with no invoice
              - saved before: at the average, as it always was
    sale      units out; the line saves the average as its cost  (derived)
    count     a stock count: quantity set to the counted figure  (anchor)
    edit      the cost typed on the inventory item               (anchor)
    write_off units taken off when a location holding them is
              deleted; the average stays                         (anchor)
    location_count  a count at a location other than the default:
              the units found above or below its figure          (anchor)
    adjustment  a deleted invoice or return whose stock was left as
              it was (sales/deletes.py): in at its cost, or out at
              the average                                        (anchor)
    service   a value added to the whole stock row, no units: a
              service invoice line's cost (Services plan, P2)    (derived)
              - plugged in by the services app (register_value_event)

Anchors are what a person did; they are kept and only their figures are
refreshed. Derived rows are deleted and written again on every rebuild.

At the same moment (back-dated records all sit at 15:00): opening,
purchases, returns, sales, write-offs, location counts, adjustments, then
counts and edits - so a count tied with a line has it in, as the stock rule
holds the line back (sales/stock_rule.py). The average is never rounded while it is worked out; what is stored (the stock
row's unit_cost, each sale line's unit_cost_at_sale and the history rows)
is rounded to 2 decimals, half up.

A purchase line held back by a stock count (stock_skipped) moves no stock,
but it is still averaged into the cost at its date: a count records how
many, never what they cost (owner, 3 Dec 2026).

The walk reads plain values and takes the model classes as `M`, so the
go-live migration can run it with historical models.
"""
from contextvars import ContextVar
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Callable

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

ANCHOR_TYPES = ('opening', 'count', 'edit', 'write_off', 'location_count', 'adjustment')
# Grows by each value event another app registers (register_value_event).
DERIVED_TYPES = ('purchase', 'return', 'sale')
SAME_DAY_ORDER = {'opening': 0, 'purchase': 1, 'return': 2, 'sale': 3, 'write_off': 4,
                  'location_count': 5, 'adjustment': 6, 'count': 7, 'edit': 8}

RECEIVED_PURCHASE_STATUSES = ('R', 'PR')
NOT_A_SALE_STATUSES = ('D', 'X')


def money2(value):
    """2 decimals, half up (22.505 -> 22.51), as a float like every money
    field. None stays None."""
    if value is None:
        return None
    return float(Decimal(str(value)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))


# ── value events other apps plug in ──────────────────────────────────────────
#
# A value event adds an amount to a stock row's value without moving units:
# the cost of polishing the tables already in stock (Services plan, P2). The
# app that owns the document registers one from its AppConfig.ready(), so
# this module never imports it:
#
#     gather(item)       -> [ValueEvent], the row's events, live models
#     write_back(item, applied)
#                        applied is {line_id: amount added, or None when it
#                        could not be}: what each document line shows
#
# The owning app calls costs_changed when one of its documents changes.
#
# The amount is spread over every unit in stock at that moment:
#     new average = (units x average + amount) / units
# With no units in stock it is not applied: there is nothing to add it to.
# Stock no purchase has priced yet counts as costing 0, so the amount is not
# lost.


@dataclass(frozen=True)
class ValueEvent:
    moment: object       # when it happened (root/moments.py)
    line_id: int         # the document line it came from; ties sort by it
    amount: float        # what it adds to the row's value
    reference: str       # the document's number, kept on the history row
    source_id: int       # the document's id, for the screen's link


@dataclass(frozen=True)
class ValueEventSource:
    kind: str            # its InventoryCostEntry.entry_type
    gather: Callable
    write_back: Callable


VALUE_EVENTS = {}


def register_value_event(kind, after, gather, write_back):
    """
    Plug a value event into the walk. `after` is the type it follows at the
    same moment; it sits before the next one. Registering again replaces it.
    """
    global DERIVED_TYPES
    VALUE_EVENTS[kind] = ValueEventSource(kind, gather, write_back)
    if kind not in DERIVED_TYPES:
        DERIVED_TYPES = DERIVED_TYPES + (kind,)
    # Halfway to the next type, so no existing order changes.
    SAME_DAY_ORDER[kind] = SAME_DAY_ORDER[after] + 0.5


# ── what one purchased unit costs ────────────────────────────────────────────

def invoice_tax_amount(tax, sub_total):
    """The tax on a whole purchase invoice: a percentage of its sub_total
    (the lines after their discounts) or an amount."""
    tax = tax if isinstance(tax, dict) else {}
    try:
        value = float(tax.get('value') or 0)
    except (TypeError, ValueError):
        return 0.0
    if tax.get('type') == 'percentage':
        return float(sub_total or 0) * value / 100
    if tax.get('type') == 'amount':
        return value
    return 0.0


def purchase_unit_cost(unit_cost, quantity, discount, tax, invoice_tax, invoice_sub_total):
    """
    One unit of a purchase line, as stock costs it (fix plan 5.2): the price
    after the line's discount, plus the line's own tax, plus its share of the
    invoice's tax by line value. Pure, so the migration can use it too.
    """
    from sales.lines import line_tax, line_total

    if not quantity:
        return float(unit_cost or 0)
    value = line_total(unit_cost, quantity, quantity, discount)
    cost = (value + line_tax(unit_cost, quantity, tax)) / quantity
    shared = invoice_tax_amount(invoice_tax, invoice_sub_total)
    if shared > 0 and invoice_sub_total:
        cost += shared * value / float(invoice_sub_total) / quantity
    return cost


# ── the walk ─────────────────────────────────────────────────────────────────

def purchase_moment(invoice):
    """A purchase is timed by its delivery, else its invoice date - the time
    the stock count rule judges it by (sales/stock_rule.py: line_moment)."""
    return invoice.delivery or invoice.date_issued


def gather_events(M, item):
    """Every event of this stock row as (moment, kind, payload, id),
    unsorted."""
    business_id, product_id = item.business_id, item.product_id
    events = []

    for anchor in M.InventoryCostEntry.objects.filter(
            inventory_item_id=item.pk, entry_type__in=ANCHOR_TYPES):
        events.append((anchor.effective_date, anchor.entry_type, anchor, anchor.pk))

    purchases = (
        M.PurchaseInvoiceItem.objects
        .filter(purchase_invoice__business_id=business_id, product_id=product_id,
                purchase_invoice__status__in=RECEIVED_PURCHASE_STATUSES)
        .select_related('purchase_invoice')
        .annotate(ledger=Sum('restocks__quantity'))
    )
    for line in purchases:
        invoice = line.purchase_invoice
        if line.ledger:
            units = line.ledger
        elif line.stock_skipped or invoice.status == 'R':
            # Held back by a count, or received before the ledger existed:
            # the whole line arrived.
            units = line.quantity
        else:
            units = 0
        if units <= 0:
            continue
        cost = purchase_unit_cost(line.unit_cost, line.quantity, line.discount,
                                  getattr(line, 'tax', None), invoice.tax, invoice.sub_total)
        events.append((purchase_moment(invoice), 'purchase', (line, units, cost), line.pk))

    sales = (
        M.SalesInvoiceItem.objects
        .filter(sales_invoice__business_id=business_id, product_id=product_id)
        .exclude(sales_invoice__status__in=NOT_A_SALE_STATUSES)
        .select_related('sales_invoice')
    )
    for line in sales:
        events.append((line.sales_invoice.date_issued, 'sale', line, line.pk))

    # Restocked returns, on their return date (for a return saved before the
    # release, the day it was typed, which migration 0040 copied there). A
    # return from a draft or cancelled invoice is skipped, as its sale is.
    returns = (
        M.ReturnedItem.objects
        .filter(business_id=business_id, return_type='to_inventory',
                product_id=product_id)
        .exclude(invoice_item__isnull=False,
                 invoice_item__sales_invoice__status__in=NOT_A_SALE_STATUSES)
        .select_related('invoice_item__sales_invoice')
    )
    for returned in returns:
        if returned.quantity > 0:
            events.append((returned.return_date, 'return', returned, returned.pk))

    # Plugged-in events read the live models only: a historical walk (a
    # migration) runs without them.
    if M is LIVE:
        for source in VALUE_EVENTS.values():
            for event in source.gather(item):
                events.append((event.moment, source.kind, event, event.line_id))

    return [e for e in events if e[0] is not None]


def walk(M, item, events=None):
    """
    Walk this stock row's events in order. Returns (rows, sale_costs,
    return_costs, average): the history rows to store (anchors keep their
    instance), each sale line's cost by id, each newer return's cost by id,
    and the last average (None when nothing ever priced it).

    `events` replaces the gathered ones, for a preview that walks the row
    with a record that is not saved yet.
    """
    if events is None:
        events = gather_events(M, item)
    events = sorted([e for e in events if e[0] is not None],
                    key=lambda e: (e[0], SAME_DAY_ORDER[e[1]], e[3]))
    quantity, average = 0, None
    rows, sale_costs, return_costs = [], {}, {}

    for day, kind, payload, _ in events:
        if kind == 'opening':
            # A cost of 0 or none prices nothing: it would water down the
            # first purchase's cost with stock that cost nothing.
            if average is None and payload.unit_cost:
                average = float(payload.unit_cost)
            rows.append(('anchor', payload, quantity, average))
        elif kind == 'purchase':
            line, units, cost = payload
            if average is None or quantity <= 0:
                average = cost
            else:
                average = (quantity * average + units * cost) / (quantity + units)
            quantity += units
            rows.append(('purchase', dict(
                effective_date=day, quantity=units, unit_cost=money2(cost),
                purchase_invoice_item_id=line.pk,
                reference=line.purchase_invoice.invoice_number or ''), quantity, average))
        elif kind == 'return':
            line = payload.invoice_item
            cost = None
            if not payload.lowers_invoice:
                # Back in at what its sale took out (owner, 4 Dec): this walk's
                # cost for the line, else the one it saved. With no invoice, or
                # a sale nothing priced, at the average, which then stays put.
                if line is not None:
                    cost = sale_costs.get(line.pk, line.unit_cost_at_sale)
                if cost is None:
                    cost = average
                if cost is not None:
                    if average is None or quantity <= 0:
                        average = cost
                    else:
                        average = ((quantity * average + payload.quantity * cost)
                                   / (quantity + payload.quantity))
                return_costs[payload.pk] = money2(cost)
            quantity += payload.quantity
            rows.append(('return', dict(
                effective_date=day, quantity=payload.quantity, unit_cost=money2(cost),
                sales_invoice_item_id=payload.invoice_item_id,
                reference=((line.sales_invoice.invoice_number or '') if line is not None
                           else f'Return #{payload.pk}')), quantity, average))
        elif kind == 'sale':
            sale_costs[payload.pk] = money2(average)
            quantity -= payload.quantity
            rows.append(('sale', dict(
                effective_date=day, quantity=-payload.quantity, unit_cost=money2(average),
                sales_invoice_item_id=payload.pk,
                reference=payload.sales_invoice.invoice_number or ''), quantity, average))
        elif kind in ('write_off', 'location_count'):
            # Units out (stored negative) or in, at the average, which stays.
            quantity += payload.quantity
            rows.append(('anchor', payload, quantity, average))
        elif kind == 'adjustment':
            # In at its own cost (a kept purchase) averages in as the
            # purchase did; anything else moves the units at the average.
            if payload.quantity > 0 and payload.unit_cost is not None:
                cost = float(payload.unit_cost)
                if average is None or quantity <= 0:
                    average = cost
                else:
                    average = (quantity * average + payload.quantity * cost) / (quantity + payload.quantity)
            quantity += payload.quantity
            rows.append(('anchor', payload, quantity, average))
        elif kind == 'count':
            quantity = payload.quantity
            rows.append(('anchor', payload, quantity, average))
        elif kind == 'edit':
            if payload.unit_cost is not None:
                average = float(payload.unit_cost)
            rows.append(('anchor', payload, quantity, average))
        elif kind in VALUE_EVENTS:
            before = average
            applied = None
            if quantity > 0:
                average = (quantity * (average or 0) + payload.amount) / quantity
                applied = money2(payload.amount)
            rows.append((kind, dict(
                effective_date=day, quantity=0, unit_cost=applied,
                previous_cost=money2(before), reference=payload.reference or '',
                source_id=payload.source_id, _line=payload.line_id), quantity, average))

    return rows, sale_costs, return_costs, average


def rebuild_item(M, item):
    """Rebuild one stock row's history, its cost and its sale lines' and
    returns' costs."""
    rows, sale_costs, return_costs, average = walk(M, item)

    M.InventoryCostEntry.objects.filter(
        inventory_item_id=item.pk, entry_type__in=DERIVED_TYPES).delete()
    derived, anchors = [], []
    applied = {kind: {} for kind in VALUE_EVENTS}
    for kind, data, quantity_after, average_after in rows:
        if kind == 'anchor':
            data.quantity_after = quantity_after
            data.average_after = money2(average_after)
            anchors.append(data)
        else:
            if kind in VALUE_EVENTS:
                data = dict(data)
                applied[kind][data.pop('_line')] = data['unit_cost']
            derived.append(M.InventoryCostEntry(
                business_id=item.business_id, inventory_item_id=item.pk, entry_type=kind,
                quantity_after=quantity_after, average_after=money2(average_after), **data))
    M.InventoryCostEntry.objects.bulk_create(derived)
    if anchors:
        M.InventoryCostEntry.objects.bulk_update(anchors, ['quantity_after', 'average_after'])

    # Sale lines: the walked cost, and none on a draft or cancelled invoice.
    lines = M.SalesInvoiceItem.objects.filter(
        sales_invoice__business_id=item.business_id, product_id=item.product_id)
    changed = []
    for line in lines.only('id', 'unit_cost_at_sale'):
        cost = sale_costs.get(line.pk)
        if line.unit_cost_at_sale != cost:
            line.unit_cost_at_sale = cost
            changed.append(line)
    if changed:
        M.SalesInvoiceItem.objects.bulk_update(changed, ['unit_cost_at_sale'], batch_size=500)

    # Returns saved after the release: the cost they went back in at, which
    # profit takes off cost of goods sold; none until restocked.
    returns = M.ReturnedItem.objects.filter(
        business_id=item.business_id, product_id=item.product_id, lowers_invoice=False)
    changed = []
    for returned in returns.only('id', 'unit_cost'):
        cost = return_costs.get(returned.pk)
        if returned.unit_cost != cost:
            returned.unit_cost = cost
            changed.append(returned)
    if changed:
        M.ReturnedItem.objects.bulk_update(changed, ['unit_cost'], batch_size=500)

    # Each plugged-in document's lines: what they added, if anything.
    if M is LIVE:
        for kind, source in VALUE_EVENTS.items():
            source.write_back(item, applied[kind])

    if average is not None:
        cost = money2(average)
        if item.unit_cost != cost:
            M.InventoryItem.objects.filter(pk=item.pk).update(unit_cost=cost)
            item.unit_cost = cost
    return average


# ── when to rebuild ──────────────────────────────────────────────────────────

class _Models:
    """The live models, for the walk."""

    def __getattr__(self, name):
        from inventory.models import InventoryCostEntry, InventoryItem
        from sales.models import (
            PurchaseInvoiceItem, PurchaseInvoiceItemRestock, ReturnedItem, SalesInvoiceItem,
            SalesInvoiceItemDeduction,
        )
        found = {
            'InventoryCostEntry': InventoryCostEntry, 'InventoryItem': InventoryItem,
            'PurchaseInvoiceItem': PurchaseInvoiceItem,
            'PurchaseInvoiceItemRestock': PurchaseInvoiceItemRestock,
            'ReturnedItem': ReturnedItem, 'SalesInvoiceItem': SalesInvoiceItem,
            'SalesInvoiceItemDeduction': SalesInvoiceItemDeduction,
        }[name]
        setattr(self, name, found)
        return found


LIVE = _Models()

# The products waiting for a rebuild in this request (CostRebuildMiddleware),
# or None outside a request.
_pending = ContextVar('inventory_cost_pending', default=None)


def rebuild(pairs):
    """Rebuild each (business_id, product_id) that has a stock row."""
    from audit.context import audit_source
    from inventory.models import InventoryItem

    with audit_source('signal:cost_rebuild'):
        for business_id, product_id in sorted(pairs):
            item = InventoryItem.objects.filter(
                business_id=business_id, product_id=product_id).first()
            if item is None:
                continue
            with transaction.atomic():
                rebuild_item(LIVE, item)


def costs_changed(business_id, product_ids):
    """
    These products' costs need working out again. Inside a request they are
    rebuilt once, when the request is done (CostRebuildMiddleware); anywhere
    else, when the current transaction commits (at once outside one).
    """
    pairs = {(business_id, p) for p in product_ids if p and business_id}
    if not pairs:
        return
    pending = _pending.get()
    if pending is not None:
        pending.update(pairs)
        return
    transaction.on_commit(lambda: rebuild(pairs))


def sales_invoice_changed(invoice):
    from sales.models import SalesInvoiceItem
    costs_changed(invoice.business_id, SalesInvoiceItem.objects.filter(
        sales_invoice_id=invoice.pk).values_list('product_id', flat=True).distinct())


def purchase_invoice_changed(invoice):
    from sales.models import PurchaseInvoiceItem
    costs_changed(invoice.business_id, PurchaseInvoiceItem.objects.filter(
        purchase_invoice_id=invoice.pk).values_list('product_id', flat=True).distinct())


class CostRebuildMiddleware:
    """Collect the products a request touched and rebuild each once, after
    the view has finished writing."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        pending = set()
        token = _pending.set(pending)
        try:
            response = self.get_response(request)
        finally:
            _pending.reset(token)
        if pending:
            try:
                rebuild(pending)
            except Exception as error:
                print(error)
        return response


# ── go-live ──────────────────────────────────────────────────────────────────

def count_quantity(M, item):
    """
    What the last stock count found, worked back from today's quantity: the
    units after the count that moved this stock since (as
    sales.stock_rule.movements_after reads them) are taken off again.
    """
    moment = item.stock_counted_at
    sold = sum(
        d.quantity for d in M.SalesInvoiceItemDeduction.objects
        .filter(sales_invoice__business_id=item.business_id,
                sales_invoice_item__product_id=item.product_id)
        .select_related('sales_invoice')
        if d.sales_invoice.date_issued > moment)
    received = sum(
        r.quantity for r in M.PurchaseInvoiceItemRestock.objects
        .filter(purchase_invoice__business_id=item.business_id,
                purchase_invoice_item__product_id=item.product_id)
        .select_related('purchase_invoice')
        if purchase_moment(r.purchase_invoice) > moment)
    returned = sum(
        r.quantity for r in M.ReturnedItem.objects
        .filter(business_id=item.business_id, return_type='to_inventory',
                product_id=item.product_id)
        if r.return_date > moment)
    return item.quantity - (received + returned - sold)


def first_movement(M, item):
    moments = [e[0] for e in gather_events(M, item)]
    if item.stock_counted_at:
        moments.append(item.stock_counted_at)
    return min(moments) if moments else timezone.now()


GO_LIVE_REFERENCE = 'Cost before 5.4'


def go_live_reverse(M, business_id=None):
    """Put back each stock row's cost from before go-live and forget the
    history and the sale costs."""
    entries = M.InventoryCostEntry.objects.all()
    lines = M.SalesInvoiceItem.objects.exclude(unit_cost_at_sale=None)
    if business_id:
        entries = entries.filter(business_id=business_id)
        lines = lines.filter(sales_invoice__business_id=business_id)
    for opening in entries.filter(entry_type='opening', reference=GO_LIVE_REFERENCE):
        M.InventoryItem.objects.filter(pk=opening.inventory_item_id).update(unit_cost=opening.unit_cost)
    entries.delete()
    lines.update(unit_cost_at_sale=None)


def go_live(M, business_id=None):
    """
    Once, at deploy: every stock row gets an opening at its cost today (dated
    at its first movement, so only stock no purchase explains takes it) and
    its last stock count, then its history is built and its sale lines costed.

    Run by the local command `costing_go_live` (dry run first), straight after
    the deploy's migrations and before the site is back - not by a migration,
    as the owner decided. `M` is the live models (costing.LIVE).
    """
    items = M.InventoryItem.objects.all().order_by('pk')
    if business_id:
        items = items.filter(business_id=business_id)
    for item in items:
        # Once per stock row: its go-live opening says it has been done. A
        # row already rebuilt by an invoice saved since the deploy has no
        # opening yet, so it is still done here.
        if M.InventoryCostEntry.objects.filter(
                inventory_item_id=item.pk, entry_type='opening',
                reference=GO_LIVE_REFERENCE).exists():
            continue
        # Kept for every row, cost or not: it is also how the migration's
        # reverse puts the old cost back.
        M.InventoryCostEntry.objects.create(
            business_id=item.business_id, inventory_item_id=item.pk,
            entry_type='opening', effective_date=first_movement(M, item),
            quantity=0, unit_cost=money2(item.unit_cost) if item.unit_cost is not None else None,
            reference=GO_LIVE_REFERENCE)
        if item.stock_counted_at:
            M.InventoryCostEntry.objects.create(
                business_id=item.business_id, inventory_item_id=item.pk,
                entry_type='count', effective_date=item.stock_counted_at,
                quantity=count_quantity(M, item), reference='Stock count')
        rebuild_item(M, item)
