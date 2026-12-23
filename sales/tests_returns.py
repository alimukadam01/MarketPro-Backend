"""
Fix plan 6: a sales return counts on its own date.

From the release, a return keeps its invoice's total. It is a "Sales return"
Credit on the customer's khaata on the return date, paying its own invoice
first; it comes off revenue in its own month, without tax; and its cost comes
off cost of goods sold only once restocked - at the line's cost at sale, or
at the average with no invoice. A return saved before the release keeps the
old rule and still lowers its invoice. Run through the API, as a user would.
"""
from root.moments import local_day
from datetime import date

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from accounts.models import MoneyAccount, PartyPayment, Transaction
from accounts.settlement import attach_settlement, settle_person
from accounts.utils import customer_balance, party_ledger, profit_estimate
from inventory.models import InventoryItem
from root.models import (
    Business, BusinessConfig, City, Customer, Product, ProductVariant, Supplier, Unit,
)

from .models import ReturnedItem, SalesInvoice, SalesInvoiceItem

User = get_user_model()
FAR_FUTURE = "2099-12-31"
NO_TAX = {"value": 0, "type": "percentage"}
NO_DISCOUNT = {"value": 0, "type": "amount"}
TEN_PERCENT = {"value": 10, "type": "percentage"}


def month(year, number):
    from calendar import monthrange
    return date(year, number, 1), date(year, number, monthrange(year, number)[1])


class ReturnsFixture(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(email="returns@example.com", password="pw-for-tests")
        cls.city = City.objects.create(name="Hyderabad", postal_code="71000")
        cls.business = Business.objects.create(
            name="Returns Paints", owner=cls.user, phone="03001234567", is_active=True)
        BusinessConfig.objects.create(business=cls.business, accounting=True)
        cls.ali = Customer.objects.create(business=cls.business, name="Ali Traders", city=cls.city)
        cls.bilal = Customer.objects.create(business=cls.business, name="Bilal Stores", city=cls.city)
        cls.supplier = Supplier.objects.create(business=cls.business, name="Return Supply Co")
        unit = Unit.objects.create(name="Tins", abv="Tin")
        product = Product.objects.create(business=cls.business, name="Tin 4L", unit=unit)
        cls.tin = ProductVariant.objects.create(base=product, name="white", sku="RET-1")
        cls.account = MoneyAccount.objects.get_default_account(cls.business.id)

    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.numbers = 0

    def number(self, prefix):
        self.numbers += 1
        return f"{prefix}-{self.numbers}"

    def buy(self, day, quantity, cost):
        number = self.number("PI")
        response = self.client.post("/purchase-invoices/create-with-items/", {
            "invoice_number": number, "supplier": self.supplier.id,
            "date_issued": f"{day}T12:00:00", "date_due": FAR_FUTURE, "delivery": day,
            "status": "R", "notes": "", "tax": NO_TAX, "project": None,
            "items": [{"product_id": self.tin.id, "quantity": quantity, "unit_cost": cost}],
        }, format="json")
        self.assertEqual(response.status_code, 201, response.content)

    def sell(self, day, quantity, price, customer=None, discount=None):
        number = self.number("SI")
        response = self.client.post("/sales-invoices/create-with-items/", {
            "invoice_number": number, "customer": str((customer or self.ali).id),
            "date_issued": day, "date_due": FAR_FUTURE,
            "discount": discount or NO_DISCOUNT, "tax": NO_TAX,
            "extra_charges": [], "project": None,
            "items": [{"product_id": self.tin.id, "quantity": quantity, "unit_price": price}],
        }, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        return SalesInvoice.objects.get(business=self.business, invoice_number=number)

    def return_line(self, invoice, quantity, day, expect=200, **extra):
        line = invoice.invoice_items.get()
        response = self.client.post(
            f"/sales-invoices/{invoice.id}/items/{line.id}/return/",
            {"quantity": quantity, "return_date": day, "reason": "leaking", **extra},
            format="json")
        self.assertEqual(response.status_code, expect, response.content)
        return ReturnedItem.objects.filter(invoice_item=line).order_by("-id").first()

    def create_return(self, expect=201, **data):
        response = self.client.post("/returned-items/", data, format="json")
        self.assertEqual(response.status_code, expect, response.content)
        return ReturnedItem.objects.get(pk=response.json()["id"]) if expect == 201 else response

    def restock(self, returned, expect=200):
        response = self.client.post(f"/returned-items/{returned.id}/inventory-return/")
        self.assertEqual(response.status_code, expect, response.content)
        returned.refresh_from_db()
        return returned

    def add_back(self, returned, expect=200):
        response = self.client.post(f"/returned-items/{returned.id}/sales-invoice-return/")
        self.assertEqual(response.status_code, expect, response.content)
        returned.refresh_from_db()
        return returned

    def profit(self, year, number):
        return profit_estimate(self.business.id, *month(year, number))

    def stock(self):
        return InventoryItem.objects.get(business=self.business, product=self.tin)

    def balance(self, customer=None):
        """What the customer owes, read both ways: they must agree."""
        customer = customer or self.ali
        listed = customer_balance(customer, self.business.id)
        engine = round(settle_person(self.business.id, "receivable", customer.person_id).balance)
        self.assertEqual(listed, engine)
        return listed


class InvoiceReturnTests(ReturnsFixture):

    def test_a_return_across_a_month_end_counts_in_its_own_month(self):
        self.buy("2026-01-10", 20, 100)
        invoice = self.sell("2026-03-18", 10, 500, discount=TEN_PERCENT)
        self.assertEqual(invoice.total, 4500)

        returned = self.return_line(invoice, 2, "2026-05-12")

        # The invoice keeps the total the customer was given.
        invoice.refresh_from_db()
        self.assertEqual(invoice.total, 4500)
        line = invoice.invoice_items.get()
        self.assertEqual(line.returned_quantity, 0)
        self.assertEqual(line.returnable_quantity, 8)
        # Worth the line's price after the invoice's 10% off, without tax.
        self.assertFalse(returned.lowers_invoice)
        self.assertEqual(returned.unit_price, 450)
        self.assertEqual(returned.value, 900)
        self.assertEqual(returned.customer_id, self.ali.id)
        self.assertEqual(returned.product_id, self.tin.id)
        self.assertEqual(local_day(returned.return_date), date(2026, 5, 12))

        # The khaata: a Credit on the return date.
        self.assertEqual(self.balance(), 3600)
        rows = party_ledger(self.business.id, customer=self.ali)["rows"]
        credit = [row for row in rows if row["description"] == "Sales return"]
        self.assertEqual(len(credit), 1)
        self.assertEqual((credit[0]["date"], credit[0]["credit"]), ("2026-05-12", 900))

        # March keeps its sale; May takes the return off revenue. Its cost
        # stays in until it is restocked.
        march, may = self.profit(2026, 3), self.profit(2026, 5)
        self.assertEqual((march["revenue"], march["cost_of_goods_sold"]), (4500, 1000))
        self.assertEqual((may["revenue"], may["sales_returns"], may["cost_of_goods_sold"]),
                         (-900, 900, 0))
        self.assertEqual(self.stock().quantity, 10)

        # Restocked: back in at the line's cost at sale, off May's COGS.
        self.restock(returned)
        self.assertEqual(self.stock().quantity, 12)
        self.assertEqual(returned.unit_cost, 100)
        self.assertEqual(self.profit(2026, 5)["cost_of_goods_sold"], -200)
        self.assertEqual(self.profit(2026, 3)["cost_of_goods_sold"], 1000)

    def test_a_return_pays_its_own_invoice_first(self):
        older = self.sell("2026-01-05", 10, 300)
        newer = self.sell("2026-03-05", 10, 500)
        self.return_line(newer, 2, "2026-04-01")

        invoices = list(SalesInvoice.objects.filter(pk__in=[older.pk, newer.pk])
                        .prefetch_related("payment_receipts__transaction_record"))
        attach_settlement(invoices)
        paid = {invoice.pk: invoice.amount_paid for invoice in invoices}
        status = {invoice.pk: invoice.payment_status for invoice in invoices}
        self.assertEqual(paid, {older.pk: 0, newer.pk: 1000})
        self.assertEqual(status, {older.pk: "PEN", newer.pk: "PP"})
        self.assertEqual(self.balance(), 3000 + 5000 - 1000)

    def test_the_quantity_is_capped_at_the_units_not_yet_returned(self):
        invoice = self.sell("2026-03-18", 5, 500)
        self.return_line(invoice, 3, "2026-04-01")
        response = self.client.post(
            f"/sales-invoices/{invoice.id}/items/{invoice.invoice_items.get().id}/return/",
            {"quantity": 3, "return_date": "2026-04-02"}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertIn("At most 2", str(response.json()))
        self.return_line(invoice, 2, "2026-04-02")
        self.assertEqual(invoice.invoice_items.get().returnable_quantity, 0)

    def test_a_return_cannot_be_dated_before_its_invoice(self):
        invoice = self.sell("2026-03-18", 5, 500)
        self.return_line(invoice, 1, "2026-03-17", expect=400)

    def test_an_invoice_cannot_move_past_its_first_return(self):
        # K10 (owner, 13 Dec 2026): the other half of the rule above.
        invoice = self.sell("2026-03-18", 5, 500)
        self.return_line(invoice, 1, "2026-03-20")
        response = self.client.patch(f"/sales-invoices/{invoice.id}/",
                                     {"date_issued": "2026-03-21T12:00:00+05:00"}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertIn("20 Mar 2026", response.json()["date_issued"][0])
        response = self.client.patch(f"/sales-invoices/{invoice.id}/",
                                     {"date_issued": "2026-03-20T12:00:00+05:00"}, format="json")
        self.assertEqual(response.status_code, 200, response.content)

    def test_a_draft_invoice_has_no_sale_to_return(self):
        invoice = self.sell("2026-03-18", 5, 500)
        SalesInvoice.objects.filter(pk=invoice.pk).update(status="D")
        self.return_line(invoice, 1, "2026-03-20", expect=400)

    def test_a_return_stops_counting_when_its_invoice_is_cancelled(self):
        invoice = self.sell("2026-03-18", 10, 500)
        self.return_line(invoice, 2, "2026-05-12")
        self.assertEqual(self.balance(), 4000)
        SalesInvoice.objects.filter(pk=invoice.pk).update(status="X")
        self.assertEqual(self.balance(), 0)
        self.assertEqual(self.profit(2026, 5)["sales_returns"], 0)

    def test_add_back_undoes_a_newer_return(self):
        invoice = self.sell("2026-03-18", 10, 500)
        returned = self.return_line(invoice, 2, "2026-05-12")
        self.add_back(returned)
        self.assertEqual(returned.return_type, "to_invoice")
        invoice.refresh_from_db()
        self.assertEqual(invoice.total, 5000)
        self.assertEqual(invoice.invoice_items.get().returnable_quantity, 10)
        self.assertEqual(self.balance(), 5000)
        self.assertEqual(self.profit(2026, 5)["revenue"], 0)
        # Added back, it cannot be restocked as well.
        self.restock(returned, expect=400)

    def test_the_customer_follows_the_invoice(self):
        invoice = self.sell("2026-03-18", 10, 500)
        returned = self.return_line(invoice, 2, "2026-05-12")
        invoice.customer = self.bilal
        invoice.save()
        returned.refresh_from_db()
        self.assertEqual(returned.customer_id, self.bilal.id)
        self.assertEqual(self.balance(self.bilal), 4000)
        self.assertEqual(self.balance(self.ali), 0)

    def test_the_invoice_shows_each_lines_return_price_and_room(self):
        # What the Create Returned Item form reads: the price a return from
        # the line takes (after discounts, without tax) and the units left.
        invoice = self.sell("2026-03-18", 10, 500, discount=TEN_PERCENT)
        self.return_line(invoice, 2, "2026-04-01")
        response = self.client.get(f"/sales-invoices/{invoice.id}/")
        self.assertEqual(response.status_code, 200, response.content)
        line = response.json()["invoice_items"][0]
        self.assertEqual(line["unit_value"], 450)
        self.assertEqual(line["returnable_quantity"], 8)

    def test_the_popup_cannot_give_cash_back(self):
        invoice = self.sell("2026-03-18", 10, 500)
        self.return_line(invoice, 1, "2026-05-12", cash_back=True, account=self.account.id)
        self.assertFalse(Transaction.objects.filter(type="sales_return_refund").exists())


class NoInvoiceReturnTests(ReturnsFixture):

    def test_a_return_with_no_invoice_goes_back_to_stock_and_counts_in_its_own_month(self):
        self.buy("2026-01-10", 20, 100)
        returned = self.create_return(
            product=self.tin.id, quantity=3, return_date="2026-12-10", unit_price=500)
        self.assertIsNone(returned.invoice_item_id)
        self.assertIsNone(returned.customer_id)
        self.assertEqual(returned.value, 1500)

        # Saving does not touch stock; no khaata moves.
        self.assertEqual(self.stock().quantity, 20)
        self.assertEqual(self.balance(), 0)
        december = self.profit(2026, 12)
        self.assertEqual((december["revenue"], december["cost_of_goods_sold"]), (-1500, 0))

        # Restocked: in at the average on the return date, off December's COGS.
        self.restock(returned)
        self.assertEqual(self.stock().quantity, 23)
        self.assertEqual(returned.unit_cost, 100)
        self.assertEqual(self.stock().unit_cost, 100)
        self.assertEqual(self.profit(2026, 12)["cost_of_goods_sold"], -300)

        # It has no invoice to be added back to.
        self.add_back(returned, expect=400)

    def test_a_blank_price_takes_the_stock_price(self):
        self.buy("2026-01-10", 20, 100)
        InventoryItem.objects.filter(business=self.business, product=self.tin).update(unit_price=650)
        returned = self.create_return(product=self.tin.id, quantity=2, return_date="2026-12-10")
        self.assertEqual(returned.unit_price, 650)

    def test_no_stock_price_and_no_price_is_refused(self):
        response = self.create_return(
            expect=400, product=self.tin.id, quantity=2, return_date="2026-12-10")
        self.assertIn("unit_price", response.json())

    def test_cash_back_with_no_customer_is_a_cash_adjustment_deleted_with_the_return(self):
        returned = self.create_return(
            product=self.tin.id, quantity=3, return_date="2026-12-10", unit_price=500,
            cash_back=True, account=self.account.id, reason="brought back by a driver")
        entry = returned.money_entry
        self.assertEqual((entry.type, entry.amount, entry.date),
                         ("cash_adjustment", -1500, date(2026, 12, 10)))
        self.assertEqual(entry.account_id, self.account.id)
        self.assertIn(f"Sales return #{returned.id}: 3", entry.notes)

        response = self.client.delete(f"/returned-items/{returned.id}/")
        self.assertEqual(response.status_code, 204, response.content)
        self.assertFalse(Transaction.objects.filter(pk=entry.pk).exists())

    def test_a_customer_with_no_invoice_gets_credit_and_a_refund_when_paid_back(self):
        self.sell("2026-11-01", 10, 500)
        returned = self.create_return(
            product=self.tin.id, customer=self.ali.id, quantity=3, return_date="2026-12-10",
            unit_price=500)
        # Pool credit, oldest debt first.
        self.assertEqual(self.balance(), 5000 - 1500)

        refunded = self.create_return(
            product=self.tin.id, customer=self.ali.id, quantity=2, return_date="2026-12-11",
            unit_price=500, cash_back=True, account=self.account.id)
        entry = refunded.money_entry
        self.assertEqual((entry.type, entry.amount), ("sales_return_refund", 1000))
        self.assertEqual(PartyPayment.objects.get(transaction=entry).customer_id, self.ali.id)
        # The refund cancels that return's Credit: the balance stays put.
        self.assertEqual(self.balance(), 5000 - 1500)
        self.assertEqual(returned.money_entry_id, None)

    def test_a_cash_back_needs_an_account(self):
        response = self.create_return(
            expect=400, product=self.tin.id, quantity=1, return_date="2026-12-10",
            unit_price=500, cash_back=True)
        self.assertIn("account", response.json())


class EditReturnTests(ReturnsFixture):

    def test_a_pending_return_can_be_edited_and_its_cash_follows(self):
        returned = self.create_return(
            product=self.tin.id, quantity=3, return_date="2026-12-10", unit_price=500,
            cash_back=True, account=self.account.id)
        response = self.client.put(f"/returned-items/{returned.id}/", {
            "quantity": 4, "return_date": "2026-12-12", "unit_price": 450,
            "reason": "two leaking", "is_damaged": True,
        }, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        returned.refresh_from_db()
        self.assertEqual((returned.quantity, returned.value), (4, 1800))
        entry = returned.money_entry
        self.assertEqual((entry.amount, entry.date), (-1800, date(2026, 12, 12)))

    def test_once_restocked_only_the_reason_and_damage_change(self):
        self.buy("2026-01-10", 20, 100)
        invoice = self.sell("2026-03-18", 10, 500)
        returned = self.restock(self.return_line(invoice, 2, "2026-05-12"))
        response = self.client.put(f"/returned-items/{returned.id}/", {
            "quantity": 3, "reason": "leaking", "is_damaged": False}, format="json")
        self.assertEqual(response.status_code, 400, response.content)
        response = self.client.put(f"/returned-items/{returned.id}/", {
            "quantity": 2, "reason": "seal broken", "is_damaged": True}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        returned.refresh_from_db()
        self.assertEqual((returned.reason, returned.is_damaged), ("seal broken", True))

    def test_an_invoice_return_keeps_its_lines_price(self):
        invoice = self.sell("2026-03-18", 10, 500)
        returned = self.return_line(invoice, 2, "2026-05-12")
        response = self.client.put(f"/returned-items/{returned.id}/", {
            "quantity": 2, "unit_price": 100}, format="json")
        self.assertEqual(response.status_code, 400, response.content)

    def test_an_edited_quantity_stays_within_the_line(self):
        invoice = self.sell("2026-03-18", 5, 500)
        returned = self.return_line(invoice, 2, "2026-05-12")
        ok = self.client.put(f"/returned-items/{returned.id}/", {"quantity": 5}, format="json")
        self.assertEqual(ok.status_code, 200, ok.content)
        too_many = self.client.put(f"/returned-items/{returned.id}/", {"quantity": 6}, format="json")
        self.assertEqual(too_many.status_code, 400, too_many.content)


class OldRuleReturnTests(ReturnsFixture):
    """Returns saved before the release (migration 0040 marks them)."""

    def old_return(self, invoice, quantity, day):
        line = invoice.invoice_items.get()
        line.returned_quantity += quantity
        line.save(update_fields=["returned_quantity"])
        return ReturnedItem.objects.create(
            business=self.business, invoice_item=line, product=line.product,
            customer=invoice.customer, quantity=quantity, return_date=day,
            lowers_invoice=True)

    def test_a_return_saved_before_the_release_still_lowers_its_invoice(self):
        self.buy("2026-01-10", 20, 100)
        invoice = self.sell("2026-03-18", 10, 500)
        returned = self.old_return(invoice, 2, date(2026, 5, 12))
        invoice.refresh_from_db()
        self.assertEqual(invoice.total, 4000)
        # No Sales return row and no May revenue: it is inside March already.
        self.assertEqual(self.balance(), 4000)
        rows = party_ledger(self.business.id, customer=self.ali)["rows"]
        self.assertFalse([row for row in rows if row["description"] == "Sales return"])
        self.assertEqual(self.profit(2026, 3)["revenue"], 4000)
        self.assertEqual(self.profit(2026, 3)["cost_of_goods_sold"], 800)
        self.assertEqual(self.profit(2026, 5)["revenue"], 0)

        # Restocked at the average, as it always was; its cost is not stored.
        self.restock(returned)
        self.assertEqual(self.stock().quantity, 12)
        self.assertIsNone(returned.unit_cost)
        self.assertEqual(self.profit(2026, 5)["cost_of_goods_sold"], 0)

    def test_an_old_return_still_edits_and_adds_back_through_its_line(self):
        invoice = self.sell("2026-03-18", 10, 500)
        returned = self.old_return(invoice, 2, date(2026, 5, 12))
        response = self.client.put(f"/returned-items/{returned.id}/", {"quantity": 1}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        invoice.refresh_from_db()
        self.assertEqual(invoice.total, 4500)
        self.add_back(returned)
        invoice.refresh_from_db()
        self.assertEqual(invoice.total, 5000)
        self.assertEqual(invoice.invoice_items.get().returned_quantity, 0)
