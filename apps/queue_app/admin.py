from django.contrib import admin

from .models import DeadLetterTask, SentEmail


@admin.register(DeadLetterTask)
class DeadLetterTaskAdmin(admin.ModelAdmin):
    list_display = ('task_name', 'task_id', 'created_at')


@admin.register(SentEmail)
class SentEmailAdmin(admin.ModelAdmin):
    list_display = ('to_address', 'subject', 'attempt_number', 'sent_at')
