"""
Location-wise stock (plans/location-stock.md, inventory/locations.py).

Only non-default locations store units; the default holds the rest. Run
through the API, as a user would.
"""
from root.moments import local_day
from datetime import timedelta

from django.utils import timezone

from root.models import Location

from .locations import holdings_at, quantity_at
from .models import InventoryCostEntry, LocationStock, StockTransfer
from .tests_costing import CostFixture


class LocationFixture(CostFixture):

    def setUp(self):
        super().setUp()
        self.shop = Location.objects.create(business=self.business, name="Shop", address="-",
                                            is_default=True)
        self.store = Location.objects.create(business=self.business, name="Store", address="-")
        self.godown = Location.objects.create(business=self.business, name="Godown", address="-")

    def at(self, location, product=None):
        return quantity_at(self.stock(product), Location.objects.get(pk=location.pk))

    def transfer(self, source, target, lines, expect=201, **extra):
        response = self.client.post("/stock-transfers/", {
            "from_location": source.id, "to_location": target.id,
            "items": [{"inventory_item": self.stock(product).id, "quantity": quantity}
                      for product, quantity in lines],
            **extra,
        }, format="json")
        self.assertEqual(response.status_code, expect, response.content)
        return response.json()

    def delete_location(self, location):
        return self.client.delete(f"/locations/{location.id}/", {"confirm_name": f" {location.name.lower()} "},
                                  format="json")

    def one(self, source, target, quantity, expect=201):
        return self.transfer(source, target, [(self.tin, quantity)], expect=expect)

    def count(self, rows, expect=200, **extra):
        """Save the stock row's form: {location: (quantity, counted_at)}."""
        item = self.stock()
        response = self.client.patch(f"/inventory/{item.inventory_id}/items/{item.id}/", {
            "locations": [{"location": location.id, "quantity": quantity,
                           "counted_at": day.isoformat() if day else None}
                          for location, (quantity, day) in rows.items()],
            **extra,
        }, format="json")
        self.assertEqual(response.status_code, expect, response.content)
        return response.json()

    def last_quantity_after(self, product=None):
        """The cost history's last quantity: must be the stock row's."""
        from .costing import SAME_DAY_ORDER
        entries = InventoryCostEntry.objects.filter(inventory_item=self.stock(product))
        return max(entries, key=lambda e: (e.effective_date, SAME_DAY_ORDER[e.entry_type],
                                           e.id)).quantity_after

    def assert_adds_up(self, product=None):
        item = self.stock(product)
        total = sum(quantity_at(item, location)
                    for location in Location.objects.filter(business=self.business))
        self.assertEqual(total, item.quantity)


class RemainderTests(LocationFixture):

    def test_purchases_and_sales_land_on_the_default(self):
        self.buy("2026-11-01", 10, 100)
        self.one(self.shop, self.store, 3)
        self.buy("2026-11-02", 5, 100)
        self.assertEqual((self.at(self.shop), self.at(self.store)), (12, 3))
        self.sell("2026-11-03", 4)
        self.assertEqual((self.at(self.shop), self.at(self.store)), (8, 3))
        self.assert_adds_up()

    def test_the_default_can_go_negative_on_a_sale(self):
        """Default 2, store 8, sale of 5: default -3 (owner, 11 Dec 2026)."""
        self.buy("2026-11-01", 10, 100)
        self.one(self.shop, self.store, 8)
        self.sell("2026-11-02", 5)
        self.assertEqual((self.at(self.shop), self.at(self.store), self.stock().quantity), (-3, 8, 5))
        self.assert_adds_up()

    def test_a_count_moves_the_default_by_the_difference(self):
        self.buy("2026-11-01", 10, 100)
        self.one(self.shop, self.store, 3)
        response = self.edit_item(quantity=6)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual((self.at(self.shop), self.at(self.store)), (3, 3))


class TransferTests(LocationFixture):

    def test_a_transfer_moves_units_and_no_cost(self):
        self.buy("2026-11-01", 10, 100)
        history = InventoryCostEntry.objects.count()
        body = self.one(self.shop, self.store, 4)
        self.assertEqual(body["number"], "TR-0001")
        self.assertEqual(body["date"], timezone.localdate().isoformat())
        self.assertEqual((self.at(self.shop), self.at(self.store)), (6, 4))
        self.assertEqual(InventoryCostEntry.objects.count(), history)
        self.assertEqual(self.stock().quantity, 10)

    def test_capped_at_what_the_from_location_holds(self):
        self.buy("2026-11-01", 10, 100)
        self.one(self.shop, self.store, 4)
        refused = self.one(self.store, self.godown, 5, expect=400)
        self.assertIn("Store holds 4", refused["detail"])
        refused = self.one(self.shop, self.godown, 7, expect=400)
        self.assertIn("Shop holds 6", refused["detail"])
        self.assertEqual(StockTransfer.objects.count(), 1)

    def test_between_two_non_default_locations(self):
        self.buy("2026-11-01", 10, 100)
        self.one(self.shop, self.store, 4)
        self.one(self.store, self.godown, 4)
        self.assertEqual((self.at(self.shop), self.at(self.store), self.at(self.godown)), (6, 0, 4))
        self.assertFalse(LocationStock.objects.filter(location=self.store).exists())

    def test_refused_as_a_whole(self):
        self.buy("2026-11-01", 10, 100)
        self.buy("2026-11-01", 2, 100, product=self.other)
        self.transfer(self.shop, self.store, [(self.tin, 3), (self.other, 5)], expect=400)
        self.assertEqual(self.at(self.store), 0)
        self.assertEqual(StockTransfer.objects.count(), 0)

    def test_dated_today_only(self):
        self.buy("2026-11-01", 10, 100)
        self.transfer(self.shop, self.store, [(self.tin, 1)], expect=400, date="2026-11-01")
        self.transfer(self.shop, self.store, [(self.tin, 1)],
                      date=timezone.localdate().isoformat())

    def test_same_location_and_duplicate_lines_refused(self):
        self.buy("2026-11-01", 10, 100)
        self.one(self.shop, self.shop, 1, expect=400)
        self.transfer(self.shop, self.store, [(self.tin, 1), (self.tin, 2)], expect=400)

    def test_edit_puts_back_then_applies(self):
        self.buy("2026-11-01", 10, 100)
        body = self.one(self.shop, self.store, 4)
        response = self.client.put(f"/stock-transfers/{body['id']}/", {
            "from_location": self.shop.id, "to_location": self.godown.id,
            "items": [{"inventory_item": self.stock().id, "quantity": 10}],
        }, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual((self.at(self.shop), self.at(self.store), self.at(self.godown)), (0, 0, 10))
        self.assertEqual(response.json()["date"], body["date"])

    def test_delete_puts_back(self):
        self.buy("2026-11-01", 10, 100)
        body = self.one(self.shop, self.store, 4)
        self.assertEqual(self.client.delete(f"/stock-transfers/{body['id']}/").status_code, 204)
        self.assertEqual((self.at(self.shop), self.at(self.store)), (10, 0))

    def test_delete_refused_when_the_units_moved_on(self):
        self.buy("2026-11-01", 10, 100)
        first = self.one(self.shop, self.store, 4)
        self.one(self.store, self.godown, 4)
        response = self.client.delete(f"/stock-transfers/{first['id']}/")
        self.assertEqual(response.status_code, 400)
        self.assertIn("Store no longer holds", response.json()["detail"])
        self.assertEqual(self.at(self.godown), 4)

    def test_putting_back_into_the_default_may_go_negative(self):
        self.buy("2026-11-01", 10, 100)
        body = self.one(self.shop, self.store, 4)
        self.sell("2026-11-02", 6)
        back = self.one(self.store, self.shop, 4)
        self.sell("2026-11-03", 3)   # the shop holds 4, then 1
        self.assertEqual(self.client.delete(f"/stock-transfers/{back['id']}/").status_code, 204)
        self.assertEqual((self.at(self.shop), self.at(self.store)), (-3, 4))
        self.assertEqual(self.client.delete(f"/stock-transfers/{body['id']}/").status_code, 204)
        self.assert_adds_up()

    def test_list_and_holdings(self):
        self.buy("2026-11-01", 10, 100)
        self.one(self.shop, self.store, 4)
        rows = self.client.get("/stock-transfers/").json()
        self.assertEqual((rows[0]["item_count"], rows[0]["total_quantity"]), (1, 4))
        held = self.client.get(f"/stock-transfers/holdings/?location={self.store.id}").json()
        self.assertEqual([r["quantity"] for r in held["results"]], [4])
        self.assertEqual(holdings_at(self.shop), {self.stock().id: 6})

    def test_a_stock_row_on_a_transfer_cannot_be_deleted(self):
        self.buy("2026-11-01", 10, 100)
        self.one(self.shop, self.store, 4)
        item = self.stock()
        response = self.client.delete(f"/inventory/{item.inventory_id}/items/{item.id}/")
        self.assertEqual(response.status_code, 400)
        self.assertIn("stock transfer", response.json()["detail"])


class DefaultTests(LocationFixture):

    def test_making_another_default_moves_no_figure(self):
        self.buy("2026-11-01", 10, 100)
        self.one(self.shop, self.store, 4)
        self.one(self.shop, self.godown, 1)
        before = {loc.name: self.at(loc) for loc in (self.shop, self.store, self.godown)}
        response = self.client.post(f"/locations/{self.store.id}/make-default/")
        self.assertEqual(response.status_code, 200, response.content)
        after = {loc.name: self.at(loc) for loc in (self.shop, self.store, self.godown)}
        self.assertEqual(before, after)
        self.assertTrue(Location.objects.get(pk=self.store.pk).is_default)
        self.assertFalse(LocationStock.objects.filter(location=self.store).exists())
        self.buy("2026-11-02", 2, 100)   # now lands on the store
        self.assertEqual(self.at(self.store), 6)

    def test_refused_while_the_old_default_is_negative(self):
        self.buy("2026-11-01", 10, 100)
        self.one(self.shop, self.store, 8)
        self.sell("2026-11-02", 5)
        response = self.client.post(f"/locations/{self.store.id}/make-default/")
        self.assertEqual(response.status_code, 400)
        self.assertTrue(Location.objects.get(pk=self.shop.pk).is_default)

    def test_the_first_location_becomes_the_default(self):
        Location.objects.filter(business=self.business).delete()
        response = self.client.post("/locations/", {"name": "Main", "address": "-"}, format="json")
        self.assertTrue(response.json()["is_default"])
        response = self.client.post("/locations/", {"name": "Second", "address": "-"}, format="json")
        self.assertFalse(response.json()["is_default"])


class DeleteLocationTests(LocationFixture):

    def test_its_stock_is_written_off(self):
        self.buy("2026-11-01", 10, 100)
        self.one(self.shop, self.store, 4)
        preview = self.client.get(f"/locations/{self.store.id}/delete-preview/").json()
        self.assertEqual((preview["units"], preview["value"], preview["transfers"]), (4, 400, 1))

        refused = self.client.delete(f"/locations/{self.store.id}/")
        self.assertEqual(refused.status_code, 400)
        self.assertIn("Type its name", refused.json()["detail"])
        self.assertEqual(self.delete_location(self.store).status_code, 204)
        item = self.stock()
        self.assertEqual((item.quantity, item.quantity_on_hand, item.unit_cost), (6, 6, 100))
        entry = InventoryCostEntry.objects.get(inventory_item=item, entry_type="write_off")
        self.assertEqual((entry.quantity, entry.quantity_after, entry.average_after), (-4, 6, 100))
        self.assertEqual(self.at(self.shop), 6)
        # The transfer keeps the name; it can no longer be changed.
        transfer = StockTransfer.objects.get()
        self.assertEqual((transfer.to_location, transfer.to_name), (None, "Store"))
        response = self.client.delete(f"/stock-transfers/{transfer.id}/")
        self.assertEqual(response.status_code, 400)

    def test_a_write_off_is_not_a_count(self):
        self.buy("2026-11-01", 10, 100)
        self.one(self.shop, self.store, 4)
        self.delete_location(self.store)
        self.assertIsNone(self.stock().stock_counted_at)
        self.assertFalse(InventoryCostEntry.objects.filter(entry_type="count").exists())
        self.sell("2026-11-02", 2)
        self.assertEqual(self.stock().quantity, 4)

    def test_profit_does_not_move(self):
        self.buy("2026-11-01", 10, 100)
        sale = self.sell("2026-11-02", 2)
        self.one(self.shop, self.store, 4)
        self.delete_location(self.store)
        self.assertEqual(self.sale_cost(sale), 100)

    def test_the_default_cannot_be_deleted(self):
        response = self.client.delete(f"/locations/{self.shop.id}/")
        self.assertEqual(response.status_code, 400)
        self.assertIn("default", response.json()["detail"])

    def test_bulk_delete_only_empty_locations(self):
        self.buy("2026-11-01", 10, 100)
        self.one(self.shop, self.store, 4)
        response = self.client.post("/locations/bulk-delete/",
                                    {"location_ids": [self.store.id, self.godown.id]}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertTrue(Location.objects.filter(pk=self.godown.pk).exists())
        response = self.client.post("/locations/bulk-delete/",
                                    {"location_ids": [self.godown.id]}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Location.objects.filter(pk=self.godown.pk).exists())

    def test_a_write_off_lowers_a_count_dated_today(self):
        """A count today recorded the total with the store's units in it; the
        write-off after it must not be undone by the cost history."""
        self.buy("2026-11-01", 10, 100)
        self.one(self.shop, self.store, 4)
        self.count({self.shop: (5, None)})   # total 9
        self.delete_location(self.store)
        self.assertEqual(self.stock().quantity, 5)
        self.assertEqual(self.last_quantity_after(), 5)


class CountTests(LocationFixture):
    """The stock row's form: one row per location, each with its own count
    date (owner, 11 Dec 2026). Only the default's is the stock count."""

    def test_the_detail_lists_every_location(self):
        self.buy("2026-11-01", 10, 100)
        self.one(self.shop, self.store, 3)
        item = self.stock()
        body = self.client.get(f"/inventory/{item.inventory_id}/items/{item.id}/").json()
        self.assertEqual([(r["name"], r["is_default"], r["quantity"]) for r in body["locations"]],
                         [("Shop", True, 7), ("Godown", False, 0), ("Store", False, 3)])

    def test_a_count_elsewhere_sets_only_that_location(self):
        self.buy("2026-11-01", 10, 100)
        self.one(self.shop, self.store, 3)
        self.count({self.store: (5, None)})
        item = self.stock()
        self.assertEqual((self.at(self.shop), self.at(self.store), item.quantity), (7, 5, 12))
        self.assertIsNone(item.stock_counted_at)   # not the stock count
        entry = InventoryCostEntry.objects.get(entry_type="location_count")
        self.assertEqual((entry.quantity, local_day(entry.effective_date)), (2, timezone.localdate()))
        self.assertEqual(local_day(LocationStock.objects.get(location=self.store).counted_at),
                         timezone.localdate())
        self.assertEqual(self.last_quantity_after(), 12)

    def test_a_count_at_the_default_keeps_the_others(self):
        self.buy("2026-11-01", 10, 100)
        self.one(self.shop, self.store, 3)
        self.count({self.shop: (5, None)})
        item = self.stock()
        self.assertEqual((self.at(self.shop), self.at(self.store), item.quantity), (5, 3, 8))
        self.assertEqual(local_day(item.stock_counted_at), timezone.localdate())
        self.assertEqual(InventoryCostEntry.objects.get(entry_type="count").quantity, 8)

    def test_a_late_count_at_the_default_carries_sales_and_transfers(self):
        """Counted 9 at the shop two days ago; since then 2 sold and 4 moved to
        the store. Shop 3, store 4, total 7; the count's total on its day 9."""
        counted = timezone.localdate() - timedelta(days=2)
        self.buy("2026-11-01", 10, 100)
        self.sell(date_before_today().isoformat(), 2)
        self.one(self.shop, self.store, 4)
        self.count({self.shop: (9, counted)})
        item = self.stock()
        self.assertEqual((self.at(self.shop), self.at(self.store), item.quantity), (3, 4, 7))
        self.assertEqual(InventoryCostEntry.objects.get(entry_type="count").quantity, 9)
        self.assertEqual(self.last_quantity_after(), 7)
        moved = self.client.get(
            f"/inventory/{item.inventory_id}/items/{item.id}/movements-after/?date={counted}").json()
        self.assertEqual((moved["sold"], moved["transferred_out"], moved["net"]), (2, 4, -6))

    def test_a_late_count_elsewhere_corrects_a_later_stock_count(self):
        self.buy("2026-11-01", 10, 100)
        self.count({self.shop: (8, date_before_today())})
        self.count({self.store: (4, timezone.localdate() - timedelta(days=2))})
        item = self.stock()
        self.assertEqual((self.at(self.shop), self.at(self.store), item.quantity), (8, 4, 12))
        self.assertEqual(InventoryCostEntry.objects.get(entry_type="count").quantity, 12)
        self.assertEqual(self.last_quantity_after(), 12)

    def test_both_in_one_save(self):
        self.buy("2026-11-01", 10, 100)
        self.one(self.shop, self.store, 3)
        self.count({self.shop: (6, None), self.store: (1, None), self.godown: (2, None)})
        self.assertEqual((self.at(self.shop), self.at(self.store), self.at(self.godown),
                          self.stock().quantity), (6, 1, 2, 9))
        self.assertEqual(self.last_quantity_after(), 9)

    def test_an_unchanged_figure_with_a_new_date_is_a_count(self):
        """Any figure, any date (plans/stock-count-fixes.md 4.3): the same
        figure on a new date is recorded, +0 at a location."""
        self.buy("2026-11-01", 10, 100)
        self.one(self.shop, self.store, 3)
        day = date_before_today()
        self.count({self.store: (3, day)})
        row = LocationStock.objects.get(location=self.store)
        self.assertEqual((row.quantity, local_day(row.counted_at)), (3, day))
        entry = InventoryCostEntry.objects.get(entry_type="location_count")
        self.assertEqual(entry.quantity, 0)
        self.count({self.shop: (7, None)})  # nothing changed: not a count
        self.assertIsNone(self.stock().stock_counted_at)
        self.count({self.shop: (7, timezone.localdate())})
        item = self.stock()
        self.assertEqual((item.quantity, local_day(item.stock_counted_at)), (10, timezone.localdate()))
        self.assertEqual(InventoryCostEntry.objects.get(entry_type="count").quantity, 10)
        self.assertEqual(self.last_quantity_after(), 10)

    def test_a_count_older_than_the_latest_goes_into_the_history_only(self):
        self.buy("2026-11-01", 10, 100)
        yesterday = timezone.localdate() - timedelta(days=1)
        self.count({self.shop: (8, yesterday)})
        self.count({self.shop: (5, yesterday - timedelta(days=1))})
        item = self.stock()
        self.assertEqual((item.quantity, local_day(item.stock_counted_at)), (8, yesterday))
        self.assertEqual(InventoryCostEntry.objects.filter(entry_type="count").count(), 2)
        self.assertEqual(self.last_quantity_after(), 8)

    def test_a_location_count_older_than_its_latest_goes_into_the_history_only(self):
        self.buy("2026-11-01", 10, 100)
        yesterday = timezone.localdate() - timedelta(days=1)
        self.count({self.store: (4, yesterday)})
        self.count({self.store: (2, yesterday - timedelta(days=1))})
        self.assertEqual((self.at(self.store), self.stock().quantity), (4, 14))
        older = InventoryCostEntry.objects.filter(entry_type="location_count").order_by("id").last()
        self.assertEqual(older.quantity, 0)
        self.assertEqual(self.last_quantity_after(), 14)

    def test_location_counts_that_cancel_out_still_rebuild_the_history(self):
        """Problem 11: +2 at one location and -2 at another leave the total as
        it was; the history is rebuilt all the same."""
        self.buy("2026-11-01", 10, 100)
        self.one(self.shop, self.store, 3)
        self.one(self.shop, self.godown, 2)
        self.count({self.store: (5, None), self.godown: (0, None)})
        self.assertEqual(self.stock().quantity, 10)
        self.assertEqual(self.last_quantity_after(), 10)

    def test_refused_rows(self):
        self.buy("2026-11-01", 10, 100)
        self.count({self.store: (-1, None)}, expect=400)
        self.count({self.store: (1, timezone.localdate() + timedelta(days=1))}, expect=400)
        self.count({self.store: (1, None)}, expect=400, quantity=4)

    def test_create_with_locations(self):
        counted = date_before_today()
        inventory = self.stock().inventory_id if self.buy("2026-11-01", 1, 100) else None
        response = self.client.post(f"/inventory/{inventory}/items/", {
            "product": self.other.id, "unit_cost": 50, "unit_price": 80,
            "locations": [{"location": self.shop.id, "quantity": 5, "counted_at": counted.isoformat()},
                          {"location": self.store.id, "quantity": 3, "counted_at": None},
                          {"location": self.godown.id, "quantity": 0}],
        }, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        item = self.stock(self.other)
        self.assertEqual((item.quantity, local_day(item.stock_counted_at)), (8, counted))
        self.assertEqual((self.at(self.shop, self.other), self.at(self.store, self.other),
                          self.at(self.godown, self.other)), (5, 3, 0))
        self.assertEqual(InventoryCostEntry.objects.get(inventory_item=item, entry_type="count")
                         .quantity, 8)
def date_before_today():
    return timezone.localdate() - timedelta(days=1)
