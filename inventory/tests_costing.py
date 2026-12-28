"""
Fix plan 5.4: weighted-average cost rebuilt from the invoices, each sale's
cost saved on its line (inventory/costing.py, plans/inventory-costing.md
Revision 2). Run through the API, so the rebuild runs as it does for a
user: once, after the request (CostRebuildMiddleware).
"""
from root.moments import local_day
from datetime import date

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from accounts.utils import profit_estimate
from root.models import (
    WALK_IN_CUSTOMER_NAME, Business, BusinessConfig, City, Customer, Product, ProductVariant,
    Supplier, Unit,
)
from sales.models import PurchaseInvoice, SalesInvoice, SalesInvoiceItem

from .costing import LIVE, go_live, money2
from .models import InventoryCostEntry, InventoryItem

User = get_user_model()
FAR_FUTURE = "2099-12-31"
EIGHTEEN = {"type": "percentage", "value": 18}


class CostFixture(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(email="cost@example.com", password="pw-for-tests")
        City.objects.create(name="Hyderabad", postal_code="71000")
        cls.business = Business.objects.create(
            name="Costed Paints", owner=cls.user, phone="03001234567", is_active=True)
        BusinessConfig.objects.create(business=cls.business, accounting=True)
        cls.customer = Customer.objects.get(
            business=cls.business, person__name=WALK_IN_CUSTOMER_NAME)
        cls.supplier = Supplier.objects.create(business=cls.business, name="Cost Supply Co")
        unit = Unit.objects.create(name="Tins", abv="Tin")
        product = Product.objects.create(business=cls.business, name="Enamel 1L", unit=unit)
        cls.tin = ProductVariant.objects.create(base=product, name="white", sku="COST-1")
        cls.other = ProductVariant.objects.create(base=product, name="black", sku="COST-2")

    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.numbers = 0

    def number(self, prefix):
        self.numbers += 1
        return f"{prefix}-{self.numbers}"

    def buy(self, day, quantity, cost, product=None, tax=None, invoice_tax=None):
        number = self.number("PI")
        response = self.client.post("/purchase-invoices/create-with-items/", {
            "invoice_number": number, "supplier": self.supplier.id,
            "date_issued": f"{day}T12:00:00", "date_due": FAR_FUTURE, "delivery": day,
            "status": "R", "notes": "",
            "tax": invoice_tax or {"value": 0, "type": "percentage"}, "project": None,
            "items": [{"product_id": (product or self.tin).id, "quantity": quantity,
                       "unit_cost": cost, **({"tax": tax} if tax else {})}],
        }, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        return PurchaseInvoice.objects.get(business=self.business, invoice_number=number)

    def sell(self, day, quantity, price=2000, product=None):
        number = self.number("SI")
        response = self.client.post("/sales-invoices/create-with-items/", {
            "invoice_number": number, "customer": str(self.customer.id),
            "date_issued": day, "date_due": FAR_FUTURE,
            "discount": {"value": 0, "type": "amount"},
            "tax": {"value": 0, "type": "percentage"},
            "extra_charges": [], "project": None,
            "items": [{"product_id": (product or self.tin).id, "quantity": quantity,
                       "unit_price": price}],
        }, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        return SalesInvoice.objects.get(business=self.business, invoice_number=number)

    def stock(self, product=None):
        return InventoryItem.objects.get(business=self.business, product=product or self.tin)

    def sale_cost(self, invoice):
        return invoice.invoice_items.get().unit_cost_at_sale

    def edit_item(self, **fields):
        item = self.stock()
        return self.client.patch(
            f"/inventory/{item.inventory_id}/items/{item.id}/", fields, format="json")


class RoundingTests(TestCase):

    def test_two_decimals_half_up(self):
        self.assertEqual([money2(v) for v in (22.505, 131.1111, 1166.6666, 22.5, None)],
                         [22.51, 131.11, 1166.67, 22.5, None])


class WeightedAverageTests(CostFixture):

    def test_a_purchase_averages_with_the_stock_on_hand(self):
        self.buy("2026-01-10", 10, 100)
        self.buy("2026-02-10", 10, 120)
        self.assertEqual(self.stock().unit_cost, 110)

    def test_the_tin_example(self):
        """plans/inventory-costing.md: sold + left = what was paid."""
        self.buy("2026-01-10", 100, 1000)
        march = self.sell("2026-03-15", 80)
        self.buy("2026-06-20", 100, 1200)
        august = self.sell("2026-08-10", 90)
        self.buy("2026-10-05", 50, 1300)
        october = self.sell("2026-10-10", 20)

        self.assertEqual(self.sale_cost(march), 1000)
        self.assertEqual(self.sale_cost(august), 1166.67)
        self.assertEqual(self.sale_cost(october), 1250)
        self.assertEqual(self.stock().unit_cost, 1250)
        sold = 80 * 1000 + 90 * (35000 / 30) + 20 * 1250
        self.assertAlmostEqual(sold + 60 * 1250, 285000, places=0)

    def test_empty_stock_takes_the_new_cost(self):
        self.buy("2026-01-10", 10, 100)
        self.sell("2026-01-20", 10)
        self.buy("2026-02-10", 5, 300)
        self.assertEqual(self.stock().unit_cost, 300)

    def test_purchases_come_before_sales_on_the_same_day(self):
        self.buy("2026-01-10", 10, 100)
        sale = self.sell("2026-02-10", 5)
        self.buy("2026-02-10", 10, 200)
        # 10 @ 100 and 10 @ 200 are both in by the sale: 150.
        sale.refresh_from_db()
        self.assertEqual(self.sale_cost(sale), 150)

    def test_tax_paid_is_part_of_the_cost(self):
        self.buy("2026-01-10", 10, 100, tax=EIGHTEEN, invoice_tax={"value": 2, "type": "percentage"})
        # 100 + 18 line tax + 2% of the 100 on the invoice.
        self.assertEqual(self.stock().unit_cost, 120)


class ForwardOnlyTests(CostFixture):

    def test_a_new_purchase_never_reprices_a_past_sale(self):
        self.buy("2026-01-10", 10, 100)
        sale = self.sell("2026-02-10", 5)
        self.buy("2026-03-10", 10, 400)
        self.assertEqual(self.sale_cost(sale), 100)
        self.assertNotEqual(self.stock().unit_cost, 100)

    def test_profit_reads_the_saved_cost(self):
        self.buy("2026-01-10", 10, 100)
        self.sell("2026-02-10", 5, price=300)
        self.buy("2026-03-10", 10, 400)
        february = profit_estimate(self.business.id, date(2026, 2, 1), date(2026, 2, 28))
        self.assertEqual(february["cost_of_goods_sold"], 500)


class CorrectionsRecostTests(CostFixture):

    def test_a_backdated_purchase_recosts_the_sales_after_it(self):
        self.buy("2026-01-10", 10, 100)
        sale = self.sell("2026-03-10", 5)
        self.assertEqual(self.sale_cost(sale), 100)
        self.buy("2026-02-10", 10, 200)
        self.assertEqual(self.sale_cost(sale), 150)

    def test_deleting_a_purchase_recalculates(self):
        self.buy("2026-01-10", 10, 100)
        late = self.buy("2026-02-10", 10, 200)
        sale = self.sell("2026-03-10", 5)
        self.assertEqual(self.sale_cost(sale), 150)
        response = self.client.delete(f"/purchase-invoices/{late.id}/")
        self.assertIn(response.status_code, (200, 204), response.content)
        self.assertEqual(self.sale_cost(sale), 100)
        self.assertEqual(self.stock().unit_cost, 100)

    def test_a_draft_has_no_cost_and_a_cancelled_sale_loses_it(self):
        self.buy("2026-01-10", 10, 100)
        sale = self.sell("2026-02-10", 5)
        self.client.post(f"/sales-invoices/{sale.id}/cancel/")
        self.assertIsNone(self.sale_cost(sale))


class StockCountTests(CostFixture):

    def test_a_count_sets_the_quantity_and_keeps_the_cost(self):
        self.buy("2026-01-10", 10, 100)
        response = self.edit_item(quantity=4, stock_counted_at="2026-02-01")
        self.assertEqual(response.status_code, 200, response.content)
        self.buy("2026-03-10", 4, 200)
        # 4 counted @ 100 and 4 @ 200, not 10 @ 100.
        self.assertEqual(self.stock().unit_cost, 150)
        count = InventoryCostEntry.objects.get(entry_type="count")
        self.assertEqual((count.quantity, local_day(count.effective_date)), (4, date(2026, 2, 1)))

    def test_a_purchase_held_back_by_a_count_still_prices_the_stock(self):
        """Rule B: a count records how many, never what they cost."""
        self.buy("2026-01-10", 10, 100)
        self.edit_item(quantity=20, stock_counted_at="2026-02-01")
        late = self.buy("2026-01-20", 10, 200)
        self.assertTrue(late.invoice_items.get().stock_skipped)
        self.assertEqual(self.stock().quantity, 20)
        self.assertEqual(self.stock().unit_cost, 150)

    def test_a_sale_held_back_by_a_count_says_so(self):
        """The Update screen reads stock_skipped to know a new date would
        take the line's stock out (register BD4)."""
        self.buy("2026-01-10", 10, 100)
        self.edit_item(quantity=0, stock_counted_at="2026-02-01")
        back_dated = self.sell("2026-01-20", 3)
        after = self.sell("2026-02-02", 1)
        flags = {invoice.id: self.client.get(f"/sales-invoices/{invoice.id}/").json()["invoice_items"][0]["stock_skipped"]
                 for invoice in (back_dated, after)}
        self.assertEqual(flags, {back_dated.id: True, after.id: False})
        self.assertEqual(self.stock().quantity, -1)


class CostEditTests(CostFixture):

    def test_an_edit_is_kept_and_later_purchases_average_from_it(self):
        self.buy("2026-01-10", 10, 100)
        response = self.edit_item(unit_cost=80)
        self.assertEqual(response.status_code, 200, response.content)
        edit = InventoryCostEntry.objects.get(entry_type="edit")
        self.assertEqual((edit.unit_cost, edit.previous_cost), (80, 100))
        self.assertEqual(self.stock().unit_cost, 80)

        # A backdated purchase rebuilds the history; the edit still holds.
        self.buy("2026-01-05", 10, 300)
        self.assertEqual(self.stock().unit_cost, 80)

    def test_an_edit_records_who_made_it(self):
        """The signed-in user, as the audit trail has it (a real request
        sets it in AuditedJWTAuthentication; force_authenticate does not)."""
        from audit import context
        self.buy("2026-01-10", 10, 100)
        item = self.stock()
        context.start_request()
        try:
            context.set_actor(self.user)
            item.unit_cost = 90
            item.save()
        finally:
            context.end_request()
        self.assertEqual(InventoryCostEntry.objects.get(entry_type="edit").created_by, self.user)

    def test_saving_the_same_cost_is_not_an_edit(self):
        self.buy("2026-01-10", 10, 100)
        self.edit_item(unit_cost=100, reorder_level=3)
        self.assertFalse(InventoryCostEntry.objects.filter(entry_type="edit").exists())


class CostHistoryEndpointTests(CostFixture):

    def url(self):
        item = self.stock()
        return f"/inventory/{item.inventory_id}/items/{item.id}/cost-history/"

    def test_newest_first_with_the_invoice(self):
        purchase = self.buy("2026-01-10", 10, 100)
        self.sell("2026-02-10", 3)
        body = self.client.get(self.url()).json()
        self.assertEqual(body["count"], 2)
        self.assertEqual([row["type"] for row in body["results"]], ["sale", "purchase"])
        bought = body["results"][1]
        self.assertEqual((bought["quantity"], bought["unit_cost"], bought["purchase_invoice"]),
                         (10, 100, purchase.id))
        self.assertEqual(body["results"][0]["quantity_after"], 7)

    def test_hidden_without_accounting(self):
        self.buy("2026-01-10", 10, 100)
        BusinessConfig.objects.filter(business=self.business).update(accounting=False)
        self.assertEqual(self.client.get(self.url()).status_code, 403)

    def test_every_row_at_once_without_a_limit(self):
        # Owner, 24 Dec 2026: the stock history loads all at once.
        self.buy("2026-01-10", 10, 100)
        item = self.stock()
        first = item.cost_history.get()
        InventoryCostEntry.objects.bulk_create([
            InventoryCostEntry(business=self.business, inventory_item=item, entry_type="adjustment",
                               effective_date=first.effective_date, quantity=0,
                               quantity_after=first.quantity_after, average_after=first.average_after)
            for _ in range(250)])
        body = self.client.get(self.url()).json()
        self.assertEqual((body["count"], len(body["results"])), (251, 251))
        paged = self.client.get(self.url(), {"offset": 0, "limit": 500}).json()
        self.assertEqual(len(paged["results"]), 200)


class GoLiveTests(CostFixture):

    def test_stock_no_purchase_explains_keeps_its_cost(self):
        item = InventoryItem.objects.create(
            business=self.business, inventory=self.business.inventory_glance,
            product=self.other, quantity=10, quantity_on_hand=10, unit_cost=55)
        InventoryCostEntry.objects.all().delete()
        sale = self.sell("2026-02-10", 2, product=self.other)
        InventoryCostEntry.objects.all().delete()
        SalesInvoiceItem.objects.update(unit_cost_at_sale=None)

        go_live(LIVE)
        item.refresh_from_db()
        self.assertEqual(item.unit_cost, 55)
        self.assertEqual(sale.invoice_items.get().unit_cost_at_sale, 55)
        self.assertTrue(InventoryCostEntry.objects.filter(
            inventory_item=item, entry_type="opening", unit_cost=55).exists())

    def test_a_counted_row_keeps_its_count_and_worked_back_quantity(self):
        """The count found 20 on 1 Feb; 5 sold after it moved stock to 15."""
        self.buy("2026-01-10", 10, 100)
        self.edit_item(quantity=20, stock_counted_at="2026-02-01")
        self.sell("2026-03-10", 5)
        InventoryCostEntry.objects.all().delete()

        go_live(LIVE)
        count = InventoryCostEntry.objects.get(entry_type="count")
        self.assertEqual((count.quantity, local_day(count.effective_date)), (20, date(2026, 2, 1)))
        self.assertEqual(self.stock().quantity, 15)
        self.assertEqual(self.stock().unit_cost, 100)

    def test_running_it_twice_changes_nothing(self):
        self.buy("2026-01-10", 10, 100)
        InventoryCostEntry.objects.all().delete()
        go_live(LIVE)
        rows = InventoryCostEntry.objects.count()
        go_live(LIVE)
        self.assertEqual(InventoryCostEntry.objects.count(), rows)

    def test_undo_puts_the_old_cost_back(self):
        from .costing import go_live_reverse
        self.buy("2026-01-10", 10, 100)
        self.buy("2026-02-10", 10, 200)
        InventoryCostEntry.objects.all().delete()
        InventoryItem.objects.filter(product=self.tin).update(unit_cost=200)
        go_live(LIVE)
        go_live_reverse(LIVE)
        self.assertEqual(self.stock().unit_cost, 200)
        self.assertFalse(InventoryCostEntry.objects.exists())

    def test_purchases_on_file_rebuild_the_cost(self):
        self.buy("2026-01-10", 10, 100)
        self.buy("2026-02-10", 10, 200)
        InventoryCostEntry.objects.all().delete()
        InventoryItem.objects.filter(product=self.tin).update(unit_cost=200)   # as before 5.4

        go_live(LIVE)
        self.assertEqual(self.stock().unit_cost, 150)
