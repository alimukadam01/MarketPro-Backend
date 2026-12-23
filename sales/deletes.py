"""
Deleting sales invoices, purchase invoices and returns moves their stock
back (plans/stock-count-fixes.md Phase B; owner, 20 and 22 Dec 2026).

    sales line        gives back what its deduction ledger shows
    purchase line     takes out what its restock ledger shows
    restocked return  takes its units back out

A line nothing was deducted for (a draft's, a cancelled invoice's, one held
back by a count, a migrated one) has an empty ledger and moves nothing, as
in restockOnCancel.

The count guard: for each item, a record issued at or before that item's
latest stock count moves nothing - the count already shows it. It is judged
as the stock rule judges lines (sales/stock_rule.py: stock_applies, and
return_applies for returns), by time since plan Phase C: a record issued
after the count's time moves stock even on the count's day; one tied with it
(back-dated records sit at 15:00) moves nothing.

No delete takes an item below 0 (its total across locations), and none is
refused for it (owner, 23 Dec 2026): an item without enough in stock is
taken out down to 0, never further, and the units not taken out are
recorded as a "Stock adjusted" row, the same as a kept line's. The delete
dialog lists such items before anything changes. Ticking "Do not restock" /
"Do not take out of stock" (`keep`) leaves stock as it is and records a
"Stock adjusted" row at the time of the delete instead, so the cost history
still ends on the stock figure:

    a kept sale       -units, at the average (the average stays)
    a kept return     +units, at the average
    a kept purchase   +units, at the line's own cost (owner, 22 Dec)

A batch is refused or deleted whole. Called from each delete path
(sales/views.py), not from a model signal: a signal would also fire when a
product or a whole business is deleted, and move stock then.
"""
from collections import defaultdict
from dataclasses import dataclass, field

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from audit import context as audit_context
from inventory.costing import costs_changed, money2
from inventory.models import InventoryCostEntry, InventoryItem
from root.search.labels import product_label

from .models import PurchaseInvoice, PurchaseInvoiceItem, ReturnedItem, SalesInvoice, SalesInvoiceItem
from .stock_rule import stock_applies
from .utils import stock_unit_cost


@dataclass
class Move:
    product_id: int
    units: int              # + back into stock, - out of it
    cost: object            # a purchase line's cost a unit; None: at the average
    reference: str          # "invoice 1043", "return #12"


@dataclass
class DeletePlan:
    business_id: int
    records: int = 0
    items: int = 0
    returns: int = 0
    moves: list = field(default_factory=list)

    def product_ids(self):
        return {move.product_id for move in self.moves}

    def net(self):
        totals = defaultdict(int)
        for move in self.moves:
            totals[move.product_id] += move.units
        return totals

    def shortfall(self, rows):
        """{product_id: units} this delete cannot take out: what would take
        the item below 0. It is taken out down to 0 (nothing when it is
        already at or below 0)."""
        short = {}
        for product_id, units in self.net().items():
            row = rows.get(product_id)
            if units < 0 and row is not None and row.quantity + units < 0:
                short[product_id] = -units - max(0, row.quantity)
        return short

    def below_zero(self, rows):
        """The items without enough in stock, for the dialog: what the
        delete would take out, what is in stock, what it takes out (down to
        0) and what it leaves as a stock adjustment."""
        found = []
        short = self.shortfall(rows)
        for product_id, units in self.net().items():
            if product_id not in short:
                continue
            row = rows[product_id]
            found.append({'product_id': product_id, 'product': product_label(row.product),
                          'takes_out': -units, 'in_stock': row.quantity,
                          'taken_out': -units - short[product_id], 'left': short[product_id]})
        return sorted(found, key=lambda row: row['product'])

    def preview(self):
        rows = _stock_rows(self.business_id, self.product_ids())
        return {
            'records': self.records,
            'items': self.items,
            'returns': self.returns,
            'restocked': sum(move.units for move in self.moves if move.units > 0),
            # Without the box: what really comes out, down to 0 at most.
            'taken_out': (-sum(move.units for move in self.moves if move.units < 0)
                          - sum(self.shortfall(rows).values())),
            'below_zero': self.below_zero(rows),
        }


def _stock_rows(business_id, product_ids, lock=False):
    rows = InventoryItem.objects.filter(business_id=business_id, product_id__in=product_ids)
    if lock:
        rows = rows.select_for_update()
    return {row.product_id: row for row in rows.select_related('product__base')}


def _counted(business_id, product_ids):
    """Each product's latest count time (None: never counted)."""
    return dict(InventoryItem.objects
                .filter(business_id=business_id, product_id__in=product_ids)
                .values_list('product_id', 'stock_counted_at'))


def _return_product(returned):
    if returned.product_id:
        return returned.product_id
    return returned.invoice_item.product_id if returned.invoice_item_id else None


def _plan_returns(plan, returns, counted):
    for returned in returns:
        plan.returns += 1
        product_id = _return_product(returned)
        if returned.return_type != 'to_inventory' or returned.quantity <= 0 or product_id is None:
            continue
        moment = counted.get(product_id)
        if moment is not None and returned.return_date <= moment:
            continue  # the count already has it back
        plan.moves.append(Move(product_id, -returned.quantity, None, f'return #{returned.pk}'))


def plan_sales(business_id, invoices):
    invoices = list(invoices)
    plan = DeletePlan(business_id, records=len(invoices))
    lines = list(SalesInvoiceItem.objects
                 .filter(sales_invoice__in=invoices)
                 .select_related('sales_invoice')
                 .annotate(ledger=Sum('restocks__quantity')))
    returns = list(ReturnedItem.objects
                   .filter(invoice_item__sales_invoice__in=invoices)
                   .select_related('invoice_item'))
    counted = _counted(business_id, {line.product_id for line in lines}
                       | {_return_product(returned) for returned in returns})
    for line in lines:
        plan.items += 1
        units = line.ledger or 0
        if units > 0 and stock_applies(line, counted.get(line.product_id)):
            plan.moves.append(Move(line.product_id, units, None,
                                   f'invoice {line.sales_invoice.invoice_number}'))
    _plan_returns(plan, returns, counted)
    return plan


def plan_purchases(business_id, invoices):
    invoices = list(invoices)
    plan = DeletePlan(business_id, records=len(invoices))
    lines = list(PurchaseInvoiceItem.objects
                 .filter(purchase_invoice__in=invoices)
                 .select_related('purchase_invoice')
                 .annotate(ledger=Sum('restocks__quantity')))
    counted = _counted(business_id, {line.product_id for line in lines})
    for line in lines:
        plan.items += 1
        units = line.ledger or 0
        if units > 0 and stock_applies(line, counted.get(line.product_id)):
            invoice = line.purchase_invoice
            plan.moves.append(Move(line.product_id, -units, stock_unit_cost(line, invoice),
                                   f'purchase {invoice.invoice_number}'))
    return plan


def plan_returns(business_id, returns):
    returns = list(returns)
    plan = DeletePlan(business_id)
    plan.records = len(returns)
    plan.items = len(returns)
    _plan_returns(plan, returns, _counted(business_id, {_return_product(r) for r in returns}))
    plan.returns = len(returns)
    return plan


def carry_out(plan, keep=False):
    """Move the plan's stock, or with `keep` record the adjustments. An item
    without enough in stock is taken out down to 0, and what is not taken
    out is recorded as an adjustment. Call inside a database transaction,
    before the records are deleted."""
    if not plan.moves:
        return
    rows = _stock_rows(plan.business_id, plan.product_ids(), lock=True)
    now = timezone.now()
    actor = audit_context.actor()

    def adjustment(move, units, reference):
        return InventoryCostEntry(
            business_id=plan.business_id, inventory_item=rows[move.product_id],
            entry_type='adjustment', effective_date=now, quantity=units,
            unit_cost=money2(move.cost) if move.cost is not None else None,
            reference=reference, created_by=actor)

    if keep:
        InventoryCostEntry.objects.bulk_create([
            adjustment(move, -move.units, f'Deleted {move.reference}, stock left as it was')
            for move in plan.moves if move.product_id in rows])
        return

    short = plan.shortfall(rows)
    for product_id, units in plan.net().items():
        row = rows.get(product_id)
        if row is None or not units:
            continue
        units += short.get(product_id, 0)
        if not units:
            continue
        row.quantity += units
        row.quantity_on_hand += units
        # update_fields: a delete is not a stock count (inventory/signals.py).
        row.save(update_fields=['quantity', 'quantity_on_hand', 'updated_at'])
    # The units not taken out, line by line, each at its own cost (a
    # purchase's) or the average (a return's).
    kept = []
    for move in plan.moves:
        left = short.get(move.product_id, 0)
        if move.units >= 0 or not left:
            continue
        units = min(left, -move.units)
        short[move.product_id] = left - units
        kept.append(adjustment(
            move, units, f'Deleted {move.reference}, {units} not taken out: not enough in stock'))
    InventoryCostEntry.objects.bulk_create(kept)


def _delete(plan, keep, queryset):
    carry_out(plan, keep)
    queryset.delete()
    if plan.product_ids():
        costs_changed(plan.business_id, plan.product_ids())
    return plan


def delete_sales_invoices(business_id, invoice_ids, keep=False):
    with transaction.atomic():
        invoices = SalesInvoice.objects.filter(business_id=business_id, pk__in=invoice_ids)
        return _delete(plan_sales(business_id, invoices), keep, invoices)


def delete_purchase_invoices(business_id, invoice_ids, keep=False):
    with transaction.atomic():
        invoices = PurchaseInvoice.objects.filter(business_id=business_id, pk__in=invoice_ids)
        return _delete(plan_purchases(business_id, invoices), keep, invoices)


def delete_returns(business_id, return_ids, keep=False):
    with transaction.atomic():
        returns = ReturnedItem.objects.filter(business_id=business_id, pk__in=return_ids)
        return _delete(plan_returns(business_id, returns.select_related('invoice_item')),
                       keep, returns)


def preview_sales_invoices(business_id, invoice_ids):
    return plan_sales(business_id, SalesInvoice.objects.filter(
        business_id=business_id, pk__in=invoice_ids)).preview()


def preview_purchase_invoices(business_id, invoice_ids):
    return plan_purchases(business_id, PurchaseInvoice.objects.filter(
        business_id=business_id, pk__in=invoice_ids)).preview()


def preview_returns(business_id, return_ids):
    return plan_returns(business_id, ReturnedItem.objects.filter(
        business_id=business_id, pk__in=return_ids).select_related('invoice_item')).preview()


def keep_requested(request):
    """The "Do not restock" / "Do not take out of stock" box, from the body or
    the query string (a DELETE may carry no body)."""
    value = request.data.get('keep_stock') if hasattr(request.data, 'get') else None
    if value is None:
        value = request.query_params.get('keep_stock')
    return value is True or str(value).lower() in ('true', '1')
