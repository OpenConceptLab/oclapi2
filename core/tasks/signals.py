import json

from billiard.exceptions import WorkerLostError
from celery.signals import task_failure, task_postrun
from django import db
from pydash import get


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
        task = Task.on_failure(exception, task_id, args, kwargs, einfo)
        if task and not get(task.result_all, 'import_task'):  # else it queued its subtasks: import_finisher ends it
            message = IMPORT_STOPPED_WHILE_PREPARED.format(exception)
            Task.objects.filter(id=task_id).update(result=json.dumps({'detailed_summary': message, 'report': message}))
        bulk_import_new.once_backend.clear_lock(bulk_import_new.get_key(args, kwargs))
