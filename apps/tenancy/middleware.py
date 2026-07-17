from django.http import JsonResponse

from .context import set_current_tenant_id, reset_current_tenant_id
from .models import Tenant


class TenantMiddleware:
    """
    Resolves the tenant for each request from, in order:
      1. an `X-Tenant-ID` header (used by the test suite / server-to-server calls)
      2. a JWT-style `Authorization: Bearer <token>` header with a `tenant_id` claim
      3. the request subdomain (acme.ourapp.com -> tenant "acme")

    and binds it to the request-scoped context var for the duration of
    the request, then always clears it afterwards -- including on
    exceptions -- so a value never bleeds into whatever request or
    task happens to reuse this worker/thread next.
    """

    # Paths that are allowed to run without a resolved tenant (admin,
    # health checks, etc). Kept explicit rather than "guessing" from
    # the URL, so it's obvious from reading this file what's exempt.
    EXEMPT_PREFIXES = ('/admin', '/silk', '/health', '/api/orders')

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.path.startswith(self.EXEMPT_PREFIXES):
            return self.get_response(request)

        tenant_id = self._resolve_tenant_id(request)
        if tenant_id is None:
            return JsonResponse({'error': 'Unable to resolve tenant for this request'}, status=400)

        token = set_current_tenant_id(tenant_id)
        try:
            request.tenant_id = tenant_id
            response = self.get_response(request)
        finally:
            # Runs even if get_response() raised. Critical: without
            # this `finally`, an exception in one request could leave
            # its tenant bound for whatever the worker thread handles
            # next.
            reset_current_tenant_id(token)
        return response

    def _resolve_tenant_id(self, request):
        header_tenant = request.headers.get('X-Tenant-ID')
        if header_tenant:
            return self._id_for_lookup(pk=header_tenant)

        auth_header = request.headers.get('Authorization', '')
        if auth_header.startswith('Bearer '):
            claim_tenant = self._tenant_id_from_jwt(auth_header[len('Bearer '):])
            if claim_tenant:
                return claim_tenant

        host = request.get_host().split(':')[0]
        subdomain = host.split('.')[0] if host.count('.') >= 2 else None
        if subdomain:
            return self._id_for_lookup(subdomain=subdomain)

        return None

    @staticmethod
    def _id_for_lookup(**kwargs):
        tenant = Tenant.objects.filter(**kwargs).values_list('id', flat=True).first()
        return tenant

    @staticmethod
    def _tenant_id_from_jwt(token):
        """
        Minimal, dependency-free JWT *claim read* -- not signature
        verification. In production this sits behind real auth
        middleware (e.g. SimpleJWT) that already verified the
        signature; this only extracts the tenant_id claim from a
        token that's already been authenticated.
        """
        import base64
        import json

        try:
            payload_segment = token.split('.')[1]
            padded = payload_segment + '=' * (-len(payload_segment) % 4)
            payload = json.loads(base64.urlsafe_b64decode(padded))
            return payload.get('tenant_id')
        except Exception:
            return None
