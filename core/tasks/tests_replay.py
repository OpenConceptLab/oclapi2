import time
from unittest.mock import patch, Mock, PropertyMock

from celery.exceptions import Ignore
from celery.states import FAILURE, PENDING, STARTED, SUCCESS, REVOKED
from django.conf import settings
from django.test import override_settings

from core.collections.models import Expansion
from core.collections.tests.factories import OrganizationCollectionFactory, ExpansionFactory
from core.common.exceptions import StaleReplayRefused
from core.common.tasks import seed_children_to_new_version, export_source, export_collection, bulk_import, \
    bulk_import_inline, bulk_import_parallel_inline, bulk_import_new, bulk_import_subtask, bulk_import_queue, \
    bulk_import_parts_inline, seed_children_to_expansion
from core.common.tests import OCLTestCase
from core.tasks.constants import ENQUEUED_AT_HEADER, LATE_TASK_PREFIX, STALE_REPLAY_PREFIX
from core.tasks.models import Task, AsyncTask, stamp_enqueued_at

HOUR = 60 * 60


class FakeRedis:
    """Enough of Redis for mark_started: set (nx, ex), get and a pipeline of them"""
    def __init__(self, error=None):
        self.values, self.expiries, self.error = {}, {}, error

    def set(self, key, value, nx=False, ex=None):
        if self.error:
            raise self.error
        if nx and key in self.values:
            return None
        self.values[key], self.expiries[key] = str(value).encode(), ex
        return True

    def get(self, key):
        return self.values.get(key)

    def pipeline(self):
        return FakePipeline(self)


class FakePipeline:
    def __init__(self, redis):
        self.redis, self.calls = redis, []

    def set(self, *args, **kwargs):
        self.calls.append((self.redis.set, args, kwargs))

    def get(self, *args):
        self.calls.append((self.redis.get, args, {}))

    def execute(self):
        return [call(*args, **kwargs) for call, args, kwargs in self.calls]


class StampEnqueuedAtTest(OCLTestCase):
    def test_stamps_the_message_with_when_it_was_sent(self):
        headers = {'task': 'core.common.tasks.export_source'}

        stamp_enqueued_at(headers=headers)

        self.assertAlmostEqual(headers[ENQUEUED_AT_HEADER], time.time(), delta=5)

    def test_a_message_without_headers_is_left(self):
        stamp_enqueued_at(headers=None)


class DueAtTest(OCLTestCase):
    def due_at(self, **request):
        export_source.push_request(**request)
        try:
            return export_source.get_due_at()
        finally:
            export_source.pop_request()

    def test_none_for_a_message_not_stamped(self):
        self.assertIsNone(self.due_at(id='task-id'))

    def test_when_it_was_sent(self):
        self.assertEqual(self.due_at(**{ENQUEUED_AT_HEADER: 1000.5}), 1000.5)

    def test_its_eta_when_later(self):
        self.assertEqual(
            self.due_at(**{ENQUEUED_AT_HEADER: 1000.5, 'eta': '1970-01-01T01:00:00+00:00'}), 3600)
        self.assertEqual(
            self.due_at(**{ENQUEUED_AT_HEADER: 5000.5, 'eta': '1970-01-01T01:00:00+00:00'}), 5000.5)

    def test_an_eta_without_a_zone_is_utc(self):
        self.assertEqual(self.due_at(**{ENQUEUED_AT_HEADER: 0, 'eta': '1970-01-01T01:00:00'}), 3600)


class MarkStartedTest(OCLTestCase):
    def setUp(self):
        super().setUp()
        self.redis = FakeRedis()

    def mark_started(self, enqueued_at):
        seed_children_to_new_version.push_request(id='task-id', **{ENQUEUED_AT_HEADER: enqueued_at})
        try:
            with patch('core.tasks.models.get_redis_connection', return_value=self.redis):
                return seed_children_to_new_version.mark_started('task-id')
        finally:
            seed_children_to_new_version.pop_request()

    def test_a_first_start_is_marked_for_its_message(self):
        self.assertEqual(self.mark_started(1000.5), (False, False))

        mark_seconds = settings.CELERY_BROKER_TRANSPORT_OPTIONS['visibility_timeout'] + 86400
        self.assertEqual(self.redis.values, {
            'task_started:task-id:1000.5': b'1', 'task_latest_start:task-id': b'1000.5'})
        self.assertEqual(set(self.redis.expiries.values()), {mark_seconds})

    def test_the_same_message_started_before(self):
        self.mark_started(1000.5)

        self.assertEqual(self.mark_started(1000.5), (True, False))

    def test_the_original_delivered_again_after_a_rerun_under_its_id_started(self):
        self.mark_started(1000.5)
        self.assertEqual(self.mark_started(2000.25), (False, False))  # Task.rerun, sent again with a new stamp

        self.assertEqual(self.mark_started(1000.5), (True, True))
        self.assertEqual(self.mark_started(2000.25), (True, False))
        self.assertEqual(self.redis.values['task_latest_start:task-id'], b'2000.25')

    def test_an_older_message_first_started_after_a_newer_one(self):
        self.mark_started(2000.25)

        self.assertEqual(self.mark_started(1000.5), (False, True))
        self.assertEqual(self.redis.values['task_latest_start:task-id'], b'2000.25')

    def test_neither_when_redis_fails(self):
        self.redis.error = ConnectionError('down')

        self.assertEqual(self.mark_started(1000.5), (False, False))


@override_settings(TASK_LATE_START_SECONDS=HOUR, TASK_REPLAY_MAX_AGE_SECONDS=HOUR)
@patch('core.tasks.models.ERRBIT_LOGGER')
class CheckStartTest(OCLTestCase):
    def check_start(  # pylint: disable=too-many-arguments
            self, task, late_by, started_before=False, task_id='task-id', superseded=False):
        task.push_request(id=task_id, **{ENQUEUED_AT_HEADER: time.time() - late_by})
        try:
            with patch.object(AsyncTask, 'mark_started', return_value=(started_before, superseded)) as mark_mock:
                task.check_start(task_id)
                return mark_mock
        finally:
            task.pop_request()

    def test_an_on_time_start_is_not_logged(self, errbit_mock):
        with self.assertNoLogs('oclapi', level='WARNING'):
            mark_mock = self.check_start(seed_children_to_new_version, 60)

        mark_mock.assert_called_once_with('task-id')
        errbit_mock.log.assert_not_called()

    def test_a_late_start_is_logged(self, errbit_mock):
        with self.assertLogs('oclapi', level='WARNING') as logs:
            self.check_start(export_source, 2 * HOUR)

        self.assertEqual(len(logs.output), 1)
        self.assertIn(LATE_TASK_PREFIX, logs.output[0])
        self.assertIn('task-id (core.common.tasks.export_source) started 7200 s after it was due', logs.output[0])
        errbit_mock.log.assert_not_called()

    def test_a_task_that_takes_replays_is_not_marked(self, _):
        mark_mock = self.check_start(export_source, 60)

        mark_mock.assert_not_called()

    def test_a_message_not_stamped_is_left(self, _):
        seed_children_to_new_version.push_request(id='task-id')
        try:
            with patch.object(AsyncTask, 'mark_started') as mark_mock:
                seed_children_to_new_version.check_start('task-id')
        finally:
            seed_children_to_new_version.pop_request()

        mark_mock.assert_not_called()

    def test_a_stale_replay_is_refused_and_reported(self, errbit_mock):
        with self.assertLogs('oclapi', level='WARNING') as logs, self.assertRaises(StaleReplayRefused) as context:
            self.check_start(seed_children_to_new_version, 72 * HOUR, started_before=True)

        self.assertTrue(str(context.exception).startswith(STALE_REPLAY_PREFIX))
        self.assertIn('4320 min after it was due', str(context.exception))
        self.assertIn('and had started before', logs.output[0])
        self.assertIn('refused', logs.output[1])
        errbit_mock.log.assert_called_once_with(context.exception)

    def test_a_recent_replay_runs(self, errbit_mock):
        self.check_start(seed_children_to_new_version, 30 * 60, started_before=True)

        errbit_mock.log.assert_not_called()

    def test_a_late_first_start_runs(self, _):
        with self.assertLogs('oclapi', level='WARNING'):
            self.check_start(bulk_import_new, 72 * HOUR)

    @patch('core.tasks.models.app')
    def test_a_replay_of_a_task_that_ended_is_ignored_its_row_kept_and_its_result_restored(self, app_mock, errbit_mock):
        for state in (SUCCESS, FAILURE, REVOKED):
            Task.objects.create(
                id=f'ended-{state}', state=state, error_message='boom' if state == FAILURE else None,
                result='[{"processed": 1}]' if state == SUCCESS else None)
            for late_by in (60, 72 * HOUR):  # however late
                with self.assertLogs('oclapi', level='WARNING'), self.assertRaises(Ignore):
                    self.check_start(
                        seed_children_to_new_version, late_by, started_before=True, task_id=f'ended-{state}')

            task = Task.objects.get(id=f'ended-{state}')
            self.assertEqual(task.state, state)
            self.assertEqual(task.error_message, 'boom' if state == FAILURE else None)
        errbit_mock.log.assert_not_called()
        # Celery set each result STARTED for the delivery it ignored: it reads as the row ended again
        app_mock.backend.mark_as_done.assert_called_with('ended-SUCCESS', [{'processed': 1}])
        self.assertEqual(app_mock.backend.mark_as_done.call_count, 2)
        self.assertEqual(app_mock.backend.mark_as_failure.call_args[0][0], 'ended-FAILURE')
        self.assertEqual(str(app_mock.backend.mark_as_failure.call_args[0][1]), 'boom')
        app_mock.backend.mark_as_revoked.assert_called_with('ended-REVOKED', 'revoked')

    @patch('core.tasks.models.app')
    def test_a_message_sent_before_a_rerun_that_started_is_ignored(self, app_mock, errbit_mock):
        Task.objects.create(id='rerun-id', state=STARTED)

        with self.assertLogs('oclapi', level='WARNING') as logs, self.assertRaises(Ignore):
            self.check_start(seed_children_to_new_version, 72 * HOUR, True, 'rerun-id', superseded=True)

        self.assertIn('after a rerun of it started', logs.output[-1])
        self.assertEqual(Task.objects.get(id='rerun-id').state, STARTED)  # the rerun's
        app_mock.backend.mark_as_done.assert_not_called()
        app_mock.backend.mark_as_failure.assert_not_called()
        errbit_mock.log.assert_not_called()

    @patch('core.tasks.models.app')
    def test_a_message_sent_before_a_rerun_that_ended_restores_the_rerun_s_result(self, app_mock, _):
        Task.objects.create(id='rerun-id', state=SUCCESS, result='{"done": true}')

        with self.assertLogs('oclapi', level='WARNING'), self.assertRaises(Ignore):
            self.check_start(seed_children_to_new_version, 60, True, 'rerun-id', superseded=True)

        app_mock.backend.mark_as_done.assert_called_once_with('rerun-id', {'done': True})

    def test_a_replay_already_failed_as_lost_is_left_to_be_ignored(self, errbit_mock):
        Task.objects.create(id='lost-id', state=FAILURE, error_message='Lost: its worker (w) stopped before ...')

        with self.assertLogs('oclapi', level='WARNING'):
            self.check_start(seed_children_to_new_version, 72 * HOUR, started_before=True, task_id='lost-id')

        errbit_mock.log.assert_not_called()


@override_settings(TASK_LATE_START_SECONDS=HOUR, TASK_REPLAY_MAX_AGE_SECONDS=HOUR)
@patch('core.tasks.models.ERRBIT_LOGGER', Mock())
class StaleReplayTaskRowTest(OCLTestCase):
    def test_a_refused_replay_fails_its_row_with_the_reason_and_does_not_start_it(self):
        Task.objects.create(id='seed-id', name='core.common.tasks.seed_children_to_new_version', state=STARTED)
        seed_children_to_new_version.push_request(id='seed-id', **{ENQUEUED_AT_HEADER: time.time() - 72 * HOUR})
        try:
            with patch.object(AsyncTask, 'mark_started', return_value=(True, False)), \
                    patch('core.tasks.models.Task.before_start') as row_start_mock, \
                    self.assertLogs('oclapi', level='WARNING'), \
                    self.assertRaises(StaleReplayRefused) as context:
                seed_children_to_new_version.before_start('seed-id', [], {})
        finally:
            seed_children_to_new_version.pop_request()
        row_start_mock.assert_not_called()

        seed_children_to_new_version.on_failure(context.exception, 'seed-id', [], {}, None)

        task = Task.objects.get(id='seed-id')
        self.assertEqual(task.state, FAILURE)
        self.assertTrue(task.error_message.startswith(STALE_REPLAY_PREFIX))

    def test_a_first_start_marks_the_row_started(self):
        Task.objects.create(id='seed-id', name='core.common.tasks.seed_children_to_new_version', state=PENDING)
        seed_children_to_new_version.push_request(id='seed-id', **{ENQUEUED_AT_HEADER: time.time()})
        try:
            with patch.object(AsyncTask, 'mark_started', return_value=(False, False)):
                seed_children_to_new_version.before_start('seed-id', [], {})
        finally:
            seed_children_to_new_version.pop_request()

        self.assertEqual(Task.objects.get(id='seed-id').state, STARTED)


class TaskOptionsTest(OCLTestCase):
    def test_release_and_collection_seeding_and_imports_refuse_stale_replays(self):
        for task in (
                seed_children_to_new_version, seed_children_to_expansion, bulk_import, bulk_import_inline,
                bulk_import_parallel_inline, bulk_import_new, bulk_import_subtask, bulk_import_queue,
                bulk_import_parts_inline):
            self.assertTrue(task.refuse_stale_replay, task.name)
        for task in (export_source, export_collection):
            self.assertFalse(task.refuse_stale_replay, task.name)

    def test_export_and_import_locks_outlast_their_runs(self):
        for task in (export_source, export_collection):
            self.assertEqual(task.once['timeout'], settings.EXPORT_ONCE_TIMEOUT_SECONDS, task.name)
        for task in (bulk_import, bulk_import_inline, bulk_import_parallel_inline, bulk_import_new):
            self.assertEqual(task.once['timeout'], settings.IMPORT_ONCE_TIMEOUT_SECONDS, task.name)
            self.assertFalse(task.once.get('graceful', False), task.name)


@patch('core.tasks.models.QueueOnce.once_backend', new_callable=PropertyMock)
class RefusedReplayLockTest(OCLTestCase):
    def test_a_refused_replay_leaves_the_lock_a_newer_send_may_hold(self, once_backend_mock):
        bulk_import_new.after_return(
            FAILURE, StaleReplayRefused('late'), 'task-id', ['/a.json', 'ocladmin', 'Organization', 'Regen'], {}, None)

        once_backend_mock.return_value.clear_lock.assert_not_called()

    def test_any_other_end_frees_it(self, once_backend_mock):
        args = ['/a.json', 'ocladmin', 'Organization', 'Regen']

        bulk_import_new.after_return(FAILURE, ValueError('boom'), 'task-id', args, {}, None)

        once_backend_mock.return_value.clear_lock.assert_called_once_with(bulk_import_new.get_key(args, {}))


class ExpansionBuildReplayTest(OCLTestCase):
    def setUp(self):
        super().setUp()
        self.expansion = ExpansionFactory(
            collection_version=OrganizationCollectionFactory(version='v1'), is_processing=True)
        self.seed_mock = self.start_patch(patch.object(Expansion, 'seed_children', side_effect=RuntimeError('built')))
        self.delete_export_mock = self.start_patch(patch.object(Expansion, 'delete_version_export'))

    def start_patch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def build(self, is_replay):
        seed_children_to_expansion.push_request(id='build-id', is_replay=is_replay)
        try:
            seed_children_to_expansion.run(self.expansion.id, True, True)
        finally:
            seed_children_to_expansion.pop_request()

    def test_a_replay_whose_expansion_is_no_longer_being_built_is_refused(self):
        Expansion.objects.filter(id=self.expansion.id).update(is_processing=False)

        with self.assertRaises(StaleReplayRefused) as context:
            self.build(is_replay=True)

        self.assertTrue(str(context.exception).startswith(STALE_REPLAY_PREFIX))
        self.seed_mock.assert_not_called()
        self.delete_export_mock.assert_not_called()
        self.assertFalse(Expansion.objects.get(id=self.expansion.id).is_processing)

    def test_a_replay_of_a_build_still_marked_builds(self):
        with self.assertRaisesMessage(RuntimeError, 'built'):
            self.build(is_replay=True)

        self.seed_mock.assert_called_once()

    def test_a_first_delivery_builds(self):
        Expansion.objects.filter(id=self.expansion.id).update(is_processing=False)

        with self.assertRaisesMessage(RuntimeError, 'built'):
            self.build(is_replay=False)

        self.seed_mock.assert_called_once()
