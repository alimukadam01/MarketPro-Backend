"""Endpoints of the Business settings page (plans/invoice-personalization.md 3.7).

    GET/PATCH  /business-settings/                 details + invoice look
    GET/POST   /business-settings/terms/           the terms schedule
    PATCH/DELETE /business-settings/terms/{id}/
    GET        /business-settings/terms/impact/?applies_from=YYYY-MM-DD[&exclude=id]

All scoped to the active business, and for its owner only: employees and
data-entry users get 403 (owner decision, 2026-12-28; there is no employee
permission for it). Nothing here writes to an invoice.
"""
import datetime

from rest_framework import status
from rest_framework.decorators import action
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.viewsets import ModelViewSet

from .business_settings import impact
from .business_settings_serializers import BusinessSettingsSerializer, InvoiceTermsSerializer
from .models import InvoiceTerms
from .utils import get_active_business

def is_business_owner(request, business):
    """Only the business's owner; never an employee or a data-entry user."""
    user = request.user
    if not user or not user.is_authenticated or not business:
        return False
    return user.role == 'admin' and business.owner_id == user.id


class HasBusinessSettingsAccess(BasePermission):
    message = 'Only the business owner can open Business settings.'

    def has_permission(self, request, view):
        try:
            business = get_active_business(request)
        except Exception:  # neither an owner nor anyone's employee
            business = None
        return is_business_owner(request, business)


class BusinessSettingsView(APIView):
    permission_classes = [IsAuthenticated, HasBusinessSettingsAccess]
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def get(self, request):
        business = get_active_business(request)
        data = BusinessSettingsSerializer(business).data
        # Only the owner gets here; kept so the page needs no change of shape.
        data['can_edit'] = True
        return Response(data)

    def patch(self, request):
        business = get_active_business(request)
        serializer = BusinessSettingsSerializer(business, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        business.refresh_from_db()
        data = BusinessSettingsSerializer(business).data
        data['can_edit'] = True
        return Response(data)


class InvoiceTermsViewSet(ModelViewSet):
    permission_classes = [IsAuthenticated, HasBusinessSettingsAccess]
    serializer_class = InvoiceTermsSerializer
    http_method_names = ['get', 'post', 'patch', 'delete', 'head', 'options']
    pagination_class = None

    def get_queryset(self):
        business = get_active_business(self.request)
        return (InvoiceTerms.objects.filter(business_id=business.id)
                .select_related('created_by', 'updated_by')
                .order_by('applies_from'))

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context['business_id'] = get_active_business(self.request).id
        return context

    @action(['GET'], detail=False)
    def impact(self, request):
        """What saving a version from `applies_from` would reach. Read only."""
        try:
            applies_from = datetime.date.fromisoformat(
                request.query_params.get('applies_from', ''))
        except ValueError:
            return Response({'applies_from': 'Send the date as YYYY-MM-DD.'},
                            status=status.HTTP_400_BAD_REQUEST)
        exclude = request.query_params.get('exclude')
        exclude_id = int(exclude) if exclude and exclude.isdigit() else None
        business = get_active_business(request)
        return Response(impact(business.id, applies_from, exclude_id))
