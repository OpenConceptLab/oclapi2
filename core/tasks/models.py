import json
import logging
import traceback
import uuid

from celery import Task as CeleryTask
from celery.exceptions import Reject
from celery.result import AsyncResult
from celery.states import PENDING, ALL_STATES, FAILURE, RETRY, SUCCESS, REJECTED, REVOKED, STARTED
from celery.signals import task_revoked
from celery.worker.request import Request
from celery.utils.time import get_exponential_backoff_interval
from celery_once import QueueOnce, AlreadyQueued
from django.conf import settings
from django.contrib.postgres.fields import ArrayField
from django.db import models, transaction
from django.utils import timezone
from django_redis import get_redis_connection
from pydash import get

from core.celery import app
from core.common.constants import SUPER_ADMIN_USER_ID
from core.common.utils import get_bulk_import_celery_once_lock_key
from core.importers.constants import IMPORT_STOPPED_WHILE_PREPARED
from core.side_effects import refuse

logger = logging.getLogger('oclapi')


class Task(models.Model):
    class Meta:
        db_table = 'celery_tasks'
    STATE_CHOICES = ((state, state) for state in sorted(ALL_STATES))
    id = models.TextField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=1000)
    kwargs = models.JSONField(null=True, blank=True)
    args = models.JSONField(null=True, blank=True)  # Django ArrayField cant be mixed datatype
    state = models.CharField(max_length=255, default=PENDING, choices=STATE_CHOICES)
    result = models.TextField(null=True, blank=True)
    summary = models.JSONField(null=True, blank=True)
    error_message = models.TextField(null=True, blank=True)
    traceback = models.TextField(null=True, blank=True)
    retry = models.IntegerField(default=0)
    queue = models.TextField(default='default')
    file_name = models.TextField(null=True, blank=True)  # an import's
    created_by = models.ForeignKey(
        'users.UserProfile',
        on_delete=models.CASCADE,
        related_name='async_tasks',
        default=SUPER_ADMIN_USER_ID
    )
    updated_at = models.DateTimeField(auto_now=True)
    created_at = models.DateTimeField(auto_now_add=True)  # also received at
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    children = ArrayField(models.TextField(), null=True, blank=True, default=list)
    READD_REFERENCES_TASK_NAME = 'core.common.tasks.readd_references_to_expansion_on_references_removal'
    INDEXING_QUEUE = 'indexing'
    # the search index writes a failure is recorded for, to be sent again (redrive_failed_index_tasks)
    REDRIVEN_INDEX_TASK_NAMES = (
        'core.common.tasks.handle_save', 'core.common.tasks.handle_m2m_changed',
        'core.common.tasks.batch_index_resources', 'core.common.tasks.index_concepts_mapped_codes')
    RERUN_RESTORED_FIELDS = (
        'state', 'result', 'summary', 'error_message', 'traceback', 'retry', 'started_at', 'finished_at', 'children')

    @property
    def result_all(self):
        if self.result:
            try:
                return json.loads(self.result)
            except Exception:  # pylint: disable=broad-except
                pass
        return self.result

    @property
    def message(self):
        return get(self.result_all, 'detailed_summary')

    @property
    def report_result(self):
        return get(self.result_all, 'report')

    @property
    def json_result(self):
        result = self.result_all
        return get(result, 'json') or result

    @property
    def is_finished(self):
        return self.state in (SUCCESS, FAILURE)

    @property
    def is_readd_references_task(self):
        return (self.name or '').endswith(self.READD_REFERENCES_TASK_NAME.rsplit('.', 1)[-1])

    @property
    def is_success(self):
        return self.state == SUCCESS

    @property
    def user_queue(self):
        parsed_task = self.parse_id() if '~' in self.id else {}
        return parsed_task.get('queue', None)

    @property
    def queue_name(self):
        return self.user_queue or self.queue

    @property
    def runtime(self):
        elapsed_seconds = None
        start_at = self.started_at
        end_at = self.finished_at or self.updated_at
        if start_at:
            if end_at:
                time_difference = end_at - start_at
            else:
                time_difference = timezone.now() - start_at
            elapsed_seconds = time_difference.total_seconds()

        return elapsed_seconds

    @property
    def username(self):
        return self.created_by.username

    @property
    def status(self):
        return self.state

    def record_exception(self, exception):
        error_message = str(exception)
        traceback_info = traceback.format_exc()
        self.error_message = error_message
        self.traceback = traceback_info
        self.save()
        return self

    @classmethod
    def fail_lost_import(cls, task_id, exception):
        """
        An import whose own task's process was lost fails, rather than staying STARTED: Task.on_failure, which runs in
        that process, can't record it.
        """
        with transaction.atomic():
            # only one it hadn't ended: its process can be lost after it recorded its result, and the import ended
            task = cls.objects.select_for_update().filter(id=task_id, state__in=(PENDING, STARTED)).first()
            if task:
                message = IMPORT_STOPPED_WHILE_PREPARED.format(exception)
                # with any plan it recorded, by which import_finisher ends the import if it queued its subtasks
                result = task.result_all if isinstance(task.result_all, dict) else {}
                task.result = json.dumps({**result, 'detailed_summary': message, 'report': message}, default=str)
                task.state = FAILURE
                task.finished_at = timezone.now()
                task.record_exception(exception)

    def save_common(self, args, kwargs, einfo=None):  # pylint: disable=unused-argument
        self.kwargs = kwargs or self.kwargs

        if einfo:
            self.record_exception(einfo)
        else:
            self.save()

        return self

    def clean(self):
        if not self.created_by_id and '~' in self.id and '-' in self.id:
            self._set_created_by()
        super().clean()

    def _set_created_by(self):
        info = self.parse_bulk_import_task_id(self.id)
        if info and info.get('username'):
            from core.users.models import UserProfile
            user = UserProfile.objects.filter(username=info.get('username')).first()
            self.created_by_id = user.id or SUPER_ADMIN_USER_ID

    @classmethod
    def before_start(cls, task_id, args, kwargs, name=None):  # pylint: disable=unused-argument
        is_temp = kwargs.pop('permanent', None) is False
        if is_temp:
            return None
        from core.users.models import UserProfile
        task = cls.objects.filter(id=task_id).first()
        if not task:
            if name and 'bulk_import_parts_inline' in name:
                task = cls(id=task_id, state=STARTED)
                task.save()
            else:
                return None
        task.created_by = UserProfile.objects.filter(username=kwargs.pop('username', None)).first() or task.created_by
        task.name = name or task.name
        task.state = STARTED
        task.queue = kwargs.get('queue', None) or task.queue or 'default'
        # a message without kwargs keeps the ones recorded with the task
        task.kwargs = kwargs or task.kwargs
        task.started_at = timezone.now()
        task.save()
        return task

    @classmethod
    def mark_started(cls, task_id):
        """One that began before its record was committed, which before_start then couldn't find"""
        if task_id:
            cls.objects.filter(id=task_id, state=PENDING).update(state=STARTED, started_at=timezone.now())

    @classmethod
    def after_return(cls, status, retval, task_id, args, kwargs, einfo):  # pylint: disable=too-many-arguments
        task = cls.objects.filter(id=task_id).first()
        if not task:
            return None
        task.state = status
        task.result = str(retval) if retval else None
        task.finished_at = timezone.now()
        if isinstance(task.result, Exception):
            task.result = str(task.result)
            task.record_exception(task.result)

        return task.save_common(args, kwargs, einfo)

    @classmethod
    def on_failure(cls, exc, task_id, args, kwargs, einfo):  # pylint: disable=too-many-arguments
        task = cls.objects.filter(id=task_id).exclude(state=REVOKED).first()
        if not task:
            return None
        task.state = FAILURE
        task.finished_at = timezone.now()
        return task.save_common(args, kwargs, einfo or exc)

    @classmethod
    def on_retry(cls, exc, task_id, args, kwargs, einfo):  # pylint: disable=too-many-arguments
        task = cls.objects.filter(id=task_id).first()
        if not task:
            return
        task.retry += 1
        task.state = RETRY
        task.save_common(args, kwargs, einfo or exc)

    @classmethod
    def on_success(cls, retval, task_id, args, kwargs):
        with transaction.atomic():  # an import's subtasks can add to its summary meanwhile (ImportTask.add_progress)
            task = cls.objects.select_for_update().filter(id=task_id).first()
            if not task:
                return
            task.result = json.dumps(retval, default=str) if retval else None
            task.state = SUCCESS
            task.finished_at = timezone.now()
            task.save_common(args, kwargs)

    @property
    def child_tasks(self):
        return Task.objects.filter(id__in=self.children)

    def children_still_playing(self):
        return self.child_tasks.exclude(state__in=(SUCCESS, FAILURE, REVOKED))

    @property
    def celery_result(self):
        return AsyncResult(self.id)

    def clear_celery_once_lock(self, celery_result=None):
        result = celery_result or self.celery_result
        celery_once_key = get_bulk_import_celery_once_lock_key(result)
        if celery_once_key:
            celery_once = QueueOnce()
            celery_once.name = result.name
            celery_once.once_backend.clear_lock(celery_once_key)

    def revoke(self):
        result = self.celery_result

        #  If new import task
        from core.importers.importer import ImportTask
        import_result = ImportTask.import_task_from_async_result(result)
        if import_result:
            import_result.revoke()

        for child in self.children_still_playing():
            child.revoke()

        app.control.revoke(self.id, terminate=True, signal='SIGKILL')

        self.clear_celery_once_lock(result)
        self.state = REVOKED
        self.save()

    def has_access(self, user):
        return user.is_staff or user.id == self.created_by_id

    def parse_id(self):
        return self.parse_bulk_import_task_id(self.id)

    @staticmethod
    def parse_bulk_import_task_id(task_id):
        """
        Used to parse bulk import task id, which is in format '{uuid}-{username}~{queue}'.
        :param task_id:
        :return: dictionary with uuid, username, queue
        """
        task = {'uuid': task_id[:37]}
        username = task_id[37:]
        queue_index = username.find('~')
        if queue_index != -1:
            queue = username[queue_index + 1:]
            username = username[:queue_index]
        else:
            queue = 'default'

        task['username'] = username
        task['queue'] = queue
        return task

    @classmethod
    def new(cls, queue='default', user=None, username=None, import_queue=None, **kwargs):
        if not user and username:
            from core.users.models import UserProfile
            user = UserProfile.objects.filter(username=username).first()
        username = user.username if user else username
        task = cls(
            id=cls.generate_user_task_id(username, import_queue or queue or 'default'),
            created_by=user, queue=queue or 'default', **kwargs)
        task.save()
        return task

    @classmethod
    def queue_on_commit(cls, job, args, queue='default', user=None, **options):
        """Queues `job` with its task row once the caller's transaction commits (at once outside one), so its worker
        reads what was written. A row not queued is removed; in a transaction a failure is logged, not raised."""
        def publish():
            task = cls.new(queue=queue, user=user, name=job.__name__)
            queued = False
            try:
                job.apply_async(args, task_id=task.id, queue=task.queue, **options)
                queued = True
            except AlreadyQueued:
                pass
            finally:
                if not queued:
                    task.delete()

        connection = transaction.get_connection()
        connection.on_commit(publish, robust=connection.in_atomic_block)

    @classmethod
    def send_index(cls, job, args, **options):
        """Sends a search index write to the indexing queue. One the broker refuses is recorded as a failed Task with
        its arguments, for redrive_failed_index_tasks to send again, and the error raised."""
        try:
            return job.apply_async(args, queue=cls.INDEXING_QUEUE, permanent=False, **options)
        except Exception as ex:
            cls.record_index_failure(job.name, str(uuid.uuid4()), args, ex)
            raise

    @classmethod
    def record_index_failure(cls, name, task_id, args, exception, retries=0):  # pylint: disable=too-many-arguments
        """A failed Task, with the arguments to send it again, for a search index write that was given up on; one that
        failed for a reason that can pass is marked transient, for redrive_failed_index_tasks. Never raises: it's
        recorded while another error is on its way."""
        from core.common.models import BatchIndexRun
        try:
            task, created = cls.objects.get_or_create(id=task_id, defaults={
                'name': name, 'args': list(args or []), 'queue': cls.INDEXING_QUEUE, 'retry': retries})
            if not created and task.args is None:
                task.args = list(args or [])
            task.state = FAILURE
            task.finished_at = timezone.now()
            task.error_message = str(exception)
            task.summary = {**(task.summary or {}), 'transient': BatchIndexRun.is_transient(exception)}
            task.save()
            return task
        except Exception as ex:  # pylint: disable=broad-except
            logger.error('Could not record the failed search index write %s%s: %s', name, args, ex)
            return None

    @classmethod
    def failed_index_tasks(cls):
        """Search index writes to send again: failed for a reason that can pass, a while ago, and first queued in the
        last INDEX_TASK_REDRIVE_HOURS. Oldest first. One that fails for good is left for repair."""
        now = timezone.now()
        names = [*cls.REDRIVEN_INDEX_TASK_NAMES, *(name.rsplit('.', 1)[-1] for name in cls.REDRIVEN_INDEX_TASK_NAMES)]
        return cls.objects.filter(
            name__in=names, state=FAILURE, summary__transient=True,
            created_at__gte=now - timezone.timedelta(hours=settings.INDEX_TASK_REDRIVE_HOURS),
            finished_at__lt=now - timezone.timedelta(minutes=settings.INDEX_TASK_REDRIVE_AFTER_MINUTES),
        ).order_by('finished_at')

    @classmethod
    def redrive_failed_index_tasks(cls, limit):
        """Sends again up to `limit` failed search index writes (failed_index_tasks); returns how many were sent"""
        sent = 0
        for task in cls.failed_index_tasks()[:limit]:
            try:
                sent += task.redrive_index()
            except Exception as ex:  # pylint: disable=broad-except
                logger.error('Could not send again the failed search index write %s (%s): %s', task.id, task.name, ex)
                cls.record_index_failure(task.name, task.id, task.args, ex, task.retry)
        return sent

    def redrive_index(self):
        """
        Sends this failed search index write again under its id; returns whether it did. It's claimed first while it
        stays FAILURE, so a sweep that stops before the broker takes it leaves it for a later sweep, and marked PENDING
        once sent, unless its run has begun by then. False if another sweep claimed it.
        """
        celery_task = app.tasks.get(self.name)
        if not celery_task:
            raise ValueError(f'Task {self.name} is not registered.')
        claimed_at = timezone.now()
        if not Task.objects.filter(id=self.id, state=FAILURE, finished_at=self.finished_at).update(
                finished_at=claimed_at, retry=models.F('retry') + 1):
            return False
        self.clear_celery_once_lock()
        celery_task.apply_async(
            args=self.args or (), kwargs=self.kwargs or {}, queue=self.queue_name, task_id=self.id, persist_args=True)
        Task.objects.filter(id=self.id, state=FAILURE, finished_at=claimed_at).update(
            state=PENDING, summary=None, result=None, error_message=None, traceback=None, finished_at=None)
        return True

    @classmethod
    def generate_user_task_id(cls, username, queue):
        return str(uuid.uuid4()) + '-' + username + '~' + queue

    @staticmethod
    def queue_criteria(queue):
        return models.Q(queue=queue) | models.Q(id__endswith=f'~{queue}')

    @classmethod
    def unfinished_readd_references_tasks(cls):
        return cls.objects.filter(
            name__iendswith=cls.READD_REFERENCES_TASK_NAME.rsplit('.', 1)[-1]).exclude(state=SUCCESS)

    def clear_superseded_readd_references_tasks(self):
        """A successful re-add rebuilds the whole expansion, so earlier unfinished re-adds no longer matter. One of some
        concepts and mappings (its third argument) says nothing of the others', so earlier ones stay to be run again"""
        if get(self.args, '2'):
            return
        self.unfinished_readd_references_tasks().filter(
            args__0=get(self.args, '0'), created_at__lt=self.created_at, state__in=(FAILURE, REVOKED)).delete()

    def claim_readd_references_for_rerun(self):
        """Marks a failed or revoked re-add as PENDING for one caller; returns its previous fields, else None"""
        with transaction.atomic():
            locked = self.unfinished_readd_references_tasks().select_for_update().filter(
                id=self.id, state__in=(FAILURE, REVOKED)).first()
            if not locked:
                return None
            snapshot = {field: getattr(locked, field) for field in self.RERUN_RESTORED_FIELDS}
            Task.objects.filter(id=self.id).update(state=PENDING)
        self.refresh_from_db()
        return snapshot

    def rerun_readd_references(self):
        """Reruns a failed or revoked re-add and returns the record that now holds it; ValueError if not eligible"""
        snapshot = self.claim_readd_references_for_rerun()
        if snapshot is None:
            raise ValueError('Only a failed or revoked re-add can be rerun.')
        rerun = self
        try:
            if snapshot['state'] == REVOKED:
                # a revoked id stays revoked on the workers, so it reruns as a new record
                rerun = Task.new(
                    queue=self.queue, user=self.created_by, name=self.READD_REFERENCES_TASK_NAME, args=self.args)
            rerun.rerun(force=True)
        except Exception:
            if rerun is not self:
                rerun.delete()
            Task.objects.filter(id=self.id, state=PENDING).update(**snapshot)
            raise
        if rerun is not self:
            self.delete()
        rerun.refresh_from_db()
        return rerun

    @classmethod
    def find(cls, **kwargs):
        return cls.objects.filter(**kwargs).order_by('-created_at').first()

    def rerun(self, force=False):
        """
        Re-queues this task under the same id. A task still held by a live worker must never be
        re-queued, so STARTED/PENDING/RETRY are refused unless force=True -- pass force only after
        establishing that no worker owns it (see core.common.tasks.rerun_stranded_tasks).
        """
        if not force and not self.is_finished and self.state != REVOKED:
            raise ValueError('Task is not finished yet.')

        celery_task = app.tasks.get(self.name)
        if not celery_task:
            raise ValueError(f'Task {self.name} is not registered.')

        #  A worker that died mid-task never got to release its celery-once lock. Left in place,
        #  apply_async would raise AlreadyQueued and QueueOnceCustomTask would delete this row.
        self.clear_celery_once_lock()

        #  Old children would otherwise keep writing into this row alongside the new run's children,
        #  and be picked up as stranded in their own right.
        for child in self.children_still_playing():
            child.revoke()

        args = self.args or ()
        self.retry += 1
        self.state = PENDING
        self.result = None
        self.summary = None
        self.error_message = None
        self.traceback = None
        self.started_at = None
        self.finished_at = None
        self.children = []
        self.save()

        return celery_task.apply_async(
            args=args,
            kwargs=self.kwargs or {},
            queue=self.queue_name,
            task_id=self.id,
            persist_args=True,
        )


class WorkerRequest(Request):
    def on_failure(self, exc_info, send_failed_event=True, return_ok=False):
        super().on_failure(exc_info, send_failed_event=send_failed_event, return_ok=return_ok)
        Task.on_failure(exc_info.exception, self.task_id, self.args, self.kwargs, exc_info)


class AsyncTask(CeleryTask):  # pylint: disable=abstract-method
    Request = WorkerRequest

    def on_failure(self, exc, task_id, args, kwargs, einfo):  # pylint: disable=too-many-arguments
        super().on_failure(exc, task_id, args, kwargs, einfo)
        return Task.on_failure(exc, task_id, args, kwargs, einfo)

    def on_success(self, retval, task_id, args, kwargs):
        super().on_success(retval, task_id, args, kwargs)
        return Task.on_success(retval, task_id, args, kwargs)

    def on_retry(self, exc, task_id, args, kwargs, einfo):  # pylint: disable=too-many-arguments
        super().on_retry(exc, task_id, args, kwargs, einfo)
        return Task.on_retry(exc, task_id, args, kwargs, einfo)

    def after_return(self, status, retval, task_id, args, kwargs, einfo):  # pylint: disable=too-many-arguments
        super().after_return(status, retval, task_id, args, kwargs, einfo)
        return Task.after_return(status, retval, task_id, args, kwargs, einfo)

    def before_start(self, task_id, args, kwargs):
        super().before_start(task_id, args, kwargs)
        return Task.before_start(task_id, args, kwargs, self.name)

    def apply_async(self, args=None, kwargs=None, task_id=None, producer=None,  # pylint: disable=too-many-arguments
                    link=None, link_error=None, shadow=None, **options):
        if refuse('task', self.name):
            return None
        persist_args = options.pop('persist_args', False) if options else False
        should_persist = get(kwargs, 'permanent', None) is not False
        if task_id and self.name and should_persist:
            Task.objects.filter(id=task_id).update(name=self.name, args=args if persist_args else None)
        return super().apply_async(args, kwargs, task_id, producer, link, link_error, shadow, **options)


class IndexTask(AsyncTask):  # pylint: disable=abstract-method
    """
    A search index write. One that fails for a reason that can pass (BatchIndexRun.is_transient) is retried with
    backoff, up to INDEX_TASK_MAX_RETRIES times; one that still fails, or whose retry can't be sent, is recorded as a
    failed Task with its arguments (Task.record_index_failure), for redrive_failed_index_tasks to send again. A worker
    lost while it runs gives its message back to the queue.
    """
    acks_late = True
    reject_on_worker_lost = True

    def __call__(self, *args, **kwargs):
        try:
            return super().__call__(*args, **kwargs)
        except Exception as ex:
            from core.common.models import BatchIndexRun
            if self.request.called_directly or not BatchIndexRun.is_transient(ex):
                raise
            countdown = get_exponential_backoff_interval(
                settings.INDEX_TASK_RETRY_BACKOFF_SECONDS, self.request.retries,
                settings.INDEX_TASK_RETRY_BACKOFF_MAX_SECONDS, full_jitter=True)
            try:
                raise self.retry(exc=ex, countdown=countdown, max_retries=settings.INDEX_TASK_MAX_RETRIES)
            except Reject:
                Task.record_index_failure(self.name, self.request.id, args, ex, self.request.retries)
                raise

    def on_failure(self, exc, task_id, args, kwargs, einfo):  # pylint: disable=too-many-arguments
        Task.record_index_failure(self.name, task_id, args, exc, self.request.retries)
        return super().on_failure(exc, task_id, args, kwargs, einfo)

    def after_return(self, status, retval, task_id, args, kwargs, einfo):  # pylint: disable=too-many-arguments
        if status == REJECTED:  # a retry that couldn't be sent: its Task stays recorded as failed
            return CeleryTask.after_return(self, status, retval, task_id, args, kwargs, einfo)
        return super().after_return(status, retval, task_id, args, kwargs, einfo)


class OneQueuedCopyTask(AsyncTask):  # pylint: disable=abstract-method
    """
    Keeps at most one copy of a task waiting in its queue: a send while one waits is skipped, and returns None. The
    lock holds the waiting message's id, so only that message frees it: as it starts, when it's dropped without
    running (expired or revoked), or when it couldn't be sent. Should it be lost unrun, the lock lasts
    queued_lock_seconds.
    """
    queued_lock_seconds = 60 * 60
    RELEASE_SCRIPT = "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) end return 0"

    @property
    def queued_lock_key(self):
        return f'queued_copy:{self.name}'

    @staticmethod
    def get_lock_client():
        return get_redis_connection('default')

    def apply_async(self, args=None, kwargs=None, task_id=None, **options):  # pylint: disable=arguments-differ
        if refuse('task', self.name):  # before its lock is taken
            return None
        task_id = task_id or str(uuid.uuid4())
        if not self.get_lock_client().set(self.queued_lock_key, task_id, nx=True, ex=self.queued_lock_seconds):
            return None
        try:
            return super().apply_async(args, kwargs, task_id=task_id, **options)
        except Exception:
            self.release_queued_lock(task_id)
            raise

    def release_queued_lock(self, task_id):
        """Frees the lock if this message holds it: atomically, so a stale message never frees a newer one's."""
        if task_id:
            self.get_lock_client().eval(self.RELEASE_SCRIPT, 1, self.queued_lock_key, task_id)

    def __call__(self, *args, **kwargs):
        self.release_queued_lock(self.request.id)
        return super().__call__(*args, **kwargs)


@task_revoked.connect
def release_dropped_copy(sender=None, request=None, **kwargs):  # pylint: disable=unused-argument
    """A copy dropped without running, as when it expires in the queue, lets the next one be queued."""
    if isinstance(sender, OneQueuedCopyTask):
        sender.release_queued_lock(get(request, 'id'))


class HandOffRequest(WorkerRequest):
    def on_failure(self, exc_info, send_failed_event=True, return_ok=False):
        """A lost worker's task that had handed off leaves its row to the tasks it handed it to."""
        if self.task.has_handed_off(self.task_id):
            Request.on_failure(self, exc_info, send_failed_event=send_failed_event, return_ok=return_ok)
        else:
            WorkerRequest.on_failure(self, exc_info, send_failed_event=send_failed_event, return_ok=return_ok)


class HandOffTask(AsyncTask):  # pylint: disable=abstract-method
    """
    A task that can hand its Task row on to tasks it queued: when it returns HANDED_OFF, the row isn't ended here,
    and stays STARTED for them to end. A row whose summary holds handoff_summary_key has been handed off: a delivery
    of the task after that, or its lost worker, writes nothing to it, so the tasks it went to own it alone.
    """
    HANDED_OFF = 'handed_off'
    Request = HandOffRequest
    handoff_summary_key = None

    def has_handed_off(self, task_id):
        return bool(self.handoff_summary_key and task_id) and Task.objects.filter(
            id=task_id, summary__has_key=self.handoff_summary_key).exists()

    def before_start(self, task_id, args, kwargs):
        with transaction.atomic():  # the row stays locked through the startup write, or the check that skips it
            Task.objects.select_for_update().filter(id=task_id).first()
            if self.has_handed_off(task_id):
                return None
            return super().before_start(task_id, args, kwargs)

    def on_failure(self, exc, task_id, args, kwargs, einfo):  # pylint: disable=too-many-arguments
        if not self.has_handed_off(task_id):
            super().on_failure(exc, task_id, args, kwargs, einfo)

    def on_success(self, retval, task_id, args, kwargs):
        if retval != self.HANDED_OFF:
            super().on_success(retval, task_id, args, kwargs)

    def after_return(self, status, retval, task_id, args, kwargs, einfo):  # pylint: disable=too-many-arguments
        if status == SUCCESS and retval == self.HANDED_OFF:
            return
        if status != SUCCESS and self.has_handed_off(task_id):
            return
        super().after_return(status, retval, task_id, args, kwargs, einfo)


class QueueOnceCustomTask(QueueOnce, AsyncTask):  # pylint: disable=abstract-method
    def apply_async(self, args=None, kwargs=None, **options):
        if refuse('task', self.name):  # before its once lock is taken
            return None
        task_id = options.get('once', {}).get('task_id', self.once.get('task_id', False))
        try:
            response = super().apply_async(args, kwargs, **options)
            if task_id and get(response, 'state') == REJECTED:
                Task.objects.filter(id=task_id).delete()
            return response
        except AlreadyQueued as e:
            if task_id:
                Task.objects.filter(id=task_id).delete()
            raise e
