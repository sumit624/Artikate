"""
Holds "which tenant is this request for" for the lifetime of a single
request.

Implemented with contextvars.ContextVar rather than a plain
threading.local(). See ANSWERS.md (Section 3 async question) for the
full reasoning, short version: threading.local() is keyed per OS
thread. Under ASGI, Django can run several concurrent requests as
coroutines multiplexed onto the *same* thread inside one event loop,
so a thread-local set by request A is visible to request B if B's
coroutine runs on that thread before A finishes -- silent cross-tenant
leakage. contextvars.ContextVar is copied per-Task/coroutine by
asyncio, so each concurrent request gets its own isolated value, and
it also works correctly under sync WSGI (one thread per request)
without any extra code.
"""
import contextvars

_current_tenant_id = contextvars.ContextVar('current_tenant_id', default=None)


def set_current_tenant_id(tenant_id):
    return _current_tenant_id.set(tenant_id)


def get_current_tenant_id():
    return _current_tenant_id.get()


def reset_current_tenant_id(token):
    _current_tenant_id.reset(token)


class tenant_context:
    """Context manager so tests can do `with tenant_context(tenant.id): ...`"""

    def __init__(self, tenant_id):
        self.tenant_id = tenant_id
        self._token = None

    def __enter__(self):
        self._token = set_current_tenant_id(self.tenant_id)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        reset_current_tenant_id(self._token)
