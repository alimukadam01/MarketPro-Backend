"""
Times on records (plans/stock-count-fixes.md Phase C, root/moments.py).

Dates the screens send become times by the owner's rule: now for today,
15:00 for another day, and an edited date keeps its first time. The stock
rule and the delete guard then judge by time, so a sale typed after a count
on the same day moves stock. Through the API, as a user would.
"""
import datetime
from datetime import date, timedelta

from django.apps import apps
from django.db import connection
from django.utils import timezone

from root.moment_migrations import backdated
from inventory.models import InventoryItem
from root.moments import BACKDATED_TIME, at, local_day

from .models import ReturnedItem, SalesInvoice
from .tests_stock_fixes import DeleteFixture

AT_15 = BACKDATED_TIME


def clock(moment):
    return timezone.localtime(moment).time().replace(microsecond=0)


class TimeRuleTests(DeleteFixture):

    def test_a_sale_dated_today_keeps_the_time_it_was_saved(self):
        before = timezone.now()
        sale = self.sell(timezone.localdate().isoformat(), 1, 150)
        self.assertTrue(before <= sale.date_issued <= timezone.now())

    def test_a_back_dated_sale_sits_at_15_00(self):
        sale = self.sell("2026-11-03", 1, 150)
        self.assertEqual((local_day(sale.date_issued), clock(sale.date_issued)),
                         (date(2026, 11, 3), AT_15))

    def test_a_purchase_and_its_delivery_follow_the_rule(self):
        self.buy("2026-11-02", 5, 100)
        purchase = self.purchase()
        self.assertEqual(clock(purchase.date_issued), AT_15)
        self.assertEqual((local_day(purchase.delivery), clock(purchase.delivery)),
                         (date(2026, 11, 2), AT_15))

    def test_editing_the_date_keeps_the_first_time(self):
        today = timezone.localdate()
        sale = self.sell(today.isoformat(), 1, 150)
        first = clock(sale.date_issued)
        yesterday = today - timedelta(days=1)
        response = self.client.patch(f"/sales-invoices/{sale.id}/", {
            "date_issued": f"{yesterday}T12:00:00"}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        sale.refresh_from_db()
        self.assertEqual((local_day(sale.date_issued), clock(sale.date_issued)), (yesterday, first))

    def test_an_edit_that_keeps_the_date_keeps_the_time(self):
        sale = self.sell("2026-11-03", 1, 150)
        moment = sale.date_issued
        response = self.client.patch(f"/sales-invoices/{sale.id}/", {
            "date_issued": "2026-11-03T12:00:00", "notes": "fixed"}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        sale.refresh_from_db()
        self.assertEqual(sale.date_issued, moment)

    def test_a_return_follows_the_rule_and_reads_as_a_date(self):
        sale = self.sell("2026-11-03", 2, 150)
        returned = self.return_line(sale, 1, "2026-11-05")
        self.assertEqual(clock(returned.return_date), AT_15)
        body = self.client.get(f"/returned-items/{returned.id}/").json()
        self.assertEqual(body["return_date"], "2026-11-05")

    def test_the_api_still_shows_dates(self):
        self.buy("2026-11-02", 5, 100)
        purchase = self.purchase()
        body = self.client.get(f"/purchase-invoices/{purchase.id}/").json()
        self.assertEqual(body["delivery"], "2026-11-02")
        self.assertTrue(body["date_issued"].startswith("2026-11-02T15:00:00"))

    def test_a_date_given_to_a_query_is_refused(self):
        with self.assertRaises(TypeError):
            list(ReturnedItem.objects.filter(return_date__gt=date(2026, 11, 1)))
        # The date part still works.
        self.assertEqual(ReturnedItem.objects.filter(return_date__date__gt=date(2026, 11, 1)).count(), 0)


class SameDayTests(DeleteFixture):
    """The 18 Dec example of plan 6.3, on today."""

    def setUp(self):
        super().setUp()
        self.today = timezone.localdate()
        self.yesterday = self.today - timedelta(days=1)

    def test_a_sale_after_a_count_today_moves_stock(self):
        self.buy("2026-11-01", 30, 100)
        self.count(20, self.today.isoformat())
        self.sell(self.today.isoformat(), 2, 150)
        self.assert_stock(18)

    def test_a_sale_typed_before_the_count_today_is_in_it(self):
        self.buy("2026-11-01", 30, 100)
        sale = self.sell(self.today.isoformat(), 2, 150)
        self.count(20, self.today.isoformat())
        self.assert_stock(20)
        # Issued before the count: the delete gives nothing back.
        self.delete("sales-invoices", [sale.id])
        self.assert_stock(20)

    def test_deleting_a_sale_after_a_count_today_gives_it_back(self):
        self.buy("2026-11-01", 30, 100)
        self.count(20, self.today.isoformat())
        sale = self.sell(self.today.isoformat(), 2, 150)
        self.assert_stock(18)
        self.delete("sales-invoices", [sale.id])
        self.assert_stock(20)

    def test_a_back_dated_bill_on_a_back_dated_counts_day_comes_after_it(self):
        """A back-dated count is 9:00, the day's back-dated bills 15:00, so
        they move stock (owner, 24 Dec 2026)."""
        self.buy("2026-11-01", 30, 100)
        self.count(20, self.yesterday.isoformat())
        self.assertEqual(clock(self.stock().stock_counted_at), datetime.time(9, 0))
        self.sell(self.yesterday.isoformat(), 2, 150)
        self.assert_stock(18)

    def test_a_count_saved_at_15_00_still_ties_with_that_days_bills(self):
        """Counts saved before the 9:00 rule keep the 15:00 the migration
        gave them, so a bill back-dated to that day stays held back."""
        self.buy("2026-11-01", 30, 100)
        self.count(20, self.yesterday.isoformat())
        InventoryItem.objects.filter(pk=self.stock().pk).update(
            stock_counted_at=at(self.yesterday, datetime.time(15, 0)))
        self.sell(self.yesterday.isoformat(), 2, 150)
        self.assertEqual(self.stock().quantity, 20)


class MigrationStepTests(DeleteFixture):
    """root/moment_migrations.py on SQLite: every value at 15:00 Karachi time
    on its Karachi date."""

    def raw(self, sql, params=()):
        with connection.cursor() as cursor:
            cursor.execute(sql, params)

    def test_a_date_becomes_15_00_that_day(self):
        sale = self.sell("2026-11-03", 2, 150)
        returned = self.return_line(sale, 1, "2026-11-05")
        self.raw('UPDATE sales_returneditem SET return_date = %s WHERE id = %s', ['2026-11-05', returned.id])
        backdated([('sales', 'returneditem', 'return_date')], 'date')(apps, connection.schema_editor())
        returned.refresh_from_db()
        self.assertEqual((local_day(returned.return_date), clock(returned.return_date)),
                         (date(2026, 11, 5), AT_15))

    def test_a_time_keeps_its_karachi_date(self):
        sale = self.sell("2026-11-03", 1, 150)
        # 20:00 UTC on 17 Dec is 01:00 on 18 Dec in Karachi.
        late = datetime.datetime(2026, 12, 17, 20, 0, tzinfo=datetime.timezone.utc)
        SalesInvoice.objects.filter(pk=sale.pk).update(date_issued=late)
        backdated([('sales', 'salesinvoice', 'date_issued')], 'time')(apps, connection.schema_editor())
        sale.refresh_from_db()
        self.assertEqual((local_day(sale.date_issued), clock(sale.date_issued)),
                         (date(2026, 12, 18), AT_15))
