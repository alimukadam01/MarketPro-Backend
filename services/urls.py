from rest_framework_nested.routers import DefaultRouter, NestedDefaultRouter

from .views import (
    JobViewSet, ServicePurchaseInvoiceViewSet, ServicePurchaseReceiptViewSet, WorkerRateViewSet,
)

router = DefaultRouter()
router.register('jobs', JobViewSet, basename='jobs')
router.register('worker-rates', WorkerRateViewSet, basename='worker-rates')
router.register('service-purchase-invoices', ServicePurchaseInvoiceViewSet,
                basename='service-purchase-invoices')

invoice_router = NestedDefaultRouter(router, 'service-purchase-invoices',
                                     lookup='service_purchase_invoice')
invoice_router.register('payments', ServicePurchaseReceiptViewSet,
                        basename='service-purchase-invoice-payments')

urlpatterns = router.urls + invoice_router.urls
