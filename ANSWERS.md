# ANSWERS.md

## Section 3 — Failure modes of thread-local tenant scoping under async Django

**Required written answer.** (Implementation note: `apps/tenancy/context.py`
already uses `contextvars.ContextVar` rather than `threading.local()`, for
the reasons below — so this is both "why the naive approach breaks" and
"why the code in this repo is built the way it is.")

`threading.local()` stores one value **per OS thread**. Under classic WSGI,
that mapping to "one request" works because each request typically runs
start-to-finish on a single thread pulled from a pool — no interleaving,
so a thread-local set at the start of the request is safe to read for its
whole duration.

That assumption breaks under ASGI. Django's async views run as coroutines
on an event loop, and a single OS thread can run *many* coroutines,
switching between them at every `await`. If tenant scoping were built on
`threading.local()`, the sequence would be:

1. Request A arrives, resolves to Tenant 1, sets `threading.local().tenant_id = 1`.
2. Request A hits an `await` (e.g. `await sync_to_async(...)` for a query,
   or any downstream async I/O) and yields control.
3. While A is suspended, the event loop picks up Request B on the **same
   thread**, resolves it to Tenant 2, and overwrites the same
   thread-local's `tenant_id = 2`.
4. Request A resumes. It reads `threading.local().tenant_id` again — but
   it's now `2`, not `1`. Every query A makes from this point on is scoped
   to the wrong tenant.

That's not a rare race, it's the normal operating mode of an async event
loop under concurrent load — and it's a **silent** cross-tenant data leak,
which is exactly the category of bug this whole section exists to make
structurally impossible.

**What I'd change (and did change) to make it safe: `contextvars.ContextVar`
instead of `threading.local()`.** `contextvars` is Python's
asyncio-aware answer to exactly this problem: when a coroutine is created
(each request's handling is one), it gets a **copy** of the current
context, and mutations to a `ContextVar` inside that coroutine are
isolated to it — they don't leak to sibling coroutines running on the same
thread, and they survive `await` suspension/resumption correctly, because
the context travels with the `Task`, not the thread. This works correctly
under both WSGI (one context per thread, same behaviour as before) and
ASGI (one context per coroutine/request, actually correct) with the same
code — no `if async: ... else: ...` branching needed in the middleware or
manager. The one discipline this still requires: always reset the token in
a `finally` block (see `TenantMiddleware.__call__`), so a value never
survives past the request that set it, sync or async.

---

## Section 4 — Written Architecture Review

*(Answering Question A and Question C, per "answer any two of the three".)*

### Question A — Django Admin Performance

A database index on the primary key is nearly a no-op for admin
slowness — primary keys are indexed automatically, so "we added an index
on the PK" likely didn't touch the actual bottleneck. Three other causes
I'd investigate, each with the specific Django mechanism I'd change:

**1. `list_display` triggering per-row related-object queries.** If
`list_display` includes a method, property, or FK's `__str__` (e.g.
`'customer'` rendering via `Customer.__str__`), the admin's changelist
issues one query per visible row to resolve it — a straightforward N+1,
identical in shape to the Section 1 bug. Fix: add `list_select_related =
('customer',)` (or the specific FK names) to the `ModelAdmin`, which folds
those lookups into the changelist's base query as JOINs.

**2. `search_fields` forcing a full table scan.** If `search_fields`
includes a `CharField`/`TextField` without a matching index (or worse, a
related field like `'customer__email'`, which Django implements as an
`icontains` lookup across a join), every keystroke in the admin search box
runs a non-indexed `LIKE '%...%'` scan across 500k+ rows. Fix: either add
a `GinIndex`/`trigram` index (Postgres) matching the actual lookup Django
generates, or narrow `search_fields` to indexed, exact-match-friendly
columns and move free-text search to a real search backend if that UX is
required.

**3. `list_per_page` and unfiltered `get_queryset` default counting.**
Django admin's changelist calls `.count()` on the full queryset to render
pagination, and by default paginates a *fixed* number of DB-heavy rows.
On a 500k+ row table with no default filtering, that `.count()` alone can
be a full-table operation on some backends, and the default
`list_per_page = 100` (unfiltered) means every page load re-runs it. Fix:
set `show_full_result_count = False` on the `ModelAdmin` to skip the exact
count in favour of "more than N", and add sensible `list_filter` options
so operators aren't routinely browsing the full unfiltered table.

**Trade-off to acknowledge:** `list_select_related` costs more per-query
work (bigger JOINed result set) to save round trips — a good trade at
admin-page row counts (dozens to low hundreds of rows), not necessarily at
larger ones. `show_full_result_count = False` sacrifices the exact "X
results" figure operators may rely on.

### Question C — File Upload Security

Five distinct attack vectors specific to file uploads, and the Django
application-layer mitigation for each (deliberately not CDN/WAF, per the
question):

**1. Executable content disguised as media (e.g. a PHP/Python web shell
renamed `photo.jpg`, or an `.svg` with embedded `<script>`).** Mitigate by
validating actual file content, not the filename extension or
client-supplied `Content-Type` — e.g. `Pillow`'s `Image.open(...).verify()`
for images (raises on non-image content), and serving user uploads from a
storage backend/path that **never executes** as application code (no
uploads directory inside the Django app's static/media root that's also
on the Python import path or served by the same process with script
execution enabled).

**2. Path traversal via a crafted filename (`../../settings.py`).**
Django's `FileField`/`FileSystemStorage` already sanitizes filenames via
`get_available_name`/`get_valid_name`, but a custom `upload_to` callable
that builds paths from user-controlled input (e.g. a username with `/` in
it) can reintroduce this. Mitigate by never interpolating raw user input
into a filesystem path — generate a UUID-based filename server-side and
store the original name as separate metadata.

**3. Unbounded file size (DoS via disk/memory exhaustion).** Mitigate with
`FILE_UPLOAD_MAX_MEMORY_SIZE` / `DATA_UPLOAD_MAX_MEMORY_SIZE` and explicit
server-side size validation in the form/serializer (`clean_file()`
checking `file.size`) before the file is fully written to storage — client-side
limits are trivially bypassed.

**4. MIME-type / content spoofing leading to stored XSS.** A file
uploaded as an "image" but served back with a browser-sniffable HTML/SVG
payload can execute in the context of your domain if served from the same
origin. Mitigate by setting `Content-Disposition: attachment` and a fixed,
verified `Content-Type` when serving uploads back (don't trust the stored
value), and serving user-uploaded media from a separate domain/subdomain
so any script execution is cross-origin, not same-origin.

**5. Zip bombs / decompression attacks on any upload that gets
processed (e.g. avatar resizing, virus scanning unpacking an archive).**
Mitigate by enforcing decompressed-size limits before processing (most
libraries, including Pillow's decompression-bomb guard, need this
explicitly enabled/configured) and by processing untrusted uploads in a
resource-limited subprocess or worker rather than in the main
request-handling process.
