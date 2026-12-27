from django.contrib import admin

from core.admin_masking import MaskedModelAdmin

from .models import Job, ServicePurchaseInvoice, ServicePurchaseLine, ServicePurchaseReceipt, WorkerRate

# Through MaskedModelAdmin, as every other app: rates, totals and payments
# render as asterisks (core/admin_masking.py).
for model in (Job, WorkerRate, ServicePurchaseInvoice, ServicePurchaseLine, ServicePurchaseReceipt):
    admin.site.register(model, MaskedModelAdmin)
