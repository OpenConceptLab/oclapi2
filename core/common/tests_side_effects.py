from django.core.cache import cache
from django.core.cache.backends.locmem import LocMemCache
from django.test import SimpleTestCase, override_settings
from django_redis.cache import RedisCache as DjangoRedisCache
from elastic_transport import Transport, NodeConfig
from mock import patch

import core.settings
from core.common.cache import RedisCache, RefusingWrites
from core.common.tasks import delete_s3_objects, delete_organization
from core.side_effects import SideEffectRefused, refusing_side_effects, refuse, is_search_read, \
    RefusingTransport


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


class RefusingLocMemCache(RefusingWrites, LocMemCache):
    """The test cache a request-time evaluation's tests use, as the test runner's own doesn't keep anything"""


REFUSING_LOCMEM = {'default': {'BACKEND': 'core.common.tests_side_effects.RefusingLocMemCache'}}


class CacheGuardTest(SimpleTestCase):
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
                    lambda: cache.clear()):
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
                ('DELETE', '/_search/scroll'), ('POST', '/concepts/_explain/1'), ('POST', '/concepts/_field_caps')):
            self.assertTrue(is_search_read(method, target), (method, target))

    def test_writes(self):
        for method, target in (
                ('PUT', '/concepts/_doc/1'), ('POST', '/concepts/_doc'), ('POST', '/_bulk'),
                ('POST', '/concepts/_update/1'), ('POST', '/concepts/_update_by_query'),
                ('POST', '/concepts/_delete_by_query'), ('DELETE', '/concepts/_doc/1'), ('POST', '/concepts/_refresh'),
                ('PUT', '/concepts'), ('DELETE', '/concepts'), ('POST', '/concepts/_search_not_really')):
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

    def test_the_search_client_uses_it(self):
        from elasticsearch_dsl.connections import connections
        self.assertIsInstance(connections.get_connection().transport, RefusingTransport)
