from django.db.models.signals import post_save, pre_delete
from django.dispatch import receiver

from accounts.models import MoneyAccount, Transaction
from audit.context import automatic
from root.utils import local_date

from .costing import stock_rows_changed
from .models import ServicePurchaseInvoice, ServicePurchaseReceipt


### mirror a service invoice payment into the money record
@receiver(post_save, sender=ServicePurchaseReceipt)
@automatic('signal:create_transaction_for_service_purchase_receipt')
def createTransactionForServicePurchaseReceipt(sender, instance: ServicePurchaseReceipt, **kwargs):
    # As the purchase payment mirror (accounts/signals.py): no try/except, so
    # a receipt whose transaction cannot be written is rolled back with it.
    business_id = instance.invoice.business_id
    account = MoneyAccount.objects.get_default_account(business_id)

    transaction, created = Transaction.objects.get_or_create(
        service_purchase_receipt=instance,
        defaults={
            'business_id': business_id,
            'account': account,
            'type': 'service_purchase_payment',
            'amount': round(instance.amount or 0),
            'date': local_date(instance.created_at),
            'notes': instance.desc,
        },
    )

    if not created:
        transaction.amount = round(instance.amount or 0)
        transaction.save(update_fields=['amount'])


### a deleted service invoice takes its cost off the stock rows it named
@receiver(pre_delete, sender=ServicePurchaseInvoice)
@automatic('signal:service_invoice_deleted')
def rebuildCostsOnServiceInvoiceDelete(sender, instance: ServicePurchaseInvoice, **kwargs):
    # Read before the lines go; the rebuild runs once the delete is done
    # (inventory.costing.costs_changed).
    rows = instance.lines.values_list('inventory_item_id', flat=True)
    stock_rows_changed(instance.business_id, list(rows))
