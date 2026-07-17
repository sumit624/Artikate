"""
Sliding-window rate limiter backed by a Redis sorted set.

Chosen over the two alternatives in the task brief:

- Fixed window (INCR + EXPIRE) is simplest but allows up to 2x the
  limit at window boundaries (e.g. 200 requests in the last second of
  minute 1 + 200 in the first second of minute 2 = 400 in ~2 seconds).
  For a provider that will hard-throttle or ban us at 200/min, that
  boundary burst is exactly the failure we're being asked to avoid.

- Token bucket (DECR + TTL) is a close second and smooths bursts
  well, but a naive Redis DECR/TTL implementation either needs a
  second key to handle refill timing correctly or refills in discrete
  steps, both of which are harder to make exactly right than sliding
  window is to reason about for this ask (respect a hard external cap,
  no smoothing requirement).

- Sliding window log (this file) is exact: it looks at the real
  request timestamps in the last `window_seconds`, not an
  approximation, and is a good fit because our load is bursty (2,000
  requests in 10s) rather than steady, so we want a limiter with no
  boundary artefacts.

Atomicity: every read+write to the sorted set happens inside a single
Lua script executed with EVALSHA/EVAL, so "check current count" and
"add this request" are one atomic operation from Redis's point of
view. Without that, two Celery workers could both read count=199,
both decide "ok to send", and put us at 201 -- a classic
check-then-act race. A Redis pipeline with MULTI/EXEC would not be
enough here because the decision (allow/deny) depends on a value
(ZCARD) computed earlier in the same pipeline, and Redis transactions
don't support branching on a value read mid-transaction; Lua does,
atomically, server-side.
"""
import time
import uuid

import redis
from django.conf import settings

_LUA_SLIDING_WINDOW = """
-- KEYS[1] = sorted set key
-- ARGV[1] = now (float, seconds)
-- ARGV[2] = window_seconds
-- ARGV[3] = limit
-- ARGV[4] = member id for this attempt (unique per call)
local key = KEYS[1]
local now = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local member = ARGV[4]

redis.call('ZREMRANGEBYSCORE', key, '-inf', now - window)
local count = redis.call('ZCARD', key)

if count < limit then
    redis.call('ZADD', key, now, member)
    redis.call('EXPIRE', key, window)
    return 1
else
    return 0
end
"""


class RateLimitExceeded(Exception):
    pass


class SlidingWindowRateLimiter:
    def __init__(self, redis_client=None, key='email:rate_limit',
                 limit=None, window_seconds=None, fail_open=False):
        self.redis = redis_client or redis.Redis.from_url(settings.REDIS_URL)
        self.key = key
        self.limit = limit or settings.EMAIL_PROVIDER_RATE_LIMIT
        self.window_seconds = window_seconds or settings.EMAIL_PROVIDER_RATE_WINDOW_SECONDS
        # Fail open = let sends through if Redis is unreachable (favours
        # availability). Fail closed = block sends (favours never
        # breaching the provider's contractual limit). Defaulting to
        # closed: the cost of a missed/delayed transactional email is
        # lower than the cost of the provider suspending our account
        # for exceeding the rate limit. See DESIGN.md for the
        # trade-off written out in full.
        self.fail_open = fail_open
        self._script = self.redis.register_script(_LUA_SLIDING_WINDOW)

    def try_acquire(self):
        """Returns True if this call is allowed to proceed right now."""
        now = time.time()
        member = f'{now}:{uuid.uuid4().hex}'
        try:
            allowed = self._script(
                keys=[self.key],
                args=[now, self.window_seconds, self.limit, member],
            )
        except redis.RedisError:
            return self.fail_open
        allowed = bool(allowed)
        if allowed:
            # The authoritative acquisition instant, as seen by Redis
            # (well, by this client's clock, but it's the same value
            # Redis stored the member under) -- exposed so callers
            # that need to verify window behaviour precisely don't
            # have to re-derive it from wall-clock reads taken after
            # the fact, which are skewed by whatever work happens
            # between acquiring the slot and observing the effect.
            self.last_acquired_at = now
        return allowed

    def acquire_or_raise(self):
        if not self.try_acquire():
            raise RateLimitExceeded(
                f'Rate limit of {self.limit} per {self.window_seconds}s exceeded'
            )
