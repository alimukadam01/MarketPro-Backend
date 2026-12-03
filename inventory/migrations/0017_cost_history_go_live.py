"""
Fix plan 5.4 go-live (plans/inventory-costing.md Revision 2).

Every stock row gets its cost history built from the invoices on file:
an opening at its cost today (dated at its first movement, so it prices
only stock no purchase explains), its last stock count, then every
purchase (tax in, those held back by a count included), return and sale.
Each sale line saves the average on its date; each stock row's cost becomes
the last average. Quantities are not touched.

No invoice total or balance changes. Profit's cost of goods, stock value and
product costs do, once.

Reverse: each stock row gets its old cost back (kept on the opening row),
and the history and sale costs are removed.
"""
from django.db import migrations

from inventory.costing import go_live, go_live_reverse


class HistoricalModels:
    def __init__(self, apps):
        self.InventoryItem = apps.get_model('inventory', 'InventoryItem')
        self.InventoryCostEntry = apps.get_model('inventory', 'InventoryCostEntry')
        self.PurchaseInvoiceItem = apps.get_model('sales', 'PurchaseInvoiceItem')
        self.PurchaseInvoiceItemRestock = apps.get_model('sales', 'PurchaseInvoiceItemRestock')
        self.SalesInvoiceItem = apps.get_model('sales', 'SalesInvoiceItem')
        self.SalesInvoiceItemDeduction = apps.get_model('sales', 'SalesInvoiceItemDeduction')
        self.ReturnedItem = apps.get_model('sales', 'ReturnedItem')


def forwards(apps, schema_editor):
    go_live(HistoricalModels(apps))


def backwards(apps, schema_editor):
    go_live_reverse(HistoricalModels(apps))


class Migration(migrations.Migration):

    dependencies = [
        ('inventory', '0016_cost_history'),
        ('sales', '0039_sale_line_cost_at_sale'),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]
