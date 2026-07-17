# Artikate Studio — Backend Developer Assessment

Submission for the four required sections (N+1 diagnosis, rate-limited
job queue, multi-tenant isolation, written architecture review). Section
5 (screen recording) is skipped — it's marked optional/bonus in the
brief and I'd rather ship the required sections well than pad this out.

Where to find each deliverable:

| Section | Code | Write-up |
|---|---|---|
| 1. Diagnose a Broken System | `apps/orders/` | `INCIDENT_LOG.md`, `docs/profiler_evidence.txt` |
| 2. Rate-Limited Async Job Queue | `apps/queue_app/` | `DESIGN.md` |
| 3. Multi-Tenant Data Isolation | `apps/tenancy/` | `ANSWERS.md` (async question) |
| 4. Written Architecture Review | — | `ANSWERS.md` |

## Requirements

- Python 3.11+
- Redis (running locally on the default port, `redis://localhost:6379/0`)

That's it — SQLite is used for the database so there's nothing else to
provision.

## Setup (should take well under 5 minutes)

```bash
# 1. Get Redis running. Pick whichever you already have:
redis-server --daemonize yes
# or: docker run -d -p 6379:6379 redis

# 2. Clone, then from the repo root:
python3 -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate
pip install -r requirements.txt

# 3. Set up the database
python manage.py migrate

# 4. Run the tests (this is the fastest way to confirm everything works)
python manage.py test apps
```

You should see `Ran 27 tests ... OK` in under a minute (the one
intentionally slower test — 500 simulated job submissions in Section 2 —
adds ~20s of that; see the note in `apps/queue_app/tests.py` for why).

## Running the app itself

```bash
python manage.py runserver
```

- `GET /api/orders/summary/?customer_id=<id>` — Section 1's fixed
  endpoint. Create a customer/orders first via `python manage.py shell`
  or `/admin/` (create a superuser with `python manage.py createsuperuser`
  if you want the admin).
- `GET /api/tenant-orders/` — Section 3's tenant-scoped endpoint. Needs a
  tenant resolvable from either an `X-Tenant-ID` header, a `Bearer` JWT
  with a `tenant_id` claim, or a subdomain (`acme.localhost:8000` style —
  awkward to test via browser locally, the header is the easy path:
  `curl -H "X-Tenant-ID: 1" http://localhost:8000/api/tenant-orders/`).
- `/silk/` — django-silk's profiler dashboard (Section 1 requirement).
  Browse it after hitting `/api/orders/summary/` a few times to see live
  query counts per request.
- `/admin/` — standard Django admin, registered for all models in all
  three apps.

## Running the actual Celery worker (Section 2)

Not required to pass the test suite (tests run tasks synchronously via
`CELERY_TASK_ALWAYS_EAGER`, driving retries manually — see the comment
above `_drive_task_to_completion` in `apps/queue_app/tests.py` for why),
but if you want to see it queue for real:

```bash
celery -A config worker -l info
```

then, from a shell (`python manage.py shell`):

```python
from apps.queue_app.tasks import send_transactional_email
for i in range(20):
    send_transactional_email.delay(f'user{i}@example.com', 'Order confirmed')
```

Watch the worker log throttle to the configured rate
(`EMAIL_PROVIDER_RATE_LIMIT` / `EMAIL_PROVIDER_RATE_WINDOW_SECONDS` in
`config/settings.py`, defaults to 200/minute matching the brief) and
retry any simulated failures (`simulate_failure=True`) with backoff.

## A few things worth knowing going in

- **Three small Django apps, one project.** `orders` (Section 1),
  `queue_app` (Section 2), `tenancy` (Section 3) are kept separate on
  purpose — they're independent problems in the brief, and keeping them
  as separate apps means the tenant-scoping middleware in Section 3
  doesn't accidentally reach into Section 1's endpoints (see the
  `EXEMPT_PREFIXES` note in `apps/tenancy/middleware.py`).
- **`apps/orders/broken_reference.py`** is deliberately not wired into
  `urls.py`. It's the pre-fix code path, kept importable so the "before"
  half of the Section 1 query-count comparison is something the test
  suite actually runs, not just a claim in `INCIDENT_LOG.md`.
- **No `.env` file / secrets are needed** for local setup — `REDIS_URL`
  has a working default, and `SECRET_KEY` is a static local-only value
  in `config/settings.py` (clearly not meant for any real deployment).
- **What I didn't build:** a custom User model, DRF viewsets/routers
  beyond what Section 1 actually needed, or any deployment config
  (Docker, CI, etc.) — the brief explicitly says local setup is
  sufficient and asks for readable code over exhaustive scaffolding, so
  I left those out rather than padding the submission.
