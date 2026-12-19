import os
from datetime import timedelta

from celery import Celery
from celery.schedules import crontab
from django.conf import settings

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "core.settings")
app = Celery('core', task_cls='core.tasks.models:AsyncTask')
app.conf.redis_socket_timeout = 5.0
app.conf.redis_socket_connect_timeout = 5.0
app.conf.redis_backend_health_check_interval = 0
app.conf.redis_retry_on_timeout = True

app.conf.ONCE = {
    'backend': 'core.common.backends.QueueOnceRedisBackend',
    'settings': {}
}
app.conf.CELERYBEAT_SCHEDULE = {
    'healthcheck-every-minute': {
        'task': 'core.common.tasks.beat_healthcheck',
        'schedule': timedelta(seconds=60),
    },
    'first-of-every-month': {
        'task': 'core.common.tasks.resources_report',
        'schedule': crontab(1, 0, day_of_month='1'),
    },
    'vacuum-and-analyze-db': {
        'task': 'core.common.tasks.vacuum_and_analyze_db',
        'schedule': crontab(0, 1),  # Run at 1 am
    },
    'recheck-expansion-health': {
        'task': 'core.common.tasks.recheck_expansion_health',
        'schedule': crontab(0, 2),  # Run at 2 am
    },
    'expire-celery-tasks': {
        'task': 'core.common.tasks.expire_old_celery_tasks',
        'schedule': crontab(0, 1),  # Run at 1 am
    },
    'expire-stale-auto-match-runs': {
        'task': 'core.common.tasks.expire_stale_auto_match_runs',
        'schedule': timedelta(hours=1),
    },
    'redrive-failed-index-tasks': {
        'task': 'core.common.tasks.redrive_failed_index_tasks',
        'schedule': timedelta(minutes=15),
    },
    'rerun-indexing-job': {
        'task': 'core.common.tasks.rerun_indexing_job',
        'schedule': timedelta(minutes=15),
    },
    'fail-lost-tasks': {
        'task': 'core.common.tasks.fail_lost_tasks',
        'schedule': timedelta(minutes=15),
    },
    'report-stuck-work': {
        'task': 'core.common.tasks.report_stuck_work',
        'schedule': timedelta(hours=1),
    },
    'deferred-import-indexing': {  # does nothing outside IMPORT_INDEX_WINDOW
        'task': 'core.common.tasks.run_deferred_import_indexing',
        'schedule': timedelta(minutes=10),
        # dropped if the indexing workers can't start it before the next one is sent, so they don't pile up
        'options': {'expire_seconds': 9 * 60},
    },
    'delete-search-documents': {  # what a delete's own drain missed: ES failed, or it was never queued
        'task': 'core.common.tasks.delete_search_documents',
        'schedule': timedelta(minutes=5),
    },
    'sync-keycloak-groups': {
        'task': 'core.common.tasks.sync_keycloak_groups',
        'schedule': timedelta(minutes=15),
    },
}
app.config_from_object('django.conf:settings', namespace='CELERY')
app.autodiscover_tasks(lambda: settings.INSTALLED_APPS)
