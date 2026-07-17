from django.http import JsonResponse
from django.views import View

from .models import Customer, Order


class OrderSummaryView(View):
    """
    GET /api/orders/summary/?customer_id=<id>

    Returns each of the customer's orders with item count and total.
    See INCIDENT_LOG.md and apps/orders/managers.py for why this is
    built on Order.objects.for_summary() rather than Order.objects.all().
    """

    def get(self, request):
        customer_id = request.GET.get('customer_id')
        if not customer_id:
            return JsonResponse({'error': 'customer_id is required'}, status=400)

        customer = Customer.objects.filter(pk=customer_id).first()
        if customer is None:
            return JsonResponse({'error': 'customer not found'}, status=404)

        orders = Order.objects.for_summary().filter(customer=customer)

        data = [
            {
                'order_id': order.pk,
                'status': order.status,
                'item_count': order.item_count,
                # computed_total is None when an order has zero items
                'total': str(order.computed_total or 0),
                'customer_name': order.customer.name,  # free: already joined in
            }
            for order in orders
        ]
        return JsonResponse({'customer_id': customer.pk, 'orders': data})
