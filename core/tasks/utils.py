import time

from celery.result import AsyncResult
from celery.states import STARTED
from django.conf import settings
from django.db.models import Q
from django.utils import timezone

from core.tasks.constants import TASK_NOT_COMPLETED, EXPORT_TASK_NAMES

STUCK_WORK_PREFIX = 'Stuck work:'


def wait_until_task_complete(task_id, wait_time=20):
    """Wait until task finishes"""
    start_time = time.monotonic()
    while True:
        task = AsyncResult(task_id)
        if task.ready():
            return task.get()
        elapsed_seconds = time.monotonic() - start_time
        if elapsed_seconds >= wait_time:
            return TASK_NOT_COMPLETED
        time.sleep(0.5)


def get_stuck_work_lines():
    """A line for each expansion processing and export task STARTED for over STUCK_WORK_SECONDS, oldest first"""
    from core.collections.models import Expansion
    from core.tasks.models import Task
    since = timezone.now() - timezone.timedelta(seconds=settings.STUCK_WORK_SECONDS)
    is_export = Q()
    for name in EXPORT_TASK_NAMES:
        is_export |= Q(name__iendswith=name)
    lines = [
        f'{STUCK_WORK_PREFIX} expansion {uri} processing, not updated since {updated_at.isoformat()}'
        for uri, updated_at in Expansion.get_stuck().order_by('updated_at').values_list('uri', 'updated_at')
    ]
    exports = Task.objects.filter(is_export, state=STARTED, started_at__lt=since).order_by('started_at')
    lines += [
        f'{STUCK_WORK_PREFIX} export task {task_id} ({name}) of {args} STARTED at {started_at.isoformat()}'
        for task_id, name, args, started_at in exports.values_list('id', 'name', 'args', 'started_at')
    ]
    return lines
