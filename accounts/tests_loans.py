"""
People, Phase 4: loans with a person, set-offs, and the khaata by side.

Anyone can lend or borrow, whatever their roles (register #28). A loan taken
sits on Payable, a loan given on Receivable, in the same khaata as that
side's invoices (#3, #19). A repayment may name its loan (R18, #21). A
set-off settles both sides of one person by the same amount and moves no
money (#20, R25-R28). The khaata shows one side, or both with a running
balance each (#25).
"""
import datetime

from django.test import TestCase
from rest_framework.test import APIClient

from root.models import BusinessConfig, City, Customer, Person, Supplier
from root.people import side_balances
from sales.models import PurchaseInvoice

from .models import MoneyAccount, PartyPayment, Transaction
from .settlement import settle, settle_person
from .tests_settlement import KhaataFixtures, noon
from .utils import (
    customer_balance, daily_summary, payables, person_ledger, receivables,
    supplier_balance,
)


class LoanFixture(KhaataFixtures, TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.city = City.objects.create(name='Lahore', postal_code='54000')
        cls.make_business('loans@example.com')
        BusinessConfig.objects.create(business=cls.business, accounting=True)
        cls.account = MoneyAccount.objects.get_default_account(cls.business.id)
        cls.jotun = Supplier.objects.create(business=cls.business, name='Jotun')
        cls.ali = Customer.objects.create(business=cls.business, name='Ali Traders', city=cls.city)
        cls.rafiq = Person.objects.create(business=cls.business, name='Rafiq Ahmed')

    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def loan(self, txn_type, amount, person, day=(2026, 1, 10), loan=None, status='C'):
        body = {'type': txn_type, 'amount': amount, 'date': datetime.date(*day).isoformat(),
                'account': self.account.id, 'payment_method': 'cash', 'person': person.id}
        if loan is not None:
            body['loan'] = loan.id
        if status == 'PEN':
            body.update(payment_method='cheque', cheque_number='9')
        response = self.client.post('/transactions/', body, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        return Transaction.objects.get(pk=response.json()['id'])

    def sides(self, person):
        return side_balances(self.business.id, [person.id]).get(person.id, {'receivable': 0, 'payable': 0})


class LoanKhaataTests(LoanFixture):

    def test_a_lender_with_no_role_is_on_payables(self):
        self.loan('loan_received', 500000, self.rafiq)
        self.assertEqual(self.sides(self.rafiq), {'receivable': 0, 'payable': 500000})
        rows = [row for row in payables(self.business.id)['parties'] if row['person_id'] == self.rafiq.id]
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]['id'], rows[0]['balance']), (None, 500000))
        khaata = settle(self.business.id, 'payable', [self.rafiq.id])[self.rafiq.id]
        self.assertEqual(khaata.balance, 500000)

    def test_a_supplier_who_lends_has_one_payable_side(self):
        self.purchase('INV-1', 50000, (2026, 2, 1))
        self.loan('loan_received', 100000, self.jotun.person, day=(2026, 1, 15))
        self.assertEqual(self.khaata().balance, 150000)
        self.assertEqual(supplier_balance(self.jotun, self.business.id), 150000)
        # An unnamed payment settles the oldest first: the loan, then the invoice.
        self.party_txn('payment_made', 120000, (2026, 3, 1))
        khaata = self.khaata()
        self.assertEqual(khaata.balance, 30000)
        loan = Transaction.objects.get(type='loan_received')
        self.assertEqual(khaata.loan_status(loan.id)['status'], 'settled')
        self.assertEqual(self.status_of(PurchaseInvoice.objects.get(invoice_number='INV-1')), 'PP')

    def test_a_loan_given_sits_on_receivable_and_ages(self):
        given = self.loan('loan_given', 40000, self.ali.person, day=(2026, 1, 5))
        self.loan('loan_recovered', 15000, self.ali.person, day=(2026, 2, 5), loan=given)
        self.assertEqual(customer_balance(self.ali, self.business.id), 25000)
        self.assertEqual(self.sides(self.ali.person), {'receivable': 25000, 'payable': 0})
        aging = settle_person(self.business.id, 'receivable', self.ali.person_id).aging(today=datetime.date(2026, 6, 1))
        self.assertEqual(aging['days_over_60'], 25000)

    def test_a_named_repayment_goes_to_its_loan_first(self):
        self.purchase('INV-OLD', 80000, (2026, 1, 2))
        loan = self.loan('loan_received', 100000, self.jotun.person, day=(2026, 2, 1))
        self.loan('loan_repayment', 60000, self.jotun.person, day=(2026, 3, 1), loan=loan)
        khaata = self.khaata()
        self.assertEqual(khaata.balance, 120000)
        self.assertEqual(khaata.loan_status(loan.id),
                         {'amount': 100000, 'repaid': 60000, 'remaining': 40000, 'status': 'part'})
        # The older invoice was not touched.
        self.assertEqual(self.status_of(PurchaseInvoice.objects.get(invoice_number='INV-OLD')), 'PEN')
        self.assertEqual(supplier_balance(self.jotun, self.business.id), 120000)

    def test_money_beyond_the_loan_goes_on_the_khaata_as_a_payment_made(self):
        # K3: a repayment naming the loan takes at most the loan; the rest is
        # a Payment Made, which the khaata settles onto the next debt.
        self.purchase('INV-2', 30000, (2026, 4, 1))
        loan = self.loan('loan_received', 50000, self.jotun.person, day=(2026, 1, 1))
        self.loan('loan_repayment', 50000, self.jotun.person, day=(2026, 3, 1), loan=loan)
        self.party_txn('payment_made', 20000, (2026, 3, 1))
        khaata = self.khaata()
        self.assertEqual(khaata.loan_status(loan.id)['status'], 'settled')
        self.assertEqual(khaata.balance, 10000)   # 30,000 owed less the 20,000 extra
        self.assertEqual(self.status_of(PurchaseInvoice.objects.get(invoice_number='INV-2')), 'PP')

    def test_a_pending_repayment_cheque_changes_nothing_until_it_clears(self):
        loan = self.loan('loan_received', 50000, self.rafiq)
        self.loan('loan_repayment', 20000, self.rafiq, loan=loan, status='PEN')
        self.assertEqual(self.sides(self.rafiq)['payable'], 50000)

    def test_loans_stay_out_of_income_and_profit_but_have_their_own_line(self):
        self.loan('loan_received', 500000, self.rafiq, day=(2026, 5, 10))
        self.loan('loan_given', 20000, self.ali.person, day=(2026, 5, 10))
        summary = daily_summary(self.business.id, datetime.date(2026, 5, 10))
        self.assertEqual(summary['money_in']['loans'], 500000)
        self.assertEqual(summary['money_in']['other_income'], 0)
        self.assertEqual(summary['money_out']['loans'], 20000)
        for side in ('money_in', 'money_out'):
            lines = {k: v for k, v in summary[side].items() if k != 'total'}
            self.assertEqual(sum(lines.values()), summary[side]['total'], side)
        self.assertEqual(summary['profit']['profit'], 0)


class LoanValidationTests(LoanFixture):

    def post(self, **body):
        base = {'amount': 1000, 'date': '2026-01-01', 'account': self.account.id,
                'payment_method': 'cash'}
        return self.client.post('/transactions/', {**base, **body}, format='json')

    def test_a_loan_names_a_person_not_a_role(self):
        response = self.post(type='loan_given', customer=self.ali.id)
        self.assertEqual(response.status_code, 400)
        self.assertIn('person', response.json())

    def test_an_old_style_loan_without_a_person_is_still_accepted(self):
        response = self.post(type='loan_received')
        self.assertEqual(response.status_code, 201, response.content)
        self.assertFalse(PartyPayment.objects.filter(transaction_id=response.json()['id']).exists())

    def test_a_repayment_must_name_a_loan_of_its_kind_and_person(self):
        given = self.loan('loan_given', 5000, self.ali.person)
        received = self.loan('loan_received', 5000, self.rafiq)
        wrong_kind = self.post(type='loan_repayment', person=self.ali.person.id, loan=given.id)
        self.assertEqual(wrong_kind.status_code, 400)
        wrong_person = self.post(type='loan_repayment', person=self.ali.person.id, loan=received.id)
        self.assertEqual(wrong_person.status_code, 400)
        right = self.post(type='loan_repayment', person=self.rafiq.id, loan=received.id,
                          date='2026-02-01')
        self.assertEqual(right.status_code, 201, right.content)

    def test_a_set_off_cannot_be_entered_as_a_plain_transaction(self):
        response = self.post(type='set_off_payable', person=self.rafiq.id)
        self.assertEqual(response.status_code, 400)


class RecordPaymentLoanTests(LoanFixture):

    def test_a_ticked_loan_gets_a_repayment_that_names_it(self):
        self.purchase('INV-9', 40000, (2026, 1, 1))
        loan = self.loan('loan_received', 60000, self.jotun.person, day=(2026, 2, 1))
        items = self.client.get(f'/accounting-kpis/settleable-items/?supplier_id={self.jotun.id}').json()['items']
        self.assertIn(('loan', loan.id, 60000), [(i['kind'], i['id'], i['room']) for i in items])

        response = self.client.post('/transactions/record-payment/', {
            'supplier': self.jotun.id, 'amount': 70000,
            'items': [{'kind': 'loan', 'id': loan.id}],
            'account': self.account.id, 'date': '2026-06-01', 'payment_method': 'cash',
        }, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        types = sorted(row['type'] for row in response.json())
        self.assertEqual(types, ['loan_repayment', 'payment_made'])
        repayment = Transaction.objects.get(type='loan_repayment')
        self.assertEqual((repayment.amount, repayment.party_payment.loan_id), (60000, loan.id))
        khaata = self.khaata()
        self.assertEqual(khaata.loan_status(loan.id)['status'], 'settled')
        self.assertEqual(khaata.balance, 30000)


class SetOffTests(LoanFixture):

    def setUp(self):
        super().setUp()
        # Ali buys from the business and sells to it.
        self.ali_supplier = Supplier.objects.create(business=self.business, person=self.ali.person)
        self.sale = self.sell(30000)
        self.purchase('PI-0318', 50000, (2026, 3, 5), supplier=self.ali_supplier)

    def sell(self, total):
        from sales.models import SalesInvoice
        return SalesInvoice.objects.create(
            business=self.business, customer=self.ali, created_by=self.user,
            invoice_number='SI-1042', total=total, sub_total=total, status='C',
            tax={'value': 0, 'type': 'percentage'}, discount={'value': 0, 'type': 'amount'},
            date_issued=noon(2026, 3, 1))

    def set_off(self, amount, person=None):
        return self.client.post('/transactions/set-off/', {
            'person_id': (person or self.ali.person).id, 'amount': amount, 'date': '2026-04-01',
        }, format='json')

    def test_a_set_off_settles_both_sides_and_moves_no_money(self):
        before = MoneyAccount.objects.filter(pk=self.account.pk).with_balance().get().balance_value
        response = self.set_off(30000)
        self.assertEqual(response.status_code, 201, response.content)
        body = response.json()
        self.assertTrue(body['reference'].startswith('SO-20260401-'))
        self.assertEqual(self.sides(self.ali.person), {'receivable': 0, 'payable': 20000})
        halves = Transaction.objects.filter(type__in=Transaction.SET_OFF_TYPES)
        self.assertEqual(halves.count(), 2)
        self.assertTrue(all(t.account_id is None and t.direction == 'none' for t in halves))
        after = MoneyAccount.objects.filter(pk=self.account.pk).with_balance().get().balance_value
        self.assertEqual(before, after)
        self.assertEqual(self.status_of(self.sale), 'P')

    def test_a_set_off_is_at_most_the_smaller_side(self):
        response = self.set_off(30001)
        self.assertEqual(response.status_code, 400)
        self.assertIn('30,000', response.json()['detail'])

    def test_a_set_off_needs_both_sides(self):
        self.loan('loan_received', 5000, self.rafiq)
        self.assertEqual(self.set_off(1000, person=self.rafiq).status_code, 400)

    def test_editing_and_deleting_move_both_halves(self):
        group = self.set_off(10000).json()['group']
        edited = self.client.patch(f'/transactions/set-off/{group}/', {'amount': 30000}, format='json')
        self.assertEqual(edited.status_code, 200, edited.content)
        self.assertEqual(set(Transaction.objects.filter(payment_group=group).values_list('amount', flat=True)),
                         {30000})
        self.assertEqual(self.client.delete(f'/transactions/set-off/{group}/').status_code, 200)
        self.assertFalse(Transaction.objects.filter(payment_group=group).exists())
        self.assertEqual(self.sides(self.ali.person), {'receivable': 30000, 'payable': 50000})

    def test_the_khaata_shows_both_sides_with_a_balance_each(self):
        self.set_off(30000)
        both = person_ledger(self.business.id, self.ali.person, 'both')
        self.assertEqual(both['closing_balance'], {'receivable': 0, 'payable': 20000})
        set_off_rows = [row for row in both['rows'] if row['description'] == 'Set-off']
        self.assertEqual({row['side'] for row in set_off_rows}, {'receivable', 'payable'})
        last = both['rows'][-1]
        self.assertIn('receivable_balance', last)
        self.assertIn('payable_balance', last)
        one = person_ledger(self.business.id, self.ali.person, 'payable')
        self.assertEqual(one['closing_balance'], 20000)
        self.assertTrue(all('side' not in row for row in one['rows']))

    def test_the_khaata_endpoint_takes_a_person_and_side(self):
        response = self.client.get(
            f'/accounting-kpis/party-ledger/?person_id={self.ali.person.id}&side=receivable')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['party_ledger']['closing_balance'], 30000)

    def test_deleting_the_person_takes_the_set_off_and_loans_too(self):
        self.set_off(10000)
        self.loan('loan_given', 5000, self.ali.person)
        preview = self.client.get(f'/people/{self.ali.person.id}/delete-preview/').json()
        counted = {row['model']: row['count'] for row in preview['deleted']}
        self.assertEqual(counted['accounts.transaction'], 3)   # two halves and the loan
        response = self.client.delete(f'/people/{self.ali.person.id}/',
                                      {'confirm_name': 'Ali Traders'}, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(Transaction.objects.filter(type__in=['loan_given', *Transaction.SET_OFF_TYPES]).exists())


class ReceivablesWithLoansTests(LoanFixture):

    def test_receivables_and_payables_include_people_with_loans_only(self):
        borrower = Person.objects.create(business=self.business, name='Kamran Iqbal')
        self.loan('loan_given', 20000, borrower)
        self.loan('loan_received', 100000, self.rafiq)
        owed = {row['person_id']: row['balance'] for row in receivables(self.business.id)['parties']}
        owing = {row['person_id']: row['balance'] for row in payables(self.business.id)['parties']}
        self.assertEqual(owed[borrower.id], 20000)
        self.assertEqual(owing[self.rafiq.id], 100000)


class LoanRuleTests(LoanFixture):
    """The owner's loan rules of 13 Dec 2026 (register K2-K8b; accounts/loans.py)."""

    def recover(self, amount, loan=None, day='2026-02-01', person=None, **extra):
        body = {'type': 'loan_recovered', 'amount': amount, 'date': day,
                'account': self.account.id, 'payment_method': 'cash',
                'person': (person or self.ali.person).id, **extra}
        if loan is not None:
            body['loan'] = loan.id
        return self.client.post('/transactions/', body, format='json')

    def edit(self, txn, **changes):
        return self.client.patch(f'/transactions/{txn.id}/', changes, format='json')

    def given(self, amount=10000, day=(2026, 1, 10)):
        return self.loan('loan_given', amount, self.ali.person, day=day)

    # K2
    def test_a_recovery_must_name_its_loan(self):
        self.given()
        response = self.recover(1000)
        self.assertEqual(response.status_code, 400)
        self.assertIn('Payment Received', response.json()['loan'][0])

    def test_editing_a_recovery_without_sending_the_loan_keeps_it(self):
        loan = self.given()
        recovery = Transaction.objects.get(pk=self.recover(4000, loan).json()['id'])
        self.assertEqual(self.edit(recovery, notes='cash at shop').status_code, 200)
        recovery.refresh_from_db()
        self.assertEqual(recovery.party_payment.loan_id, loan.id)

    # K3
    def test_a_recovery_is_capped_at_what_the_loan_has_left(self):
        loan = self.given(10000)
        self.assertEqual(self.recover(6000, loan).status_code, 201)
        response = self.recover(4001, loan)
        self.assertEqual(response.status_code, 400)
        self.assertIn('4,000', response.json()['amount'][0])
        self.assertIn('Payment Received', response.json()['amount'][0])
        self.assertEqual(self.recover(4000, loan).status_code, 201)

    def test_a_pending_recovery_holds_its_share_and_a_bounced_one_frees_it(self):
        loan = self.given(10000)
        pending = self.recover(7000, loan, payment_method='cheque', cheque_number='77')
        self.assertEqual(pending.status_code, 201, pending.content)
        self.assertEqual(self.recover(3001, loan).status_code, 400)
        Transaction.objects.filter(pk=pending.json()['id']).update(status='B')
        self.assertEqual(self.recover(10000, loan).status_code, 201)

    def test_a_recovery_edited_counts_without_its_own_amount(self):
        loan = self.given(10000)
        recovery = Transaction.objects.get(pk=self.recover(6000, loan).json()['id'])
        self.assertEqual(self.edit(recovery, amount=10000).status_code, 200)
        response = self.edit(recovery, amount=10001)
        self.assertEqual(response.status_code, 400)
        self.assertIn('amount', response.json())

    def test_a_loan_the_khaata_paid_down_can_still_be_recovered_by_name(self):
        loan = self.given(10000)
        self.party_txn('payment_received', 10000, (2026, 1, 20), party=self.ali)
        self.assertEqual(settle_person(self.business.id, 'receivable', self.ali.person_id)
                         .loan_status(loan.id)['status'], 'settled')
        items = self.client.get(
            f'/accounting-kpis/settleable-items/?customer_id={self.ali.id}').json()['items']
        row = next(i for i in items if i['kind'] == 'loan')
        self.assertEqual((row['room'], row['owed'], row['covered']), (10000, 0, 10000))
        self.assertEqual(self.recover(10000, loan).status_code, 201)
        # The recovery pays the loan; the Payment Received is an advance again.
        self.assertEqual(self.sides(self.ali.person), {'receivable': 0, 'payable': 10000})

    # K4
    def test_a_recovery_cannot_be_dated_before_its_loan(self):
        loan = self.given(day=(2026, 1, 10))
        response = self.recover(1000, loan, day='2026-01-09')
        self.assertEqual(response.status_code, 400)
        self.assertIn('10 Jan 2026', response.json()['date'][0])
        self.assertEqual(self.recover(1000, loan, day='2026-01-10').status_code, 201)

    def test_a_loan_cannot_be_moved_after_its_first_recovery(self):
        loan = self.given(day=(2026, 1, 10))
        self.recover(1000, loan, day='2026-01-15')
        response = self.edit(loan, date='2026-01-16')
        self.assertEqual(response.status_code, 400)
        self.assertIn('15 Jan 2026', response.json()['date'][0])
        self.assertEqual(self.edit(loan, date='2026-01-15').status_code, 200)

    def test_a_recovery_in_record_payment_cannot_come_before_the_loan(self):
        loan = self.given(day=(2026, 3, 1))
        response = self.client.post('/transactions/record-payment/', {
            'customer': self.ali.id, 'amount': 1000,
            'items': [{'kind': 'loan', 'id': loan.id}],
            'account': self.account.id, 'date': '2026-02-01', 'payment_method': 'cash',
        }, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Transaction.objects.filter(type='loan_recovered').exists())

    # K5
    def test_a_loan_cannot_be_edited_below_what_was_recovered(self):
        loan = self.given(10000)
        self.recover(6000, loan)
        response = self.edit(loan, amount=5999)
        self.assertEqual(response.status_code, 400)
        self.assertIn('6,000', response.json()['amount'][0])
        self.assertEqual(self.edit(loan, amount=6000).status_code, 200)

    # K6
    def test_deleting_a_loan_deletes_its_recoveries(self):
        loan = self.given(10000)
        keep = self.given(5000)
        self.recover(3000, loan)
        self.recover(2000, keep)
        self.assertEqual(self.client.delete(f'/transactions/{loan.id}/').status_code, 200)
        left = Transaction.objects.filter(type='loan_recovered')
        self.assertEqual([t.party_payment.loan_id for t in left], [keep.id])

    def test_bulk_deleting_a_loan_deletes_its_recoveries(self):
        loan = self.given(10000)
        self.recover(3000, loan)
        self.recover(1000, loan, day='2026-02-02')
        response = self.client.post('/transactions/bulk-delete/',
                                    {'transaction_ids': [loan.id]}, format='json')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['deleted'], 3)
        self.assertFalse(Transaction.objects.filter(type__in=['loan_given', 'loan_recovered']).exists())

    # K7
    def test_the_delete_preview_names_the_loans_and_what_goes_with_them(self):
        given = self.loan('loan_given', 50000, self.rafiq)
        first = self.loan('loan_recovered', 10000, self.rafiq, day=(2026, 2, 1), loan=given)
        second = self.loan('loan_recovered', 5000, self.rafiq, day=(2026, 3, 1), loan=given)
        alone = self.loan('loan_received', 7000, self.rafiq)
        note = self.party_txn('payment_made', 900, (2026, 3, 2))
        self.loan('payment_received', 2000, self.rafiq, day=(2026, 3, 5))   # on account

        body = self.client.post('/transactions/delete-preview/', {
            'transaction_ids': [given.id, first.id, alone.id, note.id]}, format='json').json()
        found = {loan['id']: loan for loan in body['loans']}
        self.assertEqual(set(found), {given.id, alone.id})
        self.assertEqual((found[given.id]['person'], found[given.id]['amount']), ('Rafiq Ahmed', 50000))
        self.assertEqual([(row['id'], row['type'], row['amount']) for row in found[given.id]['repayments']],
                         [(first.id, 'loan_recovered', 10000), (second.id, 'loan_recovered', 5000)])
        self.assertEqual(found[alone.id]['repayments'], [])
        # What ordinary payments paid off it; those stay.
        self.assertEqual((found[given.id]['on_account'], found[alone.id]['on_account']), (2000, 0))
        self.assertEqual(body['others'], 1)
        self.assertEqual(Transaction.objects.count(), 6)

    def test_a_recovery_alone_previews_no_loan(self):
        given = self.loan('loan_given', 50000, self.rafiq)
        recovery = self.loan('loan_recovered', 10000, self.rafiq, day=(2026, 2, 1), loan=given)
        body = self.client.post('/transactions/delete-preview/', {
            'transaction_ids': [recovery.id]}, format='json').json()
        self.assertEqual(body, {'loans': [], 'others': 1})

    def test_the_book_shows_loans_and_what_was_paid_back(self):
        given = self.loan('loan_given', 50000, self.rafiq, day=(2026, 4, 1))
        self.loan('loan_recovered', 10000, self.rafiq, day=(2026, 4, 2), loan=given)
        # On account: the khaata settles 15,000 of the loan with it.
        self.loan('payment_received', 15000, self.rafiq, day=(2026, 4, 3))
        self.loan('loan_received', 20000, self.jotun.person, day=(2026, 4, 4))
        # 26,000 against 20,000 borrowed: the 6,000 over paid off no loan.
        self.loan('payment_made', 26000, self.jotun.person, day=(2026, 5, 1))

        april = daily_summary(self.business.id, datetime.date(2026, 4, 1), datetime.date(2026, 4, 30))
        self.assertEqual(april['loans'], {'given': {'amount': 50000, 'paid_back': 25000},
                                          'received': {'amount': 20000, 'paid_back': 0}})
        may = daily_summary(self.business.id, datetime.date(2026, 5, 1), datetime.date(2026, 5, 31))
        self.assertEqual(may['loans'], {'given': {'amount': 0, 'paid_back': 0},
                                        'received': {'amount': 0, 'paid_back': 20000}})

    def test_changing_a_loans_person_moves_its_recoveries(self):
        loan = self.given(10000)
        self.recover(3000, loan)
        response = self.edit(loan, person=self.rafiq.id)
        self.assertEqual(response.status_code, 200, response.content)
        recovery = Transaction.objects.get(type='loan_recovered')
        self.assertEqual(recovery.party_payment.person_id, self.rafiq.id)
        self.assertEqual(self.sides(self.rafiq)['receivable'], 7000)
        self.assertEqual(self.sides(self.ali.person)['receivable'], 0)

    # K8b
    def test_a_loans_type_is_locked_once_it_has_a_recovery(self):
        loan = self.given(10000)
        open_loan = self.given(5000)
        self.recover(3000, loan)
        response = self.edit(loan, type='loan_received')
        self.assertEqual(response.status_code, 400)
        self.assertIn('type', response.json())
        self.assertEqual(self.edit(open_loan, type='loan_received').status_code, 200)

    def test_the_list_says_what_each_loan_has_had_repaid(self):
        loan = self.given(10000)
        self.recover(3000, loan)
        rows = self.client.get(f'/transactions/?person={self.ali.person.id}&type=loan_given').json()
        rows = rows.get('results', rows) if isinstance(rows, dict) else rows
        self.assertEqual([(r['id'], r['loan_repaid']) for r in rows], [(loan.id, 3000)])

    def test_an_edit_that_keeps_the_loans_amount_and_date_goes_through(self):
        loan = self.given(10000, day=(2026, 1, 10))
        self.recover(3000, loan, day='2026-01-15')
        self.assertEqual(self.edit(loan, amount=10000, date='2026-01-10',
                                   notes='rechecked').status_code, 200)

    def test_a_recovery_takes_its_person_from_the_loan(self):
        loan = self.given(10000)
        response = self.client.post('/transactions/', {
            'type': 'loan_recovered', 'amount': 2000, 'date': '2026-02-01',
            'account': self.account.id, 'payment_method': 'cash', 'loan': loan.id,
        }, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        recovery = Transaction.objects.get(pk=response.json()['id'])
        self.assertEqual(recovery.party_payment.person_id, self.ali.person_id)
        self.assertEqual(self.sides(self.ali.person)['receivable'], 8000)

    def test_moving_a_recovery_to_another_loan_moves_its_person(self):
        loan = self.given(10000)
        other = self.loan('loan_given', 5000, self.rafiq)
        recovery = Transaction.objects.get(pk=self.recover(2000, loan).json()['id'])
        response = self.client.patch(f'/transactions/{recovery.id}/', {'loan': other.id}, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        recovery.refresh_from_db()
        self.assertEqual((recovery.party_payment.loan_id, recovery.party_payment.person_id),
                         (other.id, self.rafiq.id))

    def test_a_loan_with_no_person_cannot_be_recovered_against(self):
        response = self.client.post('/transactions/', {
            'type': 'loan_given', 'amount': 5000, 'date': '2026-01-01',
            'account': self.account.id, 'payment_method': 'cash'}, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        old = Transaction.objects.get(pk=response.json()['id'])
        response = self.client.post('/transactions/', {
            'type': 'loan_recovered', 'amount': 1000, 'date': '2026-02-01',
            'account': self.account.id, 'payment_method': 'cash', 'loan': old.id,
        }, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertIn('no person', response.json()['loan'][0])

    def test_the_list_says_who_each_loan_is_with(self):
        loan = self.given(10000)
        rows = self.client.get('/transactions/?type=loan_given').json()
        rows = rows.get('results', rows) if isinstance(rows, dict) else rows
        self.assertEqual([(r['id'], r['loan_person']) for r in rows],
                         [(loan.id, {'id': self.ali.person_id, 'name': 'Ali Traders'})])
