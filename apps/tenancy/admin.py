from django.contrib import admin

from .models import Tenant, Order


@admin.register(Tenant)
class TenantAdmin(admin.ModelAdmin):
    list_display = ('name', 'subdomain')


@admin.register(Order)
class TenantOrderAdmin(admin.ModelAdmin):
    list_display = ('reference', 'tenant', 'amount')

    def get_queryset(self, request):
        # Admin needs to see across tenants -- explicit escape hatch, not .objects.
        return self.model.all_tenants.get_queryset()
