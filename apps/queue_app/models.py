from django.db import models


class DeadLetterTask(models.Model):
    """A task that exhausted its retries. See config/celery.py's task_failure handler."""
    task_name = models.CharField(max_length=200)
    task_id = models.CharField(max_length=200, blank=True)
    args = models.TextField(blank=True)
    kwargs = models.TextField(blank=True)
    error = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f'{self.task_name} ({self.task_id})'


class SentEmail(models.Model):
    """
    Stands in for "actually called the email provider". Recording
    sends here (instead of only in a mock) is what lets the Section 2
    test assert the invariants against real data: no job lost, limit
    never exceeded, retried failure eventually recorded.
    """
    to_address = models.EmailField()
    subject = models.CharField(max_length=200)
    attempt_number = models.PositiveIntegerField(default=1)
    sent_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f'{self.to_address}: {self.subject}'
