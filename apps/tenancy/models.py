from django.db import models

from .managers import TenantManager


class Tenant(models.Model):
    name = models.CharField(max_length=200)
    subdomain = models.SlugField(unique=True)

    def __str__(self):
        return self.name


class Order(models.Model):
    """
    Deliberately named the same as apps.orders.Order (different app
    label, so no clash) to match the scaffold given in the task PDF
    verbatim -- this model exists specifically to prove tenant
    scoping, independent of the Section 1 orders app.
    """
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name='orders')
    reference = models.CharField(max_length=50)
    amount = models.DecimalField(max_digits=10, decimal_places=2, default=0)

    objects = TenantManager()
    # Escape hatch for the rare, explicit cross-tenant operation (e.g.
    # an internal admin/reporting job). Using this is a deliberate,
    # auditable choice -- not an accident, since it's a different name
    # than the default manager.
    all_tenants = models.Manager()

    def __str__(self):
        return f'{self.reference} ({self.tenant_id})'
