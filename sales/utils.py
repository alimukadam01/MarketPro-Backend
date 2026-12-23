import threading
from contextlib import contextmanager
from urllib.parse import quote

from django.db import transaction
from django.utils import timezone
from typing import Dict, Set, Tuple
from django.db.models import Q, QuerySet
from django.db.models import Sum
from rest_framework.exceptions import ValidationError
from .models import PurchaseInvoiceItem, PurchaseInvoiceItemRestock, SalesInvoice, SalesInvoiceItem, SalesInvoiceItemDeduction
from inventory.models import InventoryItem
from .models import PurchaseInvoice
from .models import PurchaseInvoiceItemRestock
from root.utils import generateTransactionId, local_date, whatsapp_number
from audit.helpers import audited_bulk_create, audited_bulk_update, audited_update
from audit.context import automatic
from .stock_rule import skip_purchase_line, skip_sales_line, stock_applies


def getRestockField(is_partial: bool) -> str:
        return 'quantity_received' if is_partial else 'quantity'

def spiltNewAndOldProducts(
        product_ids: Set[int], business_id: int
    ) -> Tuple[QuerySet['InventoryItem'], Set[int], Set[int]]:
        existing = InventoryItem.objects.filter(product_id__in=product_ids, business_id=business_id)
        existing_ids = {inv.product_id for inv in existing}
        new_ids = product_ids - existing_ids
        return existing, existing_ids, new_ids

def logRestockEvent(item, quantity_received: int, invoice):
        """
        Record one BaseRestock instance for this item.
        """
        if isinstance(item, PurchaseInvoiceItem):
            PurchaseInvoiceItemRestock.objects.create(
                purchase_invoice_item=item,
                purchase_invoice=invoice,
                quantity=quantity_received
            )
        elif isinstance(item, SalesInvoiceItem):
            SalesInvoiceItemDeduction.objects.create(
                sales_invoice_item=item,
                sales_invoice=invoice,
                quantity=quantity_received
            )

def createInventoryItemFromRestock(item, qty_field: str) -> 'InventoryItem':
        """
        Instantiate a new InventoryItem using this restock's full amount.
        """
        data = item.morph()
        qty = getattr(item, qty_field)
        return InventoryItem.objects.create(
            business_id = data['business_id'],
            inventory_id = data['inventory_id'],
            product_id = data['product_id'],
            quantity = qty,
            quantity_on_hand = qty,
            track_code = data.get('track_code'),
            notes = data.get('notes'),
            unit_cost = data.get('unit_cost'),
            last_transaction = data['last_transaction']
        )

def update_inventory(instance, is_partially_received):
    updated_invoice_items = []
    restock_objs = []

    # Decide which field holds the actual restocked amount
    qty_field = 'quantity_received' if is_partially_received else 'quantity'
    invoice_items = instance.invoice_items.all()

    # Map product_id → item data
    invoice_items_dict = {
        item.product.id: item for item in invoice_items
    }

    product_ids = set(invoice_items_dict) ### all products in the invoice.

    existing_inv_items = InventoryItem.objects.filter(product_id__in=product_ids) # existing inventory items
    existing_product_ids = {inv.product.id for inv in existing_inv_items} # set of product_ids in existing inventory items
    new_product_ids = product_ids - existing_product_ids # new inventory products

    # 1) Update existing InventoryItems
    to_update = []
    for item in existing_inv_items:
        inv_item = invoice_items_dict[item.product.id]
        data = inv_item.morph()
        agg = inv_item.restocks.aggregate(
			quantity_received = Sum(qty_field)
		)['quantity_received']
        prev_restock = agg or 0
        delta = getattr(inv_item, qty_field) - prev_restock
        item.quantity += delta
        item.last_transaction_id = data['last_transaction_id']

        inv_item.is_restocked = True if inv_item.quantity == inv_item.quantity_received else False        
        inv_item.is_partiallY_restocked = False if inv_item.quantity >= inv_item.quantity_received else True      

        updated_invoice_items.append(inv_item)
        to_update.append(item)
        restock_objs.append(
            PurchaseInvoiceItemRestock(
                purchase_invoice_id = instance.id,
                purchase_invoice_item_id = inv_item.id,
                quantity_received = delta
            )
        )

    # 2) Create new InventoryItems for products we haven’t seen before
    to_create = []
    for product_id in new_product_ids:
        inv_item = invoice_items_dict[product_id]
        data = inv_item.morph()

        to_create.append(InventoryItem(
            business_id = data['business_id'],
            inventory_id = data['inventory_id'],
            product_id = product_id,
            quantity = data[qty_field],
            track_code = data.get('track_code'),
            notes = data.get('notes'),
            unit_cost = data.get('unit_cost'),
            last_transaction_id = data['last_transaction_id']
        ))

        inv_item.is_restocked = True if inv_item.quantity == inv_item.quantity_received else False        
        inv_item.is_partiallY_restocked = False if inv_item.quantity >= inv_item.quantity_received else True      

        updated_invoice_items.append(inv_item)
        restock_objs.append(
            PurchaseInvoiceItemRestock(
                purchase_invoice_id = instance.id,
                purchase_invoice_item_id = inv_item.id,
                quantity_received = data[qty_field]
            )
        )

    try:
        with transaction.atomic():
            if to_update:
                audited_bulk_update(
                    InventoryItem, to_update,
                    ['quantity', 'quantity_on_hand', 'last_transaction_id']
                )

            if to_create:
                audited_bulk_create(InventoryItem, to_create)

            if updated_invoice_items:
                audited_bulk_update(
                    PurchaseInvoiceItem, updated_invoice_items,
                    ['is_partially_restocked', 'is_restocked']
                )

            if restock_objs:
                audited_bulk_create(PurchaseInvoiceItemRestock, restock_objs)

    except Exception as error:
        print(error)

def printObject(instance):
     
    for key, value in vars(instance).items():
        print(f"{key}: {value}")

def checkPurchaseInvoiceItemFields(attrs, context):
     
    if attrs.get('quantity_received') > attrs.get('quantity'):
        raise ValidationError("quantity_received cannot be higher than quantity")

    if PurchaseInvoice.objects.filter(id=context['purchase_invoice_id']).values_list('status', flat=True).first() == 'R':
        raise ValidationError("cannot add purchase invoice items when purchase invoice satus = received")
    
def checkPurchaseInvoiceCreateFields(attrs):
     
    if attrs.get('status') in ('R', 'PR'):
        raise ValidationError('''
            status cannot be 'PARTIALLY_RECEIVED' or 'RECEIVED' while Purchase Invoice creation
        ''')
    
def checkSalesInvoiceItemCreateFields(attrs):

    if attrs.get('quantity') <= 0:
        raise ValidationError("quantity must be greater than 0")

    if attrs.get('unit_price') <= 0:
        raise ValidationError("unit_price must be greater than 0")

    product_id = attrs.get('product').id
    if not InventoryItem.objects.filter(product_id=product_id, quantity_on_hand__gte=attrs.get('quantity')).exists():
        raise ValidationError(f"Insufficient stock.")
    
def reserveSalesInvoiceItem(item):
    pass

@automatic('signal:update_inventory_on_sale')
def updateInventoryOnSale(instance: SalesInvoice):
    """
    Move the sold goods out of stock.

    Gated on the invoice being COMPLETED, which is now derived from it having
    lines rather than chosen by hand - so completing an invoice deducts, and
    nothing else does. It used to run for 'C' or 'PC', and 'PC' was itself
    written by the deduction code, which made the rule circular.

    A cancelled invoice never deducts; restockOnCancel below puts back
    anything it already had.

    Guarded per line, not per invoice. A line added to an invoice that is
    already deducted leaves the invoice flag True, so an early return on it
    would mean the new line never left stock - Bug #001 again, one level up.
    """
    if instance.status in instance.CANCELLED_STATUSES:
        return
    if instance.stored_status != 'C':
        return

    invoice_items_dict = instance.items_by_product()
    if not invoice_items_dict:
        return

    # The old `quantity_field = getRestockField(...)` branch stood here. It was
    # the only thing that read the 'C' / 'PC' distinction, and nothing ever
    # read the value it computed - the delta always came from
    # compute_restock_delta(). Removed with the status overload.
    product_ids = set(invoice_items_dict)
    existing, _, new_ids = spiltNewAndOldProducts(product_ids, instance.business.id)

    for inventory_item in existing:
        # One product can be on several lines at different prices, and every
        # line's quantity has to leave stock.
        for item in invoice_items_dict[inventory_item.product_id]:
            # The flag, not the delta. Most migrated lines carry is_deducted
            # with an empty deduction ledger - deliberately, so importing them
            # moved no stock - and for those the delta is the full quantity.
            # Trusting the delta alone would deduct every one of them the
            # first time its invoice was edited.
            if item.is_deducted:
                continue
            # Dated on or before this product's stock count: the count
            # already has it (sales/stock_rule.py).
            if not stock_applies(item, inventory_item.stock_counted_at):
                skip_sales_line(item)
                continue
            delta = item.compute_restock_delta()
            if delta > 0:
                inventory_item.apply_restock_delta(True, delta, generateTransactionId(instance))
                logRestockEvent(item, delta, instance)
                # The ledger now holds what it held before plus delta, which
                # is the line's quantity.
                item.update_restock_flags(deducted=item.quantity)

    instance.update_deduction_flags()
    # Narrowed from a bare save(): this instance may predate adjust_totals, so
    # writing every column could put a stale total back.
    instance.save(update_fields=['is_deducted'])


@automatic('signal:restock_on_cancel')
def restockOnCancel(instance: SalesInvoice):
    """
    Cancelling an invoice returns its goods to stock.

    The deduction rows are deleted rather than offset with a counter-entry,
    because compute_restock_delta() measures what is left to deduct as
    quantity minus the logged deductions. Clearing them makes the line look
    undeducted again, so un-cancelling deducts it exactly once more and stock
    cannot drift either way.

    Nothing to undo for an invoice that never deducted - in particular the
    migrated invoices, which carry is_deducted with an empty ledger precisely
    so that their stock is never touched.
    """
    items_by_product = instance.items_by_product()
    if not items_by_product:
        return

    stock_rows = InventoryItem.objects.filter(
        business_id=instance.business_id,
        product_id__in=set(items_by_product),
    )

    for inventory_item in stock_rows:
        returned = 0
        for item in items_by_product[inventory_item.product_id]:
            deducted = item.restocks.aggregate(
                total=Sum('quantity'))['total'] or 0
            if not deducted:
                continue
            returned += deducted
            item.restocks.all().delete()
            item.is_deducted = False
            item.save(update_fields=['is_deducted'])

        if returned:
            # Added directly rather than through apply_restock_delta(False, ...),
            # which also overwrites unit_cost - a cancellation says nothing
            # about what the stock cost.
            inventory_item.quantity += returned
            inventory_item.quantity_on_hand += returned
            inventory_item.last_transaction = generateTransactionId(instance)
            inventory_item.save(update_fields=[
                'quantity', 'quantity_on_hand', 'last_transaction'])

    instance.is_deducted = False
    instance.save(update_fields=['is_deducted'])


@automatic('signal:return_removed_sales_line')
def return_removed_sales_line(line: SalesInvoiceItem):
    """A line taken off a sales invoice by an update gives back what it took
    out of stock, by its deduction ledger - as restockOnCancel does for a
    whole invoice, and as a purchase update takes a removed line's stock back
    out (take_back_from_stock).

    Deleting the line alone dropped its ledger with it and returned nothing,
    so correcting an invoice by deleting a mistyped line lost that stock for
    good. A line nothing was deducted for - a draft's, a cancelled
    invoice's, a migrated one's - has no ledger and changes nothing. Goods
    that physically came back are a return, which has its own flow.
    """
    deducted = line.restocks.aggregate(total=Sum('quantity'))['total'] or 0
    if not deducted:
        return
    row = InventoryItem.objects.select_for_update().filter(
        business_id=line.business_id, product_id=line.product_id).first()
    if row:
        row.quantity += deducted
        row.quantity_on_hand += deducted
        row.last_transaction = generateTransactionId(line.sales_invoice)
        row.save(update_fields=['quantity', 'quantity_on_hand', 'last_transaction'])
    line.restocks.all().delete()


# ── Purchase stock ────────────────────────────────────────────────────────────
# A received purchase puts its lines into stock, and each line's restock ledger
# (PurchaseInvoiceItemRestock) records how many units it put there. The ledger
# is the only proof a line moved stock: most lines received before it existed
# have none, so nothing here takes stock back that the ledger does not show.

RECEIVED_PURCHASE_STATUSES = ('R', 'PR')

_restock_held = threading.local()


@contextmanager
def restock_held(invoice_id):
    """Keep restock_purchase off this invoice for the duration.

    It runs from the invoice's post_save, and its own writes save the invoice
    again (a line's flags -> the line signal -> adjust_totals). Run re-entrant,
    the outer pass went on with a product list the inner pass had already
    stocked, and created a second inventory row for it. The update serializer
    holds it too, since it moves stock line by line itself.
    """
    held = getattr(_restock_held, 'ids', None)
    if held is None:
        held = _restock_held.ids = set()
    if invoice_id in held:
        yield
        return
    held.add(invoice_id)
    try:
        yield
    finally:
        held.discard(invoice_id)


def restock_is_held(invoice_id):
    return invoice_id in getattr(_restock_held, 'ids', ())


def units_in_stock(line):
    """What this purchase line has put into stock, by its ledger."""
    return line.restocks.aggregate(total=Sum('quantity'))['total'] or 0


def stock_unit_cost(line, invoice=None):
    """
    What one unit of this purchase line costs the business (fix plan 5.2):
    its price after its line discount (net_unit_cost, as stock has always
    taken it), plus its own line tax, plus its share of the invoice's tax.
    MarketPro keeps no tax to reclaim, so the tax paid on a purchase is part
    of the cost of the goods.

    A line's own tax is all its own (sales/lines.py: line_tax). Only the tax
    on the whole invoice is shared, across the lines by their value after
    line discounts - the sub_total it was charged on.
    """
    invoice = invoice or line.purchase_invoice
    price = float(line.net_unit_cost or 0)
    if not line.quantity:
        return price
    cost = price + float(line.line_tax or 0) / line.quantity
    if invoice is None:
        return cost
    subtotal, _, invoice_tax = invoice.total_parts()
    if invoice_tax <= 0 or not subtotal:
        return cost
    return cost + float(invoice_tax) * float(line.line_total) / float(subtotal) / line.quantity


@automatic('signal:receive_into_stock')
def receive_into_stock(line, units, invoice):
    """Put `units` of this line's product into stock and log them against it."""
    if units <= 0 or line.stock_skipped:
        return
    # Delivered on or before this product's stock count: the count already
    # has it (sales/stock_rule.py).
    stock = InventoryItem.objects.filter(
        business_id=line.business_id, product_id=line.product_id).first()
    if not stock_applies(line, stock.stock_counted_at if stock else None):
        skip_purchase_line(line)
        return
    data = line.morph()
    cost = stock_unit_cost(line, invoice)
    if stock:
        stock.apply_restock_delta(
            False, units, data['last_transaction'], cost)
    else:
        InventoryItem.objects.create(
            business_id=data['business_id'],
            inventory_id=data['inventory_id'],
            product_id=data['product_id'],
            quantity=units,
            quantity_on_hand=units,
            track_code=data.get('track_code'),
            notes=data.get('notes'),
            unit_cost=cost,
            last_transaction=data['last_transaction'],
        )
    logRestockEvent(line, units, invoice)
    line.update_restock_flags()


@automatic('signal:take_back_from_stock')
def take_back_from_stock(line, units, product_id=None):
    """Take `units` this line put into stock back out, and off its ledger.

    Capped at what the ledger shows. `product_id` names the product the units
    went in as, when the line has since been changed to another.
    """
    if product_id and product_id != line.product_id:
        # Stocked as another product: that product's cost history loses
        # this purchase (fix plan 5.4).
        from inventory.costing import costs_changed
        costs_changed(line.business_id, [product_id])
    units = min(units, units_in_stock(line))
    if units <= 0:
        return
    stock = InventoryItem.objects.filter(
        business_id=line.business_id,
        product_id=product_id or line.product_id).first()
    if stock:
        stock.apply_restock_delta(True, units, generateTransactionId(line))

    # Newest entries first, so the ledger still reads as the line's history.
    left = units
    for entry in line.restocks.order_by('-id'):
        if left <= 0:
            break
        if entry.quantity <= left:
            left -= entry.quantity
            entry.delete()
        else:
            entry.quantity -= left
            entry.save(update_fields=['quantity'])
            left = 0


@automatic('signal:restock_purchase')
def restock_purchase(invoice):
    """Stock whatever a received purchase's lines have not put in yet.

    Driven by each line's ledger, so it can run any number of times. The lines
    are read fresh: the viewsets prefetch them, and a prefetched list taken
    before an update still holds lines the update deleted - it stocked them a
    second time and then failed writing their ledger (FOREIGN KEY), after the
    update itself had committed.
    """
    if invoice.is_restocked or invoice.status not in RECEIVED_PURCHASE_STATUSES:
        return
    if restock_is_held(invoice.pk):
        return

    with restock_held(invoice.pk):
        lines = PurchaseInvoiceItem.objects.filter(
            purchase_invoice_id=invoice.pk).select_related(
                'product', 'purchase_invoice', 'business__inventory_glance')
        for line in lines:
            if line.stock_skipped:
                continue
            receive_into_stock(line, line.compute_restock_delta(), invoice)
        invoice.update_restock_flags()


def build_whatsapp_payload(invoice):
    """
    The wa.me link and its message for one invoice, or None when there is no
    number to send it to.

    Never raises. It is called after a write has already committed, where an
    exception would be reported to the user as a failure the database does not
    agree with.
    """
    try:
        customer = invoice.customer
        number = whatsapp_number(customer.phone) if customer else ''
        if not number:
            return None

        total = round(invoice.total or 0)
        paid = round(invoice.amount_paid or 0)
        due = total - paid
        issued = local_date(invoice.date_issued or invoice.created_at)

        lines = [
            f"Assalam-o-Alaikum {customer.name},",
            "",
            f"Invoice {invoice.invoice_number or invoice.id} "
            f"from {invoice.business.name}",
            f"Date: {issued.strftime('%d/%m/%Y')}",
            "",
            f"Items: {invoice.invoice_items.count()}",
        ]

        # Itemised above the total, not folded into it. A customer who is being
        # asked for a delivery fee should be able to see that is what it is.
        for charge in (invoice.extra_charges or []):
            try:
                label = str(charge.get('label') or '').strip()
                amount = round(float(charge.get('amount') or 0))
            except (AttributeError, TypeError, ValueError):
                continue
            if label and amount:
                lines.append(f"{label}: PKR {amount:,}")

        lines.append(f"Total: PKR {total:,}")

        # A customer who has cleared the bill should not be shown a balance
        # line at all - it reads like a demand.
        if paid:
            lines.append(f"Paid: PKR {paid:,}")
        if due > 0:
            lines.append(f"Balance due: PKR {due:,}")
        else:
            lines.append("Paid in full - thank you.")

        lines += ["", "Thank you for your business."]
        message = "\n".join(lines)

        return {
            'phone': number,
            'message': message,
            'whatsapp_url': f"https://wa.me/{number}?text={quote(message)}",
        }

    except Exception as error:
        print(error)
        return None


# ── Receipt / transaction money details ───────────────────────────────────────
# Shared by the receipt serializers here, the expense serializer in root/, and
# the transaction dispatcher in accounts/. Kept in one place so a payment
# recorded on an invoice screen and the same payment recorded on the
# transaction screen patch the mirrored transaction identically.

# A payment holds its share of the invoice while it is cleared or still
# pending. A bounced one never arrives, so it frees its share up again.
# Receipts with no transaction behind them predate the accounting module.
LIVE_RECEIPT = (
    Q(transaction_record__isnull=True) |
    Q(transaction_record__status__in=['C', 'PEN'])
)


def live_receipt_total(invoice):
    """
    What the invoice already has spoken for, counting pending cheques.
    """
    return (
        invoice.payment_receipts
        .filter(LIVE_RECEIPT)
        .aggregate(total=Sum('amount'))['total'] or 0
    )


def payment_date_error(invoice, day):
    """
    Why a payment naming this invoice can't be dated `day`, or None.

    A payment on an invoice can't come before the invoice (owner's rule,
    27 Nov 2026). Money paid ahead is an advance: it goes on the khaata as a
    Payment Received or Payment Made, which the next invoice uses. `day` None
    means today: an invoice dated in the future can't be paid yet either.
    """
    if invoice is None or not invoice.date_issued:
        return None
    issued = local_date(invoice.date_issued)
    day = day or timezone.localdate()
    if day >= issued:
        return None
    on_account = ('Payment Received' if isinstance(invoice, SalesInvoice)
                  else 'Payment Made')
    return (f"A payment on an invoice can't be dated before the invoice "
            f"({issued:%d %b %Y}). Record money paid in advance as a "
            f"{on_account}.")



def invoice_date_error(invoice, issued):
    """
    Why a saved invoice can't be re-dated to `issued`, or None.

    The other half of payment_date_error and of the rule that a return can't
    be dated before its invoice (K10, owner 13 Dec 2026): an invoice can't be
    moved later than any of its payments or returns, or one of them would end
    up dated before it. A bounced cheque paid nothing, so it is left out.
    Returns come from sales invoice lines only.
    """
    if invoice is None or invoice.pk is None or not issued:
        return None
    day = local_date(issued)
    first = (invoice.payment_receipts
             .filter(transaction_record__status__in=['C', 'PEN'])
             .order_by('transaction_record__date')
             .values_list('transaction_record__date', flat=True)
             .first())
    if first is not None and first < day:
        return (f"An invoice can't be dated after its payments. Its first "
                f"payment is dated {first:%d %b %Y}.")
    if isinstance(invoice, SalesInvoice):
        from .models import ReturnedItem
        first = (ReturnedItem.objects
                 .filter(invoice_item__sales_invoice=invoice)
                 .order_by('return_date')
                 .values_list('return_date', flat=True)
                 .first())
        first = local_date(first) if first is not None else None
        if first is not None and first < day:
            return (f"An invoice can't be dated after its returns. Its first "
                    f"return is dated {first:%d %b %Y}.")
    return None


def invoice_room(invoice):
    """
    How much more this invoice can still accept as a payment that names it.
    Never negative.

    Its total less what its own payments have claimed, pending cheques
    included. What the party's khaata has settled onto it does NOT count
    against it (owner's rule, 27 Nov 2026): an invoice takes all its own
    payments first, and the khaata's advance only covers what they leave
    unpaid. So an invoice the advance already covers can still be paid on its
    own; the settlement then applies that payment first, and the advance goes
    back to the khaata for the next debt. It was capped at the pool's share
    before, which made a customer who paid such an invoice separately look
    as if the advance had paid it.

    Its returns count like its own payments (fix plan 6.1): what came back is
    no longer owed on it.
    """
    return max(
        float(invoice.total or 0)
        - float(live_receipt_total(invoice))
        - float(getattr(invoice, 'returns_credited', 0) or 0),
        0.0,
    )


def apply_money_details(source, money_details):
    """
    Push the money details onto the transaction a signal mirrored from this
    source record. `source` is anything carrying a `transaction_record`
    reverse accessor: a SalesReceipt, a PurchaseReceipt or an Expense.

    Returns the patched Transaction, so a caller that needs the mirrored row
    does not have to go looking for it again.

    Deliberately does NOT swallow. This used to catch every exception and
    return, which turned "the mirror never ran" into a 201: the invoice was
    paid down while the money sat on the default account, on the wrong date,
    with no photo. Letting Transaction.DoesNotExist propagate rolls the source
    record back with it.

    The caller may pass anything settable on Transaction, not just
    MONEY_FIELDS - the transaction dispatcher also passes image, reference and
    created_by_id.
    """
    transaction_record = source.transaction_record

    if not money_details:
        return transaction_record

    # A cheque stays pending until it clears, so it moves no money yet.
    if money_details.get('payment_method') == 'cheque':
        money_details['status'] = 'PEN'

    for attr, value in money_details.items():
        setattr(transaction_record, attr, value)
    transaction_record.save(update_fields=list(money_details.keys()))

    return transaction_record


# ── Extra charges as expenses ─────────────────────────────────────────────────
#
# Every extra charge on a sales invoice is money the shop pays out again - the
# rider, the labourer - so each one is mirrored as an Expense in the
# "invoice_extra_charge" category, and through the Expense mirror as an
# expense Transaction. The customer pays the charge as part of the invoice
# total, which counts in revenue; the expense takes it back out, so a charge
# nets to nothing in profit.
#
# The expense goes out of the account the customer's payment came into. Until
# there is a payment there is no account to choose, so there is no expense.

# Which account wins when an invoice was paid into several: cash first, then
# bank, then a mobile wallet.
CHARGE_ACCOUNT_PRIORITY = ['cash', 'bank', 'wallet']

# The payment method a transaction on each kind of account carries.
ACCOUNT_PAYMENT_METHOD = {
    'cash': 'cash',
    'bank': 'bank_transfer',
    'wallet': 'wallet',
}


def deleting_with_invoice(origin):
    """
    True when a delete began at a sales invoice (or its whole business), so
    the line or payment being deleted is going with it.

    Django deletes an invoice's lines and payments before the invoice row, and
    their post_delete receivers would otherwise resync the invoice: making
    expenses that point at a row about to disappear, which PostgreSQL refuses.
    `origin` is what Django passes post_delete: the instance or queryset whose
    delete() started it all.
    """
    from root.models import Business

    if origin is None:
        return False
    model = origin.model if isinstance(origin, QuerySet) else type(origin)
    return model in (SalesInvoice, Business)


def paid_into_account(invoice):
    """
    The account an invoice's own payments came into - which its extra charges
    are paid out of, and an automatic refund goes back through - or None if
    no payment has come in yet. Works for a sales or a purchase invoice: both
    keep their receipts under payment_receipts.

    Of the accounts the invoice's own payments went into, the first type in
    CHARGE_ACCOUNT_PRIORITY wins. Two accounts of that type: the one that took
    more of the money, then the one paid into first.

    A bounced cheque never brought money into its account, so it is ignored. A
    pending cheque counts: it names the account the money is going to.
    Settlement from the khaata (credit notes, money on account) moves no money
    into any account, so it never decides this.
    """
    received = {}   # account id -> [account, total received, first receipt id]
    receipts = invoice.payment_receipts.select_related('transaction_record__account')
    for receipt in receipts:
        txn = getattr(receipt, 'transaction_record', None)
        if txn is None or txn.account_id is None or txn.status == 'B':
            continue
        entry = received.setdefault(txn.account_id, [txn.account, 0, receipt.id])
        entry[1] += txn.amount or 0
        entry[2] = min(entry[2], receipt.id)

    for account_type in CHARGE_ACCOUNT_PRIORITY:
        candidates = [e for e in received.values() if e[0].type == account_type]
        if candidates:
            candidates.sort(key=lambda e: (-e[1], e[2]))
            return candidates[0][0]
    return None


# A charge the shopkeeper keeps (fix plan follow-up, 27 Nov): its automatic
# expense was deleted, so the charge stays in the invoice total as revenue and
# no money is paid out for it. Marked on the charge itself, so the rebuild
# below leaves it alone.
CHARGE_EXPENSED = 'expensed'


def charge_is_expensed(charge):
    return charge.get(CHARGE_EXPENSED, True) is not False


def paid_out_charges(invoice):
    """
    (position, label, amount) for each extra charge that gets an expense, in
    the order sync_charge_expenses makes them. Positions are in the invoice's
    extra_charges list.
    """
    out = []
    for position, charge in enumerate(invoice.extra_charges or []):
        try:
            label = str(charge.get('label') or '').strip()
            amount = round(float(charge.get('amount') or 0), 2)
        except (AttributeError, TypeError, ValueError):
            continue
        if label and amount > 0 and charge_is_expensed(charge):
            out.append((position, label, amount))
    return out


def stop_charge_expenses(expenses):
    """
    Delete these extra-charge expenses for good.

    Each one's charge is marked as kept, then the invoice's expenses are
    rebuilt without it, which deletes the expense and its transaction. The
    invoice itself is untouched: its total already carries the charge, and
    with no expense against it the charge counts as revenue.
    """
    from root.models import Expense

    by_invoice = {}
    for expense in expenses:
        by_invoice.setdefault(expense.sales_invoice_id, []).append(expense)

    with transaction.atomic():
        for invoice_id, chosen in by_invoice.items():
            invoice = SalesInvoice.objects.select_for_update().filter(pk=invoice_id).first()
            if invoice is None:
                continue
            charges = [dict(charge) for charge in (invoice.extra_charges or [])]
            made = list(Expense.objects.filter(sales_invoice=invoice).order_by('id'))
            paid = paid_out_charges(invoice)
            marked = set()
            for expense in chosen:
                position = _charge_position(expense, made, paid, marked)
                if position is not None:
                    charges[position][CHARGE_EXPENSED] = False
                    marked.add(position)
            if marked:
                SalesInvoice.objects.filter(pk=invoice.pk).update(extra_charges=charges)
            # The rebuild deletes the marked charges' expenses with their
            # transactions. One that matched no charge stays: deleting it here
            # would only last until the invoice was next rebuilt.
            sync_charge_expenses(invoice)


def _charge_position(expense, made, paid, marked):
    """
    Which charge an expense was made for. The sync makes them in charge
    order, so the expense's place among the invoice's expenses names it; the
    label and amount confirm it, and are the fallback if the two lists ever
    disagree.
    """
    def same(entry):
        _, label, amount = entry
        return label == expense.name and amount == round(expense.amount or 0, 2)

    if len(made) == len(paid):
        index = next((i for i, e in enumerate(made) if e.pk == expense.pk), None)
        if index is not None and same(paid[index]) and paid[index][0] not in marked:
            return paid[index][0]
    for entry in paid:
        if same(entry) and entry[0] not in marked:
            return entry[0]
    return None


@automatic('signal:sync_charge_expenses')
def sync_charge_expenses(invoice):
    """
    Make an invoice's charge expenses match its extra charges, now.

    Idempotent, so every write that could change the answer calls it rather
    than working out what changed: the charges, the lines (Draft has none), a
    cancellation, a payment arriving or going, a cheque bouncing. When nothing
    differs it writes nothing.

    One expense per charge, dated on the invoice - the day the delivery or the
    labour happened - and on the account paid_into_account() picks. None at all
    for a draft or a cancelled invoice, or while nothing has been paid, and
    none for a charge the shopkeeper keeps (charge_is_expensed).

    When anything differs the old expenses are deleted and new ones made,
    rather than patched one by one: a charge has no identity of its own to
    match an expense against, only a position in a JSON list.
    """
    # Function-level imports: accounts and root both sit above sales.
    from root.models import Expense

    invoice = SalesInvoice.objects.filter(pk=invoice.pk).first()
    if invoice is None:
        return

    desired = []
    account = None
    if (invoice.status not in invoice.CANCELLED_STATUSES
            and invoice.status not in invoice.DRAFT_STATUSES
            and invoice.extra_charges):
        account = paid_into_account(invoice)
        if account is not None:
            desired = [(label, amount)
                       for _, label, amount in paid_out_charges(invoice)]

    date = local_date(invoice.date_issued or invoice.created_at)
    method = ACCOUNT_PAYMENT_METHOD.get(account.type) if account else None

    existing = list(
        Expense.objects.filter(sales_invoice=invoice)
        .select_related('transaction_record').order_by('id'))

    def unchanged():
        if len(existing) != len(desired):
            return False
        for expense, (label, amount) in zip(existing, desired):
            txn = getattr(expense, 'transaction_record', None)
            if (expense.name != label
                    or round(expense.amount or 0, 2) != amount
                    or txn is None
                    or txn.account_id != account.id
                    or txn.date != date
                    or txn.payment_method != method):
                return False
        return True

    if unchanged():
        return

    with transaction.atomic():
        for expense in existing:
            expense.delete()   # its transaction goes with it (CASCADE)

        reference = invoice.invoice_number or invoice.id
        for label, amount in desired:
            expense = Expense.objects.create(
                business_id=invoice.business_id,
                sales_invoice=invoice,
                name=label,
                category=Expense.INVOICE_CHARGE_CATEGORY,
                amount=amount,
                desc=f"Extra charge on sales invoice {reference}",
            )
            # The Expense mirror has just made the transaction on the default
            # account, dated today; point it at the right account and day.
            apply_money_details(expense, {
                'account_id': account.id,
                'date': date,
                'payment_method': method,
            })


def returns_follow_customer(invoice):
    """
    Put the invoice's returns on its customer's khaata (fix plan 6.1). The
    khaata reads a return's own customer, so an invoice moved to another
    customer - an edit, or capture-customer's one-column update - takes its
    returns with it.
    """
    from .models import ReturnedItem
    audited_update(
        ReturnedItem.objects.filter(invoice_item__sales_invoice_id=invoice.pk)
        .exclude(customer_id=invoice.customer_id),
        customer_id=invoice.customer_id)


# ── A sales return's cash (fix plan 6.2) ─────────────────────────────────────

def return_cash_description(returned):
    """'Sales return #12: 3 Tin (4L)', naming the return in the entry."""
    product = returned.product
    if product is None:
        name = 'items'
    elif product.name:
        name = f"{product.base.name} ({product.name})"
    else:
        name = product.base.name
    return f"Sales return #{returned.pk}: {returned.quantity} {name}"


def return_cash_amount(returned):
    """The cash given back: the return's value, in whole rupees as every
    transaction is."""
    return int(round(returned.value or 0))


def record_return_cash(returned, account, user_id=None):
    """
    Record the cash given back for a return, out of `account`, on the return
    date. Returns the Transaction.

    With a customer it is a Sales Return Refund on their khaata (owner, 4 Dec):
    a Debit that cancels the return's Credit, so their balance ends where it
    was and the cash leaves the account. With no customer there is no khaata,
    so it is a cash adjustment (owner, 27 Nov), its notes naming the return.
    """
    from accounts.models import PartyPayment, Transaction

    amount = return_cash_amount(returned)
    common = dict(
        business_id=returned.business_id, account=account, date=local_date(returned.return_date),
        payment_method=ACCOUNT_PAYMENT_METHOD.get(account.type, 'cash'),
        status='C', notes=return_cash_description(returned), created_by_id=user_id)
    if returned.customer_id:
        entry = Transaction.objects.create(type='sales_return_refund', amount=amount, **common)
        PartyPayment.objects.create(
            business_id=returned.business_id, customer_id=returned.customer_id,
            transaction=entry)
    else:
        entry = Transaction.objects.create(type='cash_adjustment', amount=-amount, **common)
    return entry


def follow_return_cash(returned):
    """Keep a return's cash entry in step with an edit of the return: its
    amount, date and notes."""
    entry = returned.money_entry
    if entry is None:
        return
    amount = return_cash_amount(returned)
    entry.amount = -amount if entry.type == 'cash_adjustment' else amount
    entry.date = local_date(returned.return_date)
    entry.notes = return_cash_description(returned)
    entry.save(update_fields=['amount', 'date', 'notes'])

# ── Automatic refunds ─────────────────────────────────────────────────────────
#
# An Update that brings an invoice's billed amount under what has been paid on
# it - an item removed, the discount raised, a charge taken off - leaves the
# party paid for more than they were billed. The khaata already reads the
# excess as an "overpayment" credit; the system records a refund of it, which
# the khaata reads as a debt that uses the credit up. If the user deletes the
# refund, the excess simply stays on the khaata as credit.

# Refund types per invoice kind: money back to a customer goes out; money
# back from a supplier comes in.
REFUND_TYPE = {'sales': 'sales_return_refund', 'purchase': 'purchase_return_refund'}


def overpaid_by(invoice):
    """
    How much more has been paid on this invoice than it bills. Never negative.

    Matches the khaata (accounts/settlement.py): only cleared payments count,
    and a draft or cancelled invoice bills nothing, so everything paid on one
    is excess. Reads the invoice's receipts through payment_receipts.all(), so
    pass an instance fetched after the change - a prefetched one still holds
    the receipts from before.
    """
    excluded = invoice.CANCELLED_STATUSES + invoice.DRAFT_STATUSES
    billed = 0.0 if invoice.status in excluded else float(invoice.total or 0)
    return max(float(invoice.receipts_paid or 0) - billed, 0.0)


def refund_new_overpayment(invoice, before, user_id=None):
    """
    Refund the overpayment an Update has just created, if any. Returns the
    refund Transaction, or None.

    `before` is overpaid_by() taken before the Update. Only the increase is
    refunded: an invoice already overpaid before this edit - because a refund
    was deleted, say - is not refunded again for that, so deleting a refund
    stays deleted.

    Whole rupees, as every transaction is. Out of (or for a supplier, into)
    the account the invoice's payments used, by the same rule as its extra
    charges, falling back to the default account. Dated today: the day the
    money goes back.
    """
    # Function-level imports: accounts sits above sales.
    from accounts.models import MoneyAccount, PartyPayment, Transaction
    from django.utils import timezone

    is_sales = isinstance(invoice, SalesInvoice)
    model = SalesInvoice if is_sales else PurchaseInvoice
    invoice = model.objects.filter(pk=invoice.pk).first()
    if invoice is None:
        return None

    excess = round(overpaid_by(invoice) - (before or 0))
    if excess < 1:
        return None

    account = (paid_into_account(invoice)
               or MoneyAccount.objects.get_default_account(invoice.business_id))
    reference = invoice.invoice_number or invoice.id

    with transaction.atomic():
        refund = Transaction.objects.create(
            business_id=invoice.business_id,
            account=account,
            type=REFUND_TYPE['sales' if is_sales else 'purchase'],
            amount=excess,
            date=timezone.localdate(),
            payment_method=ACCOUNT_PAYMENT_METHOD.get(account.type, 'cash'),
            status='C',
            notes=(f"Refund of the overpayment on "
                   f"{'sales' if is_sales else 'purchase'} invoice {reference}"),
            created_by_id=user_id,
        )
        PartyPayment.objects.create(
            business_id=invoice.business_id,
            customer_id=invoice.customer_id if is_sales else None,
            supplier_id=None if is_sales else invoice.supplier_id,
            transaction=refund,
            sales_invoice=invoice if is_sales else None,
            purchase_invoice=None if is_sales else invoice,
        )
    return refund
