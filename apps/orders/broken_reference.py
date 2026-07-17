"""
NOT wired into urls.py. Kept only so the "before" behaviour described
in INCIDENT_LOG.md is reproducible and testable side-by-side with the
fix, instead of asking you to take the write-up on faith.

This is what /api/orders/summary/ effectively did after the routine
deployment described in the scenario. The view function itself was
never touched -- what changed was the manager method it calls
(`Order.objects.for_summary()`), which used to carry
`select_related`/`prefetch_related` and lost them in an unrelated
refactor. From the view's perspective nothing looks wrong.
"""
from .models import Order


def broken_order_summary_queryset():
    """
    The pre-incident equivalent of `Order.objects.for_summary()`
    with the join/prefetch stripped out, plus the summary computed in
    Python. This is what shipped in the "routine deployment".
    """
    return Order.objects.all()


def broken_serialize_customer_summary(customer):
    """
    Mirrors the shape of the view's response body, but built the way
    it was built before the fix: no select_related, no
    prefetch_related, totals summed in Python.

    For a customer with N orders averaging M items each, this issues:
      1 query for orders
    + N queries for order.customer (only shows up once accessed customer.name below,
      normally masked because customer is often already in memory -- included
      for completeness)
    + N queries, one per order, for order.items.all()
    = O(N) queries instead of O(1).

    At ~80ms for a handful of orders this is invisible. At 200+
    orders, 200+ round trips to Postgres is exactly the kind of thing
    that turns into a 30s timeout under real network/connection-pool
    latency, especially if the DB is not co-located with the app.
    """
    orders = broken_order_summary_queryset().filter(customer=customer)
    summary = []
    for order in orders:  # 1 query to fetch `orders`, then per-order below
        items = list(order.items.all())  # <-- N+1: one query per order
        total = sum(item.unit_price * item.quantity for item in items)  # Python, not SQL
        summary.append({
            'order_id': order.pk,
            'item_count': len(items),
            'total': total,
        })
    return summary
