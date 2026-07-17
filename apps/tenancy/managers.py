from django.db import models


class NoTenantInContext(Exception):
    """
    Raised instead of silently returning an unscoped/empty queryset.
    An empty queryset would look like "this tenant just has no data"
    from the caller's side, which is a worse failure mode than a loud
    exception -- it hides bugs instead of surfacing them.
    """


class TenantQuerySet(models.QuerySet):
    def unscoped(self):
        """Explicit escape hatch for the rare legitimate cross-tenant query."""
        return models.QuerySet(self.model, using=self._db)


class TenantManager(models.Manager.from_queryset(TenantQuerySet)):
    """
    Order.objects.all() (and .filter(), .get(), .count(), ... -- every
    queryset method, because we override get_queryset() rather than
    wrapping individual methods) is automatically scoped to
    `tenancy.context.get_current_tenant_id()`.

    The caller does not need to know a tenant context exists. That's
    the point: a missed .filter(tenant=...) call on some new query
    written six months from now still can't leak data, because there
    is no unscoped default queryset to accidentally use.
    """

    def get_queryset(self):
        from .context import get_current_tenant_id

        tenant_id = get_current_tenant_id()
        if tenant_id is None:
            raise NoTenantInContext(
                'No tenant is bound to the current context. '
                'Set one with tenancy.context.tenant_context(...), or use '
                '`.all_tenants` explicitly for an intentional cross-tenant query.'
            )
        return super().get_queryset().filter(tenant_id=tenant_id)
