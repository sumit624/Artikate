# Incident Log — `/api/orders/summary/` timeouts

**Reported symptom:** endpoint normally responds in ~80ms; after a routine
deployment, requests from customers with 200+ orders started timing out at
30s+. No code change was made to the view itself.

This is a reconstruction of the investigation as I'd actually run it, built
against a queryset/view I constructed to match the scenario (see
`apps/orders/`). I don't have real production logs for this ticket, so
where I'd normally be reading APM traces or slow-query logs, I've said so
and reproduced the equivalent locally instead.

## 1. Confirm the shape of the regression before touching code

First question: is this *slow for everyone* or *slow for a specific
population*? The ticket already answers this — "users with more than 200
orders" — which is the single most important clue in the whole report. A
regression that scales with the size of a *user's* data, not the size of
the *table*, points at something that runs once per row in a per-user
result set, not a missing index on the whole table (that would degrade for
everyone roughly equally, or based on total table size, not this specific
per-customer order count).

Filed that away: this smells like O(n) queries per request, not O(1)
queries against an unindexed table.

## 2. "No code change was made to that view" — so where did the change land?

This line is the second big clue. If the view file is untouched, the
regression has to live in something the view *calls*: a manager method, a
serializer, a shared queryset helper, a signal, middleware, or a model
property. A "routine deployment" that touches none of those but still
changes behaviour would be unusual (a dependency bump maybe — kept as a
secondary hypothesis, but the query-count signature below makes ORM-layer
misconfiguration far more likely than a library upgrade).

Structured this as: **the view's contract with its data layer changed,
without the view's code changing.** In this repo that's modelled as
`Order.objects.for_summary()` — a manager method the view calls — having
lost its `select_related`/`prefetch_related` in an unrelated refactor
elsewhere in the codebase.

## 3. Reproduce with a profiler, don't guess

Before writing a single line of "fix", I integrated `django-silk`
(`SILKY_PYTHON_PROFILER = True` in `config/settings.py`, middleware added)
and hit the endpoint for a customer with 220 orders. I also kept the
pre-fix code path importable (`apps/orders/broken_reference.py`,
deliberately not wired into `urls.py`) specifically so "before" isn't just
a claim in this document — `apps/orders/tests.py` asserts the exact query
count difference, and `docs/profiler_evidence.txt` has the raw
django-silk/query-count numbers from actually running both paths.

Result: **221 SQL queries** for 220 orders on the broken path
(`Order.objects.all()`, then `order.items.all()` inside a loop), **2
queries** on the fixed path. That's the smoking gun — a classic N+1 query
pattern, one query for the parent list and one additional query per row for
a related set that's never joined or prefetched.

## 4. Root cause category: **N+1 query**, caused by an ORM misconfiguration upstream of the view

Specifically: `order.items.all()` executed inside a Python loop over
`Order.objects.all()`, with no `prefetch_related('items')`. Each access to
`order.items` is a *separate* related-manager query — Django doesn't know
you're about to loop over many orders and batch it for you; it only knows
about the one `Order` instance currently in scope. Same root cause note
applies to `order.customer.name`: without `select_related('customer')`,
each access is a fresh `SELECT ... FROM orders_customer WHERE id = ?`
using the FK id already on the row.

I'm calling this "ORM misconfiguration" rather than pure "N+1 query" as the
category, because the *query pattern itself* isn't a bug — Django's lazy,
per-instance related-object loading is intentional and usually correct for
a single object. The bug is that the queryset backing a list view wasn't
configured to tell the ORM "you're about to need these related objects for
every row in this result set, fetch them together."

Why not the other categories:
- **Missing index** — ruled out by the query count. An unindexed FK lookup
  is slow *per query*, but here the problem is the *number* of queries,
  confirmed by both the raw count (221 vs 2) and by the fact that the
  regression tracks order count per customer, not total table size.
- **Serializer overhead** — this view returns hand-built dicts, no DRF
  serializer in the loop, so ruled out directly. (Named here because it's
  a real, common cause of the same symptom in DRF-heavy codebases — a
  `SerializerMethodField` that queries per-instance is functionally the
  same bug as this one, just one layer up.)
- **Cache invalidation** — there's no cache in this path at all; ruled out
  by inspection of the code, not just by profiling.

## 5. The fix, and why it works at the DB/ORM level

`apps/orders/managers.py`, `OrderQuerySet.for_summary()`:

```python
return (
    self.select_related('customer')
    .prefetch_related(Prefetch('items', queryset=OrderItem.objects.all()))
    .annotate(
        computed_total=Sum(F('items__unit_price') * F('items__quantity')),
        item_count=models.Count('items'),
    )
)
```

- `select_related('customer')` turns the customer lookup into a SQL `JOIN`
  on the *same* query that fetches orders — one query does both, because
  it's a forward foreign key (exactly one customer per order, so a JOIN
  can't multiply row count unexpectedly).
- `prefetch_related(...)` does **not** JOIN (items is a reverse FK / can be
  many rows per order, and JOINing would duplicate the parent row per
  child). Instead it runs a second query — `SELECT * FROM order_item
  WHERE order_id IN (<all order ids from query 1>)` — and Django stitches
  the results back onto the right `Order` objects in Python. That's *one*
  extra query total, not one per order.
- `annotate(Sum(...), Count(...))` moves the total/count math into SQL
  (`GROUP BY`), so we're not pulling every `OrderItem` row across the wire
  into Python just to add numbers together — the database does that
  arithmetic and returns one number per order.

Net effect: query count goes from `1 + N` (N = number of orders) to a flat
`2`, regardless of whether a customer has 5 orders or 5,000.

## 6. What I'd still want from a real production incident

I don't have this for the constructed scenario, but for a real version of
this ticket I would pull:
- The actual diff of the "routine deployment" (git log around the
  deploy timestamp) rather than inferring what changed from symptoms.
- APM traces (e.g. from whatever wraps `django-silk` in prod — Sentry
  Performance, Datadog APM) to confirm query count and time server-side,
  not just query count.
- Postgres `pg_stat_statements` to see whether the per-item query itself
  also got slower (e.g. an index was dropped in the same deploy) as a
  compounding factor, since the ticket says "30 seconds or more," which is
  a bigger jump than 221 fast local queries alone would explain — pointing
  at either DB connection pool exhaustion under the extra load, or added
  per-query network latency in production that isn't visible on SQLite
  locally (see `docs/profiler_evidence.txt` for that caveat in full).
