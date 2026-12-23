"""
The stock count cut-off (§8).

A person who counts stock and types the figure in (InventoryItem.
stock_counted_at) has counted everything sold or bought up to that moment.
So a sale or purchase line at or before the count must not move that stock
again - which is exactly what backfilling years of paper invoices would
otherwise do.

Judged by time since plans/stock-count-fixes.md Phase C (6.3): each of
these is a time (root/moments.py), and a tie with the count is held back,
as a same-day line was when they were dates.

  sales line     timed by its invoice's date_issued
  purchase line  by the delivery, else the invoice's date_issued
  return         by its return date (fix plan 6; for a return saved before
                 the release, the day it was recorded)

A line held back by the count is marked done (is_deducted / is_restocked)
with `stock_skipped` set and nothing in its ledger, so the existing guards
pass over it and a later recount cannot process it twice.

When an invoice's date moves across the count, reconcile_*_invoice puts it
right: a skipped line now after the count is unmarked so the normal path
moves its stock; a line that had moved stock and is now on or before the
count has exactly its ledger taken back.
"""
from django.db.models import DateTimeField, Sum
from django.db.models.functions import Coalesce

from inventory.models import InventoryItem


def counted_at(business_id, product_id):
    return (InventoryItem.objects
            .filter(business_id=business_id, product_id=product_id)
            .values_list('stock_counted_at', flat=True).first())


def line_moment(line):
    """The time a line is judged by (see the module docstring)."""
    if getattr(line, 'sales_invoice_id', None):
        return line.sales_invoice.date_issued
    invoice = line.purchase_invoice
    return invoice.delivery or invoice.date_issued


def stock_dates(invoice):
    """The times an invoice's lines are judged by. The reconcile runs only
    when these change: a recount made later already includes the lines
    processed before it, and must not make an unrelated edit move them."""
    return (invoice.date_issued, getattr(invoice, 'delivery', None))


_UNREAD = object()


def stock_applies(line, counted=_UNREAD):
    """Whether this line should move stock: no count yet, no time to judge
    it by, or after the count.

    Pass `counted` - the stock row's stock_counted_at, or None when the
    product has no stock row - when the row is already loaded."""
    if counted is _UNREAD:
        counted = counted_at(line.business_id, line.product_id)
    moment = line_moment(line)
    return counted is None or moment is None or moment > counted


def return_applies(returned):
    """Whether a return to inventory should add stock: after the count of its
    product, judged by its return date (owner, 4 Dec), as sales and purchases
    are judged by theirs."""
    counted = counted_at(returned.business_id, returned.product_id)
    return counted is None or returned.return_date > counted


def movements_after(business_id, product_id, moment, counted=None):
    """
    What has already moved this product's stock and is AFTER `moment` (a
    count's time): units sold, received and returned to inventory, and the
    net of the three. (inventory/locations.default_movements_after adds
    transfers.)

    A count entered late (counted at closing, typed in next morning) is
    dated that day, but anything recorded since has already moved the old
    figure. The count takes them in, so stock reads
    count + received + returned - sold (plans/stock-count-fixes.md 4.3; the
    "Include these" tick that made it optional is gone).

    Judged by each line's own time, as stock_applies judges it. Sales and
    purchases are read from their stock ledgers, so a line held back by an
    earlier count, or a cancelled one, contributes nothing. Returns have no
    ledger: one at or before the stock row's current count (`counted`) was
    held back by it, so only those after both times count.
    """
    from sales.models import (
        PurchaseInvoiceItemRestock, ReturnedItem, SalesInvoiceItemDeduction,
    )

    sold = (
        SalesInvoiceItemDeduction.objects
        .filter(sales_invoice__business_id=business_id,
                sales_invoice_item__product_id=product_id)
        .filter(sales_invoice__date_issued__gt=moment)
        .aggregate(total=Sum('quantity'))['total'] or 0
    )
    received = (
        PurchaseInvoiceItemRestock.objects
        .filter(purchase_invoice__business_id=business_id,
                purchase_invoice_item__product_id=product_id)
        .annotate(line_moment=Coalesce(
            'purchase_invoice__delivery', 'purchase_invoice__date_issued',
            output_field=DateTimeField()))
        .filter(line_moment__gt=moment)
        .aggregate(total=Sum('quantity'))['total'] or 0
    )
    returned_after = max(moment, counted) if counted else moment
    returned = (
        ReturnedItem.objects
        .filter(business_id=business_id, return_type='to_inventory',
                product_id=product_id, return_date__gt=returned_after)
        .aggregate(total=Sum('quantity'))['total'] or 0
    )
    return {
        'sold': sold,
        'received': received,
        'returned': returned,
        'net': received + returned - sold,
    }


def skip_sales_line(line):
    line.stock_skipped = True
    line.is_deducted = True
    line.save(update_fields=['stock_skipped', 'is_deducted'])


def skip_purchase_line(line):
    line.stock_skipped = True
    line.is_restocked = True
    line.is_partially_restocked = False
    line.save(update_fields=['stock_skipped', 'is_restocked', 'is_partially_restocked'])


def _return_sales_ledger(line):
    """Put back what a sales line took out of stock, and clear its ledger -
    restockOnCancel's per-line step."""
    from root.utils import generateTransactionId
    deducted = line.restocks.aggregate(total=Sum('quantity'))['total'] or 0
    if not deducted:
        return
    row = InventoryItem.objects.filter(business_id=line.business_id, product_id=line.product_id).first()
    if row:
        row.quantity += deducted
        row.quantity_on_hand += deducted
        row.last_transaction = generateTransactionId(line.sales_invoice)
        row.save(update_fields=['quantity', 'quantity_on_hand', 'last_transaction'])
    line.restocks.all().delete()


def reconcile_sales_invoice(invoice):
    """Bring a sales invoice's lines in line with the counts after its date
    changed. Does not deduct: updateInventoryOnSale, run after it, takes out
    whatever now applies."""
    for line in invoice.invoice_items.all():
        applies = stock_applies(line)
        if line.stock_skipped and applies:
            line.stock_skipped = False
            line.is_deducted = False
            line.save(update_fields=['stock_skipped', 'is_deducted'])
        elif not line.stock_skipped and not applies:
            _return_sales_ledger(line)
            skip_sales_line(line)


def reconcile_purchase_invoice(invoice):
    """The purchase counterpart. Returns True when a line needs stocking
    again, so the caller runs restock_purchase."""
    from sales.utils import take_back_from_stock, units_in_stock
    needs_restock = False
    for line in invoice.invoice_items.all():
        applies = stock_applies(line)
        if line.stock_skipped and applies:
            line.stock_skipped = False
            line.is_restocked = False
            line.save(update_fields=['stock_skipped', 'is_restocked'])
            needs_restock = True
        elif not line.stock_skipped and not applies:
            take_back_from_stock(line, units_in_stock(line))
            skip_purchase_line(line)
    if needs_restock and invoice.is_restocked:
        invoice.is_restocked = False
        invoice.save(update_fields=['is_restocked'])
    return needs_restock
