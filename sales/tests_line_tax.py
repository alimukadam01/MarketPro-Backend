"""
Tax on a purchase line (sales/lines.py): a percentage or an amount, charged on
quantity x unit cost BEFORE the line's discount, as Jotun's bills do. It adds
to the invoice total, on top of any tax on the whole invoice.
"""
from rest_framework import serializers

from django.test import TestCase

from inventory.models import InventoryItem

from .lines import NO_TAX, clean_line_tax, line_tax
from .models import PurchaseInvoice
from .tests_line_extras import FAR_FUTURE, LineFixture

EIGHTEEN = {"type": "percentage", "value": 18}
TEN_OFF = {"type": "percentage", "value": 10}


class LineTaxRulesTests(TestCase):

    def test_blank_or_zero_is_zero_percent(self):
        for raw in (None, "", {}, {"type": "percentage", "value": 0}, {"type": "amount", "value": 0}):
            self.assertEqual(clean_line_tax(raw), NO_TAX)

    def test_a_tax_is_a_percentage_or_an_amount(self):
        self.assertEqual(clean_line_tax(EIGHTEEN), EIGHTEEN)
        self.assertEqual(clean_line_tax({"type": "amount", "value": "1080.50"}),
                         {"type": "amount", "value": 1080.5})

    def test_bad_taxes_are_refused(self):
        for raw in ({"type": "flat", "value": 5}, {"type": "percentage", "value": "x"},
                    {"type": "percentage", "value": -1}, {"type": "percentage", "value": 101},
                    "18"):
            with self.assertRaises(serializers.ValidationError):
                clean_line_tax(raw)

    def test_a_percentage_is_on_the_line_before_its_discount(self):
        self.assertEqual(line_tax(6000, 10, EIGHTEEN), 10800)
        self.assertEqual(line_tax(6000, 10, {"type": "amount", "value": 500}), 500)
        self.assertEqual(line_tax(6000, 10, NO_TAX), 0)


class LineTaxOnPurchasesTests(LineFixture):

    def update(self, invoice, items, tax=None):
        return self.client.post(f"/purchase-invoices/{invoice.pk}/update-with-items/", {
            "invoice_number": invoice.invoice_number,
            "supplier": self.supplier.id,
            "date_issued": "2026-11-09T12:00:00",
            "date_due": FAR_FUTURE,
            "delivery": "2026-11-09",
            "status": invoice.status,
            "notes": "",
            "tax": tax or {"value": 0, "type": "percentage"},
            "project": None,
            "items": items,
        }, format="json")

    def test_the_jotun_bill(self):
        """10 at 6,000 less 10%, 18% tax on the 60,000: 54,000 + 10,800."""
        response = self.purchase([{"product_id": self.brush.id, "quantity": 10, "unit_cost": 6000,
                                   "discount": TEN_OFF, "tax": EIGHTEEN}])
        self.assertEqual(response.status_code, 201, response.content)
        invoice = PurchaseInvoice.objects.get(business=self.business)
        self.assertEqual((invoice.sub_total, invoice.total), (54000, 64800))

    def test_lines_with_different_quantities_each_pay_their_own(self):
        self.purchase([
            {"product_id": self.brush.id, "quantity": 10, "unit_cost": 6000, "tax": EIGHTEEN},
            {"product_id": self.quarter.id, "quantity": 20, "unit_cost": 2000, "discount": TEN_OFF,
             "tax": EIGHTEEN},
            {"product_id": self.gallon.id, "quantity": 1, "unit_cost": 1000,
             "tax": {"type": "amount", "value": 150}},
        ])
        invoice = PurchaseInvoice.objects.get(business=self.business)
        # Lines: 60,000 + 36,000 + 1,000. Tax: 10,800 + 7,200 (on 40,000) + 150.
        self.assertEqual(invoice.sub_total, 97000)
        self.assertEqual(invoice.total, 97000 + 10800 + 7200 + 150)

    def test_an_invoice_tax_is_charged_on_the_lines_not_on_their_tax(self):
        response = self.client.post("/purchase-invoices/create-with-items/", {
            "invoice_number": "PUR-BOTH", "supplier": self.supplier.id,
            "date_issued": "2026-11-09T12:00:00", "date_due": FAR_FUTURE,
            "delivery": "2026-11-09", "status": "D", "notes": "",
            "tax": {"value": 1, "type": "percentage"}, "project": None,
            "items": [{"product_id": self.brush.id, "quantity": 10, "unit_cost": 1000, "tax": EIGHTEEN}],
        }, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        invoice = PurchaseInvoice.objects.get(business=self.business)
        # 10,000 + 1,800 line tax + 1% of the 10,000.
        self.assertEqual(invoice.total, 10000 + 1800 + 100)

    def test_a_line_without_a_tax_is_as_before(self):
        self.purchase([{"product_id": self.brush.id, "quantity": 10, "unit_cost": 100}])
        invoice = PurchaseInvoice.objects.get(business=self.business)
        self.assertEqual(invoice.total, 1000)
        self.assertEqual(invoice.invoice_items.get().tax, NO_TAX)

    def test_a_bad_tax_is_a_400_naming_the_line(self):
        response = self.purchase([{"product_id": self.brush.id, "quantity": 1, "unit_cost": 100,
                                   "tax": {"type": "percentage", "value": -5}}])
        self.assertEqual(response.status_code, 400)
        self.assertIn("Line 1", str(response.content))

    def test_another_tax_is_another_line_but_the_same_one_twice_is_refused(self):
        line = {"product_id": self.brush.id, "quantity": 1, "unit_cost": 100}
        response = self.purchase([{**line, "tax": EIGHTEEN}, {**line, "tax": NO_TAX}])
        self.assertEqual(response.status_code, 201, response.content)
        response = self.purchase([{**line, "tax": EIGHTEEN}, {**line, "tax": EIGHTEEN}], number="PUR-2")
        self.assertEqual(response.status_code, 400)
        self.assertIn("discount and tax", str(response.content))

    def test_update_keeps_a_saved_lines_tax_and_takes_a_new_lines(self):
        self.purchase([{"product_id": self.brush.id, "quantity": 10, "unit_cost": 1000, "tax": EIGHTEEN}])
        invoice = PurchaseInvoice.objects.get(business=self.business)
        saved = invoice.invoice_items.get()
        response = self.update(invoice, [
            # A saved line is not edited in place: the tax sent is ignored.
            {"id": saved.id, "product_id": self.brush.id, "quantity": 5, "unit_cost": 1000,
             "tax": {"type": "percentage", "value": 5}},
            {"id": None, "product_id": self.gallon.id, "quantity": 2, "unit_cost": 500,
             "tax": {"type": "amount", "value": 90}},
        ])
        self.assertEqual(response.status_code, 200, response.content)
        invoice.refresh_from_db()
        saved.refresh_from_db()
        self.assertEqual(saved.tax, EIGHTEEN)
        # 5,000 + 18% (900) and 1,000 + 90.
        self.assertEqual(invoice.total, 5000 + 900 + 1000 + 90)

    def test_the_screens_get_each_lines_tax(self):
        self.purchase([{"product_id": self.brush.id, "quantity": 10, "unit_cost": 6000,
                        "discount": TEN_OFF, "tax": EIGHTEEN}])
        invoice = PurchaseInvoice.objects.get(business=self.business)
        body = self.client.get(f"/purchase-invoices/{invoice.id}/").json()
        line = body["invoice_items"][0]
        self.assertEqual((line["tax"], line["line_total"], line["line_tax"]), (EIGHTEEN, 54000, 10800))
        listed = self.client.get(f"/purchase-invoices/{invoice.id}/items/").json()
        rows = listed["results"] if isinstance(listed, dict) else listed
        self.assertEqual(rows[0]["line_tax"], 10800)

    def test_stock_cost_carries_the_line_tax(self):
        """Fix plan 5.2: tax paid is part of the stock's cost. 90 after the
        discount, plus 18% of the 1,000 before it (180) over 10 units."""
        InventoryItem.objects.get(product=self.brush).delete()
        self.purchase([{"product_id": self.brush.id, "quantity": 10, "unit_cost": 100,
                        "discount": TEN_OFF, "tax": EIGHTEEN}], status="R")
        self.assertAlmostEqual(InventoryItem.objects.get(product=self.brush).unit_cost, 108)

    def test_each_line_keeps_its_own_tax_and_shares_only_the_invoice_tax(self):
        """A taxed and an untaxed line of 1,000 each, with 1% on the invoice:
        the 180 line tax stays on its line; the 20 invoice tax is split by value."""
        from .utils import stock_unit_cost
        self.client.post("/purchase-invoices/create-with-items/", {
            "invoice_number": "PUR-MIX", "supplier": self.supplier.id,
            "date_issued": "2026-11-09T12:00:00", "date_due": FAR_FUTURE,
            "delivery": "2026-11-09", "status": "D", "notes": "",
            "tax": {"value": 1, "type": "percentage"}, "project": None,
            "items": [
                {"product_id": self.brush.id, "quantity": 10, "unit_cost": 100, "tax": EIGHTEEN},
                {"product_id": self.gallon.id, "quantity": 10, "unit_cost": 100},
            ],
        }, format="json")
        invoice = PurchaseInvoice.objects.get(business=self.business)
        taxed, plain = invoice.invoice_items.order_by("id")
        self.assertEqual(invoice.total, 2000 + 180 + 20)
        self.assertAlmostEqual(stock_unit_cost(taxed, invoice), 100 + 18 + 1)
        self.assertAlmostEqual(stock_unit_cost(plain, invoice), 100 + 1)

    def test_what_is_owed_includes_the_line_tax(self):
        from accounts.utils import supplier_balance
        self.purchase([{"product_id": self.brush.id, "quantity": 10, "unit_cost": 6000,
                        "discount": TEN_OFF, "tax": EIGHTEEN}], status="R")
        self.assertEqual(supplier_balance(self.supplier, self.business.id), 64800)
