from io import StringIO
from unittest.mock import patch, Mock, PropertyMock

from billiard.einfo import ExceptionWithTraceback
from billiard.exceptions import WorkerLostError
from celery.exceptions import Ignore, Reject, Retry
from celery.signals import task_failure
from celery.states import STARTED, FAILURE, SUCCESS, PENDING
from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone

from core.collections.models import Expansion, Collection
from core.collections.tests.factories import OrganizationCollectionFactory, ExpansionFactory
from core.importers.models import BulkImportParallelRunner
from core.common.tasks import fail_lost_tasks, report_stuck_work, was_silent_before, export_source, \
    import_finisher, bulk_import_parts_inline, bulk_import_parallel_inline
from core.common.constants import SUPER_ADMIN_USER_ID
from core.common.tests import OCLTestCase
from core.common.utils import get_queue_task_names
from core.sources.models import Source
from core.sources.tests.factories import OrganizationSourceFactory
from core.tasks.models import Task, WorkerRequest
from core.tasks.utils import get_stuck_work_lines
from core.users.tests.factories import UserProfileFactory

DEAD_WORKER = 'celery@default-dead0001'
LIVE_WORKER = 'celery@default-live0001'


def hours_ago(hours):
    return timezone.now() - timezone.timedelta(hours=hours)


def inspector_mock(active=None, active_queues=None):
    if active_queues is None:
        active_queues = {LIVE_WORKER: [{'name': 'default'}]}
    if active is None:  # each worker answers, running nothing
        active = {worker: [] for worker in active_queues}
    return Mock(
        active_queues=Mock(return_value=active_queues),
        active=Mock(return_value=active),
        reserved=Mock(return_value={}),
        scheduled=Mock(return_value={}),
    )


@patch('core.common.models.celery_app', Mock(backend=Mock(get_many=Mock(return_value=[]))))
@patch('core.common.tasks.was_silent_before', Mock(return_value=True))
@patch('core.tasks.models.Task.store_lost_result')
@patch('core.tasks.models.Task.clear_celery_once_lock')
@patch('core.common.tasks.export_source.apply_async')
@patch('core.common.tasks.app')
class FailLostTasksTest(OCLTestCase):
    def setUp(self):
        super().setUp()
        self.version = OrganizationSourceFactory(version='v1')
        self.task = self.lost_task('export-task-id', 'core.common.tasks.export_source', [self.version.id])
        Source.objects.filter(id=self.version.id).update(_background_process_ids=[self.task.id])

    @staticmethod
    def lost_task(task_id, name, args=None, queue='default', started_at=None, **kwargs):
        return Task.objects.create(
            id=task_id, name=name, args=args, state=STARTED, queue=queue, started_at=started_at or hours_ago(1),
            **kwargs)

    @staticmethod
    def sweep(  # pylint: disable=too-many-arguments
            app_mock, active=None, active_queues=None, worker=DEAD_WORKER, state=STARTED, ping=None):
        app_mock.control.inspect = Mock(return_value=inspector_mock(active, active_queues))
        app_mock.control.ping = Mock(return_value=ping or [])
        with patch('core.tasks.models.Task.get_result_state', return_value=(state, worker)):
            fail_lost_tasks()
        return app_mock

    def test_fails_a_lost_export_releases_its_version_and_queues_it_again(
            self, app_mock, apply_async_mock, clear_lock_mock, store_mock):
        self.sweep(app_mock)

        self.task.refresh_from_db()
        self.assertEqual(self.task.state, FAILURE)
        self.assertTrue(self.task.was_lost)
        self.assertIn(DEAD_WORKER, self.task.error_message)
        self.assertIsNotNone(self.task.finished_at)
        clear_lock_mock.assert_called_once()
        store_mock.assert_called_once()
        version = Source.objects.get(id=self.version.id)
        self.assertEqual(version._background_process_ids, [])  # pylint: disable=protected-access
        self.assertFalse(version.is_processing)
        app_mock.control.ping.assert_called_once_with(destination=[DEAD_WORKER], timeout=30)
        requeued = Task.objects.exclude(id=self.task.id).get(name__iendswith='export_source')
        self.assertEqual(requeued.retry, 1)
        apply_async_mock.assert_called_once_with(
            (self.version.id,), queue='default', task_id=requeued.id, persist_args=True)

    def test_a_lost_export_is_queued_again_only_once(self, app_mock, apply_async_mock, *_):
        Task.objects.filter(id=self.task.id).update(retry=1)

        self.sweep(app_mock)

        self.assertTrue(Task.objects.get(id=self.task.id).was_lost)
        apply_async_mock.assert_not_called()

    def test_fails_a_task_whose_worker_answers_but_does_not_hold_it(self, app_mock, *_):
        self.sweep(app_mock, worker=LIVE_WORKER)

        self.assertTrue(Task.objects.get(id=self.task.id).was_lost)
        app_mock.control.ping.assert_not_called()

    def test_skips_a_task_whose_owner_misses_active_but_answers_a_ping(self, app_mock, *_):
        self.sweep(app_mock, worker=LIVE_WORKER, active={}, ping=[{LIVE_WORKER: {'ok': 'pong'}}])

        self.assertEqual(Task.objects.get(id=self.task.id).state, STARTED)
        app_mock.control.ping.assert_called_once_with(destination=[LIVE_WORKER], timeout=30)

    def test_a_task_with_no_owner_on_record_is_reported_not_failed(self, app_mock, apply_async_mock, *_):
        # a busy worker that missed queue discovery may run it, while an idle one on its queue answers everything
        Task.objects.filter(id=self.task.id).update(started_at=hours_ago(73))

        with patch('core.common.tasks.logger') as logger_mock:
            self.sweep(app_mock, worker=None, state=PENDING)

        self.assertEqual(Task.objects.get(id=self.task.id).state, STARTED)
        self.assertEqual(Source.objects.get(id=self.version.id)._background_process_ids, [self.task.id])  # pylint: disable=protected-access
        apply_async_mock.assert_not_called()
        app_mock.control.ping.assert_not_called()
        logger_mock.warning.assert_called_once()
        message, *values = logger_mock.warning.call_args[0]
        self.assertTrue((message % tuple(values)).startswith(f'Stuck work: task {self.task.id} '))

    def test_a_lost_import_on_a_named_queue_is_failed(self, app_mock, *_):
        Task.objects.filter(id=self.task.id).delete()
        user = UserProfileFactory(username='importer')
        task = get_queue_task_names('my-label', user.username, name='core.common.tasks.bulk_import_new')
        Task.objects.filter(id=task.id).update(state=STARTED, started_at=hours_ago(1))
        self.assertNotEqual(task.queue, task.queue_name)

        self.sweep(app_mock, active_queues={LIVE_WORKER: [{'name': task.queue}]})

        self.assertTrue(Task.objects.get(id=task.id).was_lost)

    def redelivered_while_inspected(self, task_id):
        """Its owner is read as the old one while the message is delivered again to a new worker"""
        def get_result_state():
            Task.before_start(task_id, [], {}, Task.objects.get(id=task_id).name)
            return STARTED, DEAD_WORKER
        return patch('core.tasks.models.Task.get_result_state', side_effect=get_result_state)

    def test_an_export_delivered_again_while_inspected_is_not_claimed(self, app_mock, apply_async_mock, *_):
        app_mock.control.inspect = Mock(return_value=inspector_mock())
        app_mock.control.ping = Mock(return_value=[])

        with self.redelivered_while_inspected(self.task.id):
            fail_lost_tasks()

        task = Task.objects.get(id=self.task.id)
        self.assertEqual(task.state, STARTED)
        self.assertGreater(task.started_at, hours_ago(0.1))
        self.assertEqual(Source.objects.get(id=self.version.id)._background_process_ids, [self.task.id])  # pylint: disable=protected-access
        apply_async_mock.assert_not_called()

    def test_an_import_delivered_again_while_inspected_is_not_claimed(self, app_mock, *_):
        Task.objects.filter(id=self.task.id).delete()
        self.lost_task('import-id', 'core.common.tasks.bulk_import_new', queue='bulk_import_0')
        app_mock.control.inspect = Mock(return_value=inspector_mock(
            active_queues={LIVE_WORKER: [{'name': 'bulk_import_0'}]}))
        app_mock.control.ping = Mock(return_value=[])

        with self.redelivered_while_inspected('import-id'):
            fail_lost_tasks()

        self.assertEqual(Task.objects.get(id='import-id').state, STARTED)

    def test_a_claim_on_an_attempt_that_started_again_fails(self, _app_mock, apply_async_mock, *_):
        inspected = Task.objects.get(id=self.task.id)
        Task.before_start(self.task.id, [], {}, inspected.name)

        self.assertFalse(inspected.fail_as_lost(DEAD_WORKER))
        self.assertEqual(Task.objects.get(id=self.task.id).state, STARTED)
        apply_async_mock.assert_not_called()

    def test_only_the_sweep_that_claims_a_lost_export_recovers_it(
            self, app_mock, apply_async_mock, clear_lock_mock, store_mock):  # pylint: disable=unused-argument
        first, second = Task.objects.get(id=self.task.id), Task.objects.get(id=self.task.id)

        self.assertTrue(first.fail_as_lost(DEAD_WORKER))
        self.assertFalse(second.fail_as_lost(DEAD_WORKER))

        apply_async_mock.assert_called_once()
        clear_lock_mock.assert_called_once()
        store_mock.assert_called_once()

    def test_only_the_sweep_that_claims_a_lost_import_recovers_it(
            self, app_mock, apply_async_mock, clear_lock_mock, store_mock):  # pylint: disable=unused-argument
        self.lost_task('import-id', 'core.common.tasks.bulk_import_new', queue='bulk_import_0')
        first, second = Task.objects.get(id='import-id'), Task.objects.get(id='import-id')

        self.assertTrue(first.fail_as_lost(DEAD_WORKER))
        self.assertFalse(second.fail_as_lost(DEAD_WORKER))

        clear_lock_mock.assert_called_once()
        store_mock.assert_called_once()

    def test_skips_a_task_a_worker_holds(self, app_mock, apply_async_mock, *_):
        self.sweep(app_mock, active={LIVE_WORKER: [{'id': self.task.id}]})

        self.assertEqual(Task.objects.get(id=self.task.id).state, STARTED)
        apply_async_mock.assert_not_called()

    def test_skips_a_task_whose_worker_answers_a_ping(self, app_mock, *_):
        self.sweep(app_mock, ping=[{DEAD_WORKER: {'ok': 'pong'}}])

        self.assertEqual(Task.objects.get(id=self.task.id).state, STARTED)

    def test_skips_a_task_whose_owner_misses_its_first_ping(self, app_mock, *_):
        with patch('core.common.tasks.was_silent_before', return_value=False) as silent_mock:
            self.sweep(app_mock)

        silent_mock.assert_called_once_with(DEAD_WORKER)
        self.assertEqual(Task.objects.get(id=self.task.id).state, STARTED)

    def test_pings_each_missing_worker_once(self, app_mock, *_):
        self.lost_task('other-task-id', 'core.common.tasks.add_references')

        self.sweep(app_mock, ping=[{DEAD_WORKER: {'ok': 'pong'}}])

        app_mock.control.ping.assert_called_once()

    def test_skips_a_task_whose_result_ended(self, app_mock, *_):
        self.sweep(app_mock, state=SUCCESS)

        self.assertEqual(Task.objects.get(id=self.task.id).state, STARTED)

    def test_skips_the_sweep_when_no_worker_answers(self, app_mock, *_):
        self.sweep(app_mock, active_queues={})

        self.assertEqual(Task.objects.get(id=self.task.id).state, STARTED)

    def test_skips_a_task_within_the_grace_period(self, app_mock, *_):
        Task.objects.filter(id=self.task.id).update(started_at=timezone.now())

        self.sweep(app_mock)

        self.assertEqual(Task.objects.get(id=self.task.id).state, STARTED)

    def test_leaves_indexing_jobs_to_rerun_indexing_job(self, app_mock, *_):
        Task.objects.filter(id=self.task.id).update(queue='indexing')

        self.sweep(app_mock, active_queues={LIVE_WORKER: [{'name': 'indexing'}]})

        self.assertEqual(Task.objects.get(id=self.task.id).state, STARTED)

    def test_skips_a_task_with_children_still_running(self, app_mock, *_):
        self.lost_task('child-id', 'core.common.tasks.bulk_import_parts_inline', started_at=timezone.now())
        Task.objects.filter(id=self.task.id).update(children=['child-id'])

        self.sweep(app_mock)

        self.assertEqual(Task.objects.get(id=self.task.id).state, STARTED)

    @override_settings(LOST_TASK_BATCH_SIZE=1)
    def test_fails_the_oldest_up_to_the_batch_size(self, app_mock, *_):
        older = self.lost_task('older-id', 'core.common.tasks.add_references', started_at=hours_ago(2))

        self.sweep(app_mock)

        self.assertTrue(Task.objects.get(id=older.id).was_lost)
        self.assertEqual(Task.objects.get(id=self.task.id).state, STARTED)

    def test_a_lost_import_fails_with_its_report(self, app_mock, *_):
        Task.objects.filter(id=self.task.id).delete()
        task = self.lost_task('import-id', 'core.common.tasks.bulk_import_new', queue='bulk_import_0')

        self.sweep(app_mock, active_queues={LIVE_WORKER: [{'name': 'bulk_import_0'}]})

        task.refresh_from_db()
        self.assertTrue(task.was_lost)
        self.assertIn(DEAD_WORKER, task.message)

    def test_a_lost_collection_seed_fails_the_expansion_it_was_building(self, app_mock, *_):
        collection = OrganizationCollectionFactory(version='v1')
        expansion = ExpansionFactory(collection_version=collection, is_processing=True)
        Expansion.objects.filter(id=expansion.id).update(updated_at=hours_ago(1))
        seed = self.lost_task(
            'seed-id', 'core.common.tasks.seed_children_to_new_version', ['collection', collection.id])
        Collection.objects.filter(id=collection.id).update(_background_process_ids=[seed.id])

        self.sweep(app_mock)

        self.assertTrue(Task.objects.get(id=seed.id).was_lost)
        expansion.refresh_from_db()
        self.assertFalse(expansion.is_processing)
        self.assertIsNotNone(expansion.build_failed_at)


class WasSilentBeforeTest(OCLTestCase):
    @staticmethod
    def was_silent_before(exists=0, error=None):
        pipeline = Mock(execute=Mock(return_value=[exists, True], side_effect=error))
        with patch('core.common.tasks.get_redis_connection', return_value=Mock(pipeline=Mock(return_value=pipeline))):
            return was_silent_before(DEAD_WORKER), pipeline

    def test_a_first_missed_ping_is_marked_and_not_enough(self):
        was_silent, pipeline = self.was_silent_before()

        self.assertFalse(was_silent)
        pipeline.set.assert_called_once_with(f'silent_worker:{DEAD_WORKER}', 1, ex=25 * 60)

    def test_one_missed_in_the_sweep_before_too(self):
        self.assertTrue(self.was_silent_before(exists=1)[0])

    def test_not_silent_when_redis_fails(self):
        self.assertFalse(self.was_silent_before(error=ConnectionError('down'))[0])


@patch('core.tasks.models.QueueOnce.once_backend', new_callable=PropertyMock)
@patch('core.common.tasks.export_source.apply_async')
class LostProcessTest(OCLTestCase):
    """A task's own process lost, as on running out of memory, while its worker lives on"""
    def setUp(self):
        super().setUp()
        self.version = OrganizationSourceFactory(version='v1')
        self.task = Task.objects.create(
            id='export-id', name='core.common.tasks.export_source', args=[self.version.id], state=STARTED)
        Source.objects.filter(id=self.version.id).update(_background_process_ids=[self.task.id])
        self.lost = WorkerLostError('Worker exited prematurely: signal 9 (SIGKILL) Job: 1.')

    def lose(self, exception=None, sender=export_source, args=None):
        task_failure.send(
            sender=sender, task_id=self.task.id, exception=exception or self.lost, args=args or [self.version.id],
            kwargs={})

    def test_a_lost_export_frees_its_lock_and_version_and_is_queued_again(self, apply_async_mock, once_backend_mock):
        self.lose()

        once_backend_mock.return_value.clear_lock.assert_called_once_with(export_source.get_key([self.version.id], {}))
        self.assertEqual(Source.objects.get(id=self.version.id)._background_process_ids, [])  # pylint: disable=protected-access
        requeued = Task.objects.exclude(id=self.task.id).get(name__iendswith='export_source')
        self.assertEqual(requeued.retry, 1)
        apply_async_mock.assert_called_once_with(
            (self.version.id,), queue='default', task_id=requeued.id, persist_args=True)

    def test_a_lost_export_is_queued_again_only_once(self, apply_async_mock, once_backend_mock):
        Task.objects.filter(id=self.task.id).update(retry=1)

        self.lose()

        once_backend_mock.return_value.clear_lock.assert_called_once()
        apply_async_mock.assert_not_called()

    def test_any_other_failure_is_left_to_the_task(self, apply_async_mock, once_backend_mock):
        self.lose(exception=ValueError('boom'))

        once_backend_mock.return_value.clear_lock.assert_not_called()
        apply_async_mock.assert_not_called()

    def test_a_task_whose_children_still_run_keeps_its_lock(self, _, once_backend_mock):
        Task.objects.create(id='part-id', name='core.common.tasks.bulk_import_parts_inline', state=PENDING)
        Task.objects.filter(id=self.task.id).update(
            name='core.common.tasks.bulk_import_parallel_inline', children=['part-id'])

        self.lose(sender=bulk_import_parallel_inline, args=['[]', 'ocladmin', True])

        once_backend_mock.return_value.clear_lock.assert_not_called()

    def test_a_task_whose_children_ended_frees_its_lock(self, _, once_backend_mock):
        Task.objects.create(id='part-id', name='core.common.tasks.bulk_import_parts_inline', state=SUCCESS)
        Task.objects.filter(id=self.task.id).update(
            name='core.common.tasks.bulk_import_parallel_inline', children=['part-id'])

        self.lose(sender=bulk_import_parallel_inline, args=['[]', 'ocladmin', True])

        once_backend_mock.return_value.clear_lock.assert_called_once_with(
            bulk_import_parallel_inline.get_key(['[]', 'ocladmin', True], {}))

    def test_a_task_without_a_once_lock_frees_none(self, apply_async_mock, once_backend_mock):
        Task.objects.filter(id=self.task.id).update(name='core.common.tasks.import_finisher')

        self.lose(sender=import_finisher)

        once_backend_mock.return_value.clear_lock.assert_not_called()
        apply_async_mock.assert_not_called()


class WorkerRequestFailureTest(OCLTestCase):
    @staticmethod
    def is_failure(exception, acks_late=True, reject_on_worker_lost=False):
        request = Mock(task=Mock(acks_late=acks_late, reject_on_worker_lost=reject_on_worker_lost))
        return WorkerRequest.is_failure(request, exception)

    def test_an_ignored_rejected_or_retried_task_keeps_its_row(self):
        for exception in (Ignore(), Reject(), Retry()):
            self.assertFalse(self.is_failure(exception), exception)
            self.assertFalse(self.is_failure(Mock(spec=ExceptionWithTraceback, exc=exception)), exception)

    def test_a_lost_task_sent_again_keeps_its_row(self):
        self.assertFalse(self.is_failure(WorkerLostError('lost'), reject_on_worker_lost=True))

    def test_a_failure_is_recorded(self):
        self.assertTrue(self.is_failure(ValueError('boom')))
        self.assertTrue(self.is_failure(WorkerLostError('lost')))
        self.assertTrue(self.is_failure(WorkerLostError('lost'), acks_late=False, reject_on_worker_lost=True))


class LostTaskRowTest(OCLTestCase):
    def test_a_message_delivered_again_for_a_lost_task_is_ignored(self):
        Task.objects.create(id='lost-id', state=FAILURE, error_message='Lost: its worker (w) stopped before ...')

        with patch('core.tasks.models.Task.store_lost_result') as store_mock, self.assertRaises(Ignore):
            Task.before_start('lost-id', [], {}, 'core.common.tasks.export_source')

        store_mock.assert_called_once()
        self.assertEqual(Task.objects.get(id='lost-id').state, FAILURE)

    def test_a_lost_task_rerun_is_not_ignored(self):
        # Task.rerun sets it PENDING before it queues it again
        Task.objects.create(id='failed-id', state=PENDING, error_message='Lost: its worker (w) stopped before ...')

        task = Task.before_start('failed-id', [], {}, 'core.common.tasks.export_source')

        self.assertEqual(task.state, STARTED)

    @patch('core.tasks.models.app')
    def test_store_lost_result_marks_the_result_failed(self, app_mock):
        task = Task(id='lost-id', error_message='Lost: its worker (w) stopped before ...')

        task.store_lost_result()

        app_mock.backend.mark_as_failure.assert_called_once()
        self.assertEqual(app_mock.backend.mark_as_failure.call_args[0][0], 'lost-id')

    @patch('core.tasks.models.app')
    def test_get_result_state_reads_the_worker_from_the_result(self, app_mock):
        app_mock.backend.get_task_meta.return_value = {'status': STARTED, 'result': {'hostname': DEAD_WORKER}}

        self.assertEqual(Task(id='some-id').get_result_state(), (STARTED, DEAD_WORKER))

    def test_fail_as_lost_leaves_a_task_that_ended_meanwhile(self):
        task = Task.objects.create(id='ended-id', name='core.common.tasks.add_references', state=SUCCESS)

        self.assertFalse(task.fail_as_lost(DEAD_WORKER))
        self.assertEqual(Task.objects.get(id='ended-id').state, SUCCESS)


@patch('core.common.models.celery_app')
class IsProcessingTest(OCLTestCase):
    def test_an_id_whose_task_row_ended_is_not_processing(self, celery_app_mock):
        celery_app_mock.backend.get_many.return_value = []  # its result expired
        version = OrganizationSourceFactory(version='v1')
        Task.objects.create(id='ended-id', state=FAILURE)
        Task.objects.create(id='running-id', state=STARTED)
        Source.objects.filter(id=version.id).update(_background_process_ids=['ended-id', 'running-id'])
        version.refresh_from_db()

        self.assertTrue(version.is_processing)
        self.assertEqual(
            Source.objects.get(id=version.id)._background_process_ids, ['running-id'])  # pylint: disable=protected-access

        Task.objects.filter(id='running-id').update(state=SUCCESS)
        self.assertFalse(version.is_processing)


class AbandonedExpansionBuildTest(OCLTestCase):
    def setUp(self):
        super().setUp()
        self.collection = OrganizationCollectionFactory(version='v1')
        self.expansion = ExpansionFactory(collection_version=self.collection, is_processing=True)
        Expansion.objects.filter(id=self.expansion.id).update(updated_at=hours_ago(1))

    def build_task(self, args, state=STARTED):
        return Task.objects.create(
            id=f'build-{state}-{args}', name='core.common.tasks.seed_children_to_expansion', args=args, state=state)

    def assert_still_processing(self):
        self.assertEqual(Expansion.fail_abandoned_builds(), [])
        self.expansion.refresh_from_db()
        self.assertTrue(self.expansion.is_processing)
        self.assertIsNone(self.expansion.build_failed_at)

    def test_fails_an_expansion_no_build_will_end(self):
        self.build_task([self.expansion.id, True, True], state=FAILURE)

        self.assertEqual(Expansion.fail_abandoned_builds(), [self.expansion.id])

        self.expansion.refresh_from_db()
        self.assertFalse(self.expansion.is_processing)
        self.assertIsNotNone(self.expansion.build_failed_at)

    def test_keeps_one_whose_build_is_queued_or_running(self):
        self.build_task([self.expansion.id, True], state=PENDING)

        self.assert_still_processing()

    def test_keeps_one_an_unnamed_build_may_be_running(self):
        self.build_task(None)

        self.assert_still_processing()

    def test_an_old_unnamed_build_does_not_keep_it(self):
        build = self.build_task(None, state=PENDING)
        Task.objects.filter(id=build.id).update(created_at=hours_ago(25))
        Expansion.objects.filter(id=self.expansion.id).update(created_at=hours_ago(26))

        self.assertEqual(Expansion.fail_abandoned_builds(), [self.expansion.id])

    def test_a_build_of_another_expansion_does_not_keep_it(self):
        other = ExpansionFactory(collection_version=OrganizationCollectionFactory(version='v1'))
        self.build_task([other.id, True], state=PENDING)

        self.assertEqual(Expansion.fail_abandoned_builds(), [self.expansion.id])

    def test_a_synchronous_build_leaves_no_build_task_behind(self):
        collection = OrganizationCollectionFactory(version='v1')

        built = Expansion.persist(index=False, collection_version=collection)

        built.refresh_from_db()
        self.assertFalse(built.is_processing)
        self.assertFalse(Task.objects.filter(name__iendswith='seed_children_to_expansion').exists())
        self.assertEqual(Expansion.fail_abandoned_builds(), [self.expansion.id])

    def test_keeps_one_whose_version_is_processing(self):
        Task.objects.create(id='seed-id', state=STARTED)
        Collection.objects.filter(id=self.collection.id).update(_background_process_ids=['seed-id'])

        with patch('core.common.models.celery_app') as celery_app_mock:
            celery_app_mock.backend.get_many.return_value = []
            self.assert_still_processing()

    def test_keeps_one_whose_build_ended_while_it_was_checked(self):
        def build_ends():
            Expansion.objects.filter(id=self.expansion.id).update(is_processing=False)
            return False

        with patch.object(Expansion, 'has_build_to_run', side_effect=build_ends):
            self.assertEqual(Expansion.fail_abandoned_builds(), [])

        self.expansion.refresh_from_db()
        self.assertIsNone(self.expansion.build_failed_at)

    def test_keeps_one_re_evaluated_while_it_was_checked(self):
        def re_evaluated():
            Expansion.objects.filter(id=self.expansion.id).update(updated_at=timezone.now())
            return False

        with patch.object(Expansion, 'has_build_to_run', side_effect=re_evaluated):
            self.assert_still_processing()

    def test_keeps_one_within_the_grace_period(self):
        Expansion.objects.filter(id=self.expansion.id).update(updated_at=timezone.now())

        self.assert_still_processing()

    @override_settings(EXPORT_EXPANSION_WAIT_SECONDS=0)
    @patch('core.collections.models.time.sleep')
    def test_an_export_waiting_for_it_times_out_with_a_reason(self, _):
        with self.assertRaises(TimeoutError) as context:
            self.expansion.wait_until_processed()

        self.assertIn(self.expansion.uri, str(context.exception))


class StuckWorkReportTest(OCLTestCase):
    def test_reports_expansions_processing_and_exports_started_over_the_threshold(self):
        collection = OrganizationCollectionFactory(version='v1')
        stuck = ExpansionFactory(collection_version=collection, is_processing=True)
        ExpansionFactory(collection_version=collection, is_processing=True)  # recently updated
        ExpansionFactory(collection_version=collection, is_processing=False)
        Expansion.objects.filter(id=stuck.id).update(updated_at=hours_ago(2))
        Task.objects.create(
            id='stuck-export', name='core.common.tasks.export_collection', state=STARTED, started_at=hours_ago(2),
            args=[collection.id])
        Task.objects.create(
            id='recent-export', name='core.common.tasks.export_source', state=STARTED, started_at=timezone.now())
        Task.objects.create(
            id='old-seed', name='core.common.tasks.seed_children_to_new_version', state=STARTED,
            started_at=hours_ago(2))

        lines = get_stuck_work_lines()

        self.assertEqual(len(lines), 2)
        self.assertIn(stuck.uri, lines[0])
        self.assertIn('stuck-export', lines[1])

        stdout = StringIO()
        call_command('report_stuck_work', stdout=stdout)
        self.assertEqual(stdout.getvalue().splitlines(), lines)

        with patch('core.common.tasks.logger') as logger_mock:
            report_stuck_work()
        self.assertEqual(logger_mock.warning.call_count, 2)

    def test_says_when_nothing_is_stuck(self):
        stdout = StringIO()
        call_command('report_stuck_work', stdout=stdout)
        self.assertEqual(stdout.getvalue().strip(), 'Nothing stuck.')


class ParallelImportPartsTest(OCLTestCase):
    def setUp(self):
        super().setUp()
        self.parent = Task.objects.create(id='parent-id', name='core.common.tasks.bulk_import_parallel_inline',
                                          state=STARTED)
        self.runner = BulkImportParallelRunner.__new__(BulkImportParallelRunner)
        self.runner.task = self.parent
        self.runner.username = 'ocladmin'
        self.runner.update_if_exists = True
        self.runner.index = True
        self.runner.isolated_version = False
        self.runner.parallel = 2
        self.runner.groups = []
        self.runner.tasks = []
        self.lines = [{'type': 'Organization', 'id': f'org{i}'} for i in range(4)]

    def test_parts_are_recorded_as_children_before_they_are_sent(self):
        recorded = {}

        def apply_async(**_):
            recorded.setdefault('children', Task.objects.get(id='parent-id').children)
            recorded.setdefault(
                'states', set(Task.objects.filter(id__in=recorded['children']).values_list('state', flat=True)))
            return Mock(task_id='part')

        with patch('core.importers.models.bulk_import_parts_inline') as part_mock:
            part_mock.s.return_value.set.return_value.apply_async.side_effect = apply_async
            self.runner.queue_tasks(self.lines, False)

        self.assertEqual(len(recorded['children']), 2)
        self.assertEqual(recorded['states'], {PENDING})
        self.assertEqual(
            sorted(call.kwargs['task_id'] for call in part_mock.s.return_value.set.call_args_list),
            sorted(recorded['children']))
        self.assertTrue(self.parent.children_still_playing().exists())
        self.assertEqual(
            set(Task.objects.filter(id__in=recorded['children']).values_list('name', flat=True)),
            {bulk_import_parts_inline.name})
        # internal, as before: not the importer's to list or cancel
        self.assertEqual(
            set(Task.objects.filter(id__in=recorded['children']).values_list('created_by_id', flat=True)),
            {SUPER_ADMIN_USER_ID})

    def test_parts_not_sent_are_forgotten(self):
        with patch('core.importers.models.bulk_import_parts_inline') as part_mock, \
                self.assertRaises(ConnectionError):
            part_mock.s.return_value.set.return_value.apply_async.side_effect = ConnectionError('broker down')
            self.runner.queue_tasks(self.lines, False)
        raised = part_mock.s.return_value.set.call_args_list[0].kwargs['task_id']

        # the one whose send raised is kept, as the broker may have taken it; the next was never sent
        self.assertEqual(Task.objects.get(id='parent-id').children, [raised])
        self.assertEqual(
            list(Task.objects.filter(name__iendswith='bulk_import_parts_inline').values_list('id', flat=True)),
            [raised])

    def test_parts_sent_before_a_send_failed_keep_the_import_from_their_sources(self):
        sent = []

        def apply_async(**_):
            if sent:
                raise ConnectionError('broker down')
            sent.append(part_mock.s.return_value.set.call_args.kwargs['task_id'])
            return Mock(task_id=sent[-1])

        with patch('core.importers.models.bulk_import_parts_inline') as part_mock, \
                self.assertRaises(ConnectionError):
            part_mock.s.return_value.set.return_value.apply_async.side_effect = apply_async
            self.runner.queue_tasks(self.lines, False)

        sent_or_raised = {call.kwargs['task_id'] for call in part_mock.s.return_value.set.call_args_list}
        self.assertEqual(len(sent_or_raised), 2)
        # they may run: the claim waits for them
        self.assertEqual(set(Task.objects.get(id='parent-id').children), sent_or_raised)
        self.assertEqual(
            set(Task.objects.filter(name__iendswith='bulk_import_parts_inline').values_list('id', flat=True)),
            sent_or_raised)
