"""
The money KPIs split by what the money settled (khaata engine plan, R8).

- A document payment counts by its type, as before.
- A person payment counts as Sales / Purchase money for the part the khaata
  settled onto documents, under Loans for the part that settled a loan, and
  as an Advance for the rest. It keeps its own date; only its bucket moves.
- Totals in and out never change.
"""
import datetime

from accounts.models import Transaction
from accounts.money import money_trend_rows, owed_to_suppliers, purchase_money, sales_money
from root.models import Supplier

from .tests_person_sides import PersonSidesFixture

DECEMBER = (datetime.date(2026, 12, 1), datetime.date(2026, 12, 31))


class MoneySplitTests(PersonSidesFixture):

    def test_the_plans_worked_example(self):
        # 1 Dec: 50,000 paid, no invoice yet. As of 4 Dec it is an advance.
        self.party_txn('payment_made', 50000, (2026, 12, 1))
        money = purchase_money(self.business.id, *DECEMBER)
        self.assertEqual((money.money, money.advances), (0, 50000))

        # 5 Dec: invoice 201 for 60,000. 10 Dec: 30,000 more.
        self.purchase('201', 60000, (2026, 12, 5))
        self.party_txn('payment_made', 30000, (2026, 12, 10))
        money = purchase_money(self.business.id, *DECEMBER)
        self.assertEqual((money.money, money.advances, money.loans), (60000, 20000, 0))

        body = self.client.get('/purchase-invoices/summary/', {
            'period': 'custom', 'date_from': '2026-12-01', 'date_to': '2026-12-31'}).json()
        self.assertEqual((body['payments_made'], body['advances_paid']), (60000, 20000))
        self.assertNotIn('loans_repaid', body)   # on the Book of Business now

    def test_money_that_settled_a_loan_counts_under_loans(self):
        self.loan('loan_received', 100000, self.jotun.person, day=(2026, 1, 15))
        self.purchase('INV-1', 50000, (2026, 2, 1))
        # Oldest first: the loan, then 20,000 of the invoice.
        self.party_txn('payment_made', 120000, (2026, 3, 1))
        loan = self.loan('loan_received', 10000, self.rafiq, day=(2026, 3, 2))
        self.loan('loan_repayment', 4000, self.rafiq, day=(2026, 3, 3), loan=loan)

        march = purchase_money(self.business.id, datetime.date(2026, 3, 1), datetime.date(2026, 3, 31))
        self.assertEqual((march.money, march.loans, march.advances), (20000, 104000, 0))

    def test_totals_out_never_move(self):
        invoice = self.purchase('INV-1', 50000, (2026, 2, 1))
        self.pay_invoice(invoice, 10000)
        self.party_txn('payment_made', 70000, (2026, 3, 1))
        loan = self.loan('loan_received', 10000, self.rafiq, day=(2026, 3, 2))
        self.loan('loan_repayment', 4000, self.rafiq, day=(2026, 3, 3), loan=loan)

        split = purchase_money(self.business.id)
        out = Transaction.objects.money_for_types(
            self.business.id, ['purchase_payment', 'payment_made', 'loan_repayment'])
        self.assertEqual(split.money + split.loans + split.advances, out)
        self.assertEqual((split.money, split.advances, split.loans), (50000, 30000, 4000))

    def test_sales_money_and_the_trend_leave_out_the_advance(self):
        self.sell(8000, day=(2026, 3, 1))
        self.party_txn('payment_received', 10000, (2026, 4, 1), party=self.ali)

        april = (datetime.date(2026, 4, 1), datetime.date(2026, 4, 30))
        money = sales_money(self.business.id, *april)
        self.assertEqual((money.money, money.advances, money.loans), (8000, 2000, 0))
        rows = money_trend_rows(self.business.id, 'receivable', *april)
        self.assertEqual(sum(amount for _, amount in rows), 8000)

    def test_a_later_bill_moves_an_advance_into_sales_in_its_own_period(self):
        self.party_txn('payment_received', 5000, (2026, 4, 1), party=self.ali)
        april = (datetime.date(2026, 4, 1), datetime.date(2026, 4, 30))
        self.assertEqual(sales_money(self.business.id, *april).advances, 5000)

        self.sell(5000, day=(2026, 5, 10))
        money = sales_money(self.business.id, *april)
        self.assertEqual((money.money, money.advances), (5000, 0))

    def test_a_person_payment_naming_nobody_is_an_advance(self):
        Transaction.objects.create(
            business=self.business, account=self.account, type='payment_received',
            amount=700, date=datetime.date(2026, 4, 1), status='C', payment_method='cash')
        money = sales_money(self.business.id, datetime.date(2026, 4, 1), datetime.date(2026, 4, 30))
        self.assertEqual((money.money, money.advances), (0, 700))

    def test_a_pending_payment_counts_nowhere(self):
        self.sell(8000, day=(2026, 3, 1))
        self.party_txn('payment_received', 3000, (2026, 4, 1), party=self.ali, status='PEN')
        money = sales_money(self.business.id)
        self.assertEqual((money.money, money.advances, money.loans), (0, 0, 0))


class OwedToSuppliersTests(PersonSidesFixture):
    """The Pending Purchase Payment card: what suppliers are owed, no loans."""

    def owed(self):
        body = self.client.get('/purchases-kpis/total-pending-payment/').json()
        self.assertEqual(body['total_payment'], round(owed_to_suppliers(self.business.id)))
        return body['total_payment']

    def test_invoices_and_the_opening_count_and_payments_take_them_down(self):
        self.opening(self.jotun.person, 'payable', 40000)
        self.purchase('INV-1', 10000, (2026, 2, 1))
        self.purchase('INV-D', 900, (2026, 2, 1), status='D')
        self.assertEqual(self.owed(), 50000)
        self.party_txn('payment_made', 45000, (2026, 3, 1))
        self.assertEqual(self.owed(), 5000)
        # Paid ahead: nothing is owed, and it is never below zero.
        self.party_txn('payment_made', 9000, (2026, 3, 2))
        self.assertEqual(self.owed(), 0)

    def test_a_debit_note_counts(self):
        self.party_txn('supplier_debit_note', 700, (2026, 2, 1))
        self.assertEqual(self.owed(), 700)

    def test_a_suppliers_loan_stays_out(self):
        self.purchase('INV-1', 10000, (2026, 2, 1))
        self.loan('loan_received', 100000, self.jotun.person, day=(2026, 2, 2))
        self.assertEqual(self.owed(), 10000)

    def test_only_people_with_a_supplier_role_count(self):
        self.opening(self.rafiq, 'payable', 700)
        self.opening(self.ali.person, 'payable', 5000)
        self.assertEqual(self.owed(), 0)
        # The role brings the opening in, and turning it off keeps it in:
        # the money is still owed.
        role = Supplier.objects.create(business=self.business, person=self.rafiq)
        self.assertEqual(self.owed(), 700)
        Supplier.objects.filter(pk=role.pk).update(is_active=False)
        self.assertEqual(self.owed(), 700)
