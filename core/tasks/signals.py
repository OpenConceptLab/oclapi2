from billiard.exceptions import WorkerLostError
from celery.signals import task_failure, task_postrun
from django import db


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
def on_task_process_lost(sender=None, task_id=None, exception=None, args=None, kwargs=None, **_):
    """
    The worker's main process sends this when the process running a task is lost, as on running out of memory, so the
    task's own handlers never ran. An import fails, rather than staying STARTED. A once-lock that process would have
    released is released, so the same task can be sent again, unless tasks it queued still run, when it lapses. A lost
    export is queued again, once.
    """
    if not isinstance(exception, WorkerLostError):
        return
    from celery_once import QueueOnce
    from core.common.tasks import bulk_import_new
    from core.tasks.models import Task
    if getattr(sender, 'name', None) == bulk_import_new.name:
        Task.fail_lost_import(task_id, exception)
    task = Task.objects.filter(id=task_id).first() if task_id else None
    # kept while tasks it queued, as a parallel import's parts, still run: a duplicate would run alongside them
    if isinstance(sender, QueueOnce) and not sender.unlock_before_run() and not (
            task and task.children_still_playing().exists()):
        sender.once_backend.clear_lock(sender.get_key(args, kwargs))
    if task and task.is_export:
        task.release_processing_marks()
        if not task.retry:
            task.queue_lost_export_again()
