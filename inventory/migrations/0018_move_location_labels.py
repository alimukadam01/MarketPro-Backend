"""
Today's location labels become location stock (plans/location-stock.md, 5).

A stock row labelled with a location other than its business's default keeps
its whole quantity there, as a LocationStock row. Everything else (unlabelled,
or labelled with the default) is the default's remainder and needs no row.

Stops, changing nothing, when:
- a business that holds stock and has locations has no default location (the
  owner sets them by hand before the release), or more than one. A business
  with no locations at all is passed over: it has no labels to move, and
  until it adds a location its stock isn't kept by location (owner, 11 Dec
  2026: Demo Business, 8 stock rows, no locations);
- a labelled row has a negative quantity (a location other than the default
  can't hold less than nothing), or a label from another business.

Nothing else is written: no quantity, cost or invoice changes, and no audit
rows (bulk_create sends no signals).
"""
from django.db import migrations


def move_labels(apps, schema_editor):
    Business = apps.get_model('root', 'Business')
    Location = apps.get_model('root', 'Location')
    InventoryItem = apps.get_model('inventory', 'InventoryItem')
    LocationStock = apps.get_model('inventory', 'LocationStock')

    problems = []
    defaults = {}
    for business_id in InventoryItem.objects.values_list('business_id', flat=True).distinct():
        if not Location.objects.filter(business_id=business_id).exists():
            continue
        found = list(Location.objects.filter(business_id=business_id, is_default=True)
                     .values_list('id', flat=True))
        if len(found) != 1:
            name = Business.objects.filter(pk=business_id).values_list('name', flat=True).first()
            problems.append(f'{name} (business {business_id}) has {len(found)} default locations; '
                            'it needs exactly one')
        else:
            defaults[business_id] = found[0]

    labelled = (InventoryItem.objects.filter(location__isnull=False)
                .select_related('location'))
    rows = []
    for item in labelled:
        if item.location.business_id != item.business_id:
            problems.append(f'stock row {item.pk} is labelled with location {item.location_id} '
                            'of another business')
            continue
        if item.location_id == defaults.get(item.business_id) or item.quantity == 0:
            continue
        if item.quantity < 0:
            problems.append(f'stock row {item.pk} holds {item.quantity} at '
                            f'"{item.location.name}", which is not the default')
            continue
        rows.append(LocationStock(business_id=item.business_id, inventory_item_id=item.pk,
                                  location_id=item.location_id, quantity=item.quantity))

    if problems:
        raise RuntimeError('Location stock: nothing was changed. Fix these first:\n  '
                           + '\n  '.join(problems))
    LocationStock.objects.bulk_create(rows)


def back_to_labels(apps, schema_editor):
    """Each stored row's location goes back on its stock row as the label. A
    row split over several locations keeps the one holding the most."""
    InventoryItem = apps.get_model('inventory', 'InventoryItem')
    LocationStock = apps.get_model('inventory', 'LocationStock')
    best = {}
    for row in LocationStock.objects.order_by('quantity'):
        best[row.inventory_item_id] = row.location_id
    for item_id, location_id in best.items():
        InventoryItem.objects.filter(pk=item_id).update(location_id=location_id)
    LocationStock.objects.all().delete()


class Migration(migrations.Migration):

    dependencies = [
        ('inventory', '0017_location_stock_and_transfers'),
    ]

    operations = [
        migrations.RunPython(move_labels, back_to_labels),
    ]
