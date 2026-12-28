"""
Services, Phase I: workers, jobs and their rates, and the service invoices
a business receives - on the worker's khaata, paid like a purchase, and
adding their cost to the stock they were done on (Services plan, P1-P13).
Run through the API, as the screens use it.
"""
from datetime import date

from django.test import TestCase
from rest_framework.test import APIClient

from accounts.models import MoneyAccount, Transaction
from accounts.settlement import settle_person
from accounts.utils import daily_summary, profit_estimate, person_ledger
from inventory.models import InventoryCostEntry
from inventory.tests_costing import CostFixture
from root.models import BusinessConfig, Person, Unit, Worker

from .models import Job, ServicePurchaseInvoice, ServicePurchaseLine, WorkerRate


class ServicesFixture(CostFixture):

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        BusinessConfig.objects.filter(business=cls.business).update(services=True)
        cls.worker = Worker.objects.create(business=cls.business, name="Amir Polish Wala")
        cls.sq_ft = Unit.objects.create(name="Square feet", abv="sq ft")
        # Polish adds its cost to stock; Transport is a service expense.
        cls.polish = Job.objects.create(business=cls.business, name="Polish", unit=cls.sq_ft,
                                        adds_to_cost=True)
        cls.transport = Job.objects.create(business=cls.business, name="Transport")

    def service(self, day, lines, worker=None, number=None, tax=None, date_due=None):
        """worker=False sends none: the invoice is then a Draft."""
        worker = self.worker if worker is None else worker
        response = self.client.post("/service-purchase-invoices/", {
            "worker": worker.id if worker else None, "invoice_number": number,
            "date_issued": day, "date_due": date_due, "notes": "",
            "tax": tax or {"value": 0, "type": "percentage"}, "lines": lines,
        }, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()

    def pay(self, invoice_id, amount, day="2026-12-20"):
        response = self.client.post(f"/service-purchase-invoices/{invoice_id}/payments/", {
            "amount": amount, "date": day}, format="json")
        self.assertEqual(response.status_code, 201, response.content)

    def line(self, amount, job=None, stock=True, quantity=1, **extra):
        return {"job": (job or self.polish).id, "quantity": quantity,
                "rate": amount / quantity,
                "inventory_item": self.stock().id if stock else None, **extra}


class AccessTests(ServicesFixture):

    def test_services_is_off_until_switched_on(self):
        BusinessConfig.objects.filter(business=self.business).update(services=False)
        self.assertEqual(self.client.get("/jobs/").status_code, 403)
        BusinessConfig.objects.filter(business=self.business).update(services=True)
        self.assertEqual(self.client.get("/jobs/").status_code, 200)

    def test_new_businesses_have_it_off(self):
        self.assertFalse(BusinessConfig._meta.get_field("services").default)


class WorkerRoleTests(ServicesFixture):

    def test_a_person_created_as_a_worker(self):
        response = self.client.post("/people/", {
            "name": "Rashid Carpenter", "phone": "03007654321", "roles": ["worker"],
        }, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        person = Person.objects.get(name="Rashid Carpenter")
        self.assertTrue(Worker.objects.filter(person=person).exists())

        listed = self.client.get("/people/?role=worker").json()
        names = {row["name"] for row in (listed["results"] if isinstance(listed, dict) else listed)}
        self.assertEqual(names, {"Amir Polish Wala", "Rashid Carpenter"})

    def test_the_role_is_added_and_switched_off_like_the_others(self):
        person = Person.objects.create(business=self.business, name="Saleem")
        response = self.client.post(f"/people/{person.id}/roles/",
                                    {"role": "worker", "action": "add"}, format="json")
        self.assertIn(response.status_code, (200, 201), response.content)
        response = self.client.post(f"/people/{person.id}/roles/",
                                    {"role": "worker", "action": "deactivate"}, format="json")
        self.assertIn(response.status_code, (200, 201), response.content)
        self.assertFalse(Worker.objects.get(person=person).is_active)


class JobAndRateTests(ServicesFixture):

    def test_a_job_is_rated_by_a_unit_or_per_job(self):
        self.assertEqual(self.client.get(f"/jobs/{self.polish.id}/").json()["rated_by"], "Square feet")
        self.assertEqual(self.client.get(f"/jobs/{self.transport.id}/").json()["rated_by"], "Per job")

    def test_the_rate_on_a_day_is_the_latest_from_before_it(self):
        for rate, day in ((40, "2026-01-01"), (45, "2026-06-01")):
            response = self.client.post("/worker-rates/", {
                "job": self.polish.id, "worker": self.worker.id,
                "rate": rate, "effective_from": day}, format="json")
            self.assertEqual(response.status_code, 201, response.content)

        def rate_on(day):
            return self.client.get(
                f"/worker-rates/rate-on/?worker={self.worker.id}&job={self.polish.id}&date={day}"
            ).json()["rate"]

        self.assertIsNone(rate_on("2025-12-31"))
        self.assertEqual(rate_on("2026-05-31"), 40)
        self.assertEqual(rate_on("2026-06-01"), 45)

    def test_rates_are_never_edited(self):
        rate = WorkerRate.objects.create(business=self.business, job=self.polish,
                                         worker=self.worker, rate=40, effective_from=date(2026, 1, 1))
        response = self.client.put(f"/worker-rates/{rate.id}/", {"rate": 50}, format="json")
        self.assertEqual(response.status_code, 405)

    def test_a_job_on_no_invoice_is_deleted_with_its_rates(self):
        WorkerRate.objects.create(business=self.business, job=self.polish,
                                  worker=self.worker, rate=40, effective_from=date(2026, 1, 1))
        preview = self.client.get(f"/jobs/{self.polish.id}/delete-preview/").json()
        self.assertEqual((preview["rates"], preview["invoices"], preview["needs_name"]), (1, [], False))
        self.assertEqual(self.client.delete(f"/jobs/{self.polish.id}/").status_code, 204)
        self.assertFalse(Job.objects.filter(pk=self.polish.id).exists())
        self.assertFalse(WorkerRate.objects.exists())

    def test_a_job_on_an_invoice_needs_its_name(self):
        self.buy("2026-01-10", 1, 100)
        self.service("2026-01-11", [self.line(500)])
        response = self.client.delete(f"/jobs/{self.polish.id}/")
        self.assertEqual(response.status_code, 400)
        self.assertTrue(Job.objects.filter(pk=self.polish.id).exists())
        response = self.client.delete(f"/jobs/{self.polish.id}/", {"confirm_name": " polish "}, format="json")
        self.assertEqual(response.status_code, 204, response.content)
        self.assertFalse(Job.objects.filter(pk=self.polish.id).exists())

    def test_deleting_a_job_takes_its_lines_off_and_keeps_the_rest(self):
        self.buy("2026-12-01", 20, 20000)
        mixed = self.service("2026-12-08", [self.line(43000), self.line(5000, job=self.transport, stock=False)])
        only = self.service("2026-12-09", [self.line(1000)])
        self.pay(only["id"], 1000)
        self.assertEqual(self.stock().unit_cost, 22200)

        preview = self.client.get(f"/jobs/{self.polish.id}/delete-preview/").json()
        self.assertTrue(preview["needs_name"])
        self.assertEqual([(row["id"], row["lines"], row["amount"], row["becomes_draft"])
                          for row in preview["invoices"]],
                         [(mixed["id"], 1, 43000, False), (only["id"], 1, 1000, True)])
        self.assertEqual([(row["id"], row["cost_added"]) for row in preview["stock_rows"]],
                         [(self.stock().id, 44000)])

        response = self.client.delete(f"/jobs/{self.polish.id}/", {"confirm_name": "Polish"}, format="json")
        self.assertEqual(response.status_code, 204, response.content)

        kept = ServicePurchaseInvoice.objects.get(pk=mixed["id"])
        self.assertEqual((kept.status, kept.total, kept.lines.count()), ("C", 5000, 1))
        emptied = ServicePurchaseInvoice.objects.get(pk=only["id"])
        self.assertEqual((emptied.status, emptied.total, emptied.lines.count()), ("D", 0, 0))
        # Its payment stays.
        self.assertEqual(emptied.payment_receipts.count(), 1)
        # The cost the lines added is off the stock.
        self.assertEqual(self.stock().unit_cost, 20000)


class InvoiceTests(ServicesFixture):

    def test_totals_follow_the_lines(self):
        invoice = self.service("2026-03-01", [
            {"job": self.polish.id, "quantity": 100, "rate": 50,
             "discount": {"type": "percentage", "value": 10}, "inventory_item": None},
            {"job": self.transport.id, "quantity": 1, "rate": 2000,
             "tax": {"type": "amount", "value": 100}, "inventory_item": None},
        ], tax={"type": "percentage", "value": 10})
        # 4,500 + 2,000 = 6,500; line tax 100; invoice tax 650.
        self.assertEqual(invoice["sub_total"], 6500)
        self.assertEqual(invoice["total"], 7250)
        self.assertEqual(invoice["jobs"], "Polish, Transport")

    def test_the_worker_is_owed_it_on_their_khaata(self):
        self.service("2026-03-01", [self.line(43000, stock=False)])
        balance = settle_person(self.business.id, "payable", self.worker.person_id).balance
        self.assertEqual(round(balance), 43000)

    def test_a_draft_or_cancelled_invoice_is_owed_nowhere(self):
        invoice = self.service("2026-03-01", [self.line(5000, stock=False)], worker=False)
        self.assertEqual(invoice["status"], "D")
        self.assertEqual(invoice["lines"][0]["cost_status"], "not_counted")
        completed = self.service("2026-03-01", [self.line(5000, stock=False)])
        self.client.post(f"/service-purchase-invoices/{completed['id']}/cancel/")
        self.assertEqual(round(settle_person(
            self.business.id, "payable", self.worker.person_id).balance), 0)

    def test_the_status_follows_the_worker_and_the_jobs(self):
        self.assertEqual(self.service("2026-03-01", [], worker=False)["status"], "D")
        self.assertEqual(self.service("2026-03-01", [])["status"], "D")
        no_worker = self.service("2026-03-01", [self.line(500, stock=False)], worker=False)
        self.assertEqual(no_worker["status"], "D")
        payload = {"worker": self.worker.id, "date_issued": "2026-03-01",
                   "lines": [{**self.line(500, stock=False), "id": no_worker["lines"][0]["id"]}]}
        response = self.client.put(f"/service-purchase-invoices/{no_worker['id']}/", payload, format="json")
        self.assertEqual(response.json()["status"], "C")
        # The status is not written: one sent is ignored.
        payload["status"] = "D"
        response = self.client.put(f"/service-purchase-invoices/{no_worker['id']}/", payload, format="json")
        self.assertEqual(response.json()["status"], "C")

    def test_overdue_while_unpaid_past_its_due_date(self):
        late = self.service("2026-03-01", [self.line(500, stock=False)], date_due="2026-03-15")
        self.service("2026-03-01", [self.line(500, stock=False)])
        self.assertEqual(late["status"], "O")
        listed = self.client.get("/service-purchase-invoices/?status=O").json()
        self.assertEqual([row["id"] for row in listed], [late["id"]])
        self.assertEqual(len(self.client.get("/service-purchase-invoices/?status=C").json()), 1)
        self.pay(late["id"], 500)
        detail = self.client.get(f"/service-purchase-invoices/{late['id']}/").json()
        self.assertEqual(detail["status"], "C")

    def test_only_a_completed_invoice_takes_payments(self):
        draft = self.service("2026-12-08", [])
        response = self.client.post(f"/service-purchase-invoices/{draft['id']}/payments/", {
            "amount": 100, "date": "2026-12-08"}, format="json")
        self.assertEqual(response.status_code, 400, response.content)

    def test_a_paid_invoice_keeps_its_worker(self):
        invoice = self.service("2026-12-08", [self.line(500, stock=False)])
        self.pay(invoice["id"], 100)
        payload = {"worker": None, "date_issued": "2026-12-08",
                   "lines": [{**self.line(500, stock=False), "id": invoice["lines"][0]["id"]}]}
        response = self.client.put(f"/service-purchase-invoices/{invoice['id']}/", payload, format="json")
        self.assertEqual(response.status_code, 400, response.content)

    def test_cancel_and_reinstate(self):
        invoice = self.service("2026-12-08", [self.line(500, stock=False)])
        response = self.client.post(f"/service-purchase-invoices/{invoice['id']}/cancel/")
        self.assertEqual(response.json()["status"], "X")
        # It stays cancelled through an edit.
        payload = {"worker": self.worker.id, "date_issued": "2026-12-08",
                   "lines": [{**self.line(600, stock=False), "id": invoice["lines"][0]["id"]}]}
        response = self.client.put(f"/service-purchase-invoices/{invoice['id']}/", payload, format="json")
        self.assertEqual(response.json()["status"], "X")
        response = self.client.post(f"/service-purchase-invoices/{invoice['id']}/uncancel/")
        self.assertEqual(response.json()["status"], "C")

    def test_a_payment_on_it_is_money_paid_out(self):
        invoice = self.service("2026-03-01", [self.line(10000, stock=False)])
        response = self.client.post(f"/service-purchase-invoices/{invoice['id']}/payments/", {
            "amount": 4000, "date": "2026-03-02"}, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        txn = Transaction.objects.get(service_purchase_receipt__invoice_id=invoice["id"])
        self.assertEqual((txn.type, txn.amount, txn.date), ("service_purchase_payment", 4000, date(2026, 3, 2)))
        self.assertTrue(txn.is_source_linked)

        detail = self.client.get(f"/service-purchase-invoices/{invoice['id']}/").json()
        self.assertEqual((detail["amount_paid"], detail["payment_status"]), (4000, "PP"))
        self.assertEqual(round(settle_person(
            self.business.id, "payable", self.worker.person_id).balance), 6000)

        summary = daily_summary(self.business.id, date(2026, 3, 2))
        self.assertEqual(summary["money_out"]["service_payments"], 4000)

    def test_the_payments_dialog_reads_its_settlement(self):
        invoice = self.service("2026-03-01", [self.line(10000, stock=False)])
        self.client.post(f"/service-purchase-invoices/{invoice['id']}/payments/", {
            "amount": 4000, "date": "2026-03-02"}, format="json")
        body = self.client.get(f"/service-purchase-invoices/{invoice['id']}/settlement/").json()
        self.assertEqual((body["total"], body["paid"], body["still_owed"], body["room"], body["refunds"]),
                         (10000, 4000, 6000, 6000, []))

    def test_it_cannot_be_paid_more_than_it_comes_to(self):
        invoice = self.service("2026-03-01", [self.line(1000, stock=False)])
        response = self.client.post(f"/service-purchase-invoices/{invoice['id']}/payments/", {
            "amount": 1500, "date": "2026-03-02"}, format="json")
        self.assertEqual(response.status_code, 400)

    def test_a_payment_made_on_account_settles_it(self):
        invoice = self.service("2026-03-01", [self.line(3000, stock=False)])
        response = self.client.post("/transactions/record-payment/", {
            "person": self.worker.person_id, "direction": "out", "amount": 3000,
            "items": [], "date": "2026-03-05",
            "account": MoneyAccount.objects.get_default_account(self.business.id).id,
            "payment_method": "cash"}, format="json")
        self.assertIn(response.status_code, (200, 201), response.content)
        detail = self.client.get(f"/service-purchase-invoices/{invoice['id']}/").json()
        self.assertEqual(detail["payment_status"], "P")

    def test_the_ledger_shows_it(self):
        self.service("2026-03-01", [self.line(3000, stock=False)], number="AP-7")
        rows = person_ledger(self.business.id, self.worker.person)
        rows = rows["rows"] if isinstance(rows, dict) else rows
        self.assertTrue(any(row.get("description") == "Service invoice"
                            and row.get("reference") == "AP-7" for row in rows))

    def test_it_is_not_a_purchase(self):
        self.service("2026-03-01", [self.line(3000, stock=False)])
        summary = self.client.get("/purchase-invoices/summary/").json()
        self.assertEqual(summary["purchases_invoiced"], 0)

    def test_an_inactive_worker_gets_no_new_invoices(self):
        Worker.objects.filter(pk=self.worker.pk).update(is_active=False)
        response = self.client.post("/service-purchase-invoices/", {
            "worker": self.worker.id, "date_issued": "2026-03-01",
            "lines": [self.line(100, stock=False)]}, format="json")
        self.assertEqual(response.status_code, 400)


class CostTests(ServicesFixture):
    """The polish bill (Services plan, P2): 20 tables at 20,000, 43,000 to
    polish them -> 22,150 each."""

    def test_the_cost_is_spread_over_the_stock(self):
        self.buy("2026-12-01", 20, 20000)
        invoice = self.service("2026-12-08", [self.line(43000)], number="POL-1")
        self.assertEqual(self.stock().unit_cost, 22150)

        entry = InventoryCostEntry.objects.get(inventory_item=self.stock(), entry_type="service")
        self.assertEqual((entry.quantity, entry.unit_cost, entry.previous_cost, entry.average_after,
                          entry.quantity_after, entry.reference, entry.source_id),
                         (0, 43000, 20000, 22150, 20, "POL-1", invoice["id"]))
        line = invoice["lines"][0]
        self.assertEqual((line["cost_added"], line["cost_status"]), (43000, "added"))

    def test_more_than_is_in_stock_still_adds_it_all(self):
        self.buy("2026-12-01", 20, 20000)
        self.service("2026-12-08", [self.line(43000, quantity=25)])
        self.assertEqual(self.stock().unit_cost, 22150)

    def test_nothing_in_stock_means_it_is_not_applied(self):
        # The tables come in after the polish bill's date.
        self.buy("2026-12-20", 20, 20000)
        invoice = self.service("2026-12-08", [self.line(43000)])
        line = invoice["lines"][0]
        self.assertEqual((line["cost_added"], line["cost_status"]), (None, "not_applied"))
        self.assertEqual(self.stock().unit_cost, 20000)
        self.assertEqual(round(settle_person(
            self.business.id, "payable", self.worker.person_id).balance), 43000)

    def test_a_sale_the_same_day_takes_the_new_cost(self):
        self.buy("2026-12-01", 20, 20000)
        self.service("2026-12-08", [self.line(43000)])
        sale = self.sell("2026-12-08", 2)
        self.assertEqual(self.sale_cost(sale), 22150)

    def test_a_sale_before_it_keeps_the_old_cost(self):
        self.buy("2026-12-01", 20, 20000)
        sale = self.sell("2026-12-05", 10)
        self.service("2026-12-08", [self.line(43000)])
        self.assertEqual(self.sale_cost(sale), 20000)
        # 10 left: 10 x 20,000 + 43,000 over 10.
        self.assertEqual(self.stock().unit_cost, 24300)

    def test_the_invoice_tax_is_part_of_the_cost(self):
        self.buy("2026-12-01", 10, 1000)
        self.service("2026-12-08", [self.line(1000)], tax={"type": "percentage", "value": 10})
        self.assertEqual(self.stock().unit_cost, 1110)

    def test_draft_completed_cancelled(self):
        self.buy("2026-12-01", 20, 20000)
        invoice = self.service("2026-12-08", [self.line(43000)], worker=False)
        self.assertEqual(self.stock().unit_cost, 20000)

        payload = {"worker": self.worker.id, "date_issued": "2026-12-08",
                   "lines": [{**self.line(43000), "id": invoice["lines"][0]["id"]}]}
        response = self.client.put(f"/service-purchase-invoices/{invoice['id']}/", payload, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.stock().unit_cost, 22150)

        self.client.post(f"/service-purchase-invoices/{invoice['id']}/cancel/")
        self.assertEqual(self.stock().unit_cost, 20000)
        self.assertFalse(InventoryCostEntry.objects.filter(entry_type="service").exists())

        self.client.post(f"/service-purchase-invoices/{invoice['id']}/uncancel/")
        self.assertEqual(self.stock().unit_cost, 22150)

    def test_only_a_job_that_adds_to_stock_takes_a_stock_row(self):
        self.buy("2026-12-01", 20, 20000)
        response = self.client.post("/service-purchase-invoices/", {
            "worker": self.worker.id, "date_issued": "2026-12-08",
            "lines": [self.line(500, job=self.transport)]}, format="json")
        self.assertEqual(response.status_code, 400, response.content)

    def test_a_required_stock_row(self):
        self.buy("2026-12-01", 20, 20000)
        Job.objects.filter(pk=self.polish.pk).update(stock_row_required=True)
        response = self.client.post("/service-purchase-invoices/", {
            "worker": self.worker.id, "date_issued": "2026-12-08",
            "lines": [self.line(500, stock=False)]}, format="json")
        self.assertEqual(response.status_code, 400, response.content)
        self.service("2026-12-08", [self.line(500)])

    def test_turning_it_off_leaves_the_lines_entered(self):
        self.buy("2026-12-01", 20, 20000)
        invoice = self.service("2026-12-08", [self.line(43000)])
        Job.objects.filter(pk=self.polish.pk).update(adds_to_cost=False)
        payload = {"worker": self.worker.id, "date_issued": "2026-12-08",
                   "lines": [{**self.line(43000), "id": invoice["lines"][0]["id"]}]}
        response = self.client.put(f"/service-purchase-invoices/{invoice['id']}/", payload, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.stock().unit_cost, 22150)
        # A new line of it is no longer given one.
        payload["lines"].append(self.line(100))
        response = self.client.put(f"/service-purchase-invoices/{invoice['id']}/", payload, format="json")
        self.assertEqual(response.status_code, 400, response.content)

    def test_required_needs_the_job_to_add_to_stock(self):
        response = self.client.post("/jobs/", {"name": "Carpentry", "stock_row_required": True},
                                    format="json")
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(Job.objects.get(name="Carpentry").stock_row_required, False)

    def test_moving_the_line_to_another_stock_row(self):
        self.buy("2026-12-01", 20, 20000)
        self.buy("2026-12-01", 10, 500, product=self.other)
        invoice = self.service("2026-12-08", [self.line(43000)])
        line = {**self.line(1000), "id": invoice["lines"][0]["id"],
                "inventory_item": self.stock(self.other).id}
        response = self.client.put(f"/service-purchase-invoices/{invoice['id']}/", {
            "worker": self.worker.id, "date_issued": "2026-12-08", "lines": [line]}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.stock().unit_cost, 20000)
        self.assertEqual(self.stock(self.other).unit_cost, 600)

    def test_deleting_the_invoice_takes_the_cost_off(self):
        self.buy("2026-12-01", 20, 20000)
        invoice = self.service("2026-12-08", [self.line(43000)])
        self.assertEqual(self.client.delete(f"/service-purchase-invoices/{invoice['id']}/").status_code, 204)
        self.assertEqual(self.stock().unit_cost, 20000)
        self.assertFalse(ServicePurchaseLine.objects.exists())

    def test_the_delete_preview_names_the_stock_rows(self):
        self.buy("2026-12-01", 20, 20000)
        invoice = self.service("2026-12-08", [self.line(43000)])
        body = self.client.post("/service-purchase-invoices/delete-preview/",
                                {"invoice_ids": [invoice["id"]]}, format="json").json()
        self.assertEqual([(row["id"], row["cost_added"]) for row in body["stock_rows"]],
                         [(self.stock().id, 43000)])

    def test_the_preview(self):
        self.buy("2026-12-01", 20, 20000)
        preview = self.client.get(
            f"/service-purchase-invoices/cost-preview/?inventory_item={self.stock().id}"
            f"&date=2026-12-08&amount=43000").json()
        self.assertEqual((preview["in_stock"], preview["average_before"], preview["average_after"],
                          preview["applies"]), (20, 20000, 22150, True))
        # Nothing saved by asking.
        self.assertEqual(self.stock().unit_cost, 20000)

        empty = self.client.get(
            f"/service-purchase-invoices/cost-preview/?inventory_item={self.stock().id}"
            f"&date=2026-11-08&amount=43000").json()
        self.assertFalse(empty["applies"])

    def test_the_preview_of_a_saved_invoice_leaves_itself_out(self):
        self.buy("2026-12-01", 20, 20000)
        invoice = self.service("2026-12-08", [self.line(43000)])
        preview = self.client.get(
            f"/service-purchase-invoices/cost-preview/?inventory_item={self.stock().id}"
            f"&date=2026-12-08&amount=43000&invoice={invoice['id']}").json()
        self.assertEqual((preview["average_before"], preview["average_after"]), (20000, 22150))

    def test_the_stock_history_links_to_the_invoice(self):
        self.buy("2026-12-01", 20, 20000)
        invoice = self.service("2026-12-08", [self.line(43000)])
        item = self.stock()
        response = self.client.get(f"/inventory/{item.inventory_id}/items/{item.id}/cost-history/")
        self.assertEqual(response.status_code, 200, response.content)
        service = [row for row in response.json()["results"] if row["type"] == "service"]
        self.assertEqual((service[0]["label"], service[0]["source_id"]), ("Cost added", invoice["id"]))


class ProfitTests(ServicesFixture):

    def test_a_line_with_no_stock_comes_off_profit(self):
        self.service("2026-12-08", [self.line(2000, job=self.transport, stock=False)])
        profit = profit_estimate(self.business.id, date(2026, 12, 1), date(2026, 12, 31))
        self.assertEqual((profit["service_expenses"], profit["profit"]), (2000, -2000))

    def test_a_line_on_stock_reaches_profit_through_what_is_sold(self):
        self.buy("2026-12-01", 20, 20000)
        self.service("2026-12-08", [self.line(43000)])
        self.sell("2026-12-09", 1, price=30000)
        profit = profit_estimate(self.business.id, date(2026, 12, 1), date(2026, 12, 31))
        self.assertEqual(profit["service_expenses"], 0)
        self.assertEqual(profit["cost_of_goods_sold"], 22150)
