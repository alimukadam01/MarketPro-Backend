"""
Khaata engine plan, step 1: Customer and Supplier share the abstract role
template root.models.PartyRole.

Supplier gains updated_at; existing rows start at the migration's time.
The four AlterFields change only the stored related_name pattern ('%(class)s'
gives the same 'customer' / 'supplier' names as before): no SQL runs for them.
"""
import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('root', '0031_one_default_location'),
    ]

    operations = [
        migrations.AddField(
            model_name='supplier',
            name='updated_at',
            field=models.DateTimeField(auto_now=True, default=django.utils.timezone.now),
            preserve_default=False,
        ),
        migrations.AlterField(
            model_name='customer',
            name='business',
            field=models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='%(class)ss', to='root.business'),
        ),
        migrations.AlterField(
            model_name='customer',
            name='person',
            field=models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name='%(class)s', to='root.person'),
        ),
        migrations.AlterField(
            model_name='supplier',
            name='business',
            field=models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='%(class)ss', to='root.business'),
        ),
        migrations.AlterField(
            model_name='supplier',
            name='person',
            field=models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name='%(class)s', to='root.person'),
        ),
    ]
