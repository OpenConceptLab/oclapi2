import time

from django.core.cache import cache, caches
from django.core.cache.backends.locmem import LocMemCache
from django.test import SimpleTestCase, override_settings
from django_redis.cache import RedisCache as DjangoRedisCache
from elastic_transport import Transport, NodeConfig
from mock import patch, Mock

import core.settings
from core.common.cache import RedisCache, RefusingWrites
from core.common.models import BatchIndexRun, CelerySignalProcessor
from core.common.tasks import delete_s3_objects, delete_organization, handle_save, handle_m2m_changed
from core.concepts.documents import ConceptDocument
from core.side_effects import SideEffectRefused, refusing_side_effects, refuse, is_search_read, \
    RefusingTransport, DeadlineExceeded


class SideEffectGuardTest(SimpleTestCase):
    def test_nothing_is_refused_outside_the_guard(self):
        self.assertFalse(refuse('task', 'x'))

    def test_refused_in_tests_by_raising(self):
        with refusing_side_effects(), self.assertRaisesMessage(SideEffectRefused, 'task x'):
            refuse('task', 'x')

    @override_settings(TEST_MODE=False)
    def test_refused_in_production_by_skipping_with_an_error_logged(self):
        with refusing_side_effects(), self.assertLogs('core.side_effects', 'ERROR') as logs:
            self.assertTrue(refuse('task', 'x'))
        self.assertIn('task x', logs.output[0])

    def test_the_guard_ends_with_its_block_even_on_error(self):
        with self.assertRaises(ValueError), refusing_side_effects():
            raise ValueError()
        self.assertFalse(refuse('task', 'x'))


class TaskGuardTest(SimpleTestCase):
    def test_a_task_is_not_queued(self):
        with patch('celery.app.task.Task.apply_async') as send, refusing_side_effects(), \
                self.assertRaises(SideEffectRefused):
            delete_s3_objects.apply_async(('a/',), queue='default')
        send.assert_not_called()

    @override_settings(TEST_MODE=False)
    def test_a_task_is_skipped_in_production(self):
        with patch('celery.app.task.Task.apply_async') as send, refusing_side_effects(), \
                self.assertLogs('core.side_effects', 'ERROR'):
            self.assertIsNone(delete_s3_objects.apply_async(('a/',), queue='default'))
        send.assert_not_called()

    def test_a_once_task_takes_no_lock(self):
        with patch('celery_once.tasks.QueueOnce.apply_async') as send, refusing_side_effects(), \
                self.assertRaises(SideEffectRefused):
            delete_organization.apply_async(('a',))
        send.assert_not_called()

    def test_a_task_is_queued_outside_the_guard(self):
        with patch('celery.app.task.Task.apply_async') as send:
            delete_s3_objects.apply_async(('a/',), queue='default')
        send.assert_called_once()


class BulkIndexGuardTest(SimpleTestCase):
    """Writes sent from worker threads, which don't see the guard, are refused before they're dispatched"""

    def test_a_bulk_index_is_refused_before_its_threads_start(self):
        with patch('core.common.models.parallel_bulk') as parallel, \
                patch('core.common.models.streaming_bulk') as stream, refusing_side_effects():
            for parallel_run in (True, False):
                with self.assertRaises(SideEffectRefused):
                    BatchIndexRun.bulk(ConceptDocument, iter([]), parallel=parallel_run)
        parallel.assert_not_called()
        stream.assert_not_called()

    def test_a_bulk_index_runs_outside_the_guard_for_a_document_class_or_instance(self):
        with patch('core.common.models.parallel_bulk', return_value=[]) as parallel:
            for doc in (ConceptDocument, ConceptDocument()):
                BatchIndexRun.bulk(doc, iter([]), parallel=True)
        self.assertEqual(parallel.call_count, 2)

    @override_settings(TEST_MODE=False)
    def test_a_bulk_index_is_skipped_in_production(self):
        with patch('core.common.models.parallel_bulk') as parallel, refusing_side_effects(), \
                self.assertLogs('core.side_effects', 'ERROR'):
            BatchIndexRun.bulk(ConceptDocument, iter([]), parallel=True)
        parallel.assert_not_called()

    def test_a_save_or_delete_is_not_indexed(self):
        with patch('core.common.tasks.registry') as registry, refusing_side_effects():
            for task, args in ((handle_save, ('concepts', 'concept', 1)),
                               (handle_m2m_changed, ('concepts', 'concept', 1, 'pre_clear'))):
                with patch('django.apps.apps.get_model') as get_model, self.assertRaises(SideEffectRefused):
                    get_model.return_value.objects.filter.return_value.first.return_value = object()
                    task(*args)
        registry.update.assert_not_called()
        registry.delete_related.assert_not_called()

    @override_settings(TEST_MODE=False, ES_SYNC=True)
    def test_the_signal_processor_skips_quietly_while_refusing(self):
        """What's saved under the guard is rolled back: no index task per saved row, and no error logged for each"""
        class Indexed:  # pylint: disable=too-few-public-methods
            app_name, model_name, id, should_index = 'concepts', 'concept', 1, True

        processor = CelerySignalProcessor(Mock())
        with patch('core.common.models.registry') as registry, \
                patch('core.common.models.handle_save') as save_task, \
                patch('core.common.models.handle_m2m_changed') as m2m_task, \
                patch('core.common.models.on_commit_reaching_write') as on_commit, \
                patch('core.side_effects.logger') as logger:
            registry.get_models.return_value = {Indexed}
            with refusing_side_effects():
                processor.handle_save(None, Indexed())
                processor.handle_m2m_changed(None, Indexed(), 'post_add')
            for called in (save_task.apply_async, m2m_task.apply_async, on_commit, logger.error):
                called.assert_not_called()
            processor.handle_m2m_changed(None, Indexed(), 'post_add')  # outside the guard: queued once committed
            on_commit.assert_called_once()
            on_commit.call_args[0][1]()
        m2m_task.apply_async.assert_called_once()


class RefusingLocMemCache(RefusingWrites, LocMemCache):
    """The test cache a request-time evaluation's tests use, as the test runner's own doesn't keep anything"""


REFUSING_LOCMEM = {'default': {'BACKEND': 'core.common.tests_side_effects.RefusingLocMemCache'}}


class CacheGuardTest(SimpleTestCase):
    def test_the_test_runners_own_cache_refuses_writes_too(self):
        self.assertIsInstance(caches['default'], RefusingWrites)
        with refusing_side_effects(), self.assertRaises(SideEffectRefused):
            cache.set('side-effects-test', 1)

    def test_the_deployed_cache_refuses_writes(self):
        self.assertEqual(core.settings.CACHES['default']['BACKEND'], 'core.common.cache.RedisCache')
        self.assertTrue(issubclass(RedisCache, RefusingWrites))
        redis_cache = RedisCache('redis://localhost:6379/0', {})
        with patch.object(DjangoRedisCache, 'set') as redis_set, patch.object(DjangoRedisCache, 'get') as redis_get:
            redis_cache.set('k', 1)
            with refusing_side_effects():
                redis_cache.get('k')
                with self.assertRaises(SideEffectRefused):
                    redis_cache.set('k', 2)
        redis_set.assert_called_once_with('k', 1)
        redis_get.assert_called_once_with('k')

    @override_settings(CACHES=REFUSING_LOCMEM)
    def test_writes_are_refused_and_reads_are_not(self):
        cache.set('side-effects-test', 'before')
        with refusing_side_effects():
            self.assertEqual(cache.get('side-effects-test'), 'before')
            for write in (
                    lambda: cache.set('side-effects-test', 'during'), lambda: cache.add('side-effects-new', 1),
                    lambda: cache.delete('side-effects-test'), lambda: cache.set_many({'side-effects-test': 1}),
                    lambda: cache.get_or_set('side-effects-new', 1), lambda: cache.incr('side-effects-test'),
                    cache.clear):
                with self.assertRaises(SideEffectRefused):
                    write()
        self.assertEqual(cache.get('side-effects-test'), 'before')
        self.assertIsNone(cache.get('side-effects-new'))
        cache.clear()

    @override_settings(CACHES=REFUSING_LOCMEM, TEST_MODE=False)
    def test_writes_are_skipped_in_production(self):
        with refusing_side_effects(), self.assertLogs('core.side_effects', 'ERROR'):
            self.assertIsNone(cache.set('side-effects-production', 'during'))
        self.assertIsNone(cache.get('side-effects-production'))


class SearchGuardTest(SimpleTestCase):
    def test_reads(self):
        for method, target in (
                ('GET', '/concepts/_doc/1'), ('HEAD', '/concepts'), ('POST', '/concepts/_search?size=10'),
                ('POST', '/concepts/_count'), ('POST', '/_msearch'), ('POST', '/_mget'), ('POST', '/_search/scroll'),
                ('DELETE', '/_search/scroll'), ('POST', '/_all/_search'), ('POST', '/_all/_count')):
            self.assertTrue(is_search_read(method, target), (method, target))

    def test_writes(self):
        for method, target in (
                ('PUT', '/concepts/_doc/1'), ('POST', '/concepts/_doc'), ('POST', '/_bulk'),
                ('POST', '/concepts/_update/1'), ('POST', '/concepts/_update_by_query'),
                ('POST', '/concepts/_delete_by_query'), ('DELETE', '/concepts/_doc/1'), ('POST', '/concepts/_refresh'),
                ('PUT', '/concepts'), ('DELETE', '/concepts'), ('POST', '/concepts/_search_not_really'),
                # a document whose id looks like a read's endpoint
                ('POST', '/concepts/_update/_count'), ('POST', '/concepts/_doc/_search'),
                ('PUT', '/concepts/_doc/_mget'), ('DELETE', '/concepts/_doc/_search')):
            self.assertFalse(is_search_read(method, target), (method, target))

    def test_the_client_refuses_writes_only(self):
        transport = RefusingTransport([NodeConfig('http', 'localhost', 9200)])
        with patch.object(Transport, 'perform_request', return_value='answer') as send:
            with refusing_side_effects():
                self.assertEqual(transport.perform_request('POST', '/concepts/_search', body={}), 'answer')
                with self.assertRaises(SideEffectRefused):
                    transport.perform_request('POST', '/_bulk', body=[])
            self.assertEqual(transport.perform_request('POST', '/_bulk', body=[]), 'answer')
        self.assertEqual(send.call_count, 2)

    @override_settings(TEST_MODE=False)
    def test_writes_raise_in_production_too(self):
        transport = RefusingTransport([NodeConfig('http', 'localhost', 9200)])
        with patch.object(Transport, 'perform_request') as send, refusing_side_effects(), \
                self.assertLogs('core.side_effects', 'ERROR'), self.assertRaises(SideEffectRefused):
            transport.perform_request('POST', '/_bulk', body=[])
        send.assert_not_called()

    def test_a_read_gets_the_time_left_and_no_retries(self):
        transport = RefusingTransport([NodeConfig('http', 'localhost', 9200)])
        deadline = time.monotonic() + 5
        with patch.object(Transport, 'perform_request', return_value=Mock(body={'timed_out': False})) as send:
            with refusing_side_effects(lambda: deadline):
                transport.perform_request('POST', '/concepts/_search?size=1', body={}, request_timeout=300)
                transport.perform_request('POST', '/concepts/_count', body={})
            transport.perform_request('POST', '/concepts/_search', body={}, request_timeout=300)
        search, count, outside = send.call_args_list
        self.assertRegex(search.args[1], r'^/concepts/_search\?size=1&timeout=\d+ms$')
        self.assertLessEqual(search.kwargs['request_timeout'], 5)
        self.assertEqual((search.kwargs['max_retries'], search.kwargs['retry_on_timeout']), (0, False))
        self.assertEqual(count.args[1], '/concepts/_count')
        self.assertLessEqual(count.kwargs['request_timeout'], 5)
        self.assertEqual(outside.args[1], '/concepts/_search')
        self.assertEqual(outside.kwargs, {'body': {}, 'request_timeout': 300})

    def test_a_search_of_every_index_is_a_search_too(self):
        transport = RefusingTransport([NodeConfig('http', 'localhost', 9200)])
        with patch.object(Transport, 'perform_request', return_value=Mock(body={'timed_out': False})) as send, \
                refusing_side_effects(lambda: time.monotonic() + 5):
            transport.perform_request('POST', '/_all/_search', body={})
        self.assertRegex(send.call_args.args[1], r'^/_all/_search\?timeout=\d+ms$')

    def test_a_read_with_no_time_left_or_that_timed_out_raises(self):
        transport = RefusingTransport([NodeConfig('http', 'localhost', 9200)])
        with patch.object(Transport, 'perform_request', return_value=Mock(body={'timed_out': True})) as send:
            with refusing_side_effects(lambda: time.monotonic() - 1), self.assertRaises(DeadlineExceeded):
                transport.perform_request('POST', '/concepts/_search', body={})
            send.assert_not_called()
            with refusing_side_effects(lambda: time.monotonic() + 5), self.assertRaises(DeadlineExceeded):
                transport.perform_request('POST', '/concepts/_search', body={})

    def test_the_search_client_uses_it(self):
        from elasticsearch_dsl.connections import connections
        self.assertIsInstance(connections.get_connection().transport, RefusingTransport)
