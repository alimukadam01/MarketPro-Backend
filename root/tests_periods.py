"""
Period switches: one rule for what a period covers, the list tables and the
cards that summarise them following it together, and the Book of Business.
"""
from datetime import date, datetime, timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import MoneyAccount, PartyPayment, Transaction
from root.models import (
    WALK_IN_CUSTOMER_NAME, Business, BusinessConfig, City, Customer, Expense,
    Supplier,
)
from root.periods import period_bounds, trend_buckets
from sales.models import PurchaseInvoice, SalesInvoice, SalesReceipt

User = get_user_model()


class PeriodBoundsTests(TestCase):
    """What each period covers. Every period ends today."""

    def test_the_week_starts_on_saturday(self):
        # 2026-10-17 is a Saturday.
        saturday = date(2026, 10, 17)
        for offset in range(7):
            today = saturday + timedelta(days=offset)
            self.assertEqual(period_bounds('week', today), (saturday, today))

    def test_friday_still_belongs_to_the_week_that_began_on_saturday(self):
        friday = date(2026, 10, 23)
        self.assertEqual(period_bounds('week', friday), (date(2026, 10, 17), friday))

    def test_quarters_follow_the_calendar(self):
        self.assertEqual(period_bounds('quarter', date(2026, 2, 14)), (date(2026, 1, 1), date(2026, 2, 14)))
        self.assertEqual(period_bounds('quarter', date(2026, 10, 20)), (date(2026, 10, 1), date(2026, 10, 20)))
        self.assertEqual(period_bounds('quarter', date(2026, 12, 31)), (date(2026, 10, 1), date(2026, 12, 31)))

    def test_month_year_today_and_all(self):
        today = date(2026, 10, 20)
        self.assertEqual(period_bounds('today', today), (today, today))
        self.assertEqual(period_bounds('month', today), (date(2026, 10, 1), today))
        self.assertEqual(period_bounds('year', today), (date(2026, 1, 1), today))
        self.assertEqual(period_bounds('all', today), (None, None))

    def test_custom_needs_an_ordered_pair_of_dates(self):
        first, last = date(2026, 10, 1), date(2026, 10, 15)
        self.assertEqual(period_bounds('custom', date_from=first, date_to=last), (first, last))
        with self.assertRaises(ValueError):
            period_bounds('custom', date_from=first)
        with self.assertRaises(ValueError):
            period_bounds('custom', date_from=last, date_to=first)
        with self.assertRaises(ValueError):
            period_bounds('fortnight')


class PeriodSwitchTests(TestCase):
    """The table and its cards follow the same period and the same filters."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(email="periods@example.com", password="pw-for-tests")
        city = City.objects.create(name="Sukkur", postal_code="65200")
        cls.business = Business.objects.create(
            name="Period Paints", owner=cls.user, phone="03001234567", is_active=True)
        BusinessConfig.objects.create(business=cls.business, accounting=True)
        cls.walk_in = Customer.objects.get(business=cls.business, person__name=WALK_IN_CUSTOMER_NAME)
        cls.ali = Customer.objects.create(business=cls.business, name="Ali Traders", city=city)
        cls.supplier = Supplier.objects.create(business=cls.business, name="Jotun")
        cls.cash = MoneyAccount.objects.get_default_account(cls.business.id)
        cls.today = timezone.localdate()
        cls.last_year = cls.today.replace(year=cls.today.year - 1)

    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def at(self, day):
        return timezone.make_aware(datetime(day.year, day.month, day.day, 12, 0))

    def sale(self, number, total, day, customer=None, status='C'):
        return SalesInvoice.objects.create(
            business=self.business, customer=customer or self.walk_in,
            invoice_number=number, total=total, sub_total=total, created_by=self.user,
            status=status, date_issued=self.at(day), date_due=self.at(day))

    def money(self, kind, amount, day):
        return Transaction.objects.create(
            business=self.business, account=self.cash, type=kind,
            amount=amount, date=day, status='C')

    def person_money(self, kind, amount, day, role):
        txn = self.money(kind, amount, day)
        PartyPayment.objects.create(
            business=self.business, transaction=txn, person=role.person)
        return txn

    def get(self, url, **params):
        response = self.client.get(url, params)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    # -- sales ------------------------------------------------------------

    def test_sales_summary_follows_the_period_and_leaves_out_cancelled(self):
        self.sale('S-1', 1000, self.today)
        self.sale('S-2', 3000, self.today)
        self.sale('S-X', 9999, self.today, status='X')
        self.sale('S-OLD', 5000, self.last_year)

        today = self.get('/sales-invoices/summary/', period='today')
        self.assertEqual(today['sales_invoiced'], 4000)
        self.assertEqual(today['invoices_raised'], 2)
        self.assertEqual(today['average_order_value'], 2000)
        self.assertEqual(today['period']['key'], 'today')

        everything = self.get('/sales-invoices/summary/')
        self.assertEqual(everything['sales_invoiced'], 9000)
        self.assertEqual(everything['period']['key'], 'all')

    def test_the_list_and_the_summary_cover_the_same_rows(self):
        self.sale('S-1', 1000, self.today)
        self.sale('S-OLD', 5000, self.last_year)

        rows = self.get('/sales-invoices/', period='today')
        self.assertEqual([row['invoice_number'] for row in rows], ['S-1'])
        self.assertEqual(len(self.get('/sales-invoices/')), 2)

    def test_payments_received_counts_what_the_khaata_settled_searched_or_not(self):
        mine = self.sale('S-ALI', 2000, self.today, customer=self.ali)
        self.sale('S-WALK', 1000, self.today)
        receipt = SalesReceipt.objects.create(sales_invoice=mine, amount=700)
        Transaction.objects.filter(sales_receipt=receipt).update(
            date=self.today, status='C', account=self.cash)
        self.person_money('payment_received', 300, self.today, self.ali)

        unfiltered = self.get('/sales-invoices/summary/', period='today')
        self.assertEqual(unfiltered['payments_received'], 1000)
        self.assertEqual(unfiltered['advances_received'], 0)
        self.assertEqual(unfiltered['loans_recovered'], 0)
        self.assertFalse(unfiltered['filtered'])

        searched = self.get('/sales-invoices/summary/', period='today', search='Ali')
        self.assertTrue(searched['filtered'])
        self.assertEqual(searched['sales_invoiced'], 2000)
        # 700 names the invoice; the khaata settled 300 onto it.
        self.assertEqual(searched['payments_received'], 1000)
        self.assertIsNone(searched['advances_received'])
        self.assertIsNone(searched['loans_recovered'])

    def test_a_search_counts_only_money_settled_on_the_matches_in_the_period(self):
        # 500 to the older invoice, then 400 of the 900 to the newer one.
        self.sale('S-OLD', 500, self.last_year, customer=self.ali)
        self.sale('S-NEW', 2000, self.today, customer=self.ali)
        self.person_money('payment_received', 100, self.last_year, self.ali)
        self.person_money('payment_received', 800, self.today, self.ali)

        def received(**params):
            return self.get('/sales-invoices/summary/', **params)['payments_received']

        self.assertEqual(received(search='S-NEW', period='today'), 400)
        self.assertEqual(received(search='S-OLD', period='today'), 400)
        self.assertEqual(received(search='S-OLD'), 500)
        self.assertEqual(received(search='S-OLD', period='custom',
                                  date_from=self.last_year.isoformat(),
                                  date_to=self.last_year.isoformat()), 100)
        self.assertEqual(received(search='nothing matches'), 0)

    def test_drafts_are_left_out_of_the_invoice_cards(self):
        self.sale('S-1', 1000, self.today)
        self.sale('S-D', 600, self.today, status='D')
        sales = self.get('/sales-invoices/summary/', period='today')
        self.assertEqual((sales['sales_invoiced'], sales['invoices_raised'],
                          sales['average_order_value']), (1000, 1, 1000))

        for number, total, status in (('P-1', 4000, 'R'), ('P-D', 900, 'D')):
            PurchaseInvoice.objects.create(
                business=self.business, supplier=self.supplier, invoice_number=number,
                created_by=self.user, total=total, sub_total=total, status=status,
                date_issued=self.at(self.today))
        bought = self.get('/purchase-invoices/summary/', period='today')
        self.assertEqual((bought['purchases_invoiced'], bought['invoices_raised']), (4000, 1))

    def test_the_sales_chart_adds_up_to_sales_invoiced(self):
        self.sale('S-1', 1000, self.today)
        early = self.sale('S-EARLY', 250, self.today)
        # Entered yesterday, dated today: still in today's chart.
        SalesInvoice.objects.filter(pk=early.pk).update(
            created_at=timezone.now() - timedelta(days=1))
        self.sale('S-D', 600, self.today, status='D')
        self.sale('S-X', 900, self.today, status='X')
        self.person_money('payment_received', 5000, self.today, self.ali)

        for period in ('today', 'week', 'month', 'year'):
            trend = self.get('/sales-kpis/sales-trend/', period=period)['trend']
            card = self.get('/sales-invoices/summary/', period=period)['sales_invoiced']
            self.assertEqual((sum(b['value'] for b in trend), card), (1250, 1250), period)

    def test_a_custom_range_and_a_bad_period(self):
        self.sale('S-1', 1000, self.today)
        self.sale('S-OLD', 5000, self.last_year)
        start = self.last_year - timedelta(days=1)
        end = self.last_year + timedelta(days=1)

        custom = self.get('/sales-invoices/summary/', period='custom',
                          date_from=start.isoformat(), date_to=end.isoformat())
        self.assertEqual(custom['sales_invoiced'], 5000)

        self.assertEqual(self.client.get('/sales-invoices/summary/', {'period': 'fortnight'}).status_code, 400)
        self.assertEqual(self.client.get('/sales-invoices/', {'period': 'custom'}).status_code, 400)

    # -- purchases, expenses, transactions -------------------------------

    def test_purchase_summary(self):
        for number, total, day, status in (('P-1', 4000, self.today, 'R'),
                                           ('P-X', 999, self.today, 'C'),
                                           ('P-OLD', 7000, self.last_year, 'R')):
            PurchaseInvoice.objects.create(
                business=self.business, supplier=self.supplier, invoice_number=number,
                created_by=self.user,
                total=total, sub_total=total, status=status, date_issued=self.at(day))
        self.person_money('payment_made', 2500, self.today, self.supplier)

        month = self.get('/purchase-invoices/summary/', period='month')
        self.assertEqual(month['purchases_invoiced'], 4000)
        self.assertEqual(month['invoices_raised'], 1)
        self.assertEqual(month['payments_made'], 2500)
        self.assertEqual(month['advances_paid'], 0)
        self.assertEqual(month['loans_repaid'], 0)

    def test_pending_purchase_payment_is_what_purchase_invoices_are_owed(self):
        for number, total, status in (('P-1', 4000, 'R'), ('P-D', 900, 'D'), ('P-X', 999, 'C')):
            PurchaseInvoice.objects.create(
                business=self.business, supplier=self.supplier, invoice_number=number,
                created_by=self.user, total=total, sub_total=total, status=status,
                date_issued=self.at(self.today))
        self.person_money('payment_made', 1500, self.today, self.supplier)
        # Owed, but not on a purchase: a loan and a customer's advance.
        self.person_money('loan_received', 7000, self.today, self.ali)
        self.person_money('payment_received', 300, self.today, self.ali)

        self.assertEqual(
            self.get('/purchases-kpis/total-pending-payment/')['total_payment'], 2500)

    def test_expense_summary_goes_by_when_it_was_paid(self):
        Expense.objects.create(business=self.business, name="Rent", category="kiraya", amount=50000)
        old = Expense.objects.create(business=self.business, name="Bill", category="bijli", amount=9000)
        # Entered today, paid last year: the paid date decides.
        Transaction.objects.filter(expense=old).update(date=self.last_year)

        today = self.get('/expenses/summary/', period='today')
        self.assertEqual((today['expense_count'], today['expense_amount']), (1, 50000))
        everything = self.get('/expenses/summary/')
        self.assertEqual(everything['expense_count'], 2)

    def test_transaction_summary_separates_in_and_out_and_skips_pending(self):
        self.money('payment_received', 1200, self.today)
        self.money('expense', 400, self.today)
        Transaction.objects.create(
            business=self.business, account=self.cash, type='payment_received',
            amount=5000, date=self.today, status='P')
        self.money('payment_received', 8000, self.last_year)

        today = self.get('/transactions/summary/', period='today')
        self.assertEqual((today['money_in'], today['money_out']), (1200, 400))
        receipts = self.get('/transactions/summary/', period='today', type='payment_received')
        self.assertEqual((receipts['money_in'], receipts['money_out']), (1200, 0))

    def test_cash_adjustments_count_by_their_sign_as_in_the_book(self):
        self.money('payment_received', 1200, self.today)
        self.money('cash_adjustment', 50, self.today)
        self.money('cash_adjustment', -80, self.today)

        today = self.get('/transactions/summary/', period='today')
        self.assertEqual((today['money_in'], today['money_out']), (1250, 80))
        book = self.get('/accounting-kpis/day-book/', date=self.today.isoformat())['day_book']
        self.assertEqual((book['total_money_in'], book['total_money_out']), (1250, 80))

    # -- dashboard charts, party card, book of business ------------------

    def test_trends_are_cut_into_buckets_for_their_period(self):
        week = self.get('/sales-kpis/sales-trend/', period='week')['trend']
        start, _ = period_bounds('week', self.today)
        self.assertEqual(len(week), (self.today - start).days + 1)

        year = self.get('/expenses-kpis/expenses-trend/', period='year')['trend']
        self.assertEqual(len(year), self.today.month)

        hours = self.get('/sales-kpis/sales-trend/', period='today')['trend']
        self.assertEqual(len(hours), timezone.localtime().hour + 1)

        self.assertEqual(self.client.get('/sales-kpis/sales-trend/', {'period': 'all'}).status_code, 400)

    def test_total_business_follows_the_card_period(self):
        self.sale('S-1', 1000, self.today, customer=self.ali)
        self.sale('S-OLD', 5000, self.last_year, customer=self.ali)

        self.assertEqual(self.get(f'/customers/{self.ali.id}/summary/')['total_business'], 6000)
        self.assertEqual(
            self.get(f'/customers/{self.ali.id}/summary/', period='year')['total_business'], 1000)

    def test_book_of_business_covers_a_range(self):
        yesterday = self.today - timedelta(days=1)
        self.money('payment_received', 1000, yesterday)
        self.money('payment_received', 2000, self.today)

        one_day = self.get('/accounting-kpis/day-book/', date=self.today.isoformat())['day_book']
        self.assertEqual(one_day['total_money_in'], 2000)

        both = self.get('/accounting-kpis/day-book/', period='custom',
                        date_from=yesterday.isoformat(), date_to=self.today.isoformat())['day_book']
        self.assertEqual(both['total_money_in'], 3000)
        cash = [section for section in both['accounts'] if section['account_id'] == self.cash.id][0]
        self.assertEqual(cash['closing_balance'] - cash['opening_balance'], 3000)
        self.assertEqual({row['date'] for row in cash['rows']},
                         {yesterday.isoformat(), self.today.isoformat()})

        summary = self.get('/accounting-kpis/daily-summary/', period='custom',
                           date_from=yesterday.isoformat(), date_to=self.today.isoformat())['daily_summary']
        self.assertEqual(summary['money_in']['udhaar_recovered'], 3000)
        self.assertEqual(summary['date_to'], self.today.isoformat())

        self.assertEqual(self.client.get('/accounting-kpis/day-book/', {'period': 'all'}).status_code, 400)


class TrendBucketTests(TestCase):
    """Custom ranges are cut by their length; all time goes by month."""

    def test_a_short_custom_range_goes_by_day(self):
        buckets = trend_buckets('custom', date(2026, 3, 1), date(2026, 3, 10))
        self.assertEqual(len(buckets), 10)
        self.assertEqual(buckets[0], ('1 Mar', date(2026, 3, 1), date(2026, 3, 1)))

    def test_up_to_a_month_is_still_by_day(self):
        start = date(2026, 1, 1)
        self.assertEqual(len(trend_buckets('custom', start, start + timedelta(days=30))), 31)

    def test_just_over_a_month_goes_by_week(self):
        start = date(2026, 1, 1)
        buckets = trend_buckets('custom', start, start + timedelta(days=31))
        self.assertLess(len(buckets), 32)
        self.assertTrue(all((last - first).days <= 6 for _, first, last in buckets))

    def test_over_a_quarter_goes_by_month(self):
        buckets = trend_buckets('custom', date(2026, 1, 1), date(2026, 4, 2))     # 92 days, then 93
        self.assertEqual(buckets[-1][2], date(2026, 4, 2))
        self.assertTrue(all((last - first).days <= 6 for _, first, last in buckets))
        buckets = trend_buckets('custom', date(2026, 1, 1), date(2026, 4, 3))
        self.assertEqual([label for label, _, _ in buckets], ['Jan 2026', 'Feb 2026', 'Mar 2026', 'Apr 2026'])

    def test_a_longer_custom_range_goes_by_shop_week(self):
        # 2026-01-01 is a Thursday: its week runs to Friday 2 January.
        buckets = trend_buckets('custom', date(2026, 1, 1), date(2026, 3, 31))
        self.assertEqual(buckets[0], ('1 Jan', date(2026, 1, 1), date(2026, 1, 2)))
        self.assertEqual(buckets[1][1], date(2026, 1, 3))      # a Saturday
        self.assertEqual(buckets[-1][2], date(2026, 3, 31))
        self.assertTrue(all((last - first).days <= 6 for _, first, last in buckets))

    def test_over_a_year_goes_by_month_with_the_year(self):
        buckets = trend_buckets('custom', date(2025, 2, 15), date(2026, 6, 10))
        self.assertEqual(buckets[0], ('Feb 2025', date(2025, 2, 15), date(2025, 2, 28)))
        self.assertEqual(buckets[-1], ('Jun 2026', date(2026, 6, 1), date(2026, 6, 10)))
        self.assertEqual(len(buckets), 17)

    def test_all_time_goes_by_month(self):
        buckets = trend_buckets('all', date(2026, 9, 20), date(2026, 11, 6))
        self.assertEqual([label for label, _, _ in buckets], ['Sep 2026', 'Oct 2026', 'Nov 2026'])


class CashTrendTests(TestCase):
    """The Accounting page's Net Cash Movement follows the page's period."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(email="cash-trend@example.com", password="pw-for-tests")
        cls.business = Business.objects.create(
            name="Cash Paints", owner=cls.user, phone="03001234567", is_active=True)
        BusinessConfig.objects.create(business=cls.business, accounting=True)
        cls.cash = MoneyAccount.objects.get_default_account(cls.business.id)
        cls.today = timezone.localdate()

    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def money(self, kind, amount, day, status='C'):
        return Transaction.objects.create(
            business=self.business, account=self.cash, type=kind,
            amount=amount, date=day, status=status)

    def trend(self, **params):
        response = self.client.get('/accounting-kpis/cash-trend/', params)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def test_in_less_out_cleared_only(self):
        self.money('payment_received', 1200, self.today)
        self.money('expense', 400, self.today)
        self.money('payment_received', 5000, self.today, status='P')   # an uncleared cheque
        self.money('cash_adjustment', -100, self.today)
        body = self.trend(period='month')
        self.assertEqual(body['period']['key'], 'month')
        self.assertEqual(sum(point['value'] for point in body['trend']), 700)
        self.assertEqual(len(body['trend']), self.today.day)

    def test_each_period_has_its_buckets(self):
        self.assertEqual(len(self.trend(period='today')['trend']), timezone.localtime().hour + 1)
        week_start, _ = period_bounds('week', self.today)
        self.assertEqual(len(self.trend(period='week')['trend']), (self.today - week_start).days + 1)
        self.assertEqual(len(self.trend(period='year')['trend']), self.today.month)
        self.assertTrue(all(p['label'].startswith('Week') for p in self.trend(period='quarter')['trend']))

    def test_a_custom_range_is_cut_by_its_length(self):
        def lengths(days):
            first = self.today - timedelta(days=days - 1)
            return self.trend(period='custom', date_from=first.isoformat(),
                              date_to=self.today.isoformat())['trend']
        self.assertEqual(len(lengths(10)), 10)
        self.assertLess(len(lengths(90)), 16)                      # weeks
        self.assertTrue(lengths(500)[0]['label'][-4:].isdigit())   # months, with the year

    def test_all_time_runs_from_the_first_transaction_by_month(self):
        first = (self.today.replace(day=1) - timedelta(days=40)).replace(day=5)
        self.money('payment_received', 300, first)
        self.money('expense', 50, self.today)
        body = self.trend(period='all')
        self.assertEqual(body['period']['date_from'], first.isoformat())
        self.assertEqual(body['trend'][0]['value'], 300)
        self.assertEqual(sum(point['value'] for point in body['trend']), 250)

    def test_a_bad_period_is_refused(self):
        self.assertEqual(self.client.get('/accounting-kpis/cash-trend/', {'period': 'decade'}).status_code, 400)
        self.assertEqual(self.client.get('/accounting-kpis/cash-trend/',
                                         {'period': 'custom', 'date_from': '2026-01-01'}).status_code, 400)
