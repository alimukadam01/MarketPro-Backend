"""
K10 (owner, 13 Dec 2026): a saved invoice can't be re-dated later than any
of its payments - the other half of "a payment can't be dated before its
invoice" (sales.utils.payment_date_error).
"""
from accounts.models import Transaction
from accounts.tests_fix_plan import KhaataOrderFixture
from sales.serializers import SalesInvoiceAndItemsUpdateSerializer


class InvoiceDateAfterPaymentsTests(KhaataOrderFixture):

    def sale_payment(self, invoice, amount, day):
        response = self.client.post('/transactions/', {
            'type': 'sale_payment', 'amount': amount, 'date': day,
            'account': self.account.id, 'payment_method': 'cash',
            'sales_invoice': invoice.id}, format='json')
        self.assertEqual(response.status_code, 201, response.content)

    def test_a_sales_invoice_cannot_move_past_its_first_payment(self):
        invoice = self.sale('INV-70', 10000, (2026, 3, 5))
        self.sale_payment(invoice, 1000, '2026-03-07')
        response = self.client.patch(f'/sales-invoices/{invoice.id}/',
                                     {'date_issued': '2026-03-08T12:00:00+05:00'}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertIn('07 Mar 2026', response.json()['date_issued'][0])
        # Up to the day of the payment is fine.
        response = self.client.patch(f'/sales-invoices/{invoice.id}/',
                                     {'date_issued': '2026-03-07T12:00:00+05:00'}, format='json')
        self.assertEqual(response.status_code, 200, response.content)

    def test_the_update_with_items_form_checks_it_too(self):
        invoice = self.sale('INV-71', 10000, (2026, 3, 5))
        self.sale_payment(invoice, 1000, '2026-03-06')
        serializer = SalesInvoiceAndItemsUpdateSerializer(
            invoice, data={'date_issued': '2026-03-09T12:00:00+05:00'}, partial=True,
            context={'business_id': self.business.id, 'user_id': self.user.id})
        self.assertFalse(serializer.is_valid())
        self.assertIn('date_issued', serializer.errors)

    def test_a_bounced_payment_does_not_hold_the_date_back(self):
        invoice = self.sale('INV-72', 10000, (2026, 3, 5))
        self.sale_payment(invoice, 1000, '2026-03-06')
        Transaction.objects.filter(sales_receipt__sales_invoice=invoice).update(status='B')
        response = self.client.patch(f'/sales-invoices/{invoice.id}/',
                                     {'date_issued': '2026-03-09T12:00:00+05:00'}, format='json')
        self.assertEqual(response.status_code, 200, response.content)

    def test_a_purchase_invoice_cannot_move_past_its_first_payment(self):
        invoice = self.purchase('PI-70', 20000, (2026, 2, 1))
        response = self.client.post('/transactions/', {
            'type': 'purchase_payment', 'amount': 1000, 'date': '2026-02-03',
            'account': self.account.id, 'payment_method': 'cash',
            'purchase_invoice': invoice.id}, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        response = self.client.patch(f'/purchase-invoices/{invoice.id}/',
                                     {'date_issued': '2026-02-04T12:00:00+05:00'}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertIn('03 Feb 2026', response.json()['date_issued'][0])

    def test_an_invoice_already_dated_after_a_payment_stays_editable(self):
        # Old data (14 such invoices on production, 13 Dec): an edit that keeps
        # the date goes through; only moving it is checked.
        invoice = self.sale('INV-73', 10000, (2026, 3, 5))
        self.sale_payment(invoice, 1000, '2026-03-05')
        Transaction.objects.filter(sales_receipt__sales_invoice=invoice).update(
            date='2026-03-01')
        same_day = '2026-03-05T12:00:00+05:00'
        response = self.client.patch(f'/sales-invoices/{invoice.id}/',
                                     {'date_issued': same_day, 'notes': 'fixed'}, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        response = self.client.patch(f'/sales-invoices/{invoice.id}/',
                                     {'date_issued': '2026-03-06T12:00:00+05:00'}, format='json')
        self.assertEqual(response.status_code, 400)
