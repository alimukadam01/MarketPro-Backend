"""Service figures other modules read: profit (accounts/utils.py)."""
from .models import ServiceInvoice, ServicePurchaseInvoice


def service_expenses(business_id, date_from, date_to):
    """
    What the Completed service invoices dated in the period cost on their lines
    that add to no stock (Services plan, P1, P11): each line's cost with its
    tax and its share of the invoice's tax.
    """
    invoices = (ServicePurchaseInvoice.objects
                .filter(business_id=business_id, status=ServiceInvoice.COMPLETED,
                        date_issued__date__gte=date_from, date_issued__date__lte=date_to,
                        lines__inventory_item__isnull=True)
                .distinct())
    total = 0.0
    for invoice in invoices:
        lines = invoice.stored_lines()
        costs = invoice.line_costs(lines)
        total += sum(costs[line.pk] for line in lines if line.inventory_item_id is None)
    return total
