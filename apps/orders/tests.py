from decimal import Decimal

from django.test import TestCase, Client
from django.test.utils import CaptureQueriesContext
from django.db import connection

from .models import Customer, Order, OrderItem
from .broken_reference import broken_serialize_customer_summary


def _make_customer_with_orders(order_count=25, items_per_order=4):
    customer = Customer.objects.create(name='Priya Shah', email='priya@example.com')
    for _ in range(order_count):
        order = Order.objects.create(customer=customer)
        for i in range(items_per_order):
            OrderItem.objects.create(
                order=order,
                product_name=f'Item {i}',
                unit_price=Decimal('99.00'),
                quantity=2,
            )
    return customer


class BrokenVsFixedQueryCountTests(TestCase):
    """
    Section 1: this is the "profiler evidence" in test form. It's not
    a screenshot, but it's the same measurement django-silk would
    show you, and it runs in CI instead of needing a human to look
    at a dashboard.
    """

    def setUp(self):
        self.customer = _make_customer_with_orders(order_count=25, items_per_order=4)

    def test_broken_path_scales_with_order_count(self):
        with CaptureQueriesContext(connection) as ctx:
            broken_serialize_customer_summary(self.customer)
        # 1 query for the order list + 1 per order for its items.
        self.assertEqual(len(ctx.captured_queries), 1 + 25)

    def test_fixed_path_is_constant_regardless_of_order_count(self):
        with CaptureQueriesContext(connection) as ctx:
            orders = Order.objects.for_summary().filter(customer=self.customer)
            for order in orders:
                _ = (order.item_count, order.computed_total, order.customer.name)
        # 1 query for orders (with the customer JOINed in) + 1 prefetch
        # query for items, no matter how many orders there are.
        self.assertEqual(len(ctx.captured_queries), 2)

    def test_fixed_and_broken_totals_agree(self):
        broken = {row['order_id']: row['total'] for row in broken_serialize_customer_summary(self.customer)}
        orders = Order.objects.for_summary().filter(customer=self.customer)
        for order in orders:
            self.assertEqual(order.computed_total, broken[order.pk])


class OrderSummaryViewTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.customer = _make_customer_with_orders(order_count=10, items_per_order=3)

    def test_returns_400_without_customer_id(self):
        response = self.client.get('/api/orders/summary/')
        self.assertEqual(response.status_code, 400)

    def test_returns_404_for_unknown_customer(self):
        response = self.client.get('/api/orders/summary/', {'customer_id': 999999})
        self.assertEqual(response.status_code, 404)

    def test_view_issues_constant_query_count(self):
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get('/api/orders/summary/', {'customer_id': self.customer.pk})
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(len(body['orders']), 10)
        # Excludes django-silk's own bookkeeping queries (it profiles
        # every request when installed, including this test client
        # call) -- we're asserting on *our* queries, not silk's.
        app_queries = [
            q for q in ctx.captured_queries
            if q['sql'].strip().upper().startswith('SELECT') and 'orders_' in q['sql']
        ]
        # 1 lookup for the customer + 2 for the optimised order queryset
        # (main select + one prefetch query for items).
        self.assertLessEqual(len(app_queries), 3)

    def test_totals_are_correct(self):
        # 3 items/order, each unit_price=99.00 * quantity=2 -> 594.00/order
        response = self.client.get('/api/orders/summary/', {'customer_id': self.customer.pk})
        body = response.json()
        for order in body['orders']:
            self.assertEqual(Decimal(order['total']), Decimal('594.00'))
            self.assertEqual(order['item_count'], 3)
