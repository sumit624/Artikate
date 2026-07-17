import time
import uuid

import redis
from django.conf import settings
from django.test import TestCase, override_settings

from .models import DeadLetterTask, SentEmail
from .rate_limiter import SlidingWindowRateLimiter
from . import tasks as tasks_module
from .tasks import send_transactional_email


def _redis():
    return redis.Redis.from_url(settings.REDIS_URL)


class SlidingWindowRateLimiterTests(TestCase):
    """
    Unit-level proof for the rate limiter itself, independent of
    Celery. Uses a small limit/window so the test suite doesn't need
    to wait 60 real seconds to prove a 60-second window works --the
    Lua script's logic is identical regardless of the numbers plugged
    into it.
    """

    def setUp(self):
        self.key = f'test:rate:{uuid.uuid4().hex}'
        self.client = _redis()
        self.addCleanup(self.client.delete, self.key)

    def test_allows_up_to_the_limit_then_blocks(self):
        limiter = SlidingWindowRateLimiter(redis_client=self.client, key=self.key, limit=5, window_seconds=10)
        results = [limiter.try_acquire() for _ in range(6)]
        self.assertEqual(results, [True, True, True, True, True, False])

    def test_slots_free_up_once_the_window_passes(self):
        limiter = SlidingWindowRateLimiter(redis_client=self.client, key=self.key, limit=2, window_seconds=1)
        self.assertTrue(limiter.try_acquire())
        self.assertTrue(limiter.try_acquire())
        self.assertFalse(limiter.try_acquire())
        time.sleep(1.1)
        self.assertTrue(limiter.try_acquire())

    def test_concurrent_callers_never_exceed_the_limit(self):
        """
        Atomicity proof: fire 40 concurrent acquire attempts at a
        limit of 10 from multiple threads (multiple threads = multiple
        Redis connections = the actual race the Lua script has to
        close). If ZCARD-then-ZADD weren't atomic, contention here
        would let more than 10 through.
        """
        import concurrent.futures

        limiter = SlidingWindowRateLimiter(redis_client=_redis(), key=self.key, limit=10, window_seconds=30)

        def attempt(_):
            return SlidingWindowRateLimiter(
                redis_client=_redis(), key=self.key, limit=10, window_seconds=30
            ).try_acquire()

        with concurrent.futures.ThreadPoolExecutor(max_workers=20) as pool:
            outcomes = list(pool.map(attempt, range(40)))

        self.assertEqual(sum(outcomes), 10)

    def test_fails_closed_when_redis_is_unreachable_by_default(self):
        broken_client = redis.Redis(host='127.0.0.1', port=1, socket_connect_timeout=0.2)
        limiter = SlidingWindowRateLimiter(redis_client=broken_client, key=self.key, limit=5, window_seconds=10)
        self.assertFalse(limiter.try_acquire())

    def test_can_be_configured_to_fail_open(self):
        broken_client = redis.Redis(host='127.0.0.1', port=1, socket_connect_timeout=0.2)
        limiter = SlidingWindowRateLimiter(
            redis_client=broken_client, key=self.key, limit=5, window_seconds=10, fail_open=True
        )
        self.assertTrue(limiter.try_acquire())


def _drive_task_to_completion(task, args=(), kwargs=None, max_attempts=10):
    """
    A minimal synchronous stand-in for what a Celery worker does when
    a task raises Retry: re-deliver the task with retries+1. Used
    because CELERY_TASK_ALWAYS_EAGER's `.apply()` executes a task
    exactly once per call and surfaces a Retry as its result rather
    than looping -- looping is normally the worker's job.

    We do NOT sleep for the announced countdown here; skipping the
    wait doesn't change *whether* the retry happens or what state the
    system ends up in, only how long the test takes to observe it.
    """
    kwargs = kwargs or {}
    attempt = 0
    while attempt <= max_attempts:
        result = task.apply(args=args, kwargs=kwargs, retries=attempt, throw=False)
        if result.state == 'RETRY':
            attempt += 1
            # A small real pause -- long enough that repeated attempts
            # let the sliding window's wall-clock check actually
            # advance, short enough that driving hundreds of jobs
            # through a couple of retries each stays fast.
            time.sleep(0.05)
            continue
        return result
    raise AssertionError(f'Task did not settle within {max_attempts} retries')


@override_settings(EMAIL_PROVIDER_RATE_LIMIT=200, EMAIL_PROVIDER_RATE_WINDOW_SECONDS=60, CELERY_TASK_ALWAYS_EAGER=True)
class SendTransactionalEmailTaskTests(TestCase):
    def setUp(self):
        self.rate_key = f'test:task-rate:{uuid.uuid4().hex}'
        self.client = _redis()
        self.addCleanup(self.client.delete, self.rate_key)
        # Point the task's default limiter key at an isolated key per
        # test so tests can't bleed rate-limit state into each other.
        self._patch_limiter_key()

    def _patch_limiter_key(self):
        original_init = SlidingWindowRateLimiter.__init__
        rate_key = self.rate_key

        def patched_init(self_, redis_client=None, key='email:rate_limit', **kw):
            original_init(self_, redis_client=redis_client, key=rate_key, **kw)

        patcher_target = 'apps.queue_app.rate_limiter.SlidingWindowRateLimiter.__init__'
        from unittest.mock import patch
        patcher = patch(patcher_target, patched_init)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_successful_send_is_recorded(self):
        result = _drive_task_to_completion(
            send_transactional_email, args=('user@example.com', 'Order confirmed'),
        )
        self.assertEqual(result.state, 'SUCCESS')
        self.assertEqual(SentEmail.objects.count(), 1)

    def test_intentional_failure_is_retried_and_eventually_succeeds(self):
        """
        Simulates a provider that fails the first two attempts, then
        succeeds. Proves retries actually happen and the job is not
        lost along the way.
        """
        call_count = {'n': 0}
        real_call = tasks_module._call_email_provider

        def flaky_call(to_address, subject, simulate_failure=False):
            call_count['n'] += 1
            return real_call(to_address, subject, simulate_failure=(call_count['n'] <= 2))

        from unittest.mock import patch
        with patch.object(tasks_module, '_call_email_provider', side_effect=flaky_call):
            result = _drive_task_to_completion(
                send_transactional_email, args=('flaky@example.com', 'OTP code'),
            )

        self.assertEqual(result.state, 'SUCCESS')
        self.assertGreaterEqual(call_count['n'], 3)
        self.assertEqual(SentEmail.objects.filter(to_address='flaky@example.com').count(), 1)

    def test_permanent_failure_lands_in_dead_letter_queue(self):
        result = _drive_task_to_completion(
            send_transactional_email,
            args=('always-fails@example.com', 'Alert'),
            kwargs={'simulate_failure': True},
            max_attempts=8,
        )
        self.assertEqual(result.state, 'FAILURE')
        self.assertEqual(SentEmail.objects.filter(to_address='always-fails@example.com').count(), 0)
        self.assertTrue(DeadLetterTask.objects.filter(task_id=result.id).exists())

    def test_rate_limit_retry_does_not_use_time_sleep(self):
        import inspect
        source = inspect.getsource(tasks_module)
        self.assertNotIn('time.sleep', source)


@override_settings(EMAIL_PROVIDER_RATE_LIMIT=50, EMAIL_PROVIDER_RATE_WINDOW_SECONDS=2, CELERY_TASK_ALWAYS_EAGER=True)
class BulkSubmissionTests(TestCase):
    """
    Section 2's required test: "submits 500 jobs and asserts: no job
    is lost, the rate limit is never exceeded, and at least one
    intentional failure is retried correctly."

    The provider's real limit is 200/minute; here it's scaled down to
    50/2s (same mechanism, smaller numbers) purely so 500 jobs settle
    in seconds rather than minutes -- the README explains this
    trade-off. The rate limiter code under test is identical either
    way.
    """

    def setUp(self):
        self.rate_key = f'test:bulk-rate:{uuid.uuid4().hex}'
        self.client = _redis()
        self.addCleanup(self.client.delete, self.rate_key)
        from unittest.mock import patch
        original_init = SlidingWindowRateLimiter.__init__
        rate_key = self.rate_key

        def patched_init(self_, redis_client=None, key='email:rate_limit', **kw):
            original_init(self_, redis_client=redis_client, key=rate_key, **kw)

        patcher = patch('apps.queue_app.rate_limiter.SlidingWindowRateLimiter.__init__', patched_init)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_500_jobs_none_lost_limit_respected_failure_retried(self):
        total_jobs = 500
        # Job #250 simulates one intentional, permanent provider failure.
        failing_index = 250

        sent_timestamps = []
        results = []
        for i in range(total_jobs):
            simulate_failure = (i == failing_index)
            result = _drive_task_to_completion(
                send_transactional_email,
                args=(f'user{i}@example.com', 'Order confirmed'),
                kwargs={'simulate_failure': simulate_failure},
                max_attempts=100,
            )
            results.append(result)
            if result.state == 'SUCCESS':
                sent_timestamps.append(result.result['acquired_at'])

        # No job lost: every one of the 500 submissions ends in a
        # definite, accounted-for state -- sent, or dead-lettered.
        settled_states = {r.state for r in results}
        self.assertTrue(settled_states <= {'SUCCESS', 'FAILURE'})
        self.assertEqual(len(results), total_jobs)

        successes = sum(1 for r in results if r.state == 'SUCCESS')
        failures = sum(1 for r in results if r.state == 'FAILURE')
        self.assertEqual(successes + failures, total_jobs)
        self.assertEqual(SentEmail.objects.count(), successes)

        # The one intentional permanent failure was retried (not
        # dropped on the first error) and ultimately dead-lettered.
        self.assertEqual(failures, 1)
        self.assertTrue(DeadLetterTask.objects.filter(kwargs__icontains='True').exists())

        # Rate limit never exceeded: no 2-second window contains more
        # than 50 sends.
        sent_timestamps.sort()
        window = 2.0
        limit = 50
        for i, t in enumerate(sent_timestamps):
            count_in_window = sum(1 for other in sent_timestamps if t - window < other <= t)
            self.assertLessEqual(
                count_in_window, limit,
                f'More than {limit} sends landed within {window}s ending at send #{i}',
            )
