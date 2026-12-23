"""
Stock count fixes (plans/stock-count-fixes.md), through the API as a user
would.

Phase A: the endpoints that moved stock outside the stock rules are gone.
Phase B: deleting an invoice or a return moves its stock back, except for
items counted at or after its date; never below 0 unless the stock is kept,
which records a "Stock adjusted" row. After every delete the stock figure
and the cost history's last "In stock" are the same number.
"""
from inventory.costing import SAME_DAY_ORDER
from inventory.models import InventoryCostEntry

from .models import PurchaseInvoice, ReturnedItem, SalesInvoice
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


class DeleteFixture(ReturnsFixture):

    def history_ends_on(self):
        """The cost history's last "In stock"."""
        entries = InventoryCostEntry.objects.filter(inventory_item=self.stock())
        return max(entries, key=lambda e: (e.effective_date, SAME_DAY_ORDER[e.entry_type],
                                           e.id)).quantity_after

    def assert_stock(self, quantity):
        self.assertEqual(self.stock().quantity, quantity)
        self.assertEqual(self.stock().quantity_on_hand, quantity)
        self.assertEqual(self.history_ends_on(), quantity)

    def count(self, quantity, day):
        item = self.stock()
        response = self.client.patch(f"/inventory/{item.inventory_id}/items/{item.id}/", {
            "quantity": quantity, "stock_counted_at": day}, format="json")
        self.assertEqual(response.status_code, 200, response.content)

    def purchase(self, number=1):
        return PurchaseInvoice.objects.filter(business=self.business).order_by("id")[number - 1]

    def delete(self, kind, ids, keep=False, expect=200):
        key = {"sales-invoices": "invoice_ids", "purchase-invoices": "invoice_ids",
               "returned-items": "returned_item_ids"}[kind]
        body = {key: ids}
        if keep:
            body["keep_stock"] = True
        response = self.client.post(f"/{kind}/bulk-delete/", body, format="json")
        self.assertEqual(response.status_code, expect, response.content)
        return response.json()

    def preview(self, kind, ids):
        key = "returned_item_ids" if kind == "returned-items" else "invoice_ids"
        response = self.client.post(f"/{kind}/delete-preview/", {key: ids}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def adjustments(self):
        return list(InventoryCostEntry.objects.filter(
            inventory_item=self.stock(), entry_type="adjustment").order_by("id"))


class SalesDeleteTests(DeleteFixture):

    def test_deleting_a_sale_gives_its_units_back(self):
        """The sweep's example: 14 drums, two invoices take 2, both deleted."""
        self.buy("2026-11-01", 14, 100)
        first = self.sell("2026-11-03", 1, 150)
        second = self.sell("2026-11-03", 1, 150)
        self.assert_stock(12)
        response = self.client.delete(f"/sales-invoices/{first.id}/")
        self.assertEqual(response.status_code, 204, response.content)
        self.delete("sales-invoices", [second.id])
        self.assertFalse(SalesInvoice.objects.filter(business=self.business).exists())
        self.assert_stock(14)

    def test_do_not_restock_keeps_stock_and_records_an_adjustment(self):
        self.buy("2026-11-01", 14, 100)
        first = self.sell("2026-11-03", 1, 150)
        second = self.sell("2026-11-03", 1, 150)
        self.delete("sales-invoices", [first.id, second.id], keep=True)
        self.assert_stock(12)
        rows = self.adjustments()
        self.assertEqual([row.quantity for row in rows], [-1, -1])
        self.assertIsNone(rows[0].unit_cost)
        self.assertIn("stock left as it was", rows[0].reference)

    def test_a_sale_covered_by_a_later_count_gives_nothing_back(self):
        self.buy("2026-11-01", 22, 100)
        sale = self.sell("2026-11-10", 2, 150)
        self.count(20, "2026-11-14")
        self.delete("sales-invoices", [sale.id])
        self.assert_stock(20)

    def test_a_sale_held_back_by_a_count_gives_nothing_back(self):
        self.buy("2026-11-01", 20, 100)
        self.count(20, "2026-11-14")
        sale = self.sell("2026-11-13", 2, 150)
        self.assert_stock(20)
        self.delete("sales-invoices", [sale.id])
        self.assert_stock(20)

    def test_a_sale_on_the_count_day_gives_nothing_back_until_counts_have_times(self):
        self.buy("2026-11-01", 22, 100)
        sale = self.sell("2026-11-14", 2, 150)
        self.count(20, "2026-11-14")
        self.delete("sales-invoices", [sale.id])
        self.assert_stock(20)

    def test_a_sale_after_the_count_gives_its_units_back(self):
        self.buy("2026-11-01", 20, 100)
        self.count(20, "2026-11-14")
        sale = self.sell("2026-11-18", 3, 150)
        self.assert_stock(17)
        self.delete("sales-invoices", [sale.id])
        self.assert_stock(20)

    def test_its_restocked_returns_go_back_out_with_it(self):
        self.buy("2026-11-01", 10, 100)
        sale = self.sell("2026-11-03", 4, 150)
        self.restock(self.return_line(sale, 1, "2026-11-05"))
        self.assert_stock(7)
        preview = self.preview("sales-invoices", [sale.id])
        self.assertEqual((preview["records"], preview["items"], preview["returns"],
                          preview["restocked"], preview["taken_out"]), (1, 1, 1, 4, 1))
        self.delete("sales-invoices", [sale.id])
        self.assertFalse(ReturnedItem.objects.filter(business=self.business).exists())
        self.assert_stock(10)


class PurchaseDeleteTests(DeleteFixture):

    def test_deleting_a_purchase_takes_its_units_out(self):
        self.buy("2026-11-01", 30, 100)
        self.buy("2026-11-02", 20, 1200)
        self.assert_stock(50)
        response = self.client.delete(f"/purchase-invoices/{self.purchase(2).id}/")
        self.assertEqual(response.status_code, 204, response.content)
        self.assert_stock(30)

    def test_not_enough_in_stock_takes_out_down_to_0(self):
        """Owner, 23 Dec 2026: the delete goes ahead; the item is taken out
        down to 0 and the rest is recorded as a stock adjustment."""
        self.buy("2026-11-01", 20, 1200)
        self.sell("2026-11-03", 12, 1500)
        purchase = self.purchase()
        preview = self.preview("purchase-invoices", [purchase.id])
        [row] = preview["below_zero"]
        self.assertEqual((row["takes_out"], row["in_stock"], row["taken_out"], row["left"]),
                         (20, 8, 8, 12))
        self.assertEqual(preview["taken_out"], 8)
        self.delete("purchase-invoices", [purchase.id])
        self.assertFalse(PurchaseInvoice.objects.filter(pk=purchase.pk).exists())
        self.assert_stock(0)
        [row] = self.adjustments()
        self.assertEqual((row.quantity, row.unit_cost), (12, 1200))
        self.assertIn("12 not taken out", row.reference)

    def test_already_below_0_takes_nothing_out(self):
        self.buy("2026-11-01", 5, 100)
        self.sell("2026-11-03", 8, 150)
        self.assert_stock(-3)
        self.delete("purchase-invoices", [self.purchase().id])
        self.assert_stock(-3)
        [row] = self.adjustments()
        self.assertEqual(row.quantity, 5)

    def test_kept_with_the_box(self):
        self.buy("2026-11-01", 20, 1200)
        self.sell("2026-11-03", 12, 1500)
        purchase = self.purchase()
        self.delete("purchase-invoices", [purchase.id], keep=True)
        self.assertFalse(PurchaseInvoice.objects.filter(pk=purchase.pk).exists())
        self.assert_stock(8)
        [row] = self.adjustments()
        self.assertEqual((row.quantity, row.unit_cost), (20, 1200))
        # The kept units are averaged in at the purchase's cost, so the
        # average is what it was.
        self.assertEqual(self.stock().unit_cost, 1200)

    def test_a_batch_takes_out_down_to_0(self):
        self.buy("2026-11-01", 5, 100)
        self.buy("2026-11-02", 5, 300)
        self.sell("2026-11-03", 8, 150)
        self.delete("purchase-invoices", [self.purchase(1).id, self.purchase(2).id])
        self.assertEqual(PurchaseInvoice.objects.filter(business=self.business).count(), 0)
        self.assert_stock(0)
        # The 8 not taken out, split over the two lines at their own costs.
        self.assertEqual(sorted(row.quantity for row in self.adjustments()), [3, 5])
        self.assertEqual(sum(row.quantity for row in self.adjustments()), 8)

    def test_a_purchase_covered_by_a_later_count_takes_nothing_out(self):
        self.buy("2026-11-01", 20, 100)
        self.count(18, "2026-11-14")
        self.delete("purchase-invoices", [self.purchase().id])
        self.assert_stock(18)


class ReturnDeleteTests(DeleteFixture):

    def test_a_restocked_return_goes_back_out(self):
        self.buy("2026-11-01", 20, 100)
        sale = self.sell("2026-11-03", 2, 150)
        returned = self.restock(self.return_line(sale, 2, "2026-11-05"))
        self.assert_stock(20)
        response = self.client.delete(f"/returned-items/{returned.id}/")
        self.assertEqual(response.status_code, 204, response.content)
        self.assert_stock(18)

    def test_kept_with_the_box(self):
        self.buy("2026-11-01", 20, 100)
        sale = self.sell("2026-11-03", 2, 150)
        returned = self.restock(self.return_line(sale, 2, "2026-11-05"))
        self.delete("returned-items", [returned.id], keep=True)
        self.assert_stock(20)
        [row] = self.adjustments()
        self.assertEqual((row.quantity, row.unit_cost), (2, None))

    def test_not_enough_in_stock_takes_out_down_to_0(self):
        self.buy("2026-11-01", 2, 100)
        sale = self.sell("2026-11-03", 2, 150)
        returned = self.restock(self.return_line(sale, 2, "2026-11-05"))
        self.sell("2026-11-06", 1, 150)
        self.assert_stock(1)
        self.delete("returned-items", [returned.id])
        self.assertFalse(ReturnedItem.objects.filter(pk=returned.pk).exists())
        self.assert_stock(0)
        [row] = self.adjustments()
        self.assertEqual((row.quantity, row.unit_cost), (1, None))

    def test_a_return_not_restocked_moves_nothing(self):
        self.buy("2026-11-01", 20, 100)
        sale = self.sell("2026-11-03", 2, 150)
        returned = self.return_line(sale, 1, "2026-11-05")
        self.delete("returned-items", [returned.id])
        self.assert_stock(18)
