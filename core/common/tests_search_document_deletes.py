from django.db import transaction, IntegrityError
from django.db.models import Q
from django.test import override_settings
from elasticsearch.helpers import BulkIndexError
from mock import patch, Mock

from core.celery import app
from core.common.models import SearchDocumentDelete, CelerySignalProcessor
from core.common.tasks import delete_search_documents
from core.common.tests import OCLTestCase
from core.concepts.models import Concept
from core.concepts.tests.factories import ConceptFactory
from core.mappings.models import Mapping
from core.mappings.tests.factories import MappingFactory
from core.side_effects import refusing_side_effects

# signals on, as deployed: the search documents of deleted rows go, but nothing indexes what's saved
DEPLOYED = {'TEST_MODE': False, 'ES_SYNC': False, 'ELASTICSEARCH_DSL_AUTOSYNC': True}
BULK = 'core.common.models.BatchIndexRun.bulk'
QUEUE = 'core.common.tasks.delete_search_documents.apply_async'


def drain_hooks(callbacks):
    return [callback for callback in callbacks if callback.__qualname__.startswith('SearchDocumentDelete.')]


def rows_of(resources):
    """The rows deleting these takes: each one and its versions"""
    ids = [resource.id for resource in resources]
    return sorted(type(resources[0]).objects.filter(
        Q(id__in=ids) | Q(versioned_object_id__in=ids)).values_list('id', flat=True))


def recorded(app_label='concepts', model_name='concept'):
    return sorted(SearchDocumentDelete.objects.filter(
        app_label=app_label, model_name=model_name).values_list('resource_id', flat=True))


def record(*resource_ids, app_label='concepts', model_name='concept'):
    return [SearchDocumentDelete.objects.create(
        app_label=app_label, model_name=model_name, resource_id=_id) for _id in resource_ids]


class Bulk:
    """Stands in for BatchIndexRun.bulk: keeps each request's index and ids, and fails as `fail` says"""
    def __init__(self, fail=None):
        self.requests = []
        self.fail = fail

    def __call__(self, doc, actions, **kwargs):
        ids = [action['_id'] for action in actions]
        self.requests.append((doc._index._name, ids, kwargs))  # pylint: disable=protected-access
        if self.fail:
            self.fail(ids)


class SearchDocumentDeleteTest(OCLTestCase):
    def setUp(self):
        super().setUp()
        SearchDocumentDelete._local.hooks = {}  # pylint: disable=protected-access

    @patch(QUEUE)
    def test_a_delete_records_its_rows_in_its_transaction_and_queues_one_drain_once_it_commits(self, queue):
        concepts = [ConceptFactory(), ConceptFactory()]
        mapping = MappingFactory()
        concept_ids, mapping_ids = rows_of(concepts), rows_of([mapping])

        with override_settings(**DEPLOYED), self.captureOnCommitCallbacks(execute=True) as callbacks:
            Concept.objects.filter(id__in=[c.id for c in concepts]).delete()
            Mapping.objects.filter(id=mapping.id).delete()
            # recorded with the delete, so its commit can't lose them; nothing is queued until it commits
            self.assertEqual(recorded(), concept_ids)
            self.assertEqual(recorded('mappings', 'mapping'), mapping_ids)
            queue.assert_not_called()

        self.assertEqual(len(drain_hooks(callbacks)), 1)  # one for the transaction, not one a row
        queue.assert_called_once_with(queue='indexing')

    @patch(QUEUE)
    def test_a_rolled_back_delete_records_nothing(self, queue):
        concept = ConceptFactory()
        concept_ids = rows_of([concept])  # before the delete takes them

        with override_settings(**DEPLOYED), self.captureOnCommitCallbacks(execute=True) as callbacks:
            with self.assertRaises(IntegrityError), transaction.atomic():
                Concept.objects.filter(id=concept.id).delete()
                self.assertEqual(recorded(), concept_ids)
                raise IntegrityError()

        self.assertEqual(drain_hooks(callbacks), [])
        self.assertEqual(recorded(), [])
        queue.assert_not_called()
        self.assertTrue(Concept.objects.filter(id=concept.id).exists())

    @patch(QUEUE)
    def test_nothing_is_recorded_while_indexing_is_off_or_side_effects_are_refused(self, queue):
        concept, other = ConceptFactory(), ConceptFactory()

        with override_settings(**{**DEPLOYED, 'ELASTICSEARCH_DSL_AUTOSYNC': False}), \
                self.captureOnCommitCallbacks(execute=True) as callbacks:
            Concept.objects.filter(id=concept.id).delete()
        self.assertEqual(drain_hooks(callbacks), [])

        with override_settings(**DEPLOYED), refusing_side_effects():
            CelerySignalProcessor(Mock()).handle_delete(Concept, other)

        self.assertEqual(SearchDocumentDelete.objects.count(), 0)
        queue.assert_not_called()

    def test_a_drain_that_cant_be_queued_is_left_to_beat(self):
        SearchDocumentDelete.get_queued_hooks()['default'] = []
        with patch(QUEUE, side_effect=ConnectionError('no broker')), \
                self.assertLogs('oclapi', 'WARNING') as logs:
            SearchDocumentDelete.queue_drain('default')

        self.assertIn('beat drains them', logs.output[0])
        self.assertEqual(SearchDocumentDelete.get_queued_hooks(), {})

    def test_drain_deletes_the_documents_then_the_rows(self):
        record(3, 1)
        record(7, app_label='mappings', model_name='mapping')
        bulk = Bulk()

        with patch(BULK, side_effect=bulk), patch.object(SearchDocumentDelete, 'CHUNK_SIZE', 2):
            self.assertEqual(SearchDocumentDelete.drain(), {'deleted': 3, 'failed': 0})

        self.assertEqual(SearchDocumentDelete.objects.count(), 0)
        self.assertEqual(bulk.requests, [
            ('concepts', [1, 3], {'parallel': False, 'refresh': True}),
            ('mappings', [7], {'parallel': False, 'refresh': True}),
        ])

    @patch('core.common.models.ERRBIT_LOGGER')
    def test_drain_keeps_the_rows_es_failed_for_but_not_one_it_never_had(self, errbit):
        record(1, 2, 3)

        def fail(_):
            raise BulkIndexError('2 failed', [
                {'delete': {'_id': '1', 'status': 404, 'result': 'not_found'}},
                {'delete': {'_id': '2', 'status': 500, 'error': {'type': 'x', 'reason': 'y'}}},
            ])

        with patch(BULK, side_effect=Bulk(fail)), self.assertLogs('oclapi', 'ERROR') as logs:
            self.assertEqual(SearchDocumentDelete.drain(), {'deleted': 2, 'failed': 1})

        self.assertEqual(list(SearchDocumentDelete.objects.values_list('resource_id', 'attempts')), [(2, 1)])
        errbit.log.assert_called_once()
        self.assertIn('concepts.concept:2', logs.output[0])

        with patch(BULK, side_effect=Bulk()):  # the next drain gets it
            self.assertEqual(SearchDocumentDelete.drain(), {'deleted': 1, 'failed': 0})
        self.assertEqual(SearchDocumentDelete.objects.count(), 0)

    @patch('core.common.models.ERRBIT_LOGGER')
    def test_a_request_es_fails_ends_the_drain(self, errbit):
        record(1, 2, 3)
        bulk = Bulk(Mock(side_effect=ConnectionError('ES is down')))

        with patch(BULK, side_effect=bulk), patch.object(SearchDocumentDelete, 'CHUNK_SIZE', 2), \
                self.assertLogs('oclapi', 'ERROR') as logs:
            self.assertEqual(SearchDocumentDelete.drain(), {'deleted': 0, 'failed': 2})

        self.assertEqual(len(bulk.requests), 1)  # the rest wait for the next drain
        self.assertEqual(
            list(SearchDocumentDelete.objects.order_by('resource_id').values_list('resource_id', 'attempts')),
            [(1, 1), (2, 1), (3, 0)])
        errbit.log.assert_called_once()
        self.assertIn('ES is down', logs.output[0])

    @patch('core.common.models.ERRBIT_LOGGER')
    def test_a_failure_of_one_model_or_index_leaves_the_rest_to_drain(self, errbit):
        record(1, 2, app_label='concepts', model_name='gone')  # a model no longer there: it fails every time
        record(3)
        record(7, app_label='mappings', model_name='mapping')

        def fail(ids):
            if ids == [7]:
                raise ValueError('mappings index refused it')
        bulk = Bulk(fail)

        for attempt in (1, 2):  # each run starts over, and still gets past the failing chunk
            with patch(BULK, side_effect=bulk), patch.object(SearchDocumentDelete, 'CHUNK_SIZE', 2), \
                    self.assertLogs('oclapi', 'ERROR') as logs:
                self.assertEqual(
                    SearchDocumentDelete.drain(), {'deleted': 1 if attempt == 1 else 0, 'failed': 3})
            self.assertEqual(len(logs.output), 2)  # each failing chunk

        self.assertEqual(
            list(SearchDocumentDelete.objects.order_by('id').values_list('model_name', 'resource_id', 'attempts')),
            [('gone', 1, 2), ('gone', 2, 2), ('mapping', 7, 2)])
        self.assertEqual(bulk.requests[0][:2], ('concepts', [3]))  # the healthy row behind the failing ones
        self.assertEqual(errbit.log.call_count, 4)
        self.assertIn('mappings index refused it', str(errbit.log.call_args_list[1][0][0]))

    def test_the_task_drains_and_beat_sends_it(self):
        with patch.object(SearchDocumentDelete, 'drain', return_value={'deleted': 1, 'failed': 0}) as drain:
            self.assertEqual(delete_search_documents.run(), {'deleted': 1, 'failed': 0})
        drain.assert_called_once_with()

        self.assertIn('core.common.tasks.delete_search_documents', {
            entry['task'] for entry in app.conf.CELERYBEAT_SCHEDULE.values()})
