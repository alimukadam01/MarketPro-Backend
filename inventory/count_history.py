"""
Count history: every count of a stock row at one location, and deleting a
wrong one (plans/stock-count-fixes.md 6.4; owner, 22 and 23 Dec 2026).

The counts are the cost history's kept count rows:

    the default location   'count' rows (the total they set; counted_quantity
                           is the figure typed at the default)
    another location       'location_count' rows of that location (the units
                           the count found above or below what it held)

Deleting one, by where it stands among that location's counts:

    the latest at the default  the count before it becomes the hold-back time
                               (stock_counted_at); lines the deleted count
                               held back and now after it move stock, through
                               the same paths an invoice edit uses; the stock
                               figure is set from the rebuilt history
    an older one at the default  only the history changes
    the latest elsewhere       that location goes back by what the count
                               changed, and so does the total
    an older one elsewhere     the next count there now made the whole change,
                               so its +/- takes over this one's; the totals
                               of the default's counts between the two drop it

The preview is the delete itself, rolled back, so it can't disagree with it.
"""
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from root.moments import local_day

from .costing import LIVE, costs_changed, rebuild_item, walk
from .locations import LocationStockError, _shift_counts
from .models import InventoryCostEntry, InventoryItem, LocationStock

MODULE = 'inventory'


def has_inventory_access(request, business, action):
    """Admins may do anything; employees what their `inventory` row allows."""
    user = request.user
    if not user or not user.is_authenticated or not business:
        return False
    if getattr(user, 'role', None) == 'admin':
        return True
    try:
        employee = user.emp_records.filter(business_id=business.id).first()
        if not employee:
            return False
        return bool(employee.access.permissions.get(MODULE, {}).get(action))
    except Exception as error:
        print(error)
        return False


def counts_at(item, location):
    """The counts of this stock row at one location (None or the default:
    the default), newest first."""
    if location is None or location.is_default:
        rows = InventoryCostEntry.objects.filter(inventory_item=item, entry_type='count')
    else:
        rows = InventoryCostEntry.objects.filter(
            inventory_item=item, entry_type='location_count', location=location)
    return rows.select_related('created_by').order_by('-effective_date', '-id')


def count_row(entry, latest):
    user = entry.created_by
    counted = entry.counted_quantity
    if counted is None and entry.entry_type == 'count':
        counted = entry.quantity
    return {
        'id': entry.id,
        'counted_at': local_day(entry.effective_date).isoformat(),
        'time': timezone.localtime(entry.effective_date).strftime('%H:%M'),
        'counted': counted,
        'by': (user.get_full_name() or user.username) if user else None,
        'saved_on': local_day(entry.created_at).isoformat() if entry.created_at else None,
        'is_latest': latest,
    }


def count_list(item, location):
    rows = list(counts_at(item, location))
    return [count_row(entry, index == 0) for index, entry in enumerate(rows)]


def history_quantity(item):
    """The newest "In stock" of the stock row's cost history."""
    rows = walk(LIVE, item)[0]
    return rows[-1][2] if rows else 0


class Rollback(Exception):
    """Ends a preview: everything the delete did is undone."""


def _reapply_held_back(item):
    """Lines of this product held back by a count (stock_skipped) that are
    now after the hold-back time move stock, as when an invoice's date moves
    past a count (sales/stock_rule.py reconcile_*)."""
    from sales.models import PurchaseInvoice, SalesInvoice
    from sales.stock_rule import reconcile_purchase_invoice, reconcile_sales_invoice
    from sales.utils import restock_purchase, updateInventoryOnSale

    moved = {'sales': 0, 'purchases': 0}
    for invoice in SalesInvoice.objects.filter(
            business_id=item.business_id, invoice_items__product_id=item.product_id,
            invoice_items__stock_skipped=True).distinct():
        reconcile_sales_invoice(invoice)
        updateInventoryOnSale(invoice)
        moved['sales'] += 1
    for invoice in PurchaseInvoice.objects.filter(
            business_id=item.business_id, invoice_items__product_id=item.product_id,
            invoice_items__stock_skipped=True).distinct():
        if reconcile_purchase_invoice(invoice):
            restock_purchase(invoice)
            moved['purchases'] += 1
    return moved


def _held_back_lines(item):
    """Lines of this product held back by a count, as (sales, purchases)."""
    from sales.models import PurchaseInvoiceItem, SalesInvoiceItem
    sales = SalesInvoiceItem.objects.filter(
        sales_invoice__business_id=item.business_id, product_id=item.product_id,
        stock_skipped=True).count()
    purchases = PurchaseInvoiceItem.objects.filter(
        purchase_invoice__business_id=item.business_id, product_id=item.product_id,
        stock_skipped=True).count()
    return sales, purchases


def _delete_default(item, entry, latest):
    if not latest:
        entry.delete()
        return
    entry.delete()
    previous = (InventoryCostEntry.objects
                .filter(inventory_item=item, entry_type='count')
                .order_by('-effective_date', '-id').first())
    item.stock_counted_at = previous.effective_date if previous else None
    item.save(update_fields=['stock_counted_at', 'updated_at'])
    _reapply_held_back(item)
    # The figure the history now ends on: the count before + all after it.
    item.refresh_from_db()
    rebuild_item(LIVE, item)
    figure = history_quantity(item)
    item.quantity = figure
    item.quantity_on_hand = figure - (item.quantity_reserved or 0)
    item.save(update_fields=['quantity', 'quantity_on_hand', 'updated_at'])


def _delete_elsewhere(item, entry, latest, location):
    if location is None:
        raise LocationStockError(
            'This count was at a location that has been deleted, so it stays in the history.')
    delta = entry.quantity
    if not latest:
        following = (InventoryCostEntry.objects
                     .filter(inventory_item=item, entry_type='location_count', location=location)
                     .filter(effective_date__gte=entry.effective_date)
                     .exclude(pk=entry.pk)
                     .order_by('effective_date', 'id').first())
        InventoryCostEntry.objects.filter(pk=following.pk).update(quantity=F('quantity') + delta)
        _shift_counts(item, entry.effective_date, -delta, until=following.effective_date)
        entry.delete()
        return
    row = LocationStock.objects.select_for_update().filter(
        inventory_item=item, location=location).first()
    held = row.quantity if row else 0
    if held - delta < 0:
        raise LocationStockError(
            f'{location.name} holds {held}, so the {delta:+d} this count found '
            'cannot be taken back. Count it again instead.')
    _shift_counts(item, entry.effective_date, -delta)
    entry.delete()
    previous = (InventoryCostEntry.objects
                .filter(inventory_item=item, entry_type='location_count', location=location)
                .order_by('-effective_date', '-id').first())
    if row is not None:
        row.quantity = held - delta
        row.counted_at = previous.effective_date if previous else None
        row.save(update_fields=['quantity', 'counted_at', 'updated_at'])
    elif delta:
        LocationStock.objects.create(
            business_id=item.business_id, inventory_item=item, location=location,
            quantity=-delta, counted_at=previous.effective_date if previous else None)
    if delta:
        item.quantity -= delta
        item.quantity_on_hand -= delta
        item.save(update_fields=['quantity', 'quantity_on_hand', 'updated_at'])


def _delete(item, entry):
    """Delete the count `entry`; returns the stock row's figures after."""
    location = None
    if entry.entry_type == 'count':
        rows = counts_at(item, None)
    else:
        location = entry.location
        rows = (InventoryCostEntry.objects.filter(
            inventory_item=item, entry_type='location_count', location=location)
            .order_by('-effective_date', '-id'))
    latest = rows.values_list('pk', flat=True).first() == entry.pk
    if entry.entry_type == 'count':
        _delete_default(item, entry, latest)
    else:
        _delete_elsewhere(item, entry, latest, location)
    item.refresh_from_db()
    costs_changed(item.business_id, [item.product_id])
    return latest


def _find(item, entry_id):
    entry = (InventoryCostEntry.objects
             .filter(inventory_item=item, pk=entry_id, entry_type__in=('count', 'location_count'))
             .first())
    if entry is None:
        raise LocationStockError('That count is not one of this stock row\'s.')
    return entry


def delete_count(item_id, entry_id):
    with transaction.atomic():
        item = InventoryItem.objects.select_for_update().get(pk=item_id)
        entry = _find(item, entry_id)
        _delete(item, entry)
    return item


def preview_count_delete(item_id, entry_id):
    """What deleting the count does: the stock figure before and after, and
    how many held-back lines start moving stock."""
    result = {}
    try:
        with transaction.atomic():
            item = InventoryItem.objects.select_for_update().get(pk=item_id)
            entry = _find(item, entry_id)
            before = item.quantity
            held_sales, held_purchases = _held_back_lines(item)
            latest = _delete(item, entry)
            after_sales, after_purchases = _held_back_lines(item)
            result = {
                'is_latest': latest,
                'location': entry.location.name if entry.location_id else None,
                'stock_before': before,
                'stock_after': item.quantity,
                'sales_lines': held_sales - after_sales,
                'purchase_lines': held_purchases - after_purchases,
                'counted_at': local_day(entry.effective_date).isoformat(),
                # The default's hold-back after the delete: the count before.
                'held_from': (local_day(item.stock_counted_at).isoformat()
                              if item.stock_counted_at else None),
                'counted': entry.counted_quantity if entry.counted_quantity is not None
                else entry.quantity,
            }
            raise Rollback()
    except Rollback:
        pass
    return result
