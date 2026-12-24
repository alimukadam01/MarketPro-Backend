"""
Location-wise stock (plans/location-stock.md).

A stock row (one per variant per business) has one total and one average
cost. Where its units sit:

    a location other than the default   LocationStock.quantity (never < 0)
    the default location                the rest: total - every stored row

Everything that moves stock today (purchases, sales, returns, counts, edits,
imports, the backlog) changes only the total, so it lands on the default
without knowing about locations. The default can go negative: a sale is
checked against the total, not against the default (owner, 11 Dec 2026).
Only the functions here write LocationStock:

    save_transfer / delete_transfer   move units between two locations,
                                      capped at what the from-location holds
    make_default                      moves the default; no figure changes
    delete_location                   writes off what it held, then deletes it
    count_locations                   a count at a location other than the
                                      default (the stock row's edit form)

A count at the default is the stock row's own count (stock_counted_at, the
count rule in sales/stock_rule.py; what moved since its time is taken in);
counts at other locations only set their own figure (owner, 11 Dec 2026). A
'count' entry in the cost history records the TOTAL at its time, so a change
at another location at or before it is added to it (_shift_counts).

Counts, write-offs and transfers are times (root/moments.py, plans/stock-
count-fixes.md Phase C). A transfer is dated the day it is made, so its time
is when it was saved (created_at).
"""
from django.db import transaction
from django.db.models import F, Q, Sum
from django.utils import timezone

from audit import context as audit_context
from root.models import Location
from root.moments import local_day, new_count_moment
from root.search.labels import product_label

from .costing import costs_changed, money2
from .models import InventoryCostEntry, InventoryItem, LocationStock, StockTransfer, StockTransferItem


class LocationStockError(Exception):
    """A rule refused the request; the message is for the user."""


def default_location(business_id):
    return Location.objects.filter(business_id=business_id, is_default=True).first()


def stored_totals(business_id, item_ids=None):
    """{inventory_item_id: units stored at locations other than the default}."""
    rows = LocationStock.objects.filter(business_id=business_id)
    if item_ids is not None:
        rows = rows.filter(inventory_item_id__in=item_ids)
    return dict(rows.values('inventory_item_id').annotate(total=Sum('quantity'))
                .values_list('inventory_item_id', 'total'))


def quantity_at(item, location):
    """What one stock row holds at one location."""
    if location.is_default:
        return item.quantity - stored_totals(item.business_id, [item.pk]).get(item.pk, 0)
    row = LocationStock.objects.filter(inventory_item=item, location=location).first()
    return row.quantity if row else 0


def holdings_at(location):
    """{inventory_item_id: quantity} for every stock row of the location's
    business at that location; rows holding nothing there are left out."""
    if not location.is_default:
        return dict(LocationStock.objects.filter(location=location, quantity__gt=0)
                    .values_list('inventory_item_id', 'quantity'))
    stored = stored_totals(location.business_id)
    held = {}
    for item_id, quantity in (InventoryItem.objects.filter(business_id=location.business_id)
                              .values_list('id', 'quantity')):
        here = quantity - stored.get(item_id, 0)
        if here:
            held[item_id] = here
    return held


def _label(item):
    return product_label(item.product)


def unit_abbreviation(product):
    """The variant's unit, short ("kg"), else its name; '' with none."""
    unit = getattr(product.base, 'unit', None)
    if unit is None:
        return ''
    return unit.abv or unit.name


def _shift_counts(item, moment, delta, until=None):
    """Units found or lost at a location other than the default, at
    `moment`. Every stock count of this row at that time or later (before
    `until`, when given) recorded a total that didn't know of them (a
    'count' entry sets the total; the cost history would otherwise undo the
    change), so they are added to it."""
    if delta:
        counts = InventoryCostEntry.objects.filter(
            inventory_item=item, entry_type='count', effective_date__gte=moment)
        if until is not None:
            counts = counts.filter(effective_date__lt=until)
        counts.update(quantity=F('quantity') + delta)


def location_rows(item):
    """Every location of the stock row's business with what the row holds
    there and when that was counted (a time); the default first, then
    A-Z."""
    stored = {row.location_id: row for row in LocationStock.objects.filter(inventory_item=item)}
    others = sum(row.quantity for row in stored.values())
    rows = []
    for location in (Location.objects.filter(business_id=item.business_id)
                     .order_by('-is_default', 'name')):
        if location.is_default:
            quantity, counted = item.quantity - others, item.stock_counted_at
        else:
            row = stored.get(location.pk)
            quantity, counted = (row.quantity, row.counted_at) if row else (0, None)
        rows.append({'location': location.pk, 'name': location.name,
                     'is_default': location.is_default, 'quantity': quantity,
                     'counted_at': counted})
    return rows


def transferred_out_after(item, moment, default):
    """Units of this stock row moved out of the default location by
    transfers saved after `moment`, less those moved into it."""
    out = 0
    for line in (StockTransferItem.objects
                 .filter(inventory_item=item, transfer__created_at__gt=moment)
                 .select_related('transfer')):
        transfer = line.transfer
        if transfer.from_location_id == default.pk:
            out += line.quantity
        elif transfer.to_location_id == default.pk:
            out -= line.quantity
    return out


def others_on(item, moment, default):
    """What this stock row held at locations other than the default at
    `moment`: today's stored units, less what changed them since - counts
    there, write-offs, transfers in and out of the default. A change of the
    default location since is not worked back (it moves no units)."""
    now = stored_totals(item.business_id, [item.pk]).get(item.pk, 0)
    later = (InventoryCostEntry.objects
             .filter(inventory_item=item, entry_type__in=('location_count', 'write_off'),
                     effective_date__gt=moment)
             .aggregate(total=Sum('quantity'))['total'] or 0)
    return now - later - transferred_out_after(item, moment, default)


def default_movements_after(item, moment, default):
    """What has moved the default location's units of this stock row since
    `moment` (a count's time): sold, received, returned (sales/stock_rule.
    movements_after) and transferred out to other locations - what a
    back-dated count at the default takes in."""
    from sales.stock_rule import movements_after
    moved = movements_after(item.business_id, item.product_id, moment,
                            counted=item.stock_counted_at)
    out = transferred_out_after(item, moment, default) if default else 0
    moved['transferred_out'] = out
    moved['net'] -= out
    return moved


def count_locations(item, counts):
    """
    Counts at locations other than the default: [(location, quantity, day)].
    Each sets what the location holds, at the count's time (now for today,
    9:00 for an earlier day: root/moments.py), and adds the units found (or
    lost) to the total, which the default's figure doesn't change by. A
    'location_count' row in the cost history records them, +0 when the
    figure was right (the count still happened, and moves the date), with
    its location and the figure counted. Saved with update_fields, so the
    total's change is not taken for a count at the default (inventory/
    signals.py). Call inside a database transaction.

    A count before the location's current count goes into the history only,
    as a +0 row: the latest count wins (plans/stock-count-fixes.md 4.3).
    The history is rebuilt after any count, even when the changes cancel out
    (problem 11).
    """
    total = 0
    counted = False
    for location, quantity, day in counts:
        if location.is_default:
            raise LocationStockError('A count at the default location is the stock count.')
        if quantity < 0:
            raise LocationStockError(f'{location.name}: a count cannot be less than 0.')
        row = LocationStock.objects.select_for_update().filter(
            inventory_item=item, location=location).first()
        held = row.quantity if row else 0
        counted = True
        moment = new_count_moment(day)
        if row is not None and row.counted_at and moment < row.counted_at:
            InventoryCostEntry.objects.create(
                business_id=item.business_id, inventory_item=item, entry_type='location_count',
                effective_date=moment, quantity=0, location=location, counted_quantity=quantity,
                reference=(f'Counted at {location.name}: {quantity}, before the latest count '
                           f'there ({local_day(row.counted_at):%d/%m/%Y}), history only'),
                created_by=audit_context.actor())
            continue
        delta = quantity - held
        if row is None:
            LocationStock.objects.create(business_id=item.business_id, inventory_item=item,
                                         location=location, quantity=quantity, counted_at=moment)
        else:
            row.quantity, row.counted_at = quantity, moment
            row.save(update_fields=['quantity', 'counted_at', 'updated_at'])
        InventoryCostEntry.objects.create(
            business_id=item.business_id, inventory_item=item, entry_type='location_count',
            effective_date=moment, quantity=delta, location=location, counted_quantity=quantity,
            reference=f'Counted at {location.name}: {held} to {quantity}',
            created_by=audit_context.actor())
        _shift_counts(item, moment, delta)
        total += delta
    if total:
        item.quantity += total
        item.quantity_on_hand += total
        item.save(update_fields=['quantity', 'quantity_on_hand', 'updated_at'])
    if counted:
        costs_changed(item.business_id, [item.product_id])
    return total


def _shift(item, location, delta):
    """Add delta to a non-default location's stored units. Below 0 refused."""
    row = LocationStock.objects.select_for_update().filter(
        inventory_item=item, location=location).first()
    now = (row.quantity if row else 0) + delta
    if now < 0:
        raise LocationStockError(
            f'{_label(item)}: {location.name} holds {now - delta}, so {-delta} '
            'cannot be taken from it.')
    if row is None:
        if now:
            LocationStock.objects.create(business_id=item.business_id, inventory_item=item,
                                         location=location, quantity=now)
    elif now == 0:
        row.delete()
    else:
        row.quantity = now
        row.save(update_fields=['quantity', 'updated_at'])


def _move(item, source, target, quantity, capped):
    """Move units of one stock row from source to target. With `capped` the
    source must hold them (a new transfer); without, only a non-default
    location is kept from going below 0 (putting a transfer back)."""
    if capped:
        held = quantity_at(item, source)
        if quantity > held:
            raise LocationStockError(
                f'{_label(item)}: {source.name} holds {held}, so {quantity} cannot be '
                'moved from it.')
    if not source.is_default:
        _shift(item, source, -quantity)
    if not target.is_default:
        _shift(item, target, quantity)


def _locked_items(business_id, item_ids):
    # of=('self',): lock the stock rows only. product is nullable, so
    # select_related joins it with a LEFT OUTER JOIN, and PostgreSQL refuses
    # FOR UPDATE on the nullable side of one (SQLite ignores the lock, which
    # is why the tests never saw it). Every transfer failed with a 500.
    items = (InventoryItem.objects.select_for_update(of=('self',))
             .filter(business_id=business_id, pk__in=item_ids)
             .select_related('product__base'))
    return {item.pk: item for item in items}


def _put_back(transfer):
    """Undo a saved transfer's moves."""
    if transfer.from_location is None or transfer.to_location is None:
        gone = transfer.from_name if transfer.from_location is None else transfer.to_name
        raise LocationStockError(
            f'{gone} has been deleted, so this transfer can no longer be changed or deleted.')
    lines = list(transfer.items.all())
    items = _locked_items(transfer.business_id, [line.inventory_item_id for line in lines])
    for line in lines:
        try:
            _move(items[line.inventory_item_id], transfer.to_location, transfer.from_location,
                  line.quantity, capped=False)
        except LocationStockError:
            item = items[line.inventory_item_id]
            raise LocationStockError(
                f'{_label(item)}: {transfer.to_location.name} no longer holds the '
                f'{line.quantity} this transfer moved there.')


def next_number(business_id):
    numbers = StockTransfer.objects.filter(business_id=business_id).values_list('number', flat=True)
    last = max((int(n[3:]) for n in numbers if n.startswith('TR-') and n[3:].isdigit()), default=0)
    return f'TR-{last + 1:04d}'


def save_transfer(business_id, source, target, lines, notes='', transfer=None):
    """
    Create a transfer, or replace an existing one's locations and lines.
    `lines` is [(inventory_item_id, quantity)]. Dated today on create; an
    edit keeps its date. One database transaction: refused as a whole.
    """
    if source.pk == target.pk:
        raise LocationStockError('Pick two different locations.')
    with transaction.atomic():
        if transfer is None:
            transfer = StockTransfer.objects.create(
                business_id=business_id, number=next_number(business_id),
                date=timezone.localdate(), from_location=source, from_name=source.name,
                to_location=target, to_name=target.name, notes=notes or '',
                created_by=audit_context.actor())
        else:
            transfer = StockTransfer.objects.select_for_update().get(pk=transfer.pk)
            _put_back(transfer)
            transfer.items.all().delete()
            transfer.from_location, transfer.from_name = source, source.name
            transfer.to_location, transfer.to_name = target, target.name
            transfer.notes = notes or ''
            transfer.save()

        items = _locked_items(business_id, [item_id for item_id, _ in lines])
        for item_id, quantity in lines:
            if item_id not in items:
                raise LocationStockError('A line names a stock row this business does not have.')
            _move(items[item_id], source, target, quantity, capped=True)
        StockTransferItem.objects.bulk_create([
            StockTransferItem(transfer=transfer, inventory_item_id=item_id, quantity=quantity)
            for item_id, quantity in lines])
    return transfer


def delete_transfer(transfer):
    with transaction.atomic():
        transfer = StockTransfer.objects.select_for_update().get(pk=transfer.pk)
        _put_back(transfer)
        transfer.delete()


def make_default(location):
    """
    Make this location the default. No figure moves: the old default's
    remainder is stored for it, and this location's stored units become the
    remainder. Refused while the old default holds less than nothing of a
    variant, since only the default may.
    """
    if location.is_default:
        return location
    with transaction.atomic():
        old = (Location.objects.select_for_update()
               .filter(business_id=location.business_id, is_default=True).first())
        if old is not None:
            # of=('self',): see _locked_items.
            items = list(InventoryItem.objects.select_for_update(of=('self',))
                         .filter(business_id=location.business_id).select_related('product__base'))
            stored = stored_totals(location.business_id)
            remainders = {item: item.quantity - stored.get(item.pk, 0) for item in items}
            short = [item for item, here in remainders.items() if here < 0]
            if short:
                names = ', '.join(f'{_label(item)} ({remainders[item]})' for item in short[:5])
                more = f' and {len(short) - 5} more' if len(short) > 5 else ''
                raise LocationStockError(
                    f'{old.name} holds less than nothing of {names}{more}. Bring it back to 0 '
                    'or more first (a transfer in, or a count), then change the default.')
            LocationStock.objects.bulk_create([
                LocationStock(business_id=location.business_id, inventory_item=item,
                              location=old, quantity=here)
                for item, here in remainders.items() if here > 0])
            old.is_default = False
            old.save(update_fields=['is_default'])
        for row in LocationStock.objects.filter(location=location):
            row.delete()
        location.is_default = True
        location.save(update_fields=['is_default'])
    return location


def delete_preview(location):
    """What deleting this location removes from stock, at today's average."""
    rows = (LocationStock.objects.filter(location=location, quantity__gt=0)
            .select_related('inventory_item__product__base')
            .order_by('inventory_item__product__base__name', 'inventory_item__product__name'))
    lines = []
    for row in rows:
        item = row.inventory_item
        value = row.quantity * (item.unit_cost or 0)
        lines.append({'inventory_item': item.pk, 'product': _label(item),
                      'quantity': row.quantity, 'unit_cost': item.unit_cost,
                      'value': money2(value)})
    transfers = StockTransfer.objects.filter(
        Q(from_location=location) | Q(to_location=location),
        business_id=location.business_id).count()
    return {
        'location': location.pk,
        'name': location.name,
        'is_default': location.is_default,
        'items': lines,
        'variants': len(lines),
        'units': sum(line['quantity'] for line in lines),
        'value': money2(sum(line['value'] for line in lines)),
        'transfers': transfers,
    }


def delete_location(location, confirm_name=None):
    """
    Delete a location that isn't the default. What it holds is removed from
    stock (owner, 11 Dec 2026): a write_off row in each stock row's cost
    history, at the time of the delete, the total down by those units and the cost history
    rebuilt (the average stays; the stock value drops). Transfers keep its
    name. One database transaction. When it holds stock, `confirm_name` must
    be its name, as when deleting a person.
    """
    if location.is_default:
        raise LocationStockError(
            f'{location.name} is the default location. Make another location the default first.')
    # Like deleting a person: when stock goes with it, the name is typed first.
    holds_stock = LocationStock.objects.filter(location=location, quantity__gt=0).exists()
    if holds_stock and (confirm_name or '').strip().casefold() != location.name.strip().casefold():
        raise LocationStockError(
            f'{location.name} holds stock. Type its name to confirm the delete.')
    now = timezone.now()
    with transaction.atomic():
        rows = list(LocationStock.objects.select_for_update().filter(location=location))
        items = _locked_items(location.business_id, [row.inventory_item_id for row in rows])
        products = []
        for row in rows:
            if row.quantity <= 0:
                continue
            item = items[row.inventory_item_id]
            InventoryCostEntry.objects.create(
                business_id=item.business_id, inventory_item=item, entry_type='write_off',
                effective_date=now, quantity=-row.quantity,
                reference=f'Location "{location.name}" deleted',
                created_by=audit_context.actor())
            _shift_counts(item, now, -row.quantity)
            item.quantity -= row.quantity
            item.quantity_on_hand -= row.quantity
            # update_fields: a quantity change here is not a count
            # (inventory/signals.py record_cost_anchors).
            item.save(update_fields=['quantity', 'quantity_on_hand', 'updated_at'])
            products.append(item.product_id)
        location.delete()
        costs_changed(location.business_id, products)


def locations_holding_stock(business_id, location_ids):
    """Of these locations, the ones that hold stock or are the default."""
    held = set(LocationStock.objects.filter(location_id__in=location_ids, quantity__gt=0)
               .values_list('location_id', flat=True))
    defaults = set(Location.objects.filter(business_id=business_id, pk__in=location_ids,
                                           is_default=True).values_list('id', flat=True))
    return held | defaults
