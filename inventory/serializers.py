from django.db import transaction
from django.utils import timezone
from rest_framework import serializers
from root.serializers import BaseItemSerializer, ProductVariantSerializer, SimpleProductVariantSerializer
from root.models import Location
from root.moments import DayField, local_day, new_count_moment
from root.search.labels import product_label
from audit import context as audit_context
from .models import (Inventory, InventoryCostEntry, InventoryItem, LocationStock, StockTransfer,
                     StockTransferItem)
from .signals import record_history_count

class InventoryItemSerializer(BaseItemSerializer):

    product = ProductVariantSerializer()
    quantity = serializers.IntegerField()
    quantity_on_hand = serializers.IntegerField()
    quantity_reserved = serializers.IntegerField()
    unit_cost = serializers.FloatField()
    unit_price = serializers.FloatField()
    reorder_level = serializers.IntegerField()
    last_transaction = serializers.CharField(read_only=True)
    # The count's time, shown as its Karachi date (root/moments.py).
    stock_counted_at = DayField(read_only=True)
    history_cutover_date = serializers.DateField(read_only=True)
    restock_needed = serializers.SerializerMethodField()

    def get_restock_needed(self, obj: InventoryItem):

        if not obj.reorder_level:
            return None 

        if obj.quantity_on_hand > obj.reorder_level:
            return False
        
        return True


class InventoryItemDetailSerializer(InventoryItemSerializer):
    """One stock row, with what it holds at each location (the edit form)."""

    locations = serializers.SerializerMethodField()

    def get_locations(self, obj):
        from .locations import location_rows
        # Each count's time as its Karachi date, as the form shows it.
        return [{**row, 'counted_at': local_day(row['counted_at'])} for row in location_rows(obj)]


class LocationCountSerializer(serializers.Serializer):
    """One row of the form's locations column: a figure and its count date."""

    location = serializers.IntegerField()
    quantity = serializers.IntegerField(min_value=0)
    counted_at = serializers.DateField(required=False, allow_null=True)

    def validate_counted_at(self, value):
        return validate_count_date(value)


def read_location_counts(business_id, rows):
    """
    The locations column as sent: [(Location, quantity, counted_at)], the
    default first. Every location must be the business's, once; the
    business needs a default location.
    """
    ids = [row['location'] for row in rows]
    if len(ids) != len(set(ids)):
        raise serializers.ValidationError({'locations': 'A location is listed twice.'})
    found = {location.pk: location
             for location in Location.objects.filter(business_id=business_id, pk__in=ids)}
    if len(found) != len(ids):
        raise serializers.ValidationError(
            {'locations': 'A location is not one of this business\'s.'})
    if not Location.objects.filter(business_id=business_id, is_default=True).exists():
        raise serializers.ValidationError(
            {'locations': 'This business has no default location. Make one the default first.'})
    counts = [(found[row['location']], row['quantity'], row.get('counted_at')) for row in rows]
    return sorted(counts, key=lambda count: not count[0].is_default)


def stamp_count(values, quantity_set):
    """A person typing a quantity has counted the stock (§8): the count is
    timed now, or at 9:00 on the day given (an import, or a count typed in
    after the day it was taken: root/moments.py)."""
    if quantity_set:
        values['stock_counted_at'] = new_count_moment(
            local_day(values.get('stock_counted_at')) or timezone.localdate())
    return values


# Only `quantity` is typed. On hand and reserved are the server's:
#   quantity_on_hand = quantity - quantity_reserved
# with reserved at 0, since nothing reserves stock yet (SalesReservation is
# dead). Every automatic writer - sales, purchases, cancels, returns, the
# backlog count - already moves quantity and on hand
# together; these two endpoints were the only place a person could make them
# differ, and on hand is what availability, low stock and the
# insufficient-stock check read while quantity is what stock value reads.
# Kept here rather than in InventoryItem.save() on purpose: the import
# commands create rows one by one and must keep writing their own figures.
DERIVED_STOCK_FIELDS = ('quantity_on_hand', 'quantity_reserved')


def derive_on_hand(values, reserved=0):
    """Set on hand from the typed quantity, when this write has one."""
    if 'quantity' in values:
        values['quantity_on_hand'] = values['quantity'] - (reserved or 0)
    return values


DATE_NEEDS_QUANTITY = (
    'The count date can only be set together with a new quantity - it says '
    'when that figure was counted.')


def validate_count_date(value):
    """
    A count can be dated today or earlier, never later. A future count would
    treat every sale and purchase until then as already in it
    (sales/stock_rule.py), and the stock would silently stop moving.
    """
    if value and value > timezone.localdate():
        raise serializers.ValidationError(
            'A stock count cannot be dated in the future.')
    return value


def validate_cutover_date(value):
    """The history cutover date can be today or earlier, never later: a
    future one would hide the whole cost history until that day."""
    if value and value > timezone.localdate():
        raise serializers.ValidationError(
            'The history cutover date cannot be in the future.')
    return value


class InventoryItemCreateSerializer(serializers.ModelSerializer):
    """
    `locations` (the form): what is at each location and when it was
    counted. The total is their sum, counted on the default location's date;
    the other locations keep theirs. Without it (imports, the backlog),
    `quantity` is the total, as before.
    """

    locations = LocationCountSerializer(many=True, write_only=True, required=False)

    def validate_stock_counted_at(self, value):
        return validate_count_date(value)

    def validate_history_cutover_date(self, value):
        return validate_cutover_date(value)

    def validate(self, attrs):
        if 'locations' in attrs:
            if 'quantity' in attrs or 'stock_counted_at' in attrs:
                raise serializers.ValidationError(
                    {'locations': 'Send the locations or a quantity, not both.'})
            attrs['locations'] = read_location_counts(
                self.context['business_id'], attrs['locations'])
        elif attrs.get('stock_counted_at') and 'quantity' not in attrs:
            raise serializers.ValidationError(
                {'stock_counted_at': DATE_NEEDS_QUANTITY})
        return attrs

    def create(self, validated_data):
        """
        create(), not save(): overriding save() never set self.instance, so
        DRF rendered the submitted payload back as the response instead of
        the saved row - and on hand, which the server sets, was missing from
        it. Same fault as accounts.serializers.TransactionCreateSerializer.
        """
        values = dict(validated_data)
        counts = values.pop('locations', None)
        others = []
        typed = None
        if counts is not None:
            today = timezone.localdate()
            values['quantity'] = sum(quantity for _, quantity, _ in counts)
            values['stock_counted_at'] = next(
                (day for location, _, day in counts if location.is_default and day), today)
            typed = next((quantity for location, quantity, _ in counts if location.is_default), 0)
            others = [(location, quantity, new_count_moment(day or today))
                      for location, quantity, day in counts
                      if not location.is_default and quantity]
        # A new row reserves nothing, so on hand is the quantity.
        values = derive_on_hand(values)
        values = stamp_count(values, 'quantity' in values)
        with transaction.atomic():
            item = InventoryItem(
                business_id = self.context['business_id'],
                inventory_id = self.context['inventory_id'],
                **values
            )
            # The opening count records the total; the figure counted at the
            # default is kept beside it for the count history (6.4).
            item._typed_figure = typed
            item.save()
            # Already in the total and in its opening count: only where
            # they sit is stored.
            LocationStock.objects.bulk_create([
                LocationStock(business_id=item.business_id, inventory_item=item,
                              location=location, quantity=quantity, counted_at=moment)
                for location, quantity, moment in others])
            # And each goes into that location's count history (6.4) as a +0
            # row: the units are already in the opening count's total, so the
            # row moves nothing, and deleting it changes only the history
            # (owner, 23 Dec 2026). A wrong figure is counted again on Update.
            for location, quantity, moment in others:
                InventoryCostEntry.objects.create(
                    business_id=item.business_id, inventory_item=item,
                    entry_type='location_count', effective_date=moment, quantity=0,
                    location=location, counted_quantity=quantity,
                    reference=f'Counted at {location.name}: {quantity}, when the item was created',
                    created_by=audit_context.actor())
        return item

    class Meta:
        model = InventoryItem
        fields = [
            'id', 'product', 'quantity', 'track_code',
            'notes', 'quantity_on_hand', 'quantity_reserved',
            'unit_cost', 'unit_price', 'reorder_level', 'stock_counted_at', 'locations',
            'history_cutover_date',
        ]
        # Returned, never taken from the client: see DERIVED_STOCK_FIELDS.
        read_only_fields = DERIVED_STOCK_FIELDS


class InventoryItemUpdateSerializer(serializers.ModelSerializer):
    """
    A count (§8; one rule since 22 Dec, plans/stock-count-fixes.md 4.3): any
    figure and any date can be saved, never a future date. A changed quantity
    or a changed count date is a count; a price edit is not. On hand follows
    the quantity (DERIVED_STOCK_FIELDS); reserved is not writable.

    A count dated before today always takes in what has already moved this
    stock since that day (sold, received, returned - sales.stock_rule.
    movements_after): the count is the shelf on its day, and those came
    after it. The "include movements since" tick (carry_forward) is gone.

    The latest count wins. A count before the stock row's current count goes
    into the cost history only: the quantity and stock_counted_at, which
    decides what is held back (sales/stock_rule.py), stay as they are.

    A count is a time (root/moments.py): now when dated today, 15:00 on an
    earlier day. Each count is a new one, so a second count today is later
    than the first rather than an edit of it.

    locations (the form): what is at each location and when it was counted;
    a row whose figure and date are both as they were is not a count. The
    default's row is the count above (its date is stock_counted_at); any
    other's only sets that location (inventory/locations.count_locations).
    Without it (imports), `quantity` is the total.
    """

    locations = LocationCountSerializer(many=True, write_only=True, required=False)

    def is_count(self, attrs):
        """A changed quantity or a changed count date; a price edit is not."""
        if 'quantity' in attrs and attrs['quantity'] != self.instance.quantity:
            return True
        day = attrs.get('stock_counted_at')
        return day is not None and day != local_day(self.instance.stock_counted_at)

    def is_older(self, moment):
        """Before the stock row's current count: history only."""
        counted = self.instance.stock_counted_at
        return counted is not None and moment < counted

    def validate_stock_counted_at(self, value):
        return validate_count_date(value)

    def validate_history_cutover_date(self, value):
        return validate_cutover_date(value)

    def validate(self, attrs):
        if 'locations' in attrs:
            if 'quantity' in attrs or 'stock_counted_at' in attrs:
                raise serializers.ValidationError(
                    {'locations': 'Send the locations or a quantity, not both.'})
            attrs['locations'] = self.read_locations(attrs['locations'])
        return attrs

    def read_locations(self, rows):
        """The rows that are counts, as [(Location, quantity, day)]: the
        figure or the date differs from what is saved. Without a date, a
        count is dated today."""
        from .locations import location_rows
        counts = read_location_counts(self.instance.business_id, rows)
        current = {row['location']: row for row in location_rows(self.instance)}
        changed = []
        for location, quantity, day in counts:
            now = current[location.pk]
            if quantity != now['quantity'] or (day and day != local_day(now['counted_at'])):
                changed.append((location, quantity, day or timezone.localdate()))
        return changed

    def save(self, **kwargs):
        from sales.stock_rule import movements_after

        values = dict(self.validated_data)
        if 'locations' in values:
            with transaction.atomic():
                return self.save_locations(values)
        counted = self.is_count(values)
        values.setdefault('quantity', self.instance.quantity)
        history_only = None

        if not counted:
            # Not a count, so nothing may re-date the last one, and on hand
            # is left exactly as it was.
            values.pop('stock_counted_at', None)
            values.pop('quantity', None)
        else:
            day = values.pop('stock_counted_at', None) or timezone.localdate()
            moment = new_count_moment(day)
            if self.is_older(moment):
                history_only = (moment, values.pop('quantity'))
        if counted and not history_only:
            typed = values['quantity']
            values['stock_counted_at'] = moment
            if day < timezone.localdate():
                moved = movements_after(
                    self.instance.business_id, self.instance.product_id, moment,
                    counted=self.instance.stock_counted_at)
                values['quantity'] += moved['net']
            derive_on_hand(values, self.instance.quantity_reserved)
            # The figure counted, before what moved since: the cost history
            # sets the quantity to it on the count's date and walks the later
            # movements itself (fix plan 5.4).
            self.instance._counted_figure = typed
            self.instance._is_count = True

        for attr, value in values.items():
            setattr(self.instance, attr, value)

        with transaction.atomic():
            self.instance.save()
            if history_only:
                record_history_count(self.instance, *history_only)
        return self.instance

    def save_locations(self, values):
        """
        The form's save. Counts at other locations first; then a count at the
        default, which sets the total to

            default's figure + what moved since its day + every other location now

        and records, for the cost history, the total on its day: the
        default's figure + what the other locations held then (others_on).
        A count at the default before the current count is recorded in the
        history only. Counts are times (root/moments.py).
        """
        from .locations import count_locations, default_movements_after, others_on, stored_totals

        item = self.instance
        counts = values.pop('locations')
        count_locations(item, [count for count in counts if not count[0].is_default])
        at_default = next((count for count in counts if count[0].is_default), None)
        history_only = None
        if at_default is not None:
            default, typed, day = at_default
            moment = new_count_moment(day)
            if self.is_older(moment):
                history_only = (moment, typed + others_on(item, moment, default), typed)
            else:
                others_now = stored_totals(item.business_id, [item.pk]).get(item.pk, 0)
                values['quantity'] = typed + others_now
                if day < timezone.localdate():
                    values['quantity'] += default_movements_after(item, moment, default)['net']
                values['stock_counted_at'] = moment
                derive_on_hand(values, item.quantity_reserved)
                item._counted_figure = typed + others_on(item, moment, default)
                item._typed_figure = typed
                item._is_count = True

        for attr, value in values.items():
            setattr(item, attr, value)
        item.save()
        if history_only:
            record_history_count(item, *history_only)
        return item

    class Meta:
        model = InventoryItem
        fields = [
            'id', 'product', 'quantity', 'quantity_on_hand', 'quantity_reserved','track_code',
            'notes', 'unit_cost', 'unit_price', 'reorder_level', 'stock_counted_at',
            'locations', 'history_cutover_date',
        ]
        # Returned, never taken from the client: see DERIVED_STOCK_FIELDS.
        read_only_fields = DERIVED_STOCK_FIELDS


class InventorySerializer(serializers.ModelSerializer):

    class Meta:
        model = Inventory
        fields = [
            'id', 'business', 'total_quantity_on_hand', 'total_value_reserved', 
            'net_inventory_value', 'last_transaction'
        ]


class AvailableProductSerializer(serializers.Serializer):

    product = ProductVariantSerializer()
    available_quantity = serializers.IntegerField()
    unit_price = serializers.IntegerField()
    # The day of the stock count (None if never counted, or no stock row). A
    # sale dated before that day moves no stock, so the sales screens let an
    # item run out be picked on such an invoice (register BD1-BD3).
    stock_counted_at = DayField(allow_null=True, required=False)

# ── Stock transfers (plans/location-stock.md) ────────────────────────────────

class StockTransferLineWriteSerializer(serializers.Serializer):
    inventory_item = serializers.IntegerField()
    quantity = serializers.IntegerField(min_value=1)


class StockTransferWriteSerializer(serializers.Serializer):
    """
    What the transfer form sends. The moves themselves, and their checks,
    are inventory.locations.save_transfer's. A transfer is dated the day it
    is made: a date, if sent, must be today.
    """
    from_location = serializers.IntegerField()
    to_location = serializers.IntegerField()
    notes = serializers.CharField(required=False, allow_blank=True, default='')
    date = serializers.DateField(required=False)
    items = StockTransferLineWriteSerializer(many=True, allow_empty=False)

    def validate_date(self, value):
        if value != timezone.localdate():
            raise serializers.ValidationError('A transfer is dated today: it cannot be back- or forward-dated.')
        return value

    def validate(self, attrs):
        business_id = self.context['business_id']
        if attrs['from_location'] == attrs['to_location']:
            raise serializers.ValidationError({'to_location': 'Pick two different locations.'})
        found = {location.pk: location for location in Location.objects.filter(
            business_id=business_id, pk__in=[attrs['from_location'], attrs['to_location']])}
        for field in ('from_location', 'to_location'):
            if attrs[field] not in found:
                raise serializers.ValidationError({field: 'Pick a location from the list.'})
            attrs[field] = found[attrs[field]]
        ids = [line['inventory_item'] for line in attrs['items']]
        if len(ids) != len(set(ids)):
            raise serializers.ValidationError({'items': 'A variant can appear once per transfer.'})
        if InventoryItem.objects.filter(business_id=business_id, pk__in=ids).count() != len(ids):
            raise serializers.ValidationError({'items': 'Pick each variant from the list.'})
        return attrs


class StockTransferItemSerializer(serializers.ModelSerializer):
    product = serializers.SerializerMethodField()

    unit = serializers.SerializerMethodField()

    def get_product(self, obj):
        return product_label(obj.inventory_item.product)

    def get_unit(self, obj):
        from .locations import unit_abbreviation
        return unit_abbreviation(obj.inventory_item.product)

    class Meta:
        model = StockTransferItem
        fields = ['id', 'inventory_item', 'product', 'unit', 'quantity']


class SimpleStockTransferSerializer(serializers.ModelSerializer):
    """A row of the transfers list."""
    item_count = serializers.IntegerField(read_only=True)
    total_quantity = serializers.IntegerField(read_only=True)

    class Meta:
        model = StockTransfer
        fields = ['id', 'number', 'date', 'from_location', 'from_name', 'to_location', 'to_name',
                  'item_count', 'total_quantity', 'notes', 'created_at']


class StockTransferSerializer(serializers.ModelSerializer):
    """One transfer, with its lines."""
    items = StockTransferItemSerializer(many=True, read_only=True)
    created_by = serializers.SerializerMethodField()

    def get_created_by(self, obj):
        user = obj.created_by
        return (user.get_full_name() or user.username) if user else None

    class Meta:
        model = StockTransfer
        fields = ['id', 'number', 'date', 'from_location', 'from_name', 'to_location', 'to_name',
                  'notes', 'items', 'created_by', 'created_at', 'updated_at']
