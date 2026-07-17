from django.db import models
from django.db.models import Prefetch, Sum, F


class OrderQuerySet(models.QuerySet):
    def for_summary(self):
        """
        Everything the /api/orders/summary/ view needs, in a fixed
        number of queries regardless of how many orders or items a
        customer has.

        select_related('customer') folds the customer row into the
        same query via a SQL JOIN (it's a forward FK, so this is
        valid -- there's exactly one customer per order).

        prefetch_related(...) issues one extra query for *all* items
        across *all* orders in the queryset and stitches them back
        onto each order in Python, instead of one query per order.

        annotate(...) pushes the money math into the database instead
        of pulling every OrderItem row into Python to sum it there.
        """
        return (
            self.select_related('customer')
            .prefetch_related(
                Prefetch('items', queryset=OrderItemQuerySet_for_prefetch())
            )
            .annotate(
                computed_total=Sum(F('items__unit_price') * F('items__quantity')),
                item_count=models.Count('items'),
            )
        )


def OrderItemQuerySet_for_prefetch():
    from .models import OrderItem
    return OrderItem.objects.all()


class OrderManager(models.Manager.from_queryset(OrderQuerySet)):
    pass
