from django.db.models.signals import post_save
from django.dispatch import receiver
from root.models import Business
from .models import Inventory
from audit.context import automatic

@receiver(post_save, sender=Business)
@automatic('signal:create_inventory_for_new_business')
def create_inventory_for_new_business(sender, **kwargs):
    if kwargs['created']:
        Inventory.objects.create(
            business_id = kwargs['instance'].id
        )

    return



# ── cost history anchors (fix plan 5.4, inventory/costing.py) ───────────────
# What a person does to a stock row - a new row, a count, a typed cost -
# becomes a kept row of its cost history. Stock moves set off by an invoice
# save with update_fields inside an automatic block and are skipped here: the
# rebuild derives those from the invoices.
from django.db.models.signals import post_init  # noqa: E402
from django.utils import timezone  # noqa: E402

from audit import context as audit_context  # noqa: E402
from root.moments import as_moment  # noqa: E402
from .costing import costs_changed, money2  # noqa: E402
from .models import InventoryCostEntry, InventoryItem  # noqa: E402


def _seen(item):
    return (item.unit_cost, item.quantity, item.stock_counted_at)


@receiver(post_init, sender=InventoryItem)
def remember_cost_fields(sender, instance, **kwargs):
    instance._cost_seen = _seen(instance)


def _anchor(item, entry_type, moment, **fields):
    """A kept history row at `moment` (a time; a plain date gets the
    new-record rule of root/moments.py)."""
    InventoryCostEntry.objects.create(
        business_id=item.business_id, inventory_item=item, entry_type=entry_type,
        effective_date=as_moment(moment), created_by=audit_context.actor(), **fields)


def record_history_count(item, moment, figure, typed=None):
    """A count before the stock row's current count. The latest count wins
    (plans/stock-count-fixes.md 4.3), so this one goes into the cost history
    only: the quantity and stock_counted_at stay as they are. `figure` is the
    total it records, `typed` the figure counted at the default."""
    _anchor(item, 'count', moment, quantity=figure,
            counted_quantity=figure if typed is None else typed,
            reference='Stock count (before the latest count)')
    costs_changed(item.business_id, [item.product_id])


def _counted_figure(item):
    """What the count at the default found: the form's figure when it sent
    one, else the total (an import, the backlog)."""
    typed = getattr(item, '_typed_figure', None)
    if typed is not None:
        return typed
    return getattr(item, '_counted_figure', item.quantity)


@receiver(post_save, sender=InventoryItem)
def record_cost_anchors(sender, instance, created, raw=False, update_fields=None, **kwargs):
    if raw or update_fields is not None or audit_context.source().startswith('signal:'):
        instance._cost_seen = _seen(instance)
        return
    cost, quantity, counted = getattr(instance, '_cost_seen', (None, None, None))
    now = timezone.now()
    wrote = False

    if created:
        if instance.unit_cost is not None:
            _anchor(instance, 'opening', instance.stock_counted_at or now,
                    unit_cost=money2(instance.unit_cost), reference='Opening cost')
            wrote = True
        if instance.stock_counted_at:
            _anchor(instance, 'count', instance.stock_counted_at,
                    quantity=getattr(instance, '_counted_figure', instance.quantity),
                    counted_quantity=_counted_figure(instance),
                    reference='Stock count')
            wrote = True
    else:
        if (instance.unit_cost is not None
                and (cost is None or abs(float(instance.unit_cost) - float(cost)) >= 0.005)):
            _anchor(instance, 'edit', now, unit_cost=money2(instance.unit_cost),
                    previous_cost=money2(cost), reference='Cost edited')
            wrote = True
        # _is_count: the form saved a count whose total may come out as it
        # was (same date, figure + what moved since = the old total).
        if instance.stock_counted_at and (getattr(instance, '_is_count', False)
                                          or instance.quantity != quantity
                                          or instance.stock_counted_at != counted):
            _anchor(instance, 'count', instance.stock_counted_at,
                    quantity=getattr(instance, '_counted_figure', instance.quantity),
                    counted_quantity=_counted_figure(instance),
                    reference='Stock count')
            wrote = True

    instance._is_count = False
    instance._typed_figure = None
    instance._cost_seen = _seen(instance)
    if wrote:
        costs_changed(instance.business_id, [instance.product_id])
