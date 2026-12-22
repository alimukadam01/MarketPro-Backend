"""
Stock count fixes (plans/stock-count-fixes.md), through the API as a user
would.

Phase A: the endpoints that moved stock outside the stock rules are gone.
"""
from .models import PurchaseInvoice
from .tests_returns import ReturnsFixture


class RemovedEndpointTests(ReturnsFixture):

    def test_restock_on_a_purchase_is_gone(self):
        self.buy("2026-11-02", 10, 100)
        invoice = PurchaseInvoice.objects.get(business=self.business)
        response = self.client.post(f"/purchase-invoices/{invoice.id}/restock/")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.stock().quantity, 10)

    def test_a_line_cannot_be_deleted_on_its_own(self):
        self.buy("2026-11-02", 10, 100)
        sale = self.sell("2026-11-03", 4, 150)
        line = sale.invoice_items.get()
        response = self.client.delete(f"/sales-invoices/{sale.id}/items/{line.id}/")
        self.assertEqual(response.status_code, 405)
        purchase = PurchaseInvoice.objects.get(business=self.business)
        bought = purchase.invoice_items.get()
        response = self.client.delete(f"/purchase-invoices/{purchase.id}/items/{bought.id}/")
        self.assertEqual(response.status_code, 405)
        self.assertEqual(self.stock().quantity, 6)
        # Listing an invoice's lines still works.
        self.assertEqual(self.client.get(f"/sales-invoices/{sale.id}/items/").status_code, 200)
