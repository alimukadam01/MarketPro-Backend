from django.db.models.signals import pre_save, post_save, post_delete
from django.dispatch import receiver

from root.utils import generateTransactionId
from .models import PurchaseInvoice, PurchaseInvoiceItem, SalesInvoice, SalesInvoiceItem, ReturnedItem
from .utils import (
    deleting_with_invoice, returns_follow_customer, sync_charge_expenses, restock_purchase,
)
from audit.context import automatic
from inventory.costing import costs_changed, purchase_invoice_changed, sales_invoice_changed


# Written by stock processing alone. A line's money (quantity, price,
# discount, returns) is none of them, so a save of only these leaves the
# invoice's totals, status and charges as they were.
STOCK_FLAG_FIELDS = frozenset({
    'is_deducted', 'is_restocked', 'is_partially_restocked', 'stock_skipped',
})


def only_stock_flags(update_fields):
    return bool(update_fields) and set(update_fields) <= STOCK_FLAG_FIELDS


### update invoice totals
@receiver(post_save, sender=SalesInvoiceItem)
@receiver(post_delete, sender=SalesInvoiceItem)
@automatic('signal:update_totals_after_sales_invoice_item')
def updateTotalsAfterSalesInvoiceItem(sender, instance, **kwargs):
    if only_stock_flags(kwargs.get('update_fields')):
        return
    if instance.sales_invoice:
        instance.sales_invoice.adjust_totals()
        # Gaining or losing a line is what moves an invoice between Draft and
        # Completed, so the status is re-derived here too. Safe to sit on the
        # item signal: recalculate_status writes with a queryset update, which
        # fires nothing, so it cannot re-enter adjust_totals above.
        instance.sales_invoice.recalculate_status()
        # Draft and Completed differ in whether the charges are expensed, so a
        # first or a last line changes them too. Not while the whole invoice
        # is being deleted - see deleting_with_invoice.
        if not deleting_with_invoice(kwargs.get('origin')):
            sync_charge_expenses(instance.sales_invoice)


### automatically update inventory on purchase
@receiver(post_save, sender=PurchaseInvoice)
@automatic('signal:update_inventory_on_purchase')
def updateInventoryOnPurchase(sender, instance: PurchaseInvoice, **kwargs):
    # Moved to sales/utils.py, which reads the lines fresh and cannot re-enter
    # itself - see restock_purchase.
    restock_purchase(instance)
    # Its date, status or lines may have moved the cost (fix plan 5.4).
    purchase_invoice_changed(instance)


### the cost of what was sold and bought (fix plan 5.4, inventory/costing.py)
# Every change to an invoice ends in its save (adjust_totals saves both
# kinds), and every line taken off sends post_delete, so between them these
# see every product whose cost history may have moved. The rebuild runs once,
# after the request (CostRebuildMiddleware).
@receiver(post_save, sender=SalesInvoice)
def costs_after_sales_invoice(sender, instance, **kwargs):
    sales_invoice_changed(instance)


@receiver(post_save, sender=SalesInvoiceItem)
@receiver(post_delete, sender=SalesInvoiceItem)
@receiver(post_save, sender=PurchaseInvoiceItem)
@receiver(post_delete, sender=PurchaseInvoiceItem)
def costs_after_line(sender, instance, **kwargs):
    costs_changed(instance.business_id, [instance.product_id])


@receiver(post_save, sender=ReturnedItem)
@receiver(post_delete, sender=ReturnedItem)
def costs_after_return(sender, instance, **kwargs):
    # A return with no invoice has no line, so its own product is read.
    costs_changed(instance.business_id, [instance.product_id])


### a sales return's cash goes with it (fix plan 6, owner 4 Dec)
@receiver(post_delete, sender=ReturnedItem)
@automatic('signal:delete_return_money_entry')
def deleteReturnMoneyEntry(sender, instance, **kwargs):
    # Deleting a mistaken return also removes the cash it recorded, so the
    # account and the khaata go back to where they were. One by one, so the
    # transaction's own receivers (audit, its party row) run.
    if instance.money_entry_id:
        from accounts.models import Transaction
        entry = Transaction.objects.filter(pk=instance.money_entry_id).first()
        if entry is not None:
            entry.delete()


### a return credits its invoice's customer (fix plan 6.1)
@receiver(post_save, sender=SalesInvoice)
@automatic('signal:return_customer_follows_invoice')
def returnCustomerFollowsInvoice(sender, instance, **kwargs):
    # The khaata reads a return's customer, so an invoice moved to another
    # customer takes its returns with it. A save that names its fields
    # without the customer (adjust_totals, say) cannot have moved it.
    fields = kwargs.get('update_fields')
    if fields and 'customer' not in fields:
        return
    returns_follow_customer(instance)


### update invoice totals
@receiver(post_save, sender=PurchaseInvoiceItem)
@receiver(post_delete, sender=PurchaseInvoiceItem)
@automatic('signal:update_totals_after_purchase_invoice_item')
def updateTotalsAfterPurchaseInvoiceItem(sender, instance, **kwargs):
    if only_stock_flags(kwargs.get('update_fields')):
        return
    if instance.purchase_invoice:
        instance.purchase_invoice.adjust_totals()

# There was a post_save receiver on SalesInvoice here, a second copy of
# updateInventoryOnSale. It was deleted rather than fixed, for three reasons:
#
#   - Its writes were discarded. It mutated the instance and never saved, so
#     only the copy in sales/utils.py (called explicitly by the two bundled
#     serializers) ever reached the database. Two implementations of one rule,
#     one of them silently inert, is how the status bug stayed hidden.
#   - It fired from inside adjust_totals(), which saves the invoice from within
#     the item post_save below - an invoice -> item -> invoice cycle that only
#     terminated because the deltas eventually reached zero.
#   - It could not see a final item set anyway: the update serializer saves the
#     invoice before creating and deleting lines, so a receiver at that moment
#     reads the invoice as it was, not as it will be.
#
# sales/views.py:capture-customer used .update() purely to dodge it; that is
# now simply the right write for a one-column change.


@receiver(post_save, sender=ReturnedItem)
@automatic('signal:update_totals_after_return_item')
def updateTotalsAfterReturnItem(sender, instance, created, **kwargs):
    # Only a return saved before the release lowers its invoice (fix plan
    # 6.1); a newer one leaves the total the customer was given.
    if instance.lowers_invoice and instance.invoice_item_id:
        instance.invoice_item.sales_invoice.adjust_totals()
