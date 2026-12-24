import json
import logging
import time
import traceback
import uuid
from datetime import datetime, timezone as dt_timezone

from billiard.einfo import ExceptionWithTraceback
from billiard.exceptions import WorkerLostError
from celery import Task as CeleryTask
from celery.exceptions import Ignore, Reject, Retry
from celery.result import AsyncResult
from celery.states import PENDING, ALL_STATES, FAILURE, RETRY, SUCCESS, REJECTED, REVOKED, STARTED
from celery.signals import task_revoked, before_task_publish
from celery.worker.request import Request
from celery.utils.time import get_exponential_backoff_interval
from celery_once import QueueOnce, AlreadyQueued
from django.conf import settings
from django.contrib.postgres.expressions import ArraySubquery
from django.contrib.postgres.fields import ArrayField
from django.contrib.postgres.indexes import GinIndex
from django.db import models, transaction
from django.db.models.expressions import RawSQL
from django.utils import timezone
from django_redis import get_redis_connection
from pydash import get

from core.celery import app
from core.common.constants import SUPER_ADMIN_USER_ID
from core.common.errbit import ERRBIT_LOGGER
from core.common.exceptions import StaleReplayRefused, ImportRefused
from core.common.utils import get_bulk_import_celery_once_lock_key
from core.importers.constants import IMPORT_STOPPED_WHILE_PREPARED, IMPORT_TARGET_BUSY, IMPORT_TARGET_BUSY_UNNAMED, \
    IMPORT_TASK_GONE
from core.side_effects import refuse
from core.tasks.constants import LOST_TASK_MESSAGE, LOST_TASK_PREFIX, EXPORT_TASK_NAMES, ENQUEUED_AT_HEADER, \
    LATE_TASK_PREFIX, STALE_REPLAY_MESSAGE

logger = logging.getLogger('oclapi')


class Task(models.Model):
    class Meta:
        db_table = 'celery_tasks'
        indexes = [
            GinIndex(
                fields=['import_targets'], name='celery_tasks_imp_targets_idx',
                condition=models.Q(import_targets__isnull=False)),
        ]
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
    import_targets = ArrayField(models.TextField(), null=True, blank=True)  # the sources an import writes to
    UNFINISHED_STATES = (PENDING, STARTED, RETRY)
    # its import goes on in subtasks after its own task ends, until ImportTask.finish
    IMPORT_IN_SUBTASKS_TASK_NAME = 'core.common.tasks.bulk_import_new'
    # its parts are its children, which can run on after it ends, as when its process is lost
    IMPORT_IN_PARTS_TASK_NAME = 'core.common.tasks.bulk_import_parallel_inline'
    READD_REFERENCES_TASK_NAME = 'core.common.tasks.readd_references_to_expansion_on_references_removal'
    FINISHED_STATES = (SUCCESS, FAILURE, REVOKED)
    UNFINISHED_STATES = (PENDING, STARTED, RETRY)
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
    def has_import_plan(self):
        """
        Whether this import recorded its plan, as it queued its subtasks (Importer.schedule_tasks), or has ended, which
        replaces the plan with its result.
        """
        return isinstance(self.result_all, dict) and bool(self.result_all.get('import_task') or self.has_import_ended)

    @classmethod
    def update_summary(cls, task_id, **values):
        """Sets these keys of a task's summary, keeping its others, in one write."""
        cls.objects.filter(id=task_id).update(summary=RawSQL(
            "(CASE WHEN jsonb_typeof(summary) = 'object' THEN summary ELSE '{}'::jsonb END) || %s::jsonb",
            (json.dumps(values),)))

    @property
    def has_import_ended(self):
        """Whether this import was ended by its finisher (ImportTask.finish), which keeps its result under `json`."""
        return bool(get(self.json_result, 'time_finished'))

    @property
    def short_name(self):
        return (self.name or '').rsplit('.', 1)[-1]

    @property
    def is_export(self):
        return self.short_name in EXPORT_TASK_NAMES

    @property
    def was_lost(self):
        """Failed by fail_as_lost: its worker died while it ran"""
        return self.state == FAILURE and (self.error_message or '').startswith(LOST_TASK_PREFIX)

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
    def fail_lost_import(cls, task_id, exception, states=(PENDING, STARTED), **attempt):
        """
        An import whose own task's process was lost fails, rather than staying STARTED: Task.on_failure, which runs in
        that process, can't record it. Whether this call failed it: it was still in one of states, and the attempt
        given (started_at), if any
        """
        with transaction.atomic():
            # only one it hadn't ended: its process can be lost after it recorded its result, and the import ended
            task = cls.objects.select_for_update().filter(id=task_id, state__in=states, **attempt).first()
            if task:
                message = IMPORT_STOPPED_WHILE_PREPARED.format(exception)
                # with any plan it recorded, by which import_finisher ends the import if its subtasks started
                result = task.result_all if isinstance(task.result_all, dict) else {}
                task.result = json.dumps({**result, 'detailed_summary': message, 'report': message}, default=str)
                task.state = FAILURE
                task.finished_at = timezone.now()
                task.drop_unstarted_subtasks()
                task.record_exception(exception)
        return bool(task)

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
        # locked, so a sweep failing an earlier attempt as lost (fail_as_lost) ends first, or finds this one instead
        with transaction.atomic():
            task = cls.objects.select_for_update().filter(id=task_id).first()
            if task and task.was_lost:
                # delivered again after it was failed as lost, so it doesn't run twice; its result reads failed again
                task.store_lost_result()
                raise Ignore()
            if task and name == cls.IMPORT_IN_SUBTASKS_TASK_NAME and task.has_import_plan:
                # delivered again once it queued its subtasks: its row is left as it is
                if task.state in cls.FINISHED_STATES:
                    task.store_ended_result()
                raise Ignore()
            if not task:
                if name and 'bulk_import_parts_inline' in name:
                    task = cls(id=task_id, state=STARTED)
                    task.save()
                else:
                    return None
            task.created_by = UserProfile.objects.filter(
                username=kwargs.pop('username', None)).first() or task.created_by
            task.name = name or task.name
            task.state = STARTED
            task.queue = kwargs.get('queue', None) or task.queue or 'default'
            # a message without kwargs keeps the ones recorded with the task
            task.kwargs = kwargs or task.kwargs
            task.started_at = timezone.now()
            task.save()
        return task

    @classmethod
    def get_import_claims(cls, uris):
        """The imports that claim one of these sources (claim_import_targets)."""
        unfinished_ids = ArraySubquery(cls.objects.filter(state__in=cls.UNFINISHED_STATES).values('id'))
        return cls.objects.filter(
            models.Q(state__in=cls.UNFINISHED_STATES) | (
                models.Q(name=cls.IMPORT_IN_SUBTASKS_TASK_NAME) & ~models.Q(state=REVOKED)) | (
                models.Q(name=cls.IMPORT_IN_PARTS_TASK_NAME) & ~models.Q(state=REVOKED) &
                models.Q(children__overlap=unfinished_ids)),
            import_targets__overlap=uris)

    @classmethod
    def claim_import_targets(cls, task_id, uris, user=None):
        """
        Records the sources (uris) the import `task_id` writes to. Returns why it can't, and records nothing, when an
        unfinished import already has one of them (get_import_busy_message, for `user`) or the task's row is gone.
        A claim ends with its import's task, or for an import in subtasks, when the import ends
        (release_import_targets). A cancelled import's claim ends at once.
        """
        uris = sorted(set(uris or []))
        if not task_id or not uris:
            return None
        with transaction.atomic():
            with transaction.get_connection().cursor() as cursor:  # claims are made one at a time
                cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended('import_targets', 0))")
            other = cls.get_import_claims(uris).exclude(id=task_id).first()
            if other:
                return other.get_import_busy_message(uris, user)
            if not cls.objects.filter(id=task_id).update(import_targets=uris):
                return IMPORT_TASK_GONE
        return None

    @classmethod
    def refuse_import(cls, task_id, refusal):
        """Fails the import `task_id`, which can't run: its task records why, where an import shows its message."""
        cls.objects.filter(id=task_id).update(
            result=json.dumps({'error': refusal, 'detailed_summary': refusal, 'report': refusal}))
        raise ImportRefused(refusal)

    def get_import_busy_message(self, uris, user=None):
        """Why an import into these sources can't run while this one does: naming this task only to who can see it."""
        busy = ', '.join(sorted(set(uris) & set(self.import_targets or [])))
        if user and self.has_access(user):
            return IMPORT_TARGET_BUSY.format(busy, self.id)
        return IMPORT_TARGET_BUSY_UNNAMED.format(busy)

    @classmethod
    def release_import_targets(cls, task_id):
        """Ends the claim of the import `task_id` on its sources (claim_import_targets)."""
        if task_id:
            cls.objects.filter(id=task_id).exclude(import_targets=None).update(import_targets=None)

    @classmethod
    def start_import_subtasks(cls, task_id):
        """
        Records that the subtasks of the import `task_id` start, and returns whether they may: not once it was given up
        (drop_unstarted_subtasks), cancelled or removed, as another import may write to its sources by then.
        """
        with transaction.atomic():
            task = cls.objects.select_for_update().filter(id=task_id).first()
            if not task or task.state == REVOKED:  # gone or cancelled: its claim has ended
                return False
            result = task.result_all
            if not isinstance(result, dict):
                return True
            if result.get('is_given_up') or task.has_import_ended:  # or a message sent again once it ended
                return False
            if task.state in cls.UNFINISHED_STATES and not result.get('has_started_subtasks'):
                cls.objects.filter(id=task_id).update(result=json.dumps({**result, 'has_started_subtasks': True}))
        return True

    def drop_unstarted_subtasks(self):
        """
        Gives up this import, whose own task failed, and ends its claim on its sources, unless its subtasks started:
        import_finisher then ends both. Any still queued won't start. Saves nothing: the caller holds the row's lock.
        """
        result = self.result_all if isinstance(self.result_all, dict) else {}
        if result.get('has_started_subtasks'):
            return
        self.import_targets = None
        if result.pop('import_task', None):
            self.result = json.dumps({**result, 'is_given_up': True})

    @classmethod
    def give_up_import(cls, task_id):
        """drop_unstarted_subtasks of the import `task_id`, whose own task is failing."""
        with transaction.atomic():
            task = cls.objects.select_for_update().filter(id=task_id).first() if task_id else None
            if task:
                task.drop_unstarted_subtasks()
                task.save(update_fields=['import_targets', 'result'])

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
        # a seed whose own task failed after its subtasks started has its plan on its row only
        import_result = ImportTask.import_task_from_async_result(result) or ImportTask.import_task_from_json(
            self.result_all)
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
    def record_index_failure(cls, name, task_id, args, exception):
        """A failed Task, with the arguments to send it again, for a search index write that was given up on; one that
        failed for a reason that can pass is marked transient, for redrive_failed_index_tasks. Its retry counts the
        times that sent it again. Never raises: it's recorded while another error is on its way."""
        from core.common.models import BatchIndexRun
        try:
            task, created = cls.objects.get_or_create(id=task_id, defaults={
                'name': name, 'args': list(args or []), 'queue': cls.INDEXING_QUEUE})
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
        """Search index writes to send again: failed for a reason that can pass, a while ago, first queued in the last
        INDEX_TASK_REDRIVE_HOURS and sent again fewer than INDEX_TASK_REDRIVE_MAX times. Oldest first. One that fails
        for good, or keeps failing, is left for repair."""
        now = timezone.now()
        names = [*cls.REDRIVEN_INDEX_TASK_NAMES, *(name.rsplit('.', 1)[-1] for name in cls.REDRIVEN_INDEX_TASK_NAMES)]
        return cls.objects.filter(
            name__in=names, state=FAILURE, summary__transient=True, retry__lt=settings.INDEX_TASK_REDRIVE_MAX,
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
                cls.record_index_failure(task.name, task.id, task.args, ex)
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
    def get_lost_candidates(cls, held_task_ids, excluded_queue):
        """Started before the grace period and held by no worker that answered: maybe lost, maybe its worker is busy"""
        started_before = timezone.now() - timezone.timedelta(seconds=settings.LOST_TASK_GRACE_SECONDS)
        return cls.objects.filter(state=STARTED, started_at__lt=started_before).exclude(
            cls.queue_criteria(excluded_queue)).exclude(id__in=held_task_ids).order_by('started_at')

    def get_result_state(self):
        """Its state and the worker that ran it, as the result backend has them; the worker is None once expired"""
        meta = app.backend.get_task_meta(self.id) or {}
        return meta.get('status'), meta.get('worker') or get(meta, 'result.hostname')

    def store_ended_result(self):
        """Its result reads as its row ended, where a delivery of it since, which didn't run, set it STARTED"""
        if self.was_lost:
            self.store_lost_result()
            return
        try:
            if self.state == SUCCESS:
                app.backend.mark_as_done(self.id, self.result_all)
            elif self.state == FAILURE:
                app.backend.mark_as_failure(self.id, Exception(self.error_message or 'Failed'))
            elif self.state == REVOKED:
                app.backend.mark_as_revoked(self.id, 'revoked')
        except Exception as ex:  # pylint: disable=broad-exception-caught
            logger.warning('Could not store the result of the ended task %s: %s', self.id, ex)

    def store_lost_result(self):
        """Its result reads failed, so is_processing counts it as ended wherever it's marked"""
        try:
            app.backend.mark_as_failure(self.id, WorkerLostError(self.error_message))
        except Exception as ex:  # pylint: disable=broad-exception-caught
            logger.warning('Could not store the lost task %s as failed: %s', self.id, ex)

    def fail_as_lost(self, worker=None):
        """
        Ends a task whose worker died while it ran: its row fails with the reason, its result reads failed, its lock is
        freed and the repo versions it marked processing are released. A lost export is queued again, once.
        Only the call that moves the attempt it read (its started_at) from STARTED does this; False for any other, if
        it ended meanwhile, or if it started again (a redelivery, which before_start records under the row's lock).
        """
        from core.common.tasks import bulk_import_new
        exception = WorkerLostError(LOST_TASK_MESSAGE.format(worker or 'unknown'))
        if self.short_name == bulk_import_new.__name__:
            claimed = self.fail_lost_import(self.id, exception, states=(STARTED,), started_at=self.started_at)
        else:
            claimed = Task.objects.filter(id=self.id, state=STARTED, started_at=self.started_at).update(
                state=FAILURE, finished_at=timezone.now(), error_message=str(exception), traceback=None)
        if not claimed:
            return False
        self.refresh_from_db()
        try:
            self.clear_celery_once_lock()  # read from its result's args, before they're overwritten below
        except Exception as ex:  # pylint: disable=broad-exception-caught
            logger.warning('Could not clear the lock of the lost task %s: %s', self.id, ex)
        self.store_lost_result()
        self.release_processing_marks()
        if self.is_export and not self.retry:
            self.queue_lost_export_again()
        return True

    def release_processing_marks(self):
        """Takes it off the repo versions it marked processing"""
        from core.sources.models import Source
        from core.collections.models import Collection
        for model in (Source, Collection):
            for version in model.objects.filter(_background_process_ids__contains=[self.id]).only('id'):
                version.remove_processing(self.id)

    def queue_lost_export_again(self):
        from core.sources.models import Source
        from core.collections.models import Collection
        model = Source if self.short_name == 'export_source' else Collection
        version = model.objects.filter(id=get(self.args, '0')).first()
        if version:
            version.queue_export(self.created_by, retry=self.retry + 1)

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
        if self.is_failure(exc_info.exception):
            Task.on_failure(exc_info.exception, self.task_id, self.args, self.kwargs, exc_info)

    def is_failure(self, exception):
        """Not a task ignored, rejected, retried or sent again: those leave its row as it is"""
        if isinstance(exception, ExceptionWithTraceback):
            exception = exception.exc
        if isinstance(exception, (Ignore, Reject, Retry)):
            return False
        return not (
            isinstance(exception, WorkerLostError) and self.task.acks_late and self.task.reject_on_worker_lost)


@before_task_publish.connect
def stamp_enqueued_at(headers=None, **kwargs):  # pylint: disable=unused-argument
    """Each message says when it was sent, so its worker can tell how late it starts (AsyncTask.check_start)"""
    if isinstance(headers, dict):
        headers[ENQUEUED_AT_HEADER] = time.time()


class AsyncTask(CeleryTask):  # pylint: disable=abstract-method
    Request = WorkerRequest
    # Its work isn't safe to repeat late, as it acts on the data as it is when it runs: a message that already started
    # isn't run again once it's TASK_REPLAY_MAX_AGE_SECONDS past due, as when the broker redelivers it after its worker
    # was killed. Set in the task decorator.
    refuse_stale_replay = False
    STARTED_MARK_KEY = 'task_started:{}:{}'  # a message's: its task id, and the stamp it was sent with
    LATEST_START_KEY = 'task_latest_start:{}'  # the stamp of the latest message started under a task id
    # In one step, so overlapping starts under one id can't move the latest stamp back: marks the message, raises the
    # latest stamp to its own if newer, and returns whether it had started before and whether a newer one has
    MARK_STARTED_SCRIPT = '''
local is_first = redis.call('SET', KEYS[1], 1, 'NX', 'EX', ARGV[2])
local stamp = tonumber(ARGV[1])
local current = redis.call('GET', KEYS[2])
local latest = current and tonumber(current) or nil
if latest == nil or latest < stamp then
    redis.call('SET', KEYS[2], ARGV[1], 'EX', ARGV[2])
end
return {is_first and 0 or 1, (latest ~= nil and latest > stamp) and 1 or 0}
'''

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
        self.check_start(task_id)
        return Task.before_start(task_id, args, kwargs, self.name)

    def get_due_at(self):
        """When its message was due, in epoch seconds: when it was sent, or its ETA if later. None if not stamped"""
        enqueued_at = getattr(self.request, ENQUEUED_AT_HEADER, None)
        if enqueued_at is None:
            return None
        due_at = float(enqueued_at)
        eta = self.request.eta
        if eta:
            eta = eta if isinstance(eta, datetime) else datetime.fromisoformat(eta)
            if eta.tzinfo is None:
                eta = eta.replace(tzinfo=dt_timezone.utc)
            due_at = max(due_at, eta.timestamp())
        return due_at

    def check_start(self, task_id):
        """
        Logs a start over TASK_LATE_START_SECONDS past due, for an alarm. For a task that refuses stale replays, a
        message is ignored if a rerun of its task started since, or if it started before and its task ended; else it's
        refused if it started before and is stale. One already failed as lost is left to Task.before_start, which
        ignores it.
        """
        due_at = self.get_due_at()
        if due_at is None:
            return
        delay = time.time() - due_at
        is_replay, is_superseded = self.mark_started(task_id) if self.refuse_stale_replay else (False, False)
        self.request.is_replay = is_replay  # for the task to read
        if delay > settings.TASK_LATE_START_SECONDS:
            logger.warning(
                '%s %s (%s) started %d s after it was due%s', LATE_TASK_PREFIX, task_id, self.name, delay,
                ', and had started before' if is_replay else '')
        if not (is_replay or is_superseded):
            return
        task = Task.objects.filter(id=task_id).first()
        if is_superseded:
            # sent before a rerun under its id, which started since: the task and its row are the rerun's now
            logger.warning('%s (%s) delivered after a rerun of it started: ignored', task_id, self.name)
            self.ignore(task)
        if task and task.state in Task.FINISHED_STATES:
            if task.was_lost:
                return
            # it ended, and only its acknowledgement was lost: it isn't run again, and its row is kept
            logger.warning('%s (%s) delivered again after it ended: ignored', task_id, self.name)
            self.ignore(task)
        if delay > settings.TASK_REPLAY_MAX_AGE_SECONDS:
            exception = StaleReplayRefused(STALE_REPLAY_MESSAGE.format(int(delay // 60)))
            logger.warning('%s (%s) refused: %s', task_id, self.name, exception)
            ERRBIT_LOGGER.log(exception)
            raise exception

    @staticmethod
    def ignore(task):
        """Not run, and its row left as it is. Its result, which Celery set STARTED for this delivery, reads as its row
        ended, if it did"""
        if task and task.state in Task.FINISHED_STATES:
            task.store_ended_result()
        raise Ignore()

    def mark_started(self, task_id):
        """
        Records that this message started. Says whether it had before, and whether a message sent after it under the
        same id, as Task.rerun sends, started since. Both False if that can't be told.
        """
        stamp = float(getattr(self.request, ENQUEUED_AT_HEADER))
        try:
            started_before, superseded = get_redis_connection('default').eval(
                self.MARK_STARTED_SCRIPT, 2, self.STARTED_MARK_KEY.format(task_id, stamp),
                self.LATEST_START_KEY.format(task_id), str(stamp), self.get_started_mark_seconds())
        except Exception as ex:  # pylint: disable=broad-exception-caught
            logger.warning('Could not mark task %s started: %s', task_id, ex)
            return False, False
        return bool(started_before), bool(superseded)

    @staticmethod
    def get_started_mark_seconds():
        """Outlasts the broker's redelivery of a message its worker never acknowledged"""
        return get(settings, 'CELERY_BROKER_TRANSPORT_OPTIONS.visibility_timeout', 72 * 60 * 60) + 24 * 60 * 60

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
                Task.record_index_failure(self.name, self.request.id, args, ex)
                raise

    def on_failure(self, exc, task_id, args, kwargs, einfo):  # pylint: disable=too-many-arguments
        Task.record_index_failure(self.name, task_id, args, exc)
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
    def after_return(self, status, retval, task_id, args, kwargs, einfo):  # pylint: disable=too-many-arguments
        if isinstance(retval, StaleReplayRefused):
            # its lock lapsed or was freed long ago, and may now be a newer send's: celery_once frees it by its args
            return None
        return super().after_return(status, retval, task_id, args, kwargs, einfo)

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
