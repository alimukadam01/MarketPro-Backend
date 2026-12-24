"""
Count history and deleting a wrong count (plans/stock-count-fixes.md 6.4),
and the History cutover date (6.5). Through the API, as a user would.
"""
from datetime import date, timedelta

from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework.test import APIClient

from root.models import Employee, EmployeeAccess
from root.moments import local_day

from .models import InventoryCostEntry, LocationStock
from .tests_locations import LocationFixture

User = get_user_model()


def days_ago(number):
    return timezone.localdate() - timedelta(days=number)


class CountHistoryFixture(LocationFixture):

    def url(self, tail=""):
        item = self.stock()
        return f"/inventory/{item.inventory_id}/items/{item.id}/{tail}"

    def counts(self, location=None, client=None):
        query = f"?location={location.id}" if location else ""
        response = (client or self.client).get(self.url(f"counts/{query}"))
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()["results"]

    def entry(self, location=None, number=0):
        """A count row, newest first: the default's without a location."""
        rows = (InventoryCostEntry.objects.filter(inventory_item=self.stock(), entry_type="count")
                if location is None else
                InventoryCostEntry.objects.filter(inventory_item=self.stock(),
                                                  entry_type="location_count", location=location))
        return rows.order_by("-effective_date", "-id")[number]

    def preview(self, entry, expect=200, client=None):
        response = (client or self.client).post(self.url(f"counts/{entry.id}/delete-preview/"))
        self.assertEqual(response.status_code, expect, response.content)
        return response.json()

    def remove(self, entry, expect=204, client=None):
        response = (client or self.client).delete(self.url(f"counts/{entry.id}/"))
        self.assertEqual(response.status_code, expect, response.content)
        return response

    def assert_settled(self, quantity):
        """The stock row, its locations and its history all agree."""
        self.assertEqual(self.stock().quantity, quantity)
        self.assertEqual(self.last_quantity_after(), quantity)
        self.assert_adds_up()


class ListTests(CountHistoryFixture):

    def test_each_location_lists_its_own_counts_newest_first(self):
        self.buy("2026-11-01", 10, 100)
        self.one(self.shop, self.store, 3)
        self.count({self.shop: (6, days_ago(2))})
        self.count({self.store: (5, days_ago(1))})
        self.count({self.shop: (4, None)})
        shop = self.counts()
        self.assertEqual([(r["counted_at"], r["counted"], r["is_latest"]) for r in shop],
                         [(timezone.localdate().isoformat(), 4, True),
                          (days_ago(2).isoformat(), 6, False)])
        # A back-dated count is 9:00 that day (owner, 24 Dec 2026).
        self.assertEqual(shop[1]["time"], "09:00")
        store = self.counts(self.store)
        self.assertEqual([(r["counted_at"], r["counted"]) for r in store],
                         [(days_ago(1).isoformat(), 5)])
        self.assertEqual(store[0]["time"], "09:00")
        self.assertEqual(self.counts(self.godown), [])

    def test_a_location_count_keeps_where_and_what(self):
        self.buy("2026-11-01", 10, 100)
        self.count({self.store: (5, None)})
        entry = self.entry(self.store)
        self.assertEqual((entry.location_id, entry.counted_quantity, entry.quantity),
                         (self.store.id, 5, 5))

    def test_the_cost_history_shows_the_current_name(self):
        """The saved text names the location as it was; the history shows
        the name it has now, and the saved one once the location is gone."""
        self.buy("2026-11-01", 10, 100)
        self.count({self.store: (5, days_ago(2))})
        self.count({self.store: (4, days_ago(3))})  # before the latest: history only
        self.store.name = "Back Store"
        self.store.save()

        def references():
            rows = self.client.get(self.url("cost-history/")).json()["results"]
            return sorted(r["reference"] for r in rows if r["type"] == "location_count")
        self.assertEqual(references(), [
            "Counted at Back Store: 0 to 5",
            f"Counted at Back Store: 4, before the latest count there "
            f"({days_ago(2):%d/%m/%Y}), history only",
        ])
        InventoryCostEntry.objects.filter(entry_type="location_count").update(location=None)
        self.assertTrue(all("Back Store" not in r for r in references()))


class CreatedWithLocationsTests(CountHistoryFixture):
    """Counts typed at other locations on Create Inventory Item go into
    those locations' histories as +0 rows: the units are already in the
    opening count's total (owner, 23 Dec 2026)."""

    def create(self):
        self.buy("2026-11-01", 1, 100)
        inventory = self.stock().inventory_id
        response = self.client.post(f"/inventory/{inventory}/items/", {
            "product": self.other.id, "unit_cost": 50, "unit_price": 80,
            "locations": [
                {"location": self.shop.id, "quantity": 20, "counted_at": days_ago(3).isoformat()},
                {"location": self.store.id, "quantity": 20, "counted_at": days_ago(3).isoformat()},
                {"location": self.godown.id, "quantity": 0, "counted_at": None},
            ],
        }, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        self.product = self.other

    def stock(self, product=None):
        return super().stock(product or getattr(self, "product", None))

    def test_each_location_lists_the_count_typed_on_create(self):
        self.create()
        store = self.counts(self.store)
        self.assertEqual([(r["counted_at"], r["counted"], r["is_latest"]) for r in store],
                         [(days_ago(3).isoformat(), 20, True)])
        self.assertEqual([r["counted"] for r in self.counts()], [20])
        # A location left at 0 was not counted, so it lists nothing.
        self.assertEqual(self.counts(self.godown), [])
        entry = self.entry(self.store)
        self.assertEqual((entry.quantity, entry.counted_quantity), (0, 20))
        self.assert_settled(40)

    def test_the_history_shows_the_current_name(self):
        self.create()
        self.store.name = "Back Store"
        self.store.save()
        rows = self.client.get(self.url("cost-history/")).json()["results"]
        self.assertEqual([r["reference"] for r in rows if r["type"] == "location_count"],
                         ["Counted at Back Store: 20, when the item was created"])

    def test_deleting_it_changes_only_the_history(self):
        self.create()
        self.remove(self.entry(self.store))
        self.assertEqual(self.counts(self.store), [])
        self.assertEqual(LocationStock.objects.get(inventory_item=self.stock(),
                                                   location=self.store).quantity, 20)
        self.assert_settled(40)

    def test_a_later_count_there_works_as_usual(self):
        self.create()
        self.count({self.store: (15, None)})
        self.assertEqual([r["counted"] for r in self.counts(self.store)], [15, 20])
        self.assert_settled(35)


class DefaultDeleteTests(CountHistoryFixture):

    def test_deleting_the_only_count_lets_the_held_back_sale_move_stock(self):
        """10 bought, counted 8 yesterday, then a sale of 3 dated the day
        before typed in (held back: before the count). Deleting the count:
        10 - 3 = 7."""
        self.buy("2026-11-01", 10, 100)
        self.count({self.shop: (8, days_ago(1))})
        self.sell(days_ago(2).isoformat(), 3)
        self.assert_settled(8)
        entry = self.entry()

        preview = self.preview(entry)
        self.assertEqual((preview["stock_before"], preview["stock_after"], preview["sales_lines"],
                          preview["is_latest"], preview["held_from"]), (8, 7, 1, True, None))
        # The preview changed nothing.
        self.assert_settled(8)
        self.assertTrue(InventoryCostEntry.objects.filter(pk=entry.pk).exists())

        self.remove(entry)
        item = self.stock()
        self.assertIsNone(item.stock_counted_at)
        self.assert_settled(7)
        self.assertEqual(self.counts(), [])

    def test_deleting_the_latest_goes_back_to_the_count_before(self):
        self.buy("2026-11-01", 10, 100)
        self.count({self.shop: (8, days_ago(2))})
        self.sell(days_ago(1).isoformat(), 2)
        self.count({self.shop: (5, None)})
        self.assert_settled(5)
        self.assertEqual(self.preview(self.entry())["held_from"], days_ago(2).isoformat())
        self.remove(self.entry())
        self.assertEqual(local_day(self.stock().stock_counted_at), days_ago(2))
        self.assert_settled(6)

    def test_deleting_an_older_one_changes_only_the_history(self):
        self.buy("2026-11-01", 10, 100)
        self.count({self.shop: (8, days_ago(2))})
        self.count({self.shop: (5, days_ago(1))})
        preview = self.preview(self.entry(number=1))
        self.assertEqual((preview["stock_before"], preview["stock_after"], preview["is_latest"]),
                         (5, 5, False))
        self.remove(self.entry(number=1))
        self.assertEqual(local_day(self.stock().stock_counted_at), days_ago(1))
        self.assert_settled(5)
        self.assertEqual(len(self.counts()), 1)


class LocationDeleteTests(CountHistoryFixture):

    def test_deleting_the_latest_takes_back_what_it_changed(self):
        self.buy("2026-11-01", 10, 100)
        self.one(self.shop, self.store, 3)
        self.count({self.store: (5, None)})
        self.assert_settled(12)
        preview = self.preview(self.entry(self.store))
        self.assertEqual((preview["stock_before"], preview["stock_after"], preview["location"]),
                         (12, 10, "Store"))
        self.remove(self.entry(self.store))
        row = LocationStock.objects.get(location=self.store)
        self.assertEqual((row.quantity, row.counted_at), (3, None))
        self.assertEqual(self.at(self.shop), 7)
        self.assert_settled(10)

    def test_deleting_the_latest_keeps_the_count_before(self):
        self.buy("2026-11-01", 10, 100)
        self.count({self.store: (4, days_ago(2))})
        self.count({self.store: (6, days_ago(1))})
        self.remove(self.entry(self.store))
        row = LocationStock.objects.get(location=self.store)
        self.assertEqual((row.quantity, local_day(row.counted_at)), (4, days_ago(2)))
        self.assert_settled(14)

    def test_deleting_an_older_one_hands_its_change_to_the_next(self):
        """Store counted 4 (+4), the shop 7 (total 11), the store 6 (+2): 13.
        Without the first store count the store held 0 at the shop's count
        (total 7), and its later count found +6: still 13."""
        self.buy("2026-11-01", 10, 100)
        self.count({self.store: (4, days_ago(3))})
        self.count({self.shop: (7, days_ago(2))})
        self.count({self.store: (6, days_ago(1))})
        self.assert_settled(13)
        self.remove(self.entry(self.store, number=1))
        self.assertEqual(self.entry(self.store).quantity, 6)
        self.assertEqual(self.entry().quantity, 7)
        self.assertEqual((self.at(self.shop), self.at(self.store)), (7, 6))
        self.assert_settled(13)

    def test_refused_below_zero(self):
        self.buy("2026-11-01", 10, 100)
        self.one(self.shop, self.store, 3)
        self.count({self.store: (5, days_ago(1))})
        self.one(self.store, self.shop, 4)
        self.assertEqual(self.at(self.store), 1)
        self.remove(self.entry(self.store), expect=400)
        self.preview(self.entry(self.store), expect=400)
        self.assert_settled(12)

    def test_refused_at_a_deleted_location(self):
        self.buy("2026-11-01", 10, 100)
        self.count({self.godown: (2, None)})
        self.assertEqual(self.delete_location(self.godown).status_code, 204)
        entry = InventoryCostEntry.objects.get(inventory_item=self.stock(), entry_type="location_count")
        self.assertIsNone(entry.location_id)
        self.remove(entry, expect=400)

    def test_another_rows_count_is_not_found(self):
        self.buy("2026-11-01", 10, 100)
        self.buy("2026-11-01", 10, 100, product=self.other)
        self.count({self.store: (5, None)})
        other = self.stock(self.other)
        entry = self.entry(self.store)
        response = self.client.delete(
            f"/inventory/{other.inventory_id}/items/{other.id}/counts/{entry.id}/")
        self.assertEqual(response.status_code, 400, response.content)


class PermissionTests(CountHistoryFixture):

    def setUp(self):
        super().setUp()
        self.staff = User.objects.create_user(email="counter@example.com", password="pw-for-tests",
                                              role=User.EMPLOYEE)
        employee = Employee.objects.create(user=self.staff, business=self.business,
                                           created_by=self.user)
        self.access = EmployeeAccess.objects.create(
            employee=employee, permissions={"inventory": {"view": True, "edit": False}})
        self.staff_client = APIClient()
        self.staff_client.force_authenticate(self.staff)

    def test_viewing_is_open_deleting_needs_edit(self):
        self.buy("2026-11-01", 10, 100)
        self.count({self.shop: (8, None)})
        self.assertEqual(len(self.counts(client=self.staff_client)), 1)
        self.preview(self.entry(), expect=403, client=self.staff_client)
        self.remove(self.entry(), expect=403, client=self.staff_client)
        self.access.permissions = {"inventory": {"view": True, "edit": True}}
        self.access.save()
        self.remove(self.entry(), client=self.staff_client)
        self.assertEqual(self.counts(), [])


class CutoverTests(CountHistoryFixture):

    def history(self):
        response = self.client.get(self.url("cost-history/"))
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def test_empty_shows_everything(self):
        self.buy("2026-11-01", 10, 100)
        self.sell("2026-11-05", 2)
        body = self.history()
        self.assertEqual((body["cutover"], body["count"]), (None, 2))
        self.assertEqual(body["results"][0]["time"], "15:00")

    def test_set_hides_what_came_before_and_can_be_cleared(self):
        self.buy("2026-11-01", 10, 100)
        self.sell("2026-11-05", 2)
        response = self.client.patch(self.url(), {"history_cutover_date": "2026-11-05"}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        body = self.history()
        self.assertEqual((body["cutover"], body["count"]), ("2026-11-05", 1))
        # Nothing about the stock changed.
        self.assertEqual(self.stock().quantity, 8)
        response = self.client.patch(self.url(), {"history_cutover_date": None}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.history()["count"], 2)

    def test_set_when_creating(self):
        self.buy("2026-11-01", 1, 100)
        inventory = self.stock().inventory_id
        response = self.client.post(f"/inventory/{inventory}/items/", {
            "product": self.other.id, "unit_cost": 50, "unit_price": 80,
            "locations": [{"location": self.shop.id, "quantity": 4, "counted_at": None}],
            "history_cutover_date": "2026-12-01",
        }, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        item = self.stock(self.other)
        self.assertEqual(item.history_cutover_date, date(2026, 12, 1))

    def test_future_date_refused(self):
        self.buy("2026-11-01", 10, 100)
        tomorrow = (timezone.localdate() + timedelta(days=1)).isoformat()
        response = self.client.patch(self.url(), {"history_cutover_date": tomorrow}, format="json")
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("history_cutover_date", response.json())
        self.assertIsNone(self.stock().history_cutover_date)
        today = timezone.localdate().isoformat()
        response = self.client.patch(self.url(), {"history_cutover_date": today}, format="json")
        self.assertEqual(response.status_code, 200, response.content)

    def test_future_date_refused_when_creating(self):
        self.buy("2026-11-01", 1, 100)
        inventory = self.stock().inventory_id
        tomorrow = (timezone.localdate() + timedelta(days=1)).isoformat()
        response = self.client.post(f"/inventory/{inventory}/items/", {
            "product": self.other.id, "unit_cost": 50, "unit_price": 80,
            "locations": [{"location": self.shop.id, "quantity": 4, "counted_at": None}],
            "history_cutover_date": tomorrow,
        }, format="json")
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("history_cutover_date", response.json())
