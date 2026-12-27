from django.db import models
from django.conf import settings
from root.utils import generateTransactionId
from django.db.models.functions import Coalesce
from root.models import BaseQuerySet, Business, BaseItem, Location, ProductVariant
from root.moments import MomentField
# from sales.utils import printObject

# Create your models here.
class InventoryQuerySet(BaseQuerySet):

    def get_items(self, business_id):
        """
        Every item in one business's inventory.

        Looked up by business rather than by pk. Every caller passes a business
        id and always has, but this read `self.get(id=id)`, which only agreed
        with them because inventories happen to have been created in the same
        order as their businesses - the signal makes one per Business, so the
        two id sequences run in step until anything is deleted. Once they
        diverge, a business reports another business's stock.

        `.filter().first()` rather than `.get()` so a business whose inventory
        row does not exist yet reports zero instead of raising.
        """
        inventory = self.filter(business_id=business_id).first()
        return inventory.items.all() if inventory else InventoryItem.objects.none()


class InventoryManager(models.Manager):

    def get_queryset(self):
        return InventoryQuerySet(self.model)
    
    def total_inventory_value(self, business_id):
        """What the stock on hand cost to buy: quantity times unit_cost."""
        return self._stock_value(business_id, 'unit_cost')

    def total_inventory_value_with_profit(self, business_id):
        """
        What the same stock sells for: quantity times unit_price. The gap
        between this and total_inventory_value is the profit sitting in the
        inventory.
        """
        return self._stock_value(business_id, 'unit_price')

    def _stock_value(self, business_id, price_field):
        # Aggregated in SQL rather than summed in Python, which is how
        # total_inventory_value read before. unit_cost and unit_price are both
        # nullable and `quantity * None` raises TypeError - the fault that used
        # to take average_order_value down. Coalesce says what a missing price
        # is worth here, nothing, instead of letting SQL drop the row silently.
        items = self.get_queryset().get_items(business_id)
        total = items.aggregate(
            total=models.Sum(
                models.F('quantity') * Coalesce(models.F(price_field), 0.0),
                output_field=models.FloatField(),
            )
        )['total']

        return total or 0

    def total_restocks_required(self, business_id):
        items = self.get_queryset().get_items(business_id)
        return items.filter(quantity_on_hand__lte = models.F('reorder_level')).count()

    def total_items_not_in_inventory(self, business_id):
        """
        Variants the business sells that have no inventory row at all - not a
        quantity of zero, no record. InventoryItem is unique per
        (inventory, product), so a missing row is a missing variant.

        Inactive variants, and variants of inactive products, are left out:
        the number reads as work still to do, and a discontinued line is not.
        """
        stocked = self.get_queryset().get_items(business_id).values('product_id')

        return (
            ProductVariant.objects
            .filter(base__business_id=business_id, is_active=True, base__is_active=True)
            .exclude(id__in=stocked)
            .count()
        )


class Inventory(models.Model):
    business = models.OneToOneField(Business, models.CASCADE, related_name='inventory_glance')
    total_quantity_on_hand = models.IntegerField(null=True, blank=True)
    total_value_reserved = models.IntegerField(null=True, blank=True)
    net_inventory_value = models.FloatField(null=True, blank=True)
    last_transaction = models.CharField(max_length=256, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = InventoryManager()

    def __str__(self):
        return f"{self.business}"


class InventoryItem(BaseItem):
    inventory = models.ForeignKey(Inventory, models.CASCADE, related_name='items')
    # Where the units sit: LocationStock, and the default location holds the
    # rest (inventory/locations.py). The old one-location label is gone.
    quantity_on_hand = models.IntegerField(default=0)
    quantity_reserved = models.IntegerField(default=0)
    unit_cost = models.FloatField(null=True, blank=True)
    unit_price = models.FloatField(null=True, blank=True)
    reorder_level = models.IntegerField(null=True, blank=True)
    last_transaction = models.CharField(max_length=256, null=True, blank=True)
    # When a person last counted this stock at the default location and
    # typed the figure in (§8): the latest count's time (root/moments.py).
    # A sale or purchase at or before it is already in that count, so it does
    # not move stock again (sales/stock_rule.py). Set by a count or an import
    # - never by a sale, purchase, return or price change, so not "last
    # updated at".
    stock_counted_at = MomentField(null=True, blank=True)
    # Where the Cost history panel starts (plans/stock-count-fixes.md 6.5):
    # a day, Karachi time. Empty shows all of it. Changes no figure.
    history_cutover_date = models.DateField(null=True, blank=True)

    def __str__(self):
        return f"{self.quantity} x {self.product.base.name} ({self.product.name})"
    
    def apply_restock_delta(self, is_sold, delta: int, last_transaction: str, amount=None):
        """
        Applies a restock delta to this inventory row.

        Quantity only. The cost is the weighted average of the cost history
        (inventory/costing.py), rebuilt after the invoice is saved - a
        purchase no longer reprices the stock already on hand. `amount` is
        kept for the callers and ignored.
        """
        if not is_sold:
            self.quantity += delta
            self.quantity_on_hand += delta
            self.last_transaction = last_transaction
            self.save(update_fields=['quantity', 'quantity_on_hand', 'last_transaction'])
    
        else:
            self.quantity -= delta
            self.quantity_on_hand -= delta
            self.last_transaction = last_transaction
            self.save(update_fields=['quantity', 'quantity_on_hand', 'last_transaction'])

    class Meta:
        unique_together = [('inventory', 'product')]


class InventoryCostEntry(models.Model):
    """
    One row of a stock row's cost history (inventory/costing.py).

    opening, count and edit rows are what a person did and are kept; their
    quantity_after and average_after are refreshed on every rebuild.
    purchase, return and sale rows are derived from the invoices and written
    again on every rebuild. Nothing else writes this table.
    """
    TYPE_CHOICES = [
        ('opening', 'Opening'),
        ('purchase', 'Bought'),
        ('return', 'Returned to stock'),
        ('sale', 'Sold'),
        ('count', 'Stock count'),
        ('edit', 'Cost edited'),
        # Units taken off when a location holding them is deleted
        # (inventory/locations.py): quantity is negative, the cost unchanged.
        ('write_off', 'Written off'),
        # A count at a location other than the default: the units it found
        # above (+) or below (-) the figure it held. The default's counts are
        # 'count' rows, as before (plans/location-stock.md, 12).
        ('location_count', 'Counted at a location'),
        # A deleted invoice or return whose stock was left as it was ("Do not
        # restock" / "Do not take out of stock", sales/deletes.py): the units
        # it would have moved, so the history still ends on the stock figure.
        # In (+) at the purchase's cost or the average; out (-) at the average.
        ('adjustment', 'Stock adjusted'),
        # A service invoice line's cost added to the whole row, no units
        # (Services plan, P2; plugged in by the services app). unit_cost is
        # the amount added, none when nothing was in stock to add it to;
        # previous_cost the average before.
        ('service', 'Cost added'),
    ]

    business = models.ForeignKey(Business, models.CASCADE)
    inventory_item = models.ForeignKey(InventoryItem, models.CASCADE, related_name='cost_history')
    entry_type = models.CharField(max_length=16, choices=TYPE_CHOICES)
    # When it happened (root/moments.py): same-day rows are ordered by time.
    effective_date = MomentField()
    # Units in (+) or out (-); for a count, the total it set.
    quantity = models.IntegerField(default=0)
    # A location_count's location (empty once that location is deleted). A
    # 'count' is always the default location's.
    location = models.ForeignKey(
        Location, models.SET_NULL, null=True, blank=True, related_name='+')
    # The figure typed: a count's at the default, a location_count's at its
    # location. Empty on rows saved before it was kept, where a count's
    # quantity is the figure.
    counted_quantity = models.IntegerField(null=True, blank=True)
    # A purchase's cost a unit (tax in), a sale's saved cost, an edit's or an
    # opening's typed cost.
    unit_cost = models.FloatField(null=True, blank=True)
    # The cost before an edit, to show "1,260 -> 1,240".
    previous_cost = models.FloatField(null=True, blank=True)
    quantity_after = models.IntegerField(default=0)
    average_after = models.FloatField(null=True, blank=True)
    purchase_invoice_item = models.ForeignKey(
        'sales.PurchaseInvoiceItem', models.SET_NULL, null=True, blank=True, related_name='+')
    sales_invoice_item = models.ForeignKey(
        'sales.SalesInvoiceItem', models.SET_NULL, null=True, blank=True, related_name='+')
    # The document a plugged-in row came from (a 'service' row's service
    # invoice), by id, so the screen can open it. No foreign key: inventory
    # does not depend on the app that plugs in.
    source_id = models.PositiveIntegerField(null=True, blank=True)
    # The invoice number, kept when the invoice is gone.
    reference = models.CharField(max_length=256, blank=True, default='')
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['effective_date', 'id']
        indexes = [models.Index(fields=['inventory_item', 'effective_date'])]

    def __str__(self):
        return f"{self.inventory_item_id} {self.effective_date} {self.entry_type}"


class LocationStock(models.Model):
    """
    Units of one stock row held at one location other than the business's
    default (plans/location-stock.md).

    The default location stores nothing: it holds the remainder, the stock
    row's quantity less every row here. So everything that moves stock today
    (purchases, sales, returns, counts, imports) changes only the total and
    lands on the default, and only transfers and deleting a location write
    here. A row never goes below 0, and a row that reaches 0 is deleted.
    """
    business = models.ForeignKey(Business, models.CASCADE)
    inventory_item = models.ForeignKey(
        InventoryItem, models.CASCADE, related_name='location_stock')
    location = models.ForeignKey(Location, models.CASCADE, related_name='stock')
    quantity = models.IntegerField(default=0)
    # When this location's figure was last counted (root/moments.py). The
    # default location's is the stock row's stock_counted_at.
    counted_at = MomentField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['inventory_item', 'location'],
                                    name='one_location_stock_per_item'),
            models.CheckConstraint(condition=models.Q(quantity__gte=0),
                                   name='location_stock_not_negative'),
        ]

    def __str__(self):
        return f"{self.quantity} x {self.inventory_item_id} @ {self.location_id}"


class StockTransfer(models.Model):
    """
    Stock moved from one location to another. Dated the day it is made and
    never another (owner, 11 Dec 2026). Moves no cost: a business has one
    average cost per variant, wherever the units sit.

    The locations' names are kept, so a transfer still reads after one of
    its locations is deleted.
    """
    business = models.ForeignKey(Business, models.CASCADE, related_name='stock_transfers')
    number = models.CharField(max_length=32)
    date = models.DateField()
    from_location = models.ForeignKey(
        Location, models.SET_NULL, null=True, blank=True, related_name='+')
    from_name = models.CharField(max_length=256)
    to_location = models.ForeignKey(
        Location, models.SET_NULL, null=True, blank=True, related_name='+')
    to_name = models.CharField(max_length=256)
    notes = models.TextField(blank=True, default='')
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['business', 'number'],
                                    name='one_transfer_number_per_business'),
        ]

    def __str__(self):
        return f"{self.number} {self.from_name} -> {self.to_name}"


class StockTransferItem(models.Model):
    transfer = models.ForeignKey(StockTransfer, models.CASCADE, related_name='items')
    # PROTECT: a stock row a transfer names can't be deleted out from under it.
    inventory_item = models.ForeignKey(
        InventoryItem, models.PROTECT, related_name='transfer_lines')
    quantity = models.IntegerField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['transfer', 'inventory_item'],
                                    name='one_transfer_line_per_item'),
            models.CheckConstraint(condition=models.Q(quantity__gt=0),
                                   name='transfer_line_quantity_positive'),
        ]

    def __str__(self):
        return f"{self.transfer_id}: {self.quantity} x {self.inventory_item_id}"
