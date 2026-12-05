import json

from billiard.exceptions import WorkerLostError
from celery.signals import task_failure, task_postrun
from celery.states import FAILURE, PENDING, STARTED
from django import db
from django.db import transaction
from django.utils import timezone


@task_postrun.connect
def on_task_done(sender=None, headers=None, body=None, **kwargs):  # pylint: disable=unused-argument
    for conn in db.connections.all():
        try:
            conn.close_if_unusable_or_obsolete()
        except db.utils.InterfaceError:
            pass
        except db.DatabaseError as exc:
            str_exc = str(exc)
            if 'closed' not in str_exc and 'not connected' not in str_exc:
                raise exc


@task_failure.connect
def on_import_worker_lost(sender=None, task_id=None, exception=None, args=None, kwargs=None, einfo=None, **_):
    """
    The worker's main process sends this when the process running an import's own task is lost, as Task.on_failure,
    which runs in that process, can't record it: the import then fails, rather than staying STARTED. Its lock, which that
    process would have released, is released too, so the same import can be sent again.
    """
    from core.common.tasks import bulk_import_new
    from core.importers.constants import IMPORT_STOPPED_WHILE_PREPARED
    from core.tasks.models import Task
    if isinstance(exception, WorkerLostError) and getattr(sender, 'name', None) == bulk_import_new.name:
        with transaction.atomic():
            # only one it hadn't ended: its process can be lost after it recorded its result, and the import ended
            task = Task.objects.select_for_update().filter(id=task_id, state__in=(PENDING, STARTED)).first()
            if task:
                message = IMPORT_STOPPED_WHILE_PREPARED.format(exception)
                # with any plan it recorded, by which import_finisher ends the import if it queued its subtasks
                result = task.result_all if isinstance(task.result_all, dict) else {}
                task.result = json.dumps({**result, 'detailed_summary': message, 'report': message}, default=str)
                task.state = FAILURE
                task.finished_at = timezone.now()
                task.record_exception(einfo or exception)
        bulk_import_new.once_backend.clear_lock(bulk_import_new.get_key(args, kwargs))
