from django.http import JsonResponse
from django.views import View

from .models import Order


class TenantOrderListView(View):
    """
    Deliberately trivial: it just calls Order.objects.all(). All the
    tenant-safety work already happened in the manager + middleware,
    which is exactly the point of this section -- the view doesn't
    have to know or care.
    """

    def get(self, request):
        orders = Order.objects.all()
        return JsonResponse({
            'tenant_id': request.tenant_id,
            'orders': [{'reference': o.reference, 'amount': str(o.amount)} for o in orders],
        })
