"""
Fix plan 6: returns count on their own date.

New fields on ReturnedItem, and every return that exists now is marked as the
old rule (lowers_invoice), so it keeps lowering its invoice and no past
total, balance or cost moves. Its return_date is the local day it was typed,
the day the cost walk and the stock count already judge it by; its product
and customer come from its line and invoice. unit_price, unit_cost and
money_entry stay empty: an old return's value is already out of its
invoice's total.
"""
import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models
from django.utils import timezone


def mark_old_rule(apps, schema_editor):
    ReturnedItem = apps.get_model('sales', 'ReturnedItem')
    rows = list(ReturnedItem.objects.select_related('invoice_item__sales_invoice'))
    for row in rows:
        row.lowers_invoice = True
        if row.created_at:
            row.return_date = timezone.localtime(row.created_at).date()
        line = row.invoice_item
        if line is not None:
            row.product_id = line.product_id
            row.customer_id = line.sales_invoice.customer_id
    ReturnedItem.objects.bulk_update(
        rows, ['lowers_invoice', 'return_date', 'product', 'customer'], batch_size=500)


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0012_opening_balance_person_required'),
        ('root', '0030_people_permission'),
        ('sales', '0039_sale_line_cost_at_sale'),
    ]

    operations = [
        migrations.AddField(
            model_name='returneditem',
            name='customer',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE, related_name='returns', to='root.customer'),
        ),
        migrations.AddField(
            model_name='returneditem',
            name='lowers_invoice',
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name='returneditem',
            name='money_entry',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='sales_returns', to='accounts.transaction'),
        ),
        migrations.AddField(
            model_name='returneditem',
            name='product',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE, related_name='returns', to='root.productvariant'),
        ),
        migrations.AddField(
            model_name='returneditem',
            name='return_date',
            field=models.DateField(default=django.utils.timezone.localdate),
        ),
        migrations.AddField(
            model_name='returneditem',
            name='unit_cost',
            field=models.FloatField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='returneditem',
            name='unit_price',
            field=models.FloatField(blank=True, null=True),
        ),
        migrations.AlterField(
            model_name='returneditem',
            name='invoice_item',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE, related_name='returns', to='sales.salesinvoiceitem'),
        ),
        migrations.RunPython(mark_old_rule, migrations.RunPython.noop),
    ]
