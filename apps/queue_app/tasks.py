import logging

from celery import shared_task
from celery.exceptions import Retry

from .models import SentEmail
from .rate_limiter import SlidingWindowRateLimiter

logger = logging.getLogger(__name__)

# A handful of seconds is enough headroom for the sliding window to
# free up a slot; we don't need to compute the exact remaining TTL,
# just avoid a tight retry loop hammering Redis and the provider.
RATE_LIMIT_RETRY_COUNTDOWN = 3


class EmailProviderError(Exception):
    """Raised by _call_email_provider to simulate a transient provider failure."""


def _call_email_provider(to_address, subject, simulate_failure=False):
    """
    Stand-in for the real HTTP call to the transactional email
    provider. Isolated in its own function so tests can monkeypatch
    exactly this and nothing else.
    """
    if simulate_failure:
        raise EmailProviderError(f'Provider rejected send to {to_address}')
    return True


@shared_task(
    bind=True,
    max_retries=5,
    retry_backoff=True,       # exponential backoff: 1s, 2s, 4s, 8s, 16s (celery adds jitter)
    retry_backoff_max=600,
    retry_jitter=True,
    acks_late=True,           # also set globally in settings; explicit here for clarity
)
def send_transactional_email(self, to_address, subject, simulate_failure=False):
    """
    Sends one transactional email while respecting the provider's
    200/minute cap.

    Rate limiting: if the sliding window is full we do NOT sleep the
    worker thread (that would block a worker slot doing nothing and
    defeats the point of having a queue). Instead we raise Retry with
    an explicit countdown, which hands the worker back to Celery
    immediately and re-delivers this task later -- other queued jobs
    still get processed in the meantime.

    Provider failures (`simulate_failure=True` in tests) go through
    Celery's normal retry/backoff machinery. After `max_retries` is
    exhausted, Celery marks the task FAILURE and fires task_failure,
    which our handler in config/celery.py turns into a
    DeadLetterTask row -- so a permanently-failed send is recorded
    somewhere a human will see it, not silently dropped.
    """
    limiter = SlidingWindowRateLimiter()
    if not limiter.try_acquire():
        raise self.retry(countdown=RATE_LIMIT_RETRY_COUNTDOWN, exc=Retry('rate limited'))
    acquired_at = limiter.last_acquired_at

    try:
        _call_email_provider(to_address, subject, simulate_failure=simulate_failure)
    except EmailProviderError as exc:
        logger.warning('send_transactional_email attempt %s failed for %s: %s',
                        self.request.retries + 1, to_address, exc)
        raise self.retry(exc=exc)

    SentEmail.objects.create(
        to_address=to_address,
        subject=subject,
        attempt_number=self.request.retries + 1,
    )
    return {'to': to_address, 'attempt': self.request.retries + 1, 'acquired_at': acquired_at}
