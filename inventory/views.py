import re
from datetime import date

from django.db.models import Count, ProtectedError, Sum

from django.utils import timezone
from rest_framework.viewsets import ModelViewSet, GenericViewSet, ReadOnlyModelViewSet
from rest_framework.response import Response
from rest_framework.decorators import action
from rest_framework.filters import SearchFilter
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework import status
from root.utils import get_active_business
from root.models import BaseQuerySet, Location, ProductVariant
from root.moments import local_day, new_count_moment
from .count_history import count_list, delete_count, has_inventory_access, preview_count_delete
from .locations import LocationStockError, default_location, default_movements_after
from .filters import InventoryItemFilter, StockTransferFilter
from .costing import SAME_DAY_ORDER as COST_ORDER
from .models import Inventory, InventoryCostEntry, InventoryItem, StockTransfer
from .serializers import AvailableProductSerializer, InventoryItemCreateSerializer, InventoryItemDetailSerializer, InventoryItemSerializer, InventoryItemUpdateSerializer, InventorySerializer
from .serializers import SimpleStockTransferSerializer, StockTransferSerializer, StockTransferWriteSerializer

# A stock row a transfer names can't be deleted (StockTransferItem PROTECT).
ON_A_TRANSFER = ('This stock appears on a stock transfer. Delete those transfers first, '
                 'then the stock row.')

# A location count's saved text names the location as it was then:
# "Counted at Branch 2: 4 to 6" or "Counted at Branch 2: 6, before the
# latest count there (...)". The name shown is the location's current one,
# through its link; the saved name only once the link is empty.
COUNTED_AT = re.compile(
    r'^Counted at .+?: (?=-?\d+ to -?\d+$|-?\d+, before the latest count there'
    r'|-?\d+, when the item was created$)')


def entry_reference(entry):
    if entry.entry_type == 'location_count' and entry.location_id:
        return COUNTED_AT.sub(lambda _: f'Counted at {entry.location.name}: ',
                              entry.reference, count=1)
    return entry.reference


def cost_entry_row(entry):
    """One cost history row for the screen. The invoice ids let the screen
    link to the invoice; the reference keeps its number once it is gone.
    Its date and time are Karachi time (root/moments.py)."""
    user = entry.created_by
    return {
        'id': entry.id,
        'date': local_day(entry.effective_date).isoformat(),
        'time': timezone.localtime(entry.effective_date).strftime('%H:%M'),
        'type': entry.entry_type,
        'label': entry.get_entry_type_display(),
        'quantity': entry.quantity,
        'unit_cost': entry.unit_cost,
        'previous_cost': entry.previous_cost,
        'quantity_after': entry.quantity_after,
        'average_after': entry.average_after,
        'reference': entry_reference(entry),
        'purchase_invoice': getattr(entry.purchase_invoice_item, 'purchase_invoice_id', None),
        'sales_invoice': getattr(entry.sales_invoice_item, 'sales_invoice_id', None),
        # A plugged-in row's document: a 'service' row's service invoice.
        'source_id': entry.source_id,
        'by': (user.get_full_name() or user.username) if user else None,
    }


class InventoryViewSet(ModelViewSet):

    serializer_class = InventorySerializer

    def get_queryset(self):
        business = get_active_business(self.request)
        if not business:
            return []
        
        return Inventory.objects.filter(business_id = business.id)


class InventoryItemsViewSet(ModelViewSet):

    filter_backends = [SearchFilter, DjangoFilterBackend]
    filterset_class = InventoryItemFilter
    search_fields = [
        'id', 'product__base__name', 'product__name', 'track_code', 'unit_cost', 'unit_price'
    ]

    def get_queryset(self):
        """
        One business's stock, A-Z.

        Ordered by the base product then the variant, which is how both
        InventoryItem.__str__ and transformInventoryItem on the client build
        the "Product" cell - so the order matches the text on screen. Without
        an order_by the database returned rows in whatever order it liked.

        Scoped by business rather than by the inventory_pk in the URL. An
        Inventory is one-per-business, but the two primary keys are separate
        sequences that only coincide because the signal has created them in
        step so far; InventoryQuerySet.get_items was already fixed for this
        and says so, and this read was the one left trusting the id.

        select_related because the nested ProductVariantSerializer reaches
        product.base on every row - the ordering forces those joins anyway.
        """
        business = get_active_business(self.request)
        if not business:
            return InventoryItem.objects.none()

        return (
            InventoryItem.objects
            .filter(inventory__business_id=business.id)
            # Everything a row shows, fetched with the rows rather than once
            # per row: its business (BaseItemSerializer nests it), its
            # product's base and unit, and - prefetched - the base's variants
            # and the extra fields it asks for.
            .select_related('business', 'product__base__unit')
            .prefetch_related('product__base__variants', 'product__base__field_links__field')
            .order_by('product__base__name', 'product__name')
        )
    
    def get_serializer_class(self):
        method = self.request.method
        
        if method == 'POST':
            return InventoryItemCreateSerializer
        
        if method in ('PUT', 'PATCH'):
            return InventoryItemUpdateSerializer

        if self.action == 'retrieve':
            return InventoryItemDetailSerializer

        return InventoryItemSerializer

    def get_serializer_context(self):
        
        business = get_active_business(self.request)
        if not business:
            return {}
        
        return {
            'business_id': business.id,
            'inventory_id': self.kwargs['inventory_pk']
        }
    
    def destroy(self, request, *args, **kwargs):
        try:
            return super().destroy(request, *args, **kwargs)
        except ProtectedError:
            return Response({'detail': ON_A_TRANSFER}, status=status.HTTP_400_BAD_REQUEST)

    @action(['GET'], detail=True, url_path='movements-after', url_name='movements-after')
    def movements_after(self, request, inventory_pk=None, pk=None):
        """
        What has already moved this stock at the default location since a
        count dated ?date= - now for today, 15:00 for an earlier day
        (root/moments.py) - the figures the edit screen shows for it, which
        it always takes in. The save recomputes them, so this is a preview
        only.
        """
        business = get_active_business(request)
        if not business:
            return Response({'detail': 'No active business exists. Please contact admin.'},
                            status=status.HTTP_400_BAD_REQUEST)

        try:
            day = date.fromisoformat(request.query_params.get('date') or '')
        except ValueError:
            return Response({'detail': 'Bad Request.'}, status=status.HTTP_400_BAD_REQUEST)
        if day > timezone.localdate():
            return Response({'detail': 'A stock count cannot be dated in the future.'},
                            status=status.HTTP_400_BAD_REQUEST)

        item = self.get_object()
        try:
            moved = default_movements_after(item, new_count_moment(day), default_location(business.id))
            return Response({'date': day.isoformat(), **moved}, status=status.HTTP_200_OK)
        except Exception as error:
            print(error)
            return Response({'detail': 'Internal Server Error.'},
                            status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(['GET'], detail=True, url_path='cost-history', url_name='cost-history')
    def cost_history(self, request, inventory_pk=None, pk=None):
        """
        The stock row's cost history, newest first (fix plan 5.4,
        inventory/costing.py). Accounting data: invisible without accounting
        access. Every row at once (owner, 24 Dec 2026); ?offset= and ?limit=
        (at most 200) still page it for a caller that sends them.
        With a History cutover date (plans/stock-count-fixes.md 6.5) it
        starts on that day; without one it shows everything.
        """
        from accounts.utils import has_accounting_access
        business = get_active_business(request)
        if not business:
            return Response({'detail': 'No active business exists. Please contact admin.'},
                            status=status.HTTP_400_BAD_REQUEST)
        if not has_accounting_access(request, business):
            return Response({'detail': 'You do not have access to accounting.'},
                            status=status.HTTP_403_FORBIDDEN)
        try:
            item = self.get_object()
            try:
                offset = max(int(request.query_params.get('offset', 0)), 0)
                limit = request.query_params.get('limit')
                limit = min(max(int(limit), 1), 200) if limit else None
            except ValueError:
                return Response({'detail': 'Bad Request.'}, status=status.HTTP_400_BAD_REQUEST)
            entries = (
                InventoryCostEntry.objects.filter(inventory_item=item)
                .select_related('created_by', 'purchase_invoice_item', 'sales_invoice_item', 'location')
                .order_by('-effective_date', '-id')
            )
            cutover = item.history_cutover_date
            if cutover:
                entries = entries.filter(effective_date__date__gte=cutover)
            # Same moment, newest first: the reverse of the walk's order.
            rows = sorted(entries, key=lambda e: (e.effective_date, COST_ORDER[e.entry_type], e.id),
                          reverse=True)
            page = rows[offset:offset + limit] if limit else rows[offset:]
            return Response({
                'count': len(rows),
                'cutover': cutover.isoformat() if cutover else None,
                'average_cost': item.unit_cost,
                'results': [cost_entry_row(e) for e in page],
            }, status=status.HTTP_200_OK)
        except Exception as error:
            print(error)
            return Response({'detail': 'Internal Server Error.'},
                            status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    def _count_item(self, request):
        """The business and the stock row for a count history call, or the
        error to answer with."""
        business = get_active_business(request)
        if not business:
            return None, None, Response({'detail': 'No active business exists. Please contact admin.'},
                                        status=status.HTTP_400_BAD_REQUEST)
        return business, self.get_object(), None

    @action(['GET'], detail=True, url_path='counts', url_name='counts')
    def counts(self, request, inventory_pk=None, pk=None):
        """
        The counts of this stock row at one location, newest first (plans/
        stock-count-fixes.md 6.4): ?location=<id>, the default without it.
        For anyone who can open the item.
        """
        business, item, error = self._count_item(request)
        if error:
            return error
        location = None
        if request.query_params.get('location'):
            location = Location.objects.filter(
                business_id=business.id, pk=request.query_params['location']).first()
            if location is None:
                return Response({'detail': 'Not Found'}, status=status.HTTP_404_NOT_FOUND)
        try:
            return Response({'results': count_list(item, location)}, status=status.HTTP_200_OK)
        except Exception as error:
            print(error)
            return Response({'detail': 'Internal Server Error.'},
                            status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(['POST'], detail=True, url_path=r'counts/(?P<entry_id>\d+)/delete-preview',
            url_name='count-delete-preview')
    def count_delete_preview(self, request, inventory_pk=None, pk=None, entry_id=None):
        """What deleting one count would do: the stock before and after, and
        the held-back lines that would start moving stock."""
        business, item, error = self._count_item(request)
        if error:
            return error
        if not has_inventory_access(request, business, 'edit'):
            return Response({'detail': 'You do not have permission to edit inventory.'},
                            status=status.HTTP_403_FORBIDDEN)
        try:
            return Response(preview_count_delete(item.pk, int(entry_id)), status=status.HTTP_200_OK)
        except LocationStockError as refused:
            return Response({'detail': str(refused)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as error:
            print(error)
            return Response({'detail': 'Internal Server Error.'},
                            status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(['DELETE'], detail=True, url_path=r'counts/(?P<entry_id>\d+)', url_name='count')
    def count_delete(self, request, inventory_pk=None, pk=None, entry_id=None):
        """Delete one wrong count (6.4). Needs Inventory edit permission."""
        business, item, error = self._count_item(request)
        if error:
            return error
        if not has_inventory_access(request, business, 'edit'):
            return Response({'detail': 'You do not have permission to edit inventory.'},
                            status=status.HTTP_403_FORBIDDEN)
        try:
            delete_count(item.pk, int(entry_id))
            return Response(status=status.HTTP_204_NO_CONTENT)
        except LocationStockError as refused:
            return Response({'detail': str(refused)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as error:
            print(error)
            return Response({'detail': 'Internal Server Error.'},
                            status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(['GET'], False)
    def get_available_items(self, request, inventory_pk=None):
        """What a sale can be made from: each product with what is on hand
        and its price.

        By default only what is in stock. With ?include_out_of_stock=1, every
        active product, in stock or not (0 on hand, no price) - so the sales
        screens can list a product that has run out, disabled, rather than
        leave it looking missing and invite a duplicate from Create.

        Scoped to the active business, not the URL: the screens pass the
        business id where the inventory id goes, and the two only agree while
        inventories happen to have been created in business order (see
        InventoryQuerySet.get_items).
        """
        try:
            business = get_active_business(request)
            if not business:
                return Response({'detail': 'No active business exists. Please contact admin.'},
                                status=status.HTTP_400_BAD_REQUEST)
            rows = (InventoryItem.objects.filter(inventory__business_id=business.id)
                    .select_related('product__base__unit')
                    # Each product carries the extra fields its lines ask for.
                    .prefetch_related('product__base__variants', 'product__base__field_links__field'))

            if request.query_params.get('include_out_of_stock') in ('1', 'true'):
                stock = {row.product_id: row for row in rows}
                variants = (ProductVariant.objects
                            .filter(base__business_id=business.id, is_active=True, base__is_active=True)
                            .select_related('base__unit')
                            .prefetch_related('base__variants', 'base__field_links__field')
                            .order_by('base__name', 'name'))
                available_products = [{
                    "product": variant,
                    "available_quantity": max(stock[variant.id].quantity_on_hand, 0) if variant.id in stock else 0,
                    "unit_price": stock[variant.id].unit_price if variant.id in stock else None,
                    "stock_counted_at": stock[variant.id].stock_counted_at if variant.id in stock else None,
                } for variant in variants]
            else:
                available_products = [{
                    "product": item.product,
                    "available_quantity": item.quantity_on_hand,
                    "unit_price": item.unit_price,
                    "stock_counted_at": item.stock_counted_at,
                } for item in rows.filter(quantity_on_hand__gt=0)]

            serializer = AvailableProductSerializer(available_products, many=True)
            return Response(data=serializer.data, status=status.HTTP_200_OK)

        except Exception as error:
            print(error)
            return Response({
                "detail": "Internal Server Error"
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(['POST'], detail=False, url_path='bulk-delete', url_name='bulk-delete')
    def bulk_delete(self, request, inventory_pk=None):
        item_ids = request.data.get('item_ids', [])
        if not item_ids:
            return Response({
                'detail': 'Bad Request.'
            }, status=status.HTTP_400_BAD_REQUEST)

        try:
            InventoryItem.objects.filter(id__in=item_ids).delete()
            return Response({
                'detail': 'Success.'
            }, status=status.HTTP_200_OK)

        except ProtectedError:
            return Response({'detail': ON_A_TRANSFER}, status=status.HTTP_400_BAD_REQUEST)

        except Exception as error:
            print(error)
            return Response({
                'detail': 'Internal Server Error.'
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class InventoryKPIViewSet(GenericViewSet):
    serializer_class = None

    @action(['GET'], detail=False, url_name='total-inventory-value', url_path='total-inventory-value')
    def total_inventory_value(self, request):
        if request.method == 'GET':
            business = get_active_business(request)
            if not business:
                return Response({
                    'detail': 'No active business exists. Please contact admin.'
                }, status=status.HTTP_400_BAD_REQUEST)

            total_inventory_value = Inventory.objects.total_inventory_value(business.id)
            return Response({
                "total_inventory_value": total_inventory_value
            }, status=status.HTTP_200_OK)
        
        return Response({
            "detail": "Method not allowed"
        }, status=status.HTTP_405_METHOD_NOT_ALLOWED)
    
    @action(['GET'], detail=False, url_name='total-inventory-value-with-profit', url_path='total-inventory-value-with-profit')
    def total_inventory_value_with_profit(self, request):
        business = get_active_business(request)
        if not business:
            return Response({
                'detail': 'No active business exists. Please contact admin.'
            }, status=status.HTTP_400_BAD_REQUEST)

        total = Inventory.objects.total_inventory_value_with_profit(business.id)
        return Response({
            "total_inventory_value_with_profit": total
        }, status=status.HTTP_200_OK)

    @action(['GET'], detail=False, url_name='total-items-not-in-inventory', url_path='total-items-not-in-inventory')
    def total_items_not_in_inventory(self, request):
        business = get_active_business(request)
        if not business:
            return Response({
                'detail': 'No active business exists. Please contact admin.'
            }, status=status.HTTP_400_BAD_REQUEST)

        count = Inventory.objects.total_items_not_in_inventory(business.id)
        return Response({
            "items_not_in_inventory": count
        }, status=status.HTTP_200_OK)

    @action(['GET'], detail=False, url_name='total-restocks-required', url_path='total-restocks-required')
    def total_restocks_required(self, request):
        if request.method == 'GET':
            business = get_active_business(request)
            
            if not business:
                return Response({
                    'detail': 'No active business exists. Please contact admin.'
                }, status=status.HTTP_400_BAD_REQUEST)

            restocks_req = Inventory.objects.total_restocks_required(business.id)
            return Response({
                "restocks_req": restocks_req
            }, status=status.HTTP_200_OK)
        
        return Response({
            "detail": "Method not allowed"
        }, status=status.HTTP_405_METHOD_NOT_ALLOWED)
    
 


class StockTransferViewSet(ModelViewSet):
    """
    /stock-transfers/ (plans/location-stock.md). Create, edit and delete go
    through inventory.locations, one database transaction each: a refusal
    (a location that doesn't hold enough, a deleted location) changes
    nothing and comes back as a 400 with the reason.
    """
    filter_backends = [SearchFilter, DjangoFilterBackend]
    filterset_class = StockTransferFilter
    search_fields = ['number', 'from_name', 'to_name', 'notes']

    def get_queryset(self):
        business = get_active_business(self.request)
        if not business:
            return StockTransfer.objects.none()
        queryset = StockTransfer.objects.filter(business_id=business.id)
        if self.action == 'list':
            return (queryset
                    .annotate(item_count=Count('items'), total_quantity=Sum('items__quantity'))
                    .order_by('-date', '-id'))
        return queryset.prefetch_related('items__inventory_item__product__base__unit').select_related('created_by')

    def get_serializer_class(self):
        if self.action == 'list':
            return SimpleStockTransferSerializer
        if self.request.method in ('POST', 'PUT', 'PATCH'):
            return StockTransferWriteSerializer
        return StockTransferSerializer

    def get_serializer_context(self):
        business = get_active_business(self.request)
        if not business:
            return {}
        return {'business_id': business.id}

    def _save(self, request, transfer=None):
        from .locations import LocationStockError, save_transfer
        business = get_active_business(request)
        if not business:
            return Response({'detail': 'No active business exists. Please contact admin.'},
                            status=status.HTTP_400_BAD_REQUEST)
        serializer = StockTransferWriteSerializer(data=request.data, context={'business_id': business.id})
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            saved = save_transfer(
                business.id, data['from_location'], data['to_location'],
                [(line['inventory_item'], line['quantity']) for line in data['items']],
                notes=data.get('notes', ''), transfer=transfer)
        except LocationStockError as error:
            return Response({'detail': str(error)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as error:
            print(error)
            return Response({'detail': 'Internal Server Error.'},
                            status=status.HTTP_500_INTERNAL_SERVER_ERROR)
        saved = self.get_queryset().get(pk=saved.pk)
        return Response(StockTransferSerializer(saved).data,
                        status=status.HTTP_200_OK if transfer else status.HTTP_201_CREATED)

    def create(self, request, *args, **kwargs):
        return self._save(request)

    def update(self, request, *args, **kwargs):
        return self._save(request, transfer=self.get_object())

    def partial_update(self, request, *args, **kwargs):
        return Response({'detail': 'Send the whole transfer.'}, status=status.HTTP_405_METHOD_NOT_ALLOWED)

    def destroy(self, request, *args, **kwargs):
        from .locations import LocationStockError, delete_transfer
        try:
            delete_transfer(self.get_object())
            return Response(status=status.HTTP_204_NO_CONTENT)
        except LocationStockError as error:
            return Response({'detail': str(error)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as error:
            print(error)
            return Response({'detail': 'Internal Server Error.'},
                            status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(['POST'], detail=False, url_path='bulk-delete', url_name='bulk-delete')
    def bulk_delete(self, request):
        """Delete several transfers, all or none."""
        from django.db import transaction
        from .locations import LocationStockError, delete_transfer
        business = get_active_business(request)
        if not business:
            return Response({'detail': 'No active business exists. Please contact admin.'},
                            status=status.HTTP_400_BAD_REQUEST)
        ids = request.data.get('transfer_ids', [])
        if not ids:
            return Response({'detail': 'Bad Request.'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            with transaction.atomic():
                # Newest first, so a later transfer is put back before the
                # one it moved stock on from.
                for transfer in (StockTransfer.objects.filter(business_id=business.id, pk__in=ids)
                                 .order_by('-id')):
                    delete_transfer(transfer)
            return Response({'detail': 'Success.'}, status=status.HTTP_200_OK)
        except LocationStockError as error:
            return Response({'detail': str(error)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as error:
            print(error)
            return Response({'detail': 'Internal Server Error.'},
                            status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(['GET'], detail=False, url_path='holdings', url_name='holdings')
    def holdings(self, request):
        """
        ?location=<id>: what each stock row holds there, for the transfer
        form's variant picker and its "At <location>" column. Rows holding
        nothing there are left out.
        """
        from root.models import Location
        from root.search.labels import product_label
        from .locations import holdings_at, unit_abbreviation
        business = get_active_business(request)
        if not business:
            return Response({'detail': 'No active business exists. Please contact admin.'},
                            status=status.HTTP_400_BAD_REQUEST)
        location = Location.objects.filter(
            business_id=business.id, pk=request.query_params.get('location') or 0).first()
        if location is None:
            return Response({'detail': 'Bad Request.'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            held = holdings_at(location)
            items = (InventoryItem.objects.filter(pk__in=held).select_related('product__base__unit')
                     .order_by('product__base__name', 'product__name'))
            return Response({
                'location': location.pk,
                'is_default': location.is_default,
                'results': [{'inventory_item': item.pk, 'product': product_label(item.product),
                             'unit': unit_abbreviation(item.product),
                             'quantity': held[item.pk]} for item in items],
            }, status=status.HTTP_200_OK)
        except Exception as error:
            print(error)
            return Response({'detail': 'Internal Server Error.'},
                            status=status.HTTP_500_INTERNAL_SERVER_ERROR)
