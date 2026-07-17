# DESIGN.md — Rate-Limited Async Job Queue

Covers: `apps/queue_app/` (Celery task, Redis-based rate limiter) and the
tenant-scoping work in `apps/tenancy/` where the async question overlaps
with this doc's territory.

## 1. Architecture choice: Celery + Redis

Options considered, as asked for in the brief:

| Option | Trade-off |
|---|---|
| **Celery + Redis** (chosen) | Mature retry/backoff/dead-letter primitives built in (`autoretry_for`, `retry_backoff`, `max_retries`, `task_acks_late`). Redis doubles as both the Celery broker *and* the backing store for the rate limiter, so there's one moving part to operate, not two. Downside: Celery has a real learning curve and a lot of surface area we don't need here (routing, canvas primitives, etc.) — mitigated by only using the small slice of it this task needs. |
| **Django Q / Django-Q2** | Simpler to configure, Django-native admin UI for monitoring, no separate serialization format to think about. But its retry/backoff story is thinner than Celery's, and it's a smaller, less battle-tested project for something explicitly required to survive worker crashes correctly — I didn't want to be the one finding an edge case in Django Q's ack semantics under `SIGKILL`. |
| **Custom implementation** (e.g. a hand-rolled Redis-backed queue) | Full control, no framework overhead. But retry/backoff/dead-letter/idempotent-redelivery is exactly the kind of thing that's easy to get *approximately* right and hard to get *exactly* right (the SIGKILL question in §4 is a good example of a subtlety a hand-rolled queue would have to solve itself). Rejected because it re-implements a solved problem for no benefit the task actually needs. |

**Chosen: Celery + Redis.** It's the option where the hard parts (durable
retry, backoff, crash recovery) are handled by code that's had years of
production use finding its edge cases, and Redis gives me the same
low-latency atomic primitives (`ZADD`, `ZREMRANGEBYSCORE`, Lua scripting)
the rate limiter needs anyway.

## 2. Rate limiter: sliding window (Option B), not token bucket or fixed window

Implementation: `apps/queue_app/rate_limiter.py`, `SlidingWindowRateLimiter`.

**Why this approach over the others:**

- **Fixed window (`INCR` + `EXPIRE`)** is the simplest to implement, but
  has a real boundary flaw for this use case: a burst of 200 requests in
  the last second of minute N, plus another 200 in the first second of
  minute N+1, is 400 requests in about two seconds — double the provider's
  actual limit — even though neither individual window was exceeded. The
  scenario explicitly describes flash-sale bursts (2,000 requests in
  under 10 seconds), which is exactly the traffic pattern that finds this
  flaw.
- **Token bucket (`DECR` + `TTL`)** is a reasonable second choice and
  handles bursts more gracefully than fixed window, but a correct
  implementation needs a second mechanism to handle *refill* timing (either
  a scheduled replenishment job, or computing elapsed-time-based refill on
  every read) — that's more moving parts to get atomically right than the
  sliding window log needs, for no accuracy gain here: we don't need
  smoothing or burst allowance, we need to *never* exceed a hard external
  cap.
- **Sliding window (chosen)** looks at the real timestamps of the last
  `window_seconds` of activity via a Redis sorted set, so the limit is
  exact — there's no boundary case where two adjacent windows can be
  combined to exceed the cap, because there are no fixed window
  boundaries at all.

**How atomicity is guaranteed:** the "count current members, then decide,
then add" sequence runs as a single **Lua script** (`_LUA_SLIDING_WINDOW`
in `rate_limiter.py`), executed via `redis.register_script` /
`EVALSHA`. Redis runs Lua scripts to completion without interleaving other
clients' commands, so `ZREMRANGEBYSCORE` (evict anything outside the
window) → `ZCARD` (count what's left) → conditionally `ZADD` (claim a slot)
is one atomic unit from every other client's point of view. A plain Redis
pipeline with `MULTI`/`EXEC` was **not** sufficient here, because the
decision to `ZADD` is *conditional on* the `ZCARD` result read earlier in
the same transaction — `MULTI`/`EXEC` batches commands but can't branch on
a value read mid-batch; only server-side scripting can. This is proven,
not just asserted: `test_concurrent_callers_never_exceed_the_limit` in
`apps/queue_app/tests.py` fires 40 concurrent acquire attempts (from real
separate threads/connections) at a limit of 10, and asserts exactly 10 get
through.

**What happens under Redis failure — fail open or closed:** closed, by
default (`SlidingWindowRateLimiter(fail_open=False)`). If Redis is
unreachable, `try_acquire()` returns `False` rather than letting the send
through unchecked. Reasoning: the cost of a delayed transactional email
(it'll go out once Redis recovers and the Celery retry fires) is lower
than the cost of silently exceeding the provider's contractual rate limit
while the safety mechanism is down — providers that throttle at 200/min
tend to do so precisely because breaching it has consequences (account
suspension, in the worse case). `fail_open=True` is available as an
explicit override for a deployment that weighs this differently, but it is
not the default.

## 3. Dead-letter handling for permanently failed jobs

`config/celery.py` connects to Celery's `task_failure` signal, which fires
once a task has exhausted `max_retries` and Celery is giving up on it for
good — not on every individual retry attempt. The handler writes a
`DeadLetterTask` row (`apps/queue_app/models.py`) with the task name, id,
args/kwargs, and the final exception, so a permanently-failed send is
recorded somewhere a human (or an alerting query against that table) will
actually see it, instead of disappearing into a worker's stdout log.

## 4. What happens to in-flight tasks if the Celery worker process is `SIGKILL`'d?

This is the deliverable's required written answer, so answering it fully
here rather than just in `ANSWERS.md`, since it's core to this section's
design:

By default, Celery acknowledges a task **before** executing it
(`task_acks_late = False`). Under that default, a `SIGKILL` mid-task means
the broker already marked the message as delivered-and-done — the task is
gone, silently, even though it never finished. That is precisely the
failure mode the scenario says we must avoid ("does not lose jobs if the
worker crashes mid-run").

This repo sets **`CELERY_TASK_ACKS_LATE = True`** globally in
`config/settings.py` (and again explicitly on the task in
`tasks.py` for clarity). With `acks_late=True`, the broker only removes
the message from the queue **after** the task finishes successfully. If
the worker is `SIGKILL`'d mid-task, the message was never acknowledged, so
Redis (as the broker) redelivers it to another worker once the connection
drops. Paired with **`CELERY_TASK_REJECT_ON_WORKER_LOST = True`**, a task
whose worker died mid-execution is explicitly rejected and requeued rather
than left in an ambiguous "maybe still running" state.

The trade-off `acks_late` makes explicit and worth naming: a task can now
be **executed more than once** — if the worker dies *after* successfully
calling the email provider but *before* Celery could record the ack, the
message gets redelivered and the email may be sent twice. For this
scenario (transactional emails — order confirmations, OTPs, alerts) that's
the correct trade-off: an occasional duplicate email is a minor annoyance;
a silently *dropped* OTP or order confirmation is a support ticket and a
worse user experience. A task that debited a payment, by contrast, would
need this paired with idempotency keys on the provider call — noted here
because "acks_late" alone doesn't make a task idempotent, it only makes it
*not silently lost*. `CELERY_WORKER_PREFETCH_MULTIPLIER = 1` is also set,
so a worker only reserves one unacknowledged task at a time rather than
grabbing a batch upfront — this limits how many in-flight jobs a single
`SIGKILL` can put at risk of redelivery/duplication at once.
