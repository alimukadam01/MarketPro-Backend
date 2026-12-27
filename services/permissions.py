"""
The services permission (Services plan, Q11, R12): one row covers jobs,
worker rates and service invoices. An admin has it when the business has
Services switched on (BusinessConfig.services, off by default, P5); an
employee when their `services` row allows the action.
"""
from rest_framework.permissions import BasePermission

from root.utils import get_active_business

MODULE = 'services'

ACTION_PERMISSION = {
    'list': 'view', 'retrieve': 'view', 'summary': 'view', 'rate_on': 'view',
    'cost_preview': 'view', 'settlement': 'view', 'delete_preview': 'view',
    'create': 'create', 'create_with_lines': 'create',
    'update': 'edit', 'partial_update': 'edit', 'update_with_lines': 'edit',
    'cancel': 'edit', 'uncancel': 'edit',
    'destroy': 'delete', 'bulk_delete': 'delete', 'delete_refund': 'delete',
}


def has_services_access(request, business, action):
    user = request.user
    if not user or not user.is_authenticated or not business:
        return False
    if user.role == 'admin':
        config = getattr(business, 'config', None)
        return bool(config and config.services)
    try:
        employee = user.emp_records.filter(business_id=business.id).first()
        if not employee:
            return False
        return bool(employee.access.permissions.get(MODULE, {}).get(action))
    except Exception as error:
        print(error)
        return False


class HasServicesAccess(BasePermission):

    message = 'You do not have access to Services.'

    def has_permission(self, request, view):
        business = get_active_business(request)
        if not business:
            return True  # the viewset answers with the standard 400
        action = getattr(view, 'action', None)
        needed = ACTION_PERMISSION.get(action)
        if needed is None:
            # A payment on a service invoice: the nested viewset's own verbs.
            needed = {'GET': 'view', 'POST': 'create', 'PUT': 'edit',
                      'PATCH': 'edit', 'DELETE': 'delete'}.get(request.method, 'view')
        return has_services_access(request, business, needed)
