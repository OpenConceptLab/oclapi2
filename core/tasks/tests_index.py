from unittest.mock import patch, Mock

from celery.exceptions import Reject, Retry
from celery.states import FAILURE, PENDING, REJECTED, STARTED, SUCCESS
from django.db import transaction
from django.test import override_settings
from django.utils import timezone
from elasticsearch import ApiError, ConnectionError as ESConnectionError
from elasticsearch.helpers import BulkIndexError
from kombu.exceptions import OperationalError

from core.common.exceptions import BatchIndexingError
from core.common.models import BatchIndexRun, CelerySignalProcessor
from core.common.tasks import handle_save, redrive_failed_index_tasks, index_in_parts, \
    index_concepts_mapped_codes
from core.common.tests import OCLTestCase
from core.concepts.models import Concept
from core.concepts.tests.factories import ConceptFactory
from core.mappings.models import Mapping
from core.sources.models import Source
from core.sources.tests.factories import OrganizationSourceFactory
from core.tasks.models import Task

HANDLE_SAVE = 'core.common.tasks.handle_save'
BATCH_INDEX = 'core.common.tasks.batch_index_resources'
MAPPED_CODES = 'core.common.tasks.index_concepts_mapped_codes'


def api_error(status):
    return ApiError('error', meta=Mock(status=status), body={})


class TransientIndexErrorTest(OCLTestCase):
    def test_what_can_pass_is_transient(self):
        for error in (
                ESConnectionError('down'), api_error(503), api_error(429),
                BulkIndexError('x', [{'index': {'status': 429}}, {'index': {'status': 503}}]),
                BulkIndexError('x', [{'update': {'status': 400, 'error': {'type': 'cluster_block_exception'}}}]),
                BatchIndexingError('x', transient=True)):
            with self.subTest(error=repr(error)):
                self.assertTrue(BatchIndexRun.is_transient(error))

    def test_what_a_document_causes_is_not(self):
        for error in (
                ValueError('bad'), api_error(400),
                BulkIndexError('x', [{'index': {'status': 400, 'error': {'type': 'mapper_parsing_exception'}}}]),
                BulkIndexError('x', [{'index': {'status': 429}}, {'index': {'status': 400}}]),
                BatchIndexingError('x'), BatchIndexingError('x', rejected=True)):
            with self.subTest(error=repr(error)):
                self.assertFalse(BatchIndexRun.is_transient(error))

    @patch('core.common.models.ERRBIT_LOGGER', Mock())
    def test_a_run_whose_every_failed_batch_can_pass_is_transient(self):
        run = BatchIndexRun('ConceptDocument')
        run.attempt(0, [1], Mock(side_effect=ESConnectionError('down')))
        with self.assertRaises(BatchIndexingError) as ex:
            run.finish()
        self.assertTrue(ex.exception.transient)

        run.attempt(1, [2], Mock(side_effect=ValueError('bad')))
        with self.assertRaises(BatchIndexingError) as ex:
            run.finish()
        self.assertFalse(ex.exception.transient)

    @patch('core.common.models.ERRBIT_LOGGER', Mock())
    def test_a_rejected_run_that_holds_a_document_es_won_t_take_is_not_transient(self):
        run = BatchIndexRun('ConceptDocument')
        run.attempt(0, [1, 2], Mock(side_effect=BulkIndexError('x', [
            {'index': {'status': 429}},
            {'index': {'status': 400, 'error': {'type': 'mapper_parsing_exception'}}}])))
        with self.assertRaises(BatchIndexingError) as ex:
            run.finish()

        self.assertTrue(ex.exception.rejected)  # still no heavier fallback
        self.assertFalse(BatchIndexRun.is_transient(ex.exception))

    def test_parts_are_transient_only_if_every_failed_one_is(self):
        def failing(transient):
            return Mock(side_effect=BatchIndexingError('x', {'failed_docs': 1}, rejected=True, transient=transient))

        for transients, expected in (((True, True), True), ((True, False), False)):
            with self.subTest(transients=transients):
                with self.assertRaises(BatchIndexingError) as ex:
                    index_in_parts(*map(failing, transients))
                self.assertEqual(BatchIndexRun.is_transient(ex.exception), expected)


class IndexTaskTest(OCLTestCase):
    def run_in_worker(self, error, retries=0, retry=None):
        """handle_save as a worker runs it, its body raising `error`"""
        handle_save.push_request(id='task-id', retries=retries, called_directly=False)
        try:
            with patch.object(handle_save, 'run', side_effect=error), \
                    patch.object(handle_save, 'retry', retry or Mock(side_effect=Retry())) as retry_mock:
                try:
                    handle_save('concepts', 'concept', 1)
                except (Retry, Reject, Exception):  # pylint: disable=broad-exception-caught
                    pass
                return retry_mock
        finally:
            handle_save.pop_request()

    @override_settings(INDEX_TASK_MAX_RETRIES=5)
    def test_a_transient_failure_is_retried_with_backoff(self):
        error = ESConnectionError('down')
        retry = self.run_in_worker(error, retries=2)

        retry.assert_called_once()
        self.assertIs(retry.call_args.kwargs['exc'], error)
        self.assertEqual(retry.call_args.kwargs['max_retries'], 5)
        self.assertGreaterEqual(retry.call_args.kwargs['countdown'], 0)

    def test_a_lasting_failure_is_not_retried(self):
        retry = self.run_in_worker(ValueError('bad'))

        retry.assert_not_called()

    def test_a_direct_call_raises_at_once(self):
        with patch.object(handle_save, 'run', side_effect=ESConnectionError('down')), \
                patch.object(handle_save, 'retry') as retry:
            with self.assertRaises(ESConnectionError):
                handle_save('concepts', 'concept', 1)
        retry.assert_not_called()

    def test_a_retry_that_can_t_be_sent_is_recorded_as_failed(self):
        self.run_in_worker(ESConnectionError('down'), retries=1, retry=Mock(side_effect=Reject('broker down')))

        task = Task.objects.get(id='task-id')
        self.assertEqual(task.state, FAILURE)
        self.assertEqual(task.name, HANDLE_SAVE)
        self.assertEqual(task.args, ['concepts', 'concept', 1])
        self.assertEqual(task.queue, 'indexing')
        self.assertEqual(task.retry, 0)  # counts the sweep's sends, not the worker's retries
        self.assertTrue(task.summary['transient'])

        handle_save.after_return(REJECTED, None, 'task-id', ('concepts', 'concept', 1), {}, None)
        self.assertEqual(Task.objects.get(id='task-id').state, FAILURE)

    def test_a_final_failure_is_recorded_with_its_arguments(self):
        for error, transient in ((ESConnectionError('down'), True), (ValueError('bad'), False)):
            with self.subTest(error=repr(error)):
                Task.objects.filter(id='task-id').delete()
                handle_save.on_failure(error, 'task-id', ('concepts', 'concept', 1), {}, None)

                task = Task.objects.get(id='task-id')
                self.assertEqual(task.state, FAILURE)
                self.assertEqual(task.args, ['concepts', 'concept', 1])
                self.assertEqual(task.summary, {'transient': transient})
                self.assertIsNotNone(task.finished_at)
                self.assertIn(str(error), task.error_message)

    @override_settings(INDEX_TASK_MAX_RETRIES=5)
    def test_a_sent_again_mapped_codes_refresh_is_retried_and_left_for_the_sweep(self):
        Task(id='task-id', name=MAPPED_CODES, args=[[1]], queue='indexing', retry=1).save()  # after redrive_index
        error = ESConnectionError('down')
        index_concepts_mapped_codes.push_request(id='task-id', retries=0, called_directly=False)
        try:
            with patch.object(index_concepts_mapped_codes, 'run', side_effect=error), \
                    patch.object(index_concepts_mapped_codes, 'retry', Mock(side_effect=Retry())) as retry:
                with self.assertRaises(Retry):
                    index_concepts_mapped_codes([1])
        finally:
            index_concepts_mapped_codes.pop_request()
        retry.assert_called_once()

        index_concepts_mapped_codes.on_failure(error, 'task-id', ([1], ), {}, None)  # out of retries

        task = Task.objects.get(id='task-id')
        self.assertEqual((task.state, task.summary), (FAILURE, {'transient': True}))
        Task.objects.filter(id='task-id').update(
            created_at=timezone.now(), finished_at=timezone.now() - timezone.timedelta(minutes=30))
        self.assertEqual(list(Task.failed_index_tasks().values_list('id', flat=True)), ['task-id'])

    def test_a_final_failure_of_a_recorded_task_keeps_its_row(self):
        Task(id='task-id', name=BATCH_INDEX, args=['concept', {'id__in': [1]}], queue='indexing', retry=3).save()

        handle_save.on_failure(ESConnectionError('down'), 'task-id', ('concept', {'id__in': [1]}), {}, None)

        task = Task.objects.get(id='task-id')
        self.assertEqual((task.state, task.name, task.retry), (FAILURE, BATCH_INDEX, 3))


class SendIndexTest(OCLTestCase):
    def test_a_send_the_broker_refuses_is_recorded_and_raised(self):
        job = Mock(apply_async=Mock(side_effect=OperationalError('broker down')))
        job.name = BATCH_INDEX

        with self.assertRaises(OperationalError):
            Task.send_index(job, ('concept', {'id__in': [1]}))

        job.apply_async.assert_called_once_with(('concept', {'id__in': [1]}), queue='indexing', permanent=False)
        task = Task.objects.get(name=BATCH_INDEX)
        self.assertEqual((task.state, task.args, task.summary), (FAILURE, ['concept', {'id__in': [1]}], {
            'transient': True}))

    def test_a_record_that_fails_doesn_t_hide_the_send_s_error(self):
        job = Mock(apply_async=Mock(side_effect=OperationalError('broker down')))
        job.name = BATCH_INDEX

        with patch.object(Task.objects, 'get_or_create', side_effect=Exception('db down')), \
                self.assertRaises(OperationalError):
            Task.send_index(job, ('concept', {'id__in': [1]}))


class FailedIndexTasksTest(OCLTestCase):
    @staticmethod
    def failed(task_id, name=BATCH_INDEX, transient=True, minutes_ago=30, hours_old=1, state=FAILURE):  # pylint: disable=too-many-arguments
        now = timezone.now()
        task = Task(
            id=task_id, name=name, state=state, args=['concept', {'id__in': [1]}], queue='indexing',
            summary={'transient': transient}, finished_at=now - timezone.timedelta(minutes=minutes_ago))
        task.save()
        Task.objects.filter(id=task_id).update(created_at=now - timezone.timedelta(hours=hours_old))
        return task

    @override_settings(INDEX_TASK_REDRIVE_AFTER_MINUTES=10, INDEX_TASK_REDRIVE_HOURS=24)
    def test_only_transient_failures_of_index_writes_a_while_ago_in_the_last_day(self):
        self.failed('save', name=HANDLE_SAVE)
        self.failed('short-name', name='batch_index_resources')
        self.failed('batch', minutes_ago=60)
        self.failed('lasting', transient=False)
        self.failed('just-now', minutes_ago=1)
        self.failed('too-old', hours_old=30)
        self.failed('not-failed', state=SUCCESS)
        self.failed('other-task', name='core.common.tasks.index_source_concepts')

        self.assertEqual(list(Task.failed_index_tasks().values_list('id', flat=True)), ['batch', 'save', 'short-name'])

    @override_settings(INDEX_TASK_REDRIVE_MAX=3)
    def test_one_sent_again_as_many_times_as_allowed_is_left_for_repair(self):
        self.failed('twice')
        self.failed('thrice')
        Task.objects.filter(id='twice').update(retry=2)
        Task.objects.filter(id='thrice').update(retry=3)

        self.assertEqual(list(Task.failed_index_tasks().values_list('id', flat=True)), ['twice'])

    @patch('core.tasks.models.Task.redrive_index', return_value=True)
    def test_redrive_sends_them_again_up_to_a_limit(self, redrive_index):
        self.failed('first', minutes_ago=60)
        self.failed('second', minutes_ago=30)

        self.assertEqual(Task.redrive_failed_index_tasks(1), 1)
        redrive_index.assert_called_once_with()

    @patch('core.tasks.models.Task.clear_celery_once_lock', Mock())
    def test_a_redrive_the_broker_refuses_stays_failed(self):
        self.failed('first')

        with patch('core.common.tasks.batch_index_resources.apply_async', side_effect=OperationalError('broker down')):
            self.assertEqual(Task.redrive_failed_index_tasks(5), 0)

        task = Task.objects.get(id='first')
        self.assertEqual((task.state, task.retry), (FAILURE, 1))
        self.assertTrue(task.summary['transient'])

    @patch('core.tasks.models.Task.clear_celery_once_lock', Mock())
    def test_a_redrive_reruns_the_task_under_its_id(self):
        self.failed('first')

        with patch('core.common.tasks.batch_index_resources.apply_async') as apply_async:
            self.assertEqual(Task.redrive_failed_index_tasks(5), 1)

        apply_async.assert_called_once_with(
            args=['concept', {'id__in': [1]}], kwargs={}, queue='indexing', task_id='first', persist_args=True)
        task = Task.objects.get(id='first')
        self.assertEqual((task.state, task.retry, task.summary), (PENDING, 1, None))

    @override_settings(INDEX_TASK_REDRIVE_AFTER_MINUTES=10, INDEX_TASK_REDRIVE_HOURS=24)
    @patch('core.tasks.models.Task.clear_celery_once_lock', Mock())
    def test_a_sweep_stopped_before_the_broker_took_it_leaves_it_to_a_later_one(self):
        self.failed('first')

        with patch('core.common.tasks.batch_index_resources.apply_async', side_effect=SystemExit), \
                self.assertRaises(SystemExit):
            Task.redrive_failed_index_tasks(5)

        task = Task.objects.get(id='first')
        self.assertEqual((task.state, task.retry, task.summary['transient']), (FAILURE, 1, True))
        self.assertFalse(Task.failed_index_tasks().exists())  # just claimed
        Task.objects.filter(id='first').update(finished_at=timezone.now() - timezone.timedelta(minutes=11))
        self.assertEqual(list(Task.failed_index_tasks().values_list('id', flat=True)), ['first'])

    @patch('core.tasks.models.Task.clear_celery_once_lock', Mock())
    def test_a_redriven_run_that_began_before_it_was_marked_keeps_its_state(self):
        self.failed('first')

        def start(**kwargs):
            Task.objects.filter(id=kwargs['task_id']).update(state=STARTED)

        with patch('core.common.tasks.batch_index_resources.apply_async', side_effect=start):
            self.assertEqual(Task.redrive_failed_index_tasks(5), 1)

        self.assertEqual(Task.objects.get(id='first').state, STARTED)

    @patch('core.tasks.models.Task.clear_celery_once_lock', Mock())
    def test_a_write_another_sweep_claimed_isn_t_sent_twice(self):
        task = self.failed('first')
        Task.objects.filter(id='first').update(finished_at=timezone.now())

        with patch('core.common.tasks.batch_index_resources.apply_async') as apply_async:
            self.assertFalse(task.redrive_index())

        apply_async.assert_not_called()

    @patch('core.tasks.models.Task.redrive_failed_index_tasks', return_value=1)
    @patch('core.common.tasks.get_live_indexing_task_ids', return_value=set())
    @patch('elasticsearch_dsl.connections.connections.get_connection')
    def test_the_sweep_waits_for_the_index_and_a_worker(self, get_connection, live_ids, redrive):
        get_connection.return_value.ping.return_value = True

        self.assertEqual(redrive_failed_index_tasks(), 0)  # nothing failed
        get_connection.assert_not_called()

        self.failed('first')
        for reachable, workers, sent in ((False, set(), 0), (True, None, 0), (True, set(), 1)):
            with self.subTest(reachable=reachable, workers=workers):
                get_connection.return_value.ping.return_value = reachable
                live_ids.return_value = workers
                redrive.reset_mock()

                self.assertEqual(redrive_failed_index_tasks(), sent)
                self.assertEqual(redrive.called, bool(sent))

        get_connection.return_value.ping.side_effect = ESConnectionError('down')
        self.assertEqual(redrive_failed_index_tasks(), 0)


@override_settings(TEST_MODE=False, ES_SYNC=True)
class IndexOnCommitTest(OCLTestCase):
    @staticmethod
    def rolled_back(func):
        try:
            with transaction.atomic():
                func()
                raise RuntimeError('rolled back')
        except RuntimeError:
            pass

    @patch('core.common.models.batch_index_resources')
    def test_rows_are_indexed_once_committed(self, task):
        with self.captureOnCommitCallbacks(execute=True):
            Concept.queue_index_resources('concept', {'id__in': [1]})
            task.apply_async.assert_not_called()

        task.apply_async.assert_called_once_with(('concept', {'id__in': [1]}), queue='indexing', permanent=False)

    @patch('core.common.models.batch_index_resources')
    def test_rolled_back_rows_are_not_indexed(self, task):
        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            self.rolled_back(lambda: Concept.queue_index_resources('concept', {'id__in': [1]}))

        self.assertEqual(callbacks, [])
        task.apply_async.assert_not_called()

    @patch('core.common.models.batch_index_resources')
    def test_a_send_the_broker_refuses_doesn_t_stop_the_transaction_s_other_callbacks(self, task):
        task.apply_async.side_effect = OperationalError('broker down')
        task.name = BATCH_INDEX
        after = Mock()

        with self.assertLogs('django.test', 'ERROR'), self.captureOnCommitCallbacks(execute=True):
            Concept.queue_index_resources('concept', {'id__in': [1]})
            transaction.on_commit(after)

        after.assert_called_once_with()
        self.assertEqual(Task.objects.get(name=BATCH_INDEX).state, FAILURE)

    @patch('core.common.models.handle_m2m_changed')
    def test_an_m2m_change_is_indexed_once_committed(self, task):
        source = OrganizationSourceFactory()
        with self.captureOnCommitCallbacks(execute=True):
            CelerySignalProcessor.handle_m2m_changed(None, Source, source, 'post_add')
            task.apply_async.assert_not_called()

        task.apply_async.assert_called_once_with(
            (source.app_name, source.model_name, source.id, 'post_add'), queue='indexing', permanent=False)

    @patch('core.common.models.handle_m2m_changed')
    def test_a_rolled_back_m2m_change_is_not_indexed(self, task):
        source = OrganizationSourceFactory()
        with self.captureOnCommitCallbacks(execute=True):
            self.rolled_back(lambda: CelerySignalProcessor.handle_m2m_changed(None, Source, source, 'post_remove'))

        task.apply_async.assert_not_called()

    @patch('core.common.models.batch_index_resources')
    def test_a_mapping_indexes_its_from_concept_once_committed(self, task):
        """As $clone saves them, in one transaction"""
        concept = ConceptFactory()
        mapping = Mapping(from_concept=concept)
        mapping.from_concept_id = concept.id

        with self.captureOnCommitCallbacks(execute=True):
            mapping.index_from_concept()
            task.apply_async.assert_not_called()
        task.apply_async.assert_called_once_with(
            ('concepts', {'versioned_object_id': concept.versioned_object_id}), queue='indexing', permanent=False)

        task.reset_mock()
        with self.captureOnCommitCallbacks(execute=True):
            self.rolled_back(mapping.index_from_concept)
        task.apply_async.assert_not_called()
