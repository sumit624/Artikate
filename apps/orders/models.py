from django.db import models

from .managers import OrderManager


class Customer(models.Model):
    name = models.CharField(max_length=200)
    email = models.EmailField()

    def __str__(self):
        return self.name


class Order(models.Model):
    customer = models.ForeignKey(Customer, related_name='orders', on_delete=models.CASCADE)
    created_at = models.DateTimeField(auto_now_add=True)
    status = models.CharField(max_length=20, default='completed')

    objects = OrderManager()

    def __str__(self):
        return f'Order #{self.pk} ({self.customer_id})'


class OrderItem(models.Model):
    """
    Deliberately kept simple: this is the table whose per-row access
    pattern is what causes the regression in views.py. See
    INCIDENT_LOG.md for the investigation and DESIGN reasoning.
    """
    order = models.ForeignKey(Order, related_name='items', on_delete=models.CASCADE)
    product_name = models.CharField(max_length=200)
    unit_price = models.DecimalField(max_digits=10, decimal_places=2)
    quantity = models.PositiveIntegerField(default=1)

    @property
    def line_total(self):
        return self.unit_price * self.quantity
