import os
from celery import Celery
from kombu import Queue

# Set the default Django settings module for the 'celery' program.
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'backend.settings')

app = Celery('backend')

# Using a string here means the worker doesn't have to serialize
# the configuration object to child processes.
# - namespace='CELERY' means all celery-related configuration keys
#   should have a `CELERY_` prefix.
app.config_from_object('django.conf:settings', namespace='CELERY')

# Multi-tenant queue prioritization:
# - 'fast': single/manual high-priority emails
# - 'bulk': scheduled sequence runs and background polling
app.conf.task_default_queue = 'default'
app.conf.task_default_exchange = 'default'
app.conf.task_default_routing_key = 'default'

app.conf.task_queues = (
    Queue('default', routing_key='default'),
    Queue('fast', routing_key='fast'),
    Queue('bulk', routing_key='bulk'),
)


def route_task(name, args, kwargs, options, task=None, **kw):
    """Route manual/high-priority email tasks to 'fast' and scheduled runs to 'bulk'."""
    if options and options.get('queue') in ('fast', 'bulk', 'default'):
        q = options['queue']
        return {'queue': q, 'routing_key': q}

    if name == 'campaigns.tasks.send_email_step':
        if kwargs and (kwargs.get('is_manual') or kwargs.get('priority') == 'fast'):
            return {'queue': 'fast', 'routing_key': 'fast'}
        return {'queue': 'bulk', 'routing_key': 'bulk'}

    if name in (
        'campaigns.tasks.process_active_leads',
        'campaigns.tasks.check_imap_bounces',
        'campaigns.tasks.poll_gmail_for_replies',
    ):
        return {'queue': 'bulk', 'routing_key': 'bulk'}

    return {'queue': 'default', 'routing_key': 'default'}


app.conf.task_routes = (route_task,)

# Load task modules from all registered Django apps.
app.autodiscover_tasks()
