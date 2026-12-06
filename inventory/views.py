from datetime import date

from django.utils import timezone
from rest_framework.viewsets import ModelViewSet, GenericViewSet, ReadOnlyModelViewSet
from rest_framework.response import Response
from rest_framework.decorators import action
from rest_framework.filters import SearchFilter
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework import status
from root.utils import get_active_business
from root.models import BaseQuerySet, ProductVariant
from sales.stock_rule import movements_after as stock_movements_after
from .filters import InventoryItemFilter
from .costing import SAME_DAY_ORDER as COST_ORDER
from .models import Inventory, InventoryCostEntry, InventoryItem
from .serializers import AvailableProductSerializer, InventoryItemCreateSerializer, InventoryItemSerializer, InventoryItemUpdateSerializer, InventorySerializer

# Create your views here.

def cost_entry_row(entry):
    """One cost history row for the screen. The invoice ids let the screen
    link to the invoice; the reference keeps its number once it is gone."""
    user = entry.created_by
    return {
        'id': entry.id,
        'date': entry.effective_date.isoformat(),
        'type': entry.entry_type,
        'label': entry.get_entry_type_display(),
        'quantity': entry.quantity,
        'unit_cost': entry.unit_cost,
        'previous_cost': entry.previous_cost,
        'quantity_after': entry.quantity_after,
        'average_after': entry.average_after,
        'reference': entry.reference,
        'purchase_invoice': getattr(entry.purchase_invoice_item, 'purchase_invoice_id', None),
        'sales_invoice': getattr(entry.sales_invoice_item, 'sales_invoice_id', None),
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
        'id', 'location__name', 'product__base__name', 'product__name', 'track_code', 'unit_cost', 'unit_price'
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
            .select_related('business', 'product__base__unit', 'location')
            .prefetch_related('product__base__variants', 'product__base__field_links__field')
            .order_by('product__base__name', 'product__name')
        )
    
    def get_serializer_class(self):
        method = self.request.method
        
        if method == 'POST':
            return InventoryItemCreateSerializer
        
        if method in ('PUT', 'PATCH'):
            return InventoryItemUpdateSerializer
        
        return InventoryItemSerializer

    def get_serializer_context(self):
        
        business = get_active_business(self.request)
        if not business:
            return {}
        
        return {
            'business_id': business.id,
            'inventory_id': self.kwargs['inventory_pk']
        }
    
    @action(['GET'], detail=True, url_path='movements-after', url_name='movements-after')
    def movements_after(self, request, inventory_pk=None, pk=None):
        """
        What has already moved this stock and is dated after ?date= - the
        figures the edit screen shows before the user decides whether to
        carry them forward onto a count dated that day. The save recomputes
        them, so this is a preview only.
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
            moved = stock_movements_after(
                business.id, item.product_id, day, counted=item.stock_counted_at)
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
        access. ?offset= and ?limit= (default 50, at most 200) page it.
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
                limit = min(max(int(request.query_params.get('limit', 50)), 1), 200)
            except ValueError:
                return Response({'detail': 'Bad Request.'}, status=status.HTTP_400_BAD_REQUEST)
            entries = (
                InventoryCostEntry.objects.filter(inventory_item=item)
                .select_related('created_by', 'purchase_invoice_item', 'sales_invoice_item')
                .order_by('-effective_date', '-id')
            )
            # Same day, newest first: the reverse of the walk's order.
            rows = sorted(entries, key=lambda e: (e.effective_date, COST_ORDER[e.entry_type], e.id),
                          reverse=True)
            page = rows[offset:offset + limit]
            return Response({
                'count': len(rows),
                'average_cost': item.unit_cost,
                'results': [cost_entry_row(e) for e in page],
            }, status=status.HTTP_200_OK)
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
                } for variant in variants]
            else:
                available_products = [{
                    "product": item.product,
                    "available_quantity": item.quantity_on_hand,
                    "unit_price": item.unit_price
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
    
 