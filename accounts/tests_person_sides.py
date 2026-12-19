"""
Receivable and Payable belong to the person, not the roles.

- Opening balances are the person's, one per side, whatever roles they hold.
  A Payable opening for someone who is only a customer is an advance their
  next sale uses up; a Receivable opening for someone who is only a supplier
  is used by the next purchase. Otherwise each side counts on its own khaata.
- A payment that takes a side past zero leaves the rest on the other side
  as an advance. It stays one transaction and one khaata row.
- A person payment clears its own side's dues, then pays back the other
  side's advance, and is always recorded whole.
"""
import datetime

from accounts.models import PartyOpeningBalance, Transaction
from root.models import Supplier
from root.people import side_balances

from .money import purchase_money, sales_money
from .settlement import settle_person
from .tests_loans import LoanFixture
from .tests_settlement import noon
from .utils import customer_balance, daily_summary, party_ledger, person_ledger, supplier_balance


class PersonSidesFixture(LoanFixture):

    def sell(self, total, day=(2026, 3, 1), number='SI-1'):
        from sales.models import SalesInvoice
        return SalesInvoice.objects.create(
            business=self.business, customer=self.ali, created_by=self.user,
            invoice_number=number, total=total, sub_total=total, status='C',
            tax={'value': 0, 'type': 'percentage'}, discount={'value': 0, 'type': 'amount'},
            date_issued=noon(*day))

    def opening(self, person, side, amount, day=(2025, 12, 31)):
        return PartyOpeningBalance.objects.create(
            business=self.business, person=person, side=side,
            pool_side=PartyOpeningBalance.opening_pool_side(person, side),
            amount=amount, as_of_date=datetime.date(*day))

    def pay(self, **body):
        body.setdefault('account', self.account.id)
        body.setdefault('date', '2026-04-01')
        body.setdefault('payment_method', 'cash')
        return self.client.post('/transactions/record-payment/', body, format='json')

    def sides(self, person):
        found = side_balances(self.business.id, [person.id]).get(person.id)
        return (found['receivable'], found['payable']) if found else (0, 0)


class OpeningOnThePersonTests(PersonSidesFixture):

    def test_a_customers_payable_opening_is_an_advance_the_next_sale_uses(self):
        row = self.opening(self.ali.person, 'payable', 5000)
        self.assertEqual(row.pool_side, 'receivable')
        self.assertEqual(self.sides(self.ali.person), (0, 5000))
        self.sell(8000)
        self.assertEqual(self.sides(self.ali.person), (3000, 0))

    def test_with_both_roles_the_payable_opening_waits_for_its_own_side(self):
        Supplier.objects.create(business=self.business, person=self.ali.person)
        row = self.opening(self.ali.person, 'payable', 5000)
        self.assertEqual(row.pool_side, 'payable')
        self.sell(8000)
        self.assertEqual(self.sides(self.ali.person), (8000, 5000))

    def test_someone_with_no_role_carries_both_sides(self):
        self.opening(self.rafiq, 'receivable', 300)
        self.opening(self.rafiq, 'payable', 700)
        self.assertEqual(self.sides(self.rafiq), (300, 700))

    def test_the_old_role_form_still_counts_where_it_did(self):
        row = PartyOpeningBalance.objects.create(
            business=self.business, customer=self.ali, amount=-2500,
            as_of_date=datetime.date(2025, 12, 31))
        self.assertEqual((row.person_id, row.side, row.pool_side, row.amount),
                         (self.ali.person.id, 'payable', 'receivable', 2500))
        self.assertEqual(self.ali.opening_balance.amount, -2500)

    def test_the_person_page_shows_each_role_balance_for_deactivating(self):
        self.opening(self.ali.person, 'payable', 5000)
        body = self.client.get(f'/people/{self.ali.person.id}/').json()
        self.assertEqual(body['roles']['customer']['balance'], -5000)
        self.assertEqual(body['opening_balances']['payable']['amount'], 5000)
        self.assertIsNone(body['opening_balances']['receivable'])

    def test_one_opening_per_side_of_a_person(self):
        self.opening(self.rafiq, 'payable', 700)
        response = self.client.post('/party-opening-balances/', {
            'person': self.rafiq.id, 'side': 'payable', 'amount': 5, 'as_of_date': '2026-01-01',
        }, format='json')
        self.assertEqual(response.status_code, 400)


class KhaataBySideTests(PersonSidesFixture):

    def test_an_overpayment_is_one_row_moving_both_sides(self):
        self.sell(10000)
        response = self.pay(customer=self.ali.id, amount=15000)
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(len(response.json()), 1)

        ledger = person_ledger(self.business.id, self.ali.person, side='both')
        payment = [row for row in ledger['rows'] if row['description'].startswith('On-account')]
        self.assertEqual([(row['side'], row['naam'], row['jama']) for row in payment],
                         [('both', 0, 15000)])
        self.assertEqual(payment[0]['description'], 'On-account payment')
        self.assertEqual((payment[0]['debit'], payment[0]['credit']), (0, 15000))
        self.assertEqual(payment[0]['parts'], {'receivable': -10000, 'payable': 5000})
        self.assertNotIn('_split', payment[0])
        self.assertEqual(ledger['closing_balance'], {'receivable': 0, 'payable': 5000})
        for row in ledger['rows']:
            self.assertGreaterEqual(row['receivable_balance'], 0)
            self.assertGreaterEqual(row['payable_balance'], 0)

        # Each one-side view shows its own part and adds up to its own balance.
        for side, description, debit, credit, closing in (
                ('receivable', 'On-account payment', 0, 10000, 0),
                ('payable', 'On-account payment · advance', 0, 5000, 5000)):
            one = person_ledger(self.business.id, self.ali.person, side=side)
            row = one['rows'][-1]
            self.assertEqual((row['description'], row['debit'], row['credit']),
                             (description, debit, credit))
            self.assertNotIn('_split', row)
            self.assertEqual(one['closing_balance'], closing)

    def test_overpaying_a_loan_is_one_row(self):
        """The owner's example, 19 Dec 2026: 50,000 borrowed, 30,000 repaid,
        then 50,000 paid. One Debit of 50,000; they now owe 30,000."""
        def post(txn_type, amount, day, **extra):
            response = self.client.post('/transactions/', {
                'type': txn_type, 'amount': amount, 'date': day, 'account': self.account.id,
                'payment_method': 'cash', 'person': self.rafiq.id, **extra}, format='json')
            self.assertEqual(response.status_code, 201, response.content)
            return response.json()['id']

        loan = post('loan_received', 50000, '2026-04-01')
        post('loan_repayment', 30000, '2026-04-02', loan=loan)
        post('payment_made', 50000, '2026-04-03')
        ledger = person_ledger(self.business.id, self.rafiq, side='both')
        self.assertEqual(
            [(row['side'], row['debit'], row['credit'], row['receivable_balance'], row['payable_balance'])
             for row in ledger['rows']],
            [('payable', 0, 50000, 0, 50000), ('payable', 30000, 0, 0, 20000),
             ('both', 50000, 0, 30000, 0)])
        self.assertEqual(self.sides(self.rafiq), (30000, 0))

    def test_a_date_range_carries_a_payment_past_zero_in(self):
        self.sell(10000)
        self.pay(customer=self.ali.id, amount=15000)
        ledger = person_ledger(self.business.id, self.ali.person, side='both',
                               date_from=datetime.date(2026, 5, 1))
        self.assertEqual(ledger['brought_forward'], {'receivable': 0, 'payable': 5000})

    def test_the_next_sale_uses_the_advance_on_payable_first(self):
        self.sell(10000)
        self.pay(customer=self.ali.id, amount=15000)
        self.sell(8000, day=(2026, 5, 1), number='SI-2')
        ledger = person_ledger(self.business.id, self.ali.person, side='both')
        sale = [row for row in ledger['rows'] if row['reference'] == 'SI-2']
        # The sale at its full amount, then the advance applied against it.
        self.assertEqual([(row['side'], row['description'], row['naam'], row['jama'])
                          for row in sale],
                         [('receivable', 'Sales invoice', 8000, 0),
                          ('both', 'Advance applied · Payment Received of 01/04/2026', 0, 5000)])
        self.assertEqual(ledger['closing_balance'], {'receivable': 3000, 'payable': 0})
        self.assertEqual(self.sides(self.ali.person), (3000, 0))

    def test_an_advance_applied_is_one_row_lowering_both_sides(self):
        """Owner, 13 Dec 2026: one row, not an applied and a used row."""
        self.sell(10000)
        self.pay(customer=self.ali.id, amount=15000)
        self.sell(8000, day=(2026, 5, 1), number='SI-2')
        ledger = person_ledger(self.business.id, self.ali.person, side='both')
        applied = [row for row in ledger['rows'] if row['description'].startswith('Advance')]
        self.assertEqual(len(applied), 1)
        row = applied[0]
        self.assertEqual((row['side'], row['description'], row['debit'], row['credit']),
                         ('both', 'Advance applied · Payment Received of 01/04/2026', 5000, 5000))
        self.assertEqual(row['parts'], {'receivable': -5000, 'payable': -5000})
        self.assertEqual((row['receivable_balance'], row['payable_balance']), (3000, 0))
        self.assertEqual(ledger['closing_balance'], {'receivable': 3000, 'payable': 0})

        # Each one-side view keeps its own row, named the same.
        for side, debit, credit in (('receivable', 0, 5000), ('payable', 5000, 0)):
            one = person_ledger(self.business.id, self.ali.person, side=side)
            rows = [r for r in one['rows'] if r['description'].startswith('Advance')]
            self.assertEqual([(r['description'], r['debit'], r['credit']) for r in rows],
                             [('Advance applied · Payment Received of 01/04/2026', debit, credit)])
            self.assertNotIn('_pair', rows[0])

    def test_a_date_range_after_the_advance_carries_both_sides_in(self):
        self.sell(10000)
        self.pay(customer=self.ali.id, amount=15000)
        self.sell(8000, day=(2026, 5, 1), number='SI-2')
        ledger = person_ledger(self.business.id, self.ali.person, side='both',
                               date_from=datetime.date(2026, 5, 2))
        self.assertEqual(ledger['rows'], [])
        self.assertEqual(ledger['brought_forward'], {'receivable': 3000, 'payable': 0})


class PayingBackAnAdvanceTests(PersonSidesFixture):
    """
    Money paid past a side's dues pays back the other side's advance, and the
    whole payment stays one Payment Received or Payment Made, for anyone
    (owner, 19 Dec 2026).
    """

    def record(self, person, direction, amount, day):
        response = self.pay(person=person.id, direction=direction, amount=amount,
                            items=[], date=day)
        self.assertEqual(response.status_code, 201, response.content)
        return [(txn['type'], txn['amount']) for txn in response.json()]

    def both(self, person):
        return [(row['side'], row['debit'], row['credit'],
                 row['receivable_balance'], row['payable_balance'])
                for row in person_ledger(self.business.id, person, side='both')['rows']]

    def test_the_owners_case_4000_owed_back_and_5000_paid_in(self):
        self.record(self.jotun.person, 'out', 4000, '2026-04-01')
        self.assertEqual(self.sides(self.jotun.person), (4000, 0))
        body = self.client.get('/accounting-kpis/settleable-items/', {
            'person_id': self.jotun.person.id, 'direction': 'in'}).json()
        self.assertEqual((body['owed'], body['advance']), (0, {'room': 4000}))

        self.assertEqual(self.record(self.jotun.person, 'in', 5000, '2026-04-02'),
                         [('payment_received', 5000)])
        self.assertEqual(self.sides(self.jotun.person), (0, 1000))
        self.assertEqual(supplier_balance(self.jotun, self.business.id), 0)
        # One row of 5,000 that moves both balances.
        self.assertEqual(self.both(self.jotun.person),
                         [('receivable', 4000, 0, 4000, 0), ('both', 0, 5000, 0, 1000)])
        for side, rows in (('receivable', [(4000, 0), (0, 4000)]), ('payable', [(0, 1000)])):
            ledger = person_ledger(self.business.id, self.jotun.person, side=side)
            self.assertEqual([(r['debit'], r['credit']) for r in ledger['rows']], rows)

    def test_paid_and_paid_back_closes_at_zero_for_anyone(self):
        for person in (self.rafiq, self.jotun.person, self.ali.person):
            for day, (first, back, side, kind) in enumerate((
                    ('in', 'out', (0, 5000), 'payment_made'),
                    ('out', 'in', (5000, 0), 'payment_received')), 1):
                self.record(person, first, 5000, f'2026-04-0{day * 2 - 1}')
                self.assertEqual(self.sides(person), side)
                self.assertEqual(self.record(person, back, 5000, f'2026-04-0{day * 2}'), [(kind, 5000)])
                self.assertEqual(self.sides(person), (0, 0), person.name)
        self.assertFalse(Transaction.objects.filter(type__endswith='_return_refund').exists())

    def test_the_transaction_form_pays_back_the_same_way(self):
        self.record(self.rafiq, 'in', 5000, '2026-04-01')
        response = self.client.post('/transactions/', {
            'type': 'payment_made', 'amount': 3000, 'date': '2026-04-02', 'person': self.rafiq.id,
            'account': self.account.id, 'payment_method': 'cash'}, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(self.sides(self.rafiq), (0, 2000))
        self.assertEqual([row['side'] for row in
                          person_ledger(self.business.id, self.rafiq, side='both')['rows']],
                         ['payable', 'payable'])

    def test_dues_come_before_the_advance(self):
        supplier = Supplier.objects.create(business=self.business, person=self.ali.person)
        self.sell(10000)
        self.pay(customer=self.ali.id, amount=15000)  # 5,000 advance on Payable
        invoice = self.purchase('PI-1', 20000, (2026, 3, 5), supplier=supplier)
        self.assertEqual(self.sides(self.ali.person), (0, 25000))

        # 22,000: the purchase first, then 2,000 of the advance.
        self.assertEqual(self.record(self.ali.person, 'out', 22000, '2026-06-01'),
                         [('payment_made', 22000)])
        self.assertEqual(self.sides(self.ali.person), (0, 3000))
        payable = settle_person(self.business.id, 'payable', self.ali.person_id)
        payment = Transaction.objects.get(type='payment_made')
        self.assertEqual([(row['kind'], row['applied']) for row in payable.settles(payment.id)],
                         [('invoice', 20000), ('payback', 2000)])
        self.assertEqual(payable.matches[0][1].id, invoice.id)

    def test_only_the_advance_standing_on_the_day_is_paid_back(self):
        # They owe 4,000 for a sale, then are paid 1,000: nothing to bring
        # back, and the sale stays owed until it is paid.
        self.sell(4000)
        self.record(self.ali.person, 'out', 1000, '2026-04-01')
        self.assertEqual(self.sides(self.ali.person), (5000, 0))
        self.assertEqual(customer_balance(self.ali, self.business.id), 4000)

    def test_a_note_never_pays_back_an_advance(self):
        self.record(self.jotun.person, 'out', 4000, '2026-04-01')
        response = self.client.post('/transactions/', {
            'type': 'supplier_debit_note', 'supplier': self.jotun.id, 'amount': 1000,
            'date': '2026-04-02'}, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(settle_person(self.business.id, 'payable', self.jotun.person_id).paid_back, {})

    def test_a_pending_cheque_pays_back_only_once_it_clears(self):
        self.record(self.jotun.person, 'out', 4000, '2026-04-01')
        response = self.pay(person=self.jotun.person.id, direction='in', amount=4000,
                            date='2026-04-02', payment_method='cheque', cheque_number='7')
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(self.sides(self.jotun.person), (4000, 0))
        Transaction.objects.filter(type='payment_received').update(status='C')
        self.assertEqual(self.sides(self.jotun.person), (0, 0))

    def test_money_returned_is_neither_a_sale_nor_an_advance(self):
        self.record(self.jotun.person, 'out', 4000, '2026-04-01')
        self.record(self.jotun.person, 'in', 5000, '2026-04-02')
        paid, received = purchase_money(self.business.id), sales_money(self.business.id)
        self.assertEqual((paid.money, paid.advances, paid.loans, paid.returned), (0, 0, 0, 4000))
        self.assertEqual((received.money, received.advances, received.loans, received.returned),
                         (0, 1000, 0, 4000))

    def test_receivables_payables_and_the_book_agree(self):
        self.record(self.jotun.person, 'out', 4000, '2026-04-01')
        self.record(self.jotun.person, 'in', 5000, '2026-04-02')
        day = datetime.date(2026, 4, 2)
        summary = daily_summary(self.business.id, day)
        self.assertEqual((summary['total_receivable'], summary['total_payable']), (0, 1000))

    def test_a_refund_and_a_note_still_need_the_role(self):
        for body in ({'type': 'sales_return_refund', 'account': self.account.id},
                     {'type': 'sales_return_refund', 'account': self.account.id, 'person': self.rafiq.id},
                     {'type': 'customer_credit_note', 'person': self.rafiq.id}):
            response = self.client.post('/transactions/', {
                'amount': 100, 'date': '2026-04-01', **body}, format='json')
            self.assertEqual(response.status_code, 400, body)


class FractionalAmountsTests(PersonSidesFixture):
    """
    Invoice totals carry fractions. The khaata must still close on the cards'
    figure, which rounds each role's balance once (2026-11-23 production
    check: rounding each row first left two khaatas 1 and 2 PKR short).
    """

    def test_the_khaata_closes_on_the_card_when_totals_carry_fractions(self):
        for day, number in ((1, 'SI-1'), (2, 'SI-2'), (3, 'SI-3')):
            self.sell(100.5, day=(2026, 3, day), number=number)
        # 301.5 rounds once to 302; rounding each row first gave 300.
        self.assertEqual(self.sides(self.ali.person), (302, 0))

        ledger = person_ledger(self.business.id, self.ali.person, side='both')
        self.assertEqual(ledger['closing_balance'], {'receivable': 302, 'payable': 0})
        self.assertEqual(sum(row['naam'] for row in ledger['rows']), 302)
        for row in ledger['rows']:
            self.assertIsInstance(row['naam'], int)

        one = party_ledger(self.business.id, customer=self.ali)
        self.assertEqual(one['closing_balance'], 302)
        self.assertEqual([row['balance'] for row in one['rows']], [100, 201, 302])

    def test_a_fraction_past_zero_makes_no_advance_and_does_not_add_to_the_other_role(self):
        supplier = Supplier.objects.create(business=self.business, person=self.ali.person)
        self.sell(9.6)
        response = self.pay(customer=self.ali.id, amount=10)  # 0.4 over
        self.assertEqual(response.status_code, 201, response.content)
        self.purchase('PI-1', 5.4, (2026, 3, 5), supplier=supplier)
        # The card rounds each role: the customer's -0.4 is nothing, the
        # supplier's 5.4 is 5. Adding the exact parts first would read 6.
        self.assertEqual(self.sides(self.ali.person), (0, 5))

        ledger = person_ledger(self.business.id, self.ali.person, side='both')
        self.assertEqual(ledger['closing_balance'], {'receivable': 0, 'payable': 5})
        self.assertFalse([row for row in ledger['rows'] if 'advance' in row['description']])
