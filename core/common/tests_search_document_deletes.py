from celery.exceptions import Retry
from django.db import transaction, IntegrityError
from django.db.models import Q
from django.test import override_settings
from elasticsearch.helpers import BulkIndexError
from mock import patch, Mock, call

from core.common.models import SearchDocumentDeletes, CelerySignalProcessor
from core.common.tasks import delete_search_documents
from core.common.tests import OCLTestCase
from core.concepts.models import Concept
from core.concepts.tests.factories import ConceptFactory
from core.mappings.models import Mapping
from core.mappings.tests.factories import MappingFactory
from core.side_effects import refusing_side_effects

# signals on, as deployed: the search documents of deleted rows go, but nothing indexes what's saved
DEPLOYED = {'TEST_MODE': False, 'ES_SYNC': False, 'ELASTICSEARCH_DSL_AUTOSYNC': True}


def flush_hooks(callbacks):
    return [callback for callback in callbacks if callback.__qualname__.startswith('SearchDocumentDeletes.')]


def rows_of(resources):
    """The rows deleting these takes: each one and its versions"""
    ids = [resource.id for resource in resources]
    return sorted(type(resources[0]).objects.filter(
        Q(id__in=ids) | Q(versioned_object_id__in=ids)).values_list('id', flat=True))


class SearchDocumentDeletesTest(OCLTestCase):
    def setUp(self):
        super().setUp()
        SearchDocumentDeletes._local.states = {}  # pylint: disable=protected-access

    @patch('core.common.tasks.delete_search_documents.apply_async')
    def test_documents_go_once_the_delete_commits_one_task_a_model(self, apply_async):
        concepts = [ConceptFactory(), ConceptFactory()]
        mapping = MappingFactory()
        concept_ids, mapping_ids = rows_of(concepts), rows_of([mapping])

        with override_settings(**DEPLOYED), self.captureOnCommitCallbacks(execute=True) as callbacks:
            Concept.objects.filter(id__in=[c.id for c in concepts]).delete()
            Mapping.objects.filter(id=mapping.id).delete()
            apply_async.assert_not_called()  # the rows are only gone for this transaction until it commits

        self.assertEqual(len(flush_hooks(callbacks)), 1)  # one for the transaction, not one a row
        self.assertCountEqual(apply_async.call_args_list, [
            call(('concepts', 'concept', concept_ids), queue='indexing'),
            call(('mappings', 'mapping', mapping_ids), queue='indexing'),
        ])

    @patch('core.common.tasks.delete_search_documents.apply_async')
    def test_ids_go_in_chunks(self, apply_async):
        concepts = [ConceptFactory() for _ in range(3)]
        concept_ids = rows_of(concepts)

        with override_settings(**DEPLOYED), patch.object(SearchDocumentDeletes, 'CHUNK_SIZE', 2), \
                self.captureOnCommitCallbacks(execute=True):
            Concept.objects.filter(id__in=[c.id for c in concepts]).delete()

        chunks = [args[2] for (args, ), _ in apply_async.call_args_list]
        self.assertTrue(all(len(chunk) <= 2 for chunk in chunks))
        self.assertEqual(sorted(_id for chunk in chunks for _id in chunk), concept_ids)

    @patch('core.common.tasks.delete_search_documents.apply_async')
    def test_a_rolled_back_delete_keeps_its_documents(self, apply_async):
        kept, deleted = ConceptFactory(), ConceptFactory()
        deleted_rows = rows_of([deleted])

        with override_settings(**DEPLOYED):
            with self.captureOnCommitCallbacks(execute=True):
                with self.assertRaises(IntegrityError), transaction.atomic():
                    Concept.objects.filter(id=kept.id).delete()
                    raise IntegrityError()
            apply_async.assert_not_called()

            # a later transaction's flush takes the rolled back ids along, and the task leaves them be
            with self.captureOnCommitCallbacks(execute=True):
                Concept.objects.filter(id=deleted.id).delete()
        apply_async.assert_called_once()
        self.assertIn(kept.id, apply_async.call_args[0][0][2])

        deleted_ids = []

        def bulk_delete(doc, actions, **kwargs):  # pylint: disable=unused-argument
            deleted_ids.extend(action['_id'] for action in actions)

        with patch('core.common.models.BatchIndexRun.bulk', side_effect=bulk_delete) as bulk:
            SearchDocumentDeletes.delete(*apply_async.call_args[0][0])
        self.assertEqual(sorted(deleted_ids), deleted_rows)
        self.assertEqual(bulk.call_args.args[0]._index._name, 'concepts')  # pylint: disable=protected-access
        self.assertEqual(bulk.call_args.kwargs, {'parallel': False, 'refresh': True})

    @patch('core.common.tasks.delete_search_documents.apply_async')
    def test_nothing_goes_while_indexing_is_off_or_side_effects_are_refused(self, apply_async):
        concept, other = ConceptFactory(), ConceptFactory()

        with override_settings(**{**DEPLOYED, 'ELASTICSEARCH_DSL_AUTOSYNC': False}), \
                self.captureOnCommitCallbacks(execute=True) as callbacks:
            Concept.objects.filter(id=concept.id).delete()
        self.assertEqual(flush_hooks(callbacks), [])

        with override_settings(**DEPLOYED), refusing_side_effects():
            CelerySignalProcessor(Mock()).handle_delete(Concept, other)
        self.assertEqual(SearchDocumentDeletes.get_state('default')['ids'], {})
        apply_async.assert_not_called()

    def test_delete_skips_documents_es_never_had(self):
        missing = {'delete': {'_id': 1, 'status': 404, 'result': 'not_found'}}
        failed = {'delete': {'_id': 2, 'status': 500, 'error': {'type': 'x', 'reason': 'y'}}}

        bulk = 'core.common.models.BatchIndexRun.bulk'
        with patch(bulk, side_effect=BulkIndexError('1 failed', [missing])):
            SearchDocumentDeletes.delete('concepts', 'concept', [-1, -2])

        with patch(bulk, side_effect=BulkIndexError('2 failed', [missing, failed])), \
                self.assertRaises(BulkIndexError) as raised:
            SearchDocumentDeletes.delete('concepts', 'concept', [-1, -2])
        self.assertEqual(raised.exception.errors, [failed])

    @patch('core.common.models.ERRBIT_LOGGER')
    def test_a_chunk_that_cant_be_queued_is_deleted_at_once_or_reported(self, errbit):
        with patch('core.common.tasks.delete_search_documents.apply_async', side_effect=ConnectionError), \
                patch.object(SearchDocumentDeletes, 'delete') as delete:
            SearchDocumentDeletes.get_state('default')['ids'] = {('concepts', 'concept'): {3, 1}}
            SearchDocumentDeletes.flush('default')
            delete.assert_called_once_with('concepts', 'concept', [1, 3])
            errbit.log.assert_not_called()

            delete.side_effect = ConnectionError('ES is down')
            SearchDocumentDeletes.get_state('default')['ids'] = {('concepts', 'concept'): {1}}
            with self.assertLogs('oclapi', 'ERROR') as logs:
                SearchDocumentDeletes.flush('default')

        errbit.log.assert_called_once()
        self.assertIn('concepts.concept', logs.output[0])
        self.assertIn('[1]', logs.output[0])
        self.assertEqual(SearchDocumentDeletes.get_state('default'), {'ids': {}, 'hooks': None})

    @patch('core.common.models.ERRBIT_LOGGER')
    def test_the_task_retries_then_reports(self, errbit):
        """Each failure is retried (Celery's autoretry); the last one goes to Errbit with the ids"""
        max_retries = delete_search_documents.max_retries
        self.assertEqual((delete_search_documents.autoretry_for[0], max_retries), (Exception, 5))
        with patch.object(SearchDocumentDeletes, 'delete', side_effect=ConnectionError('ES is down')) as delete, \
                patch.object(delete_search_documents, 'retry', side_effect=Retry()) as retry:
            for retries in range(max_retries + 1):
                delete_search_documents.push_request(retries=retries)
                try:
                    with self.assertRaises(Retry):
                        delete_search_documents.run('concepts', 'concept', [1])
                finally:
                    delete_search_documents.pop_request()
                self.assertEqual(errbit.log.call_count, int(retries == max_retries))

        self.assertEqual(delete.call_count, max_retries + 1)
        self.assertEqual(retry.call_count, max_retries + 1)
        self.assertIn('[1]', str(errbit.log.call_args[0][0]))

    @patch('core.common.models.ERRBIT_LOGGER')
    def test_the_task_deletes(self, errbit):
        with patch.object(SearchDocumentDeletes, 'delete') as delete:
            delete_search_documents.run('concepts', 'concept', [1])

        delete.assert_called_once_with('concepts', 'concept', [1])
        errbit.log.assert_not_called()
