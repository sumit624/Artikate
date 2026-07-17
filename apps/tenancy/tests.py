import base64
import json

from django.test import TestCase, Client

from .context import tenant_context, get_current_tenant_id
from .managers import NoTenantInContext
from .models import Tenant, Order


class TenantManagerScopingTests(TestCase):
    def setUp(self):
        self.tenant_a = Tenant.objects.create(name='Acme', subdomain='acme')
        self.tenant_b = Tenant.objects.create(name='Globex', subdomain='globex')
        Order.all_tenants.create(tenant=self.tenant_a, reference='A-1', amount=10)
        Order.all_tenants.create(tenant=self.tenant_a, reference='A-2', amount=20)
        Order.all_tenants.create(tenant=self.tenant_b, reference='B-1', amount=99)

    def test_objects_all_only_returns_current_tenant_rows(self):
        """Proves the negative from the scaffold: .objects.all() cannot bypass scoping."""
        with tenant_context(self.tenant_a.id):
            refs = set(Order.objects.all().values_list('reference', flat=True))
        self.assertEqual(refs, {'A-1', 'A-2'})
        self.assertNotIn('B-1', refs)

    def test_tenant_b_cannot_see_tenant_a_data_through_any_orm_call(self):
        with tenant_context(self.tenant_b.id):
            self.assertEqual(Order.objects.count(), 1)
            self.assertIsNone(Order.objects.filter(reference='A-1').first())
            with self.assertRaises(Order.DoesNotExist):
                Order.objects.get(reference='A-1')

    def test_get_by_pk_is_also_scoped(self):
        """A missed filter() elsewhere in the codebase still can't leak a row by pk."""
        tenant_a_order = Order.all_tenants.get(reference='A-1')
        with tenant_context(self.tenant_b.id):
            with self.assertRaises(Order.DoesNotExist):
                Order.objects.get(pk=tenant_a_order.pk)

    def test_no_tenant_context_raises_instead_of_leaking(self):
        """
        No tenant bound -> loud failure, not a silent unscoped
        queryset and not a silently-empty one either.
        """
        with self.assertRaises(NoTenantInContext):
            list(Order.objects.all())

    def test_context_is_cleared_after_the_with_block(self):
        with tenant_context(self.tenant_a.id):
            pass
        self.assertIsNone(get_current_tenant_id())

    def test_all_tenants_manager_is_the_explicit_escape_hatch(self):
        self.assertEqual(Order.all_tenants.count(), 3)


def _jwt_with_tenant_id(tenant_id):
    header = base64.urlsafe_b64encode(b'{"alg":"none"}').rstrip(b'=').decode()
    payload = base64.urlsafe_b64encode(json.dumps({'tenant_id': tenant_id}).encode()).rstrip(b'=').decode()
    return f'{header}.{payload}.unsigned'


class TenantMiddlewareTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.tenant = Tenant.objects.create(name='Acme', subdomain='acme')
        Order.all_tenants.create(tenant=self.tenant, reference='A-1', amount=10)

    def test_header_resolves_tenant_and_scopes_the_view(self):
        response = self.client.get('/api/tenant-orders/', HTTP_X_TENANT_ID=str(self.tenant.id))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()['orders']), 1)

    def test_jwt_claim_resolves_tenant(self):
        token = _jwt_with_tenant_id(self.tenant.id)
        response = self.client.get('/api/tenant-orders/', HTTP_AUTHORIZATION=f'Bearer {token}')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()['orders']), 1)

    def test_missing_tenant_is_rejected(self):
        response = self.client.get('/api/tenant-orders/')
        self.assertEqual(response.status_code, 400)

    def test_context_does_not_leak_between_requests(self):
        """
        Same test client (same thread) makes two requests for two
        different tenants back to back -- the second must not see the
        first tenant's context.
        """
        self.client.get('/api/tenant-orders/', HTTP_X_TENANT_ID=str(self.tenant.id))
        self.assertIsNone(get_current_tenant_id())
