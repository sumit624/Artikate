import os

from celery import Celery
from celery.signals import task_failure

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')

app = Celery('artikate_task')
app.config_from_object('django.conf:settings', namespace='CELERY')
app.autodiscover_tasks()


@task_failure.connect
def _route_permanently_failed_task_to_dead_letter(sender=None, task_id=None, exception=None,
                                                    args=None, kwargs=None, **extra):
    """
    Fires once a task has exhausted `max_retries` and Celery is giving
    up on it for good (not on every individual retry). This is the
    dead-letter handoff: log it durably and record it, rather than
    letting the failure disappear into the worker log.
    """
    from apps.queue_app.models import DeadLetterTask

    DeadLetterTask.objects.create(
        task_name=getattr(sender, 'name', str(sender)),
        task_id=task_id or '',
        args=str(args),
        kwargs=str(kwargs),
        error=str(exception),
    )
