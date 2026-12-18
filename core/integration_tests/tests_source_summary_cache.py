import time
from types import SimpleNamespace
from unittest.mock import Mock, patch, PropertyMock

import fakeredis
from django.core.management import call_command
from django.db import transaction
from django.utils import timezone
from elasticsearch_dsl.response import Response

from core.common.constants import ACCESS_TYPE_NONE
from core.common.tasks import index_source_concepts, index_source_mappings, populate_indexes, rebuild_indexes
from core.common.tests import OCLAPITestCase, OCLTestCase
from core.concepts.models import Concept
from core.concepts.search import ConceptFacetedSearch
from core.concepts.tests.factories import ConceptFactory
from core.mappings.models import Mapping
from core.mappings.search import MappingFacetedSearch
from core.mappings.tests.factories import MappingFactory
from core.repos.models import RepoCache
from core.sources.models import Source
from core.sources.tests.factories import OrganizationSourceFactory
from core.tasks.models import Task
from core.users.models import UserProfile
from core.users.tests.factories import UserProfileFactory

CONCEPTS = {
    'retired': 3, 'concept_class': [('Diagnosis', 2)], 'datatype': [('N/A', 2)], 'locale': [('en', 2)],
    'name_type': [], 'contributors': [('ocladmin', 2)]
}
MAPPINGS = {
    'retired': 4, 'map_type': [('SAME-AS', 1)], 'to_concept_source': [], 'from_concept_source': [],
    'contributors': [('ocladmin', 1)]
}


SEARCH_INDEX_COMMAND = 'django_elasticsearch_dsl.management.commands.search_index.Command.handle'
REFILLS = (  # the tasks, and the commands the README lists
    populate_indexes, rebuild_indexes,
    lambda: call_command('search_index', '--populate', '-f', '--parallel'),
    lambda: call_command('search_index', '--rebuild', '-f', '--parallel', '--use-alias'))
SUMMARY_APPS = ('concepts', 'mappings')
OTHER_APPS = ('sources', 'collections', 'orgs', 'users', 'url_registry')


class FakeCache:
    """The cache calls repositories make, as Redis answers them"""
    def __init__(self):
        self.data = {}
        self.timeouts = {}

    def get(self, key, default=None):
        return self.data.get(key, default)

    def set(self, key, value, timeout=None):
        assert timeout
        self.data[key] = value
        self.timeouts[key] = timeout

    def add(self, key, value, timeout=None):
        if key in self.data:
            return False
        self.set(key, value, timeout=timeout)
        return True

    def delete(self, key):
        return self.data.pop(key, None) is not None

    def delete_pattern(self, pattern):
        keys = [key for key in self.data if key.startswith(pattern.rstrip('*'))]
        for key in keys:
            del self.data[key]
        return len(keys)


class DownCache:
    """A cache whose every call fails, or every one of the named calls"""
    def __init__(self, cache=None, calls=None):
        self.cache = cache
        self.calls = calls

    def __getattr__(self, name):
        if self.calls is None or name in self.calls:
            return Mock(side_effect=ConnectionError('cache is down'))
        return getattr(self.cache, name)


class Interrupting:
    """Runs `interruption` once, before the nth call made through any of the wrappers sharing these `calls`"""
    def __init__(self, wrapped, calls, at, interruption):
        self.wrapped, self.calls, self.at, self.interruption = wrapped, calls, at, interruption

    def __getattr__(self, name):
        def call(*args, **kwargs):
            self.calls.append(name)
            if len(self.calls) == self.at:
                self.interruption()
            return getattr(self.wrapped, name)(*args, **kwargs)
        return call


class SummaryCacheMixin:
    def setUp(self):
        super().setUp()
        self.source = OrganizationSourceFactory(mnemonic='MySource')
        self.version = OrganizationSourceFactory(
            mnemonic='MySource', organization=self.source.organization, version='v1', released=True,
            active_concepts=2, active_mappings=1)
        self.cache = FakeCache()
        self.refills = fakeredis.FakeRedis(server=fakeredis.FakeServer())
        for target, kwargs in (
                ('core.common.models.cache', {'new': self.cache}),
                ('core.repos.models.cache', {'new': self.cache}),
                ('core.repos.models.get_redis_connection', {'return_value': self.refills}),
        ):
            patcher = patch(target, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.concepts = self.mock_breakdown('get_concepts_breakdown', CONCEPTS)
        self.mappings = self.mock_breakdown('get_mappings_breakdown', MAPPINGS)

    def mock_breakdown(self, method, value):
        patcher = patch.object(Source, method, side_effect=lambda: dict(value))
        self.addCleanup(patcher.stop)
        return patcher.start()

    @property
    def saved(self):
        return [value for value in self.cache.data.values() if isinstance(value, dict)]

    def settle(self):
        """As if the short wait after a hard delete or a refill had passed"""
        self.cache.data = {
            key: value for key, value in self.cache.data.items()
            if self.cache.timeouts[key] > RepoCache.SETTLE_TIMEOUT}
        self.refills.zremrangebyscore(
            RepoCache.REFILLS_KEY, '-inf', time.time() + RepoCache.SETTLE_TIMEOUT)

    def assert_computed(self, times):
        self.assertEqual((self.concepts.call_count, self.mappings.call_count), (times, times))


class SourceSummaryCacheViewTest(SummaryCacheMixin, OCLAPITestCase):
    def get_summary(self, url=None, user=None):
        headers = {'HTTP_AUTHORIZATION': f'Token {user.get_token()}'} if user else {}
        return self.client.get(f'{url or self.version.uri}summary/?verbose=true', **headers)

    def test_released_version_is_computed_once(self):
        user = UserProfileFactory()
        first = self.get_summary(user=user)
        second = self.get_summary(user=user)

        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.data['concepts'], {'active': 2, **CONCEPTS})
        self.assertEqual(first.data['mappings'], {'active': 1, **MAPPINGS})
        self.assertEqual(second.data, first.data)
        self.assert_computed(1)

    def test_latest_summary_shares_the_saved_one(self):
        self.get_summary()
        response = self.get_summary(url=f'{self.source.uri}latest/')

        self.assertEqual(response.data['id'], 'v1')
        self.assert_computed(1)

    def test_head_and_unreleased_versions_are_not_saved(self):
        self.get_summary(url=self.source.uri)
        self.get_summary(url=self.source.uri)
        self.assert_computed(2)

        Source.objects.filter(id=self.version.id).update(released=False)
        self.get_summary()
        self.get_summary()
        self.assert_computed(4)
        self.assertEqual(self.saved, [])

    def test_contributors_stay_hidden_from_anonymous_whoever_asks_first(self):
        user = UserProfileFactory()
        for requester in (None, user, None):
            data = self.get_summary(user=requester).data
            self.assertEqual('contributors' in data['concepts'], bool(requester))
            self.assertEqual('contributors' in data['mappings'], bool(requester))
        self.assert_computed(1)

    def test_private_version_is_not_served_from_the_saved_summary(self):
        Source.objects.filter(id__in=[self.source.id, self.version.id]).update(public_access=ACCESS_TYPE_NONE)
        owner = UserProfileFactory(is_superuser=True, is_staff=True)
        self.assertEqual(self.get_summary(user=owner).status_code, 200)

        self.assertEqual(self.get_summary(user=UserProfileFactory()).status_code, 403)
        self.assertIn(self.get_summary().status_code, (401, 403))

    def test_edited_fields_and_counts_are_current(self):
        self.get_summary()
        Source.objects.filter(id=self.version.id).update(supported_locales=['fr'])
        self.assertEqual(self.get_summary().data['supported_locales'], ['fr'])
        self.assert_computed(1)

        Source.objects.filter(id=self.version.id).update(active_concepts=9)
        self.assertEqual(self.get_summary().data['concepts']['active'], 9)
        self.assertEqual((self.concepts.call_count, self.mappings.call_count), (2, 1))

    def test_not_saved_while_processing(self):
        with patch.object(Source, 'is_processing', new_callable=PropertyMock, return_value=True):
            self.get_summary()
        self.assertEqual(self.saved, [])
        self.get_summary()
        self.get_summary()
        self.assert_computed(2)

    def test_not_saved_while_its_index_task_runs(self):
        task = Task.objects.create(
            id='index-task', name='core.common.tasks.index_source_concepts', state='STARTED', args=[self.version.id])
        self.get_summary()
        self.get_summary()
        self.assertEqual((self.concepts.call_count, self.mappings.call_count), (2, 1))

        Task.objects.filter(id=task.id).update(state='SUCCESS')
        self.get_summary()
        self.get_summary()
        self.assertEqual(self.concepts.call_count, 3)

    def test_an_abandoned_index_task_does_not_stop_saving(self):
        task = Task.objects.create(
            id='index-task', name='core.common.tasks.index_source_concepts', state='STARTED', args=[self.version.id])
        Task.objects.filter(id=task.id).update(created_at=timezone.now() - timezone.timedelta(days=2))
        self.get_summary()
        self.get_summary()
        self.assert_computed(1)

    def test_not_saved_while_the_search_index_is_refilled(self):
        for task in REFILLS:
            def refill(*_, **__):
                self.get_summary()
                with patch('core.common.tasks.index_concepts'):
                    index_source_concepts(self.version.id)  # warms its summary when it can be saved
            with patch(SEARCH_INDEX_COMMAND, side_effect=refill):
                task()
            self.get_summary()  # what the refill wrote last may not be searchable yet
            self.assertEqual(self.saved, [])
            self.settle()

        self.concepts.reset_mock()
        self.mappings.reset_mock()
        self.get_summary()
        self.get_summary()
        self.assert_computed(1)

    def test_not_saved_while_a_second_refill_still_runs(self):
        task = Task.objects.create(id='refill', name=populate_indexes.name, state='STARTED')
        with patch(SEARCH_INDEX_COMMAND, return_value=None):
            rebuild_indexes()
        self.settle()
        self.get_summary()
        self.version.warm_breakdown('concepts')
        self.assertEqual(self.saved, [])

        Task.objects.filter(id=task.id).update(state='SUCCESS')
        self.get_summary()
        self.assertEqual(len(self.saved), 2)

    def test_a_refill_drops_what_was_saved_before_it(self):
        for task in REFILLS:
            self.get_summary()
            self.assert_computed(1)
            with patch(SEARCH_INDEX_COMMAND, return_value=None):
                task()
            self.get_summary()
            self.assert_computed(2)
            self.settle()
            self.concepts.reset_mock()
            self.mappings.reset_mock()
            self.get_summary()

            self.assert_computed(1)

            self.concepts.reset_mock()
            self.mappings.reset_mock()
            self.cache.data.clear()

    def test_not_saved_while_a_second_command_still_runs(self):
        def finish_another(*_, **__):
            with patch(SEARCH_INDEX_COMMAND, return_value=None):
                call_command('search_index', '--rebuild', '-f', '--use-alias')
            self.settle()
            self.get_summary()
        with patch(SEARCH_INDEX_COMMAND, side_effect=finish_another):
            call_command('search_index', '--populate', '-f')
        self.assertEqual(self.saved, [])

        self.settle()
        self.get_summary()
        self.assertEqual(len(self.saved), 2)

    def test_creating_an_index_keeps_what_is_saved(self):
        self.get_summary()
        with patch(SEARCH_INDEX_COMMAND, return_value=None) as handle:
            call_command('search_index', '--create')
        self.get_summary()

        handle.assert_called_once()
        self.assert_computed(1)

    def reindex_by_command(self, action, *models):
        args = ['--models', *models] if models else []
        with patch(SEARCH_INDEX_COMMAND, return_value=None) as handle:
            call_command('search_index', action, '-f', *args)
        handle.assert_called_once()

    def reindex_by_api(self, task, *apps):
        def run(args, **_):
            task.run(*args)
            return SimpleNamespace(state='SUCCESS', task_id='reindex')
        path = task.__name__.replace('_indexes', '')
        token = UserProfile.objects.get(username='ocladmin').get_token()
        with patch(SEARCH_INDEX_COMMAND, return_value=None) as handle, patch.object(task, 'apply_async', run):
            response = self.client.post(
                f'/indexes/apps/{path}/', {'apps': ','.join(apps)}, HTTP_AUTHORIZATION=f'Token {token}')
        self.assertEqual(response.status_code, 202)
        handle.assert_called_once()

    def assert_reindex_drops_summaries(self, dropped, reindex, *args):
        with self.subTest(args=args):
            self.cache.data.clear()
            self.get_summary()
            self.concepts.reset_mock()
            self.mappings.reset_mock()
            reindex(*args)
            self.get_summary()
            self.assert_computed(1 if dropped else 0)
            Task.objects.all().delete()
            self.settle()

    def test_only_reindexing_concepts_or_mappings_by_command_drops_summaries(self):
        for action in ('--populate', '--rebuild', '--delete'):
            for app in SUMMARY_APPS:
                self.assert_reindex_drops_summaries(True, self.reindex_by_command, action, app)
            for app in OTHER_APPS:
                self.assert_reindex_drops_summaries(False, self.reindex_by_command, action, app)
            self.assert_reindex_drops_summaries(True, self.reindex_by_command, action)
            self.assert_reindex_drops_summaries(True, self.reindex_by_command, action, 'concepts.concept')
            self.assert_reindex_drops_summaries(True, self.reindex_by_command, action, 'sources', 'mappings')
            self.assert_reindex_drops_summaries(False, self.reindex_by_command, action, *OTHER_APPS)

    def test_only_reindexing_concepts_or_mappings_by_api_drops_summaries(self):
        for task in (populate_indexes, rebuild_indexes):
            for app in SUMMARY_APPS:
                self.assert_reindex_drops_summaries(True, self.reindex_by_api, task, app)
            for app in OTHER_APPS:
                self.assert_reindex_drops_summaries(False, self.reindex_by_api, task, app)
            self.assert_reindex_drops_summaries(True, self.reindex_by_api, task)
            self.assert_reindex_drops_summaries(True, self.reindex_by_api, task, 'sources', 'mappings')

    def test_a_command_runs_without_the_cache(self):
        with patch('core.repos.models.cache', DownCache()), \
                patch(SEARCH_INDEX_COMMAND, return_value=None) as handle:
            call_command('search_index', '--populate', '-f')

        handle.assert_called_once()

    def test_a_failed_refill_drops_what_was_saved_too(self):
        self.get_summary()
        with patch(SEARCH_INDEX_COMMAND, side_effect=ValueError), self.assertRaises(ValueError):
            populate_indexes()
        self.get_summary()
        self.settle()
        self.get_summary()
        self.get_summary()

        self.assert_computed(3)

    def test_a_refill_started_while_it_is_computed(self):
        def computed_during_a_refill():
            with patch(SEARCH_INDEX_COMMAND, return_value=None):
                populate_indexes()
            return {**CONCEPTS, 'retired': 99}
        self.concepts.side_effect = computed_during_a_refill
        self.get_summary()
        self.settle()
        self.concepts.side_effect = lambda: dict(CONCEPTS)

        self.assertEqual(self.get_summary().data['concepts']['retired'], CONCEPTS['retired'])

    def test_a_refill_started_while_a_warm_summary_is_computed(self):
        def computed_during_a_refill():
            with patch(SEARCH_INDEX_COMMAND, return_value=None):
                populate_indexes()
            return {**CONCEPTS, 'retired': 99}
        self.concepts.side_effect = computed_during_a_refill
        self.version.warm_breakdown('concepts')
        self.settle()
        self.concepts.side_effect = lambda: dict(CONCEPTS)

        self.assertEqual(self.get_summary().data['concepts']['retired'], CONCEPTS['retired'])

    def test_not_saved_over_a_clear_made_while_it_is_computed(self):
        def computed_during_a_clear():
            self.version.clear_cache()
            return {**CONCEPTS, 'retired': 99}
        self.concepts.side_effect = computed_during_a_clear
        self.assertEqual(self.get_summary().data['concepts']['retired'], 99)

        self.concepts.side_effect = lambda: dict(CONCEPTS)
        self.assertEqual(self.get_summary().data['concepts']['retired'], CONCEPTS['retired'])

    def test_not_saved_over_a_copy_saved_after_a_clear(self):
        def computed_during_an_index_task():
            self.concepts.side_effect = lambda: dict(CONCEPTS)
            with patch('core.common.tasks.index_concepts'):
                index_source_concepts(self.version.id)
            return {**CONCEPTS, 'retired': 99}
        self.concepts.side_effect = computed_during_an_index_task
        self.get_summary()

        self.assertEqual(self.get_summary().data['concepts']['retired'], CONCEPTS['retired'])
        self.assertEqual(self.concepts.call_count, 2)

    def test_no_reader_sees_a_copy_saved_after_a_clear(self):
        save, read = self.cache.set, []

        def save_then_read(key, value, timeout=None):
            if isinstance(value, dict) and not read:
                self.version.clear_cache()
                save(key, value, timeout=timeout)
                read.append(value)
                self.concepts.side_effect = lambda: dict(CONCEPTS)
                read.append(self.get_summary().data['concepts']['retired'])
            else:
                save(key, value, timeout=timeout)
        self.concepts.side_effect = lambda: {**CONCEPTS, 'retired': 99}
        with patch.object(self.cache, 'set', save_then_read):
            self.get_summary()

        self.assertEqual(read[1], CONCEPTS['retired'])

    def test_an_incomplete_breakdown_is_shown_but_not_saved(self):
        def incomplete(source):
            source.has_partial_facets = True
            return {**CONCEPTS, 'retired': 99}
        with patch.object(Source, 'get_concepts_breakdown', incomplete):
            self.assertEqual(self.get_summary().data['concepts']['retired'], 99)

        self.assertEqual(self.get_summary().data['concepts']['retired'], CONCEPTS['retired'])
        self.assertEqual(self.mappings.call_count, 1)

    def test_the_summary_is_answered_without_the_cache(self):
        user = UserProfileFactory()
        for calls in (None, ('get',), ('add',), ('set',), ('get', 'set', 'add')):
            self.cache.data.clear()
            with patch('core.repos.models.cache', DownCache(self.cache, calls)):
                response = self.get_summary(user=user)

                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.data['concepts'], {'active': 2, **CONCEPTS})
                self.assertEqual(response.data['mappings'], {'active': 1, **MAPPINGS})
            self.assertEqual(self.saved, [])

    def test_a_cache_lost_while_it_is_computed(self):
        self.concepts.side_effect = lambda: self.cache.data.clear() or dict(CONCEPTS)
        self.get_summary()
        self.concepts.side_effect = lambda: dict(CONCEPTS)
        self.get_summary()

        self.assertEqual(self.concepts.call_count, 2)

    def test_clearing_the_version_cache_clears_its_summary(self):
        self.get_summary()
        self.version.clear_concepts_cache()
        self.get_summary()
        self.assertEqual((self.concepts.call_count, self.mappings.call_count), (2, 1))

        self.version.clear_cache()
        self.get_summary()
        self.assertEqual((self.concepts.call_count, self.mappings.call_count), (3, 2))

    @patch.object(Source, 'update_children_counts')
    def test_refreshing_the_summary_computes_it_again(self, _):
        self.get_summary()
        admin = UserProfileFactory(is_superuser=True, is_staff=True)
        response = self.client.put(
            f'{self.version.uri}summary/', HTTP_AUTHORIZATION=f'Token {admin.get_token()}')
        self.assertEqual(response.status_code, 202)
        self.get_summary()
        self.assert_computed(2)


class SourceSummaryWarmTest(SummaryCacheMixin, OCLTestCase):
    @patch('core.common.tasks.index_concepts')
    def test_indexing_a_release_saves_its_concepts_summary(self, _):
        self.concepts.side_effect = lambda: {**CONCEPTS, 'retired': 99}
        self.version.warm_breakdown('concepts')
        self.concepts.reset_mock()
        self.concepts.side_effect = lambda: dict(CONCEPTS)
        index_source_concepts(self.version.id)

        self.assertEqual((self.concepts.call_count, self.mappings.call_count), (1, 0))
        self.assertEqual(self.version.concepts_distribution, {'active': 2, **CONCEPTS})
        self.assertEqual(self.concepts.call_count, 1)

    @patch('core.common.tasks.batch_index_with_summary')
    def test_indexing_a_release_saves_its_mappings_summary(self, _):
        index_source_mappings(self.version.id)

        self.assertEqual((self.concepts.call_count, self.mappings.call_count), (0, 1))
        self.assertEqual(self.version.mappings_distribution, {'active': 1, **MAPPINGS})
        self.assertEqual(self.mappings.call_count, 1)

    @patch('core.common.tasks.index_concepts')
    def test_indexing_head_or_an_unreleased_version_saves_nothing(self, _):
        Source.objects.filter(id=self.version.id).update(released=False)
        index_source_concepts(self.source.id)
        index_source_concepts(self.version.id)

        self.assert_computed(0)

    @patch('core.common.tasks.index_concepts')
    def test_indexing_does_not_save_an_incomplete_summary(self, _):
        def incomplete(source):
            source.has_partial_facets = True
            return dict(CONCEPTS)
        with patch.object(Source, 'get_concepts_breakdown', incomplete):
            index_source_concepts(self.version.id)

        self.assertEqual(self.saved, [])

    @patch('core.common.tasks.index_concepts')
    def test_a_failed_save_does_not_fail_the_index_task(self, _):
        self.concepts.side_effect = Exception('search is down')
        index_source_concepts(self.version.id)

        self.assertEqual(self.saved, [])


class OverlappingRefillsTest(SummaryCacheMixin, OCLTestCase):
    """Two refills, with a step of one between every two cache calls of the other"""
    def is_saving(self):
        return bool(self.version.get_breakdown_cache('concepts').get_key())

    def interleave(self, step, interruption):
        """Yields once per cache call of step, with interruption run before it, until step has no more calls"""
        at = 1
        while True:
            self.cache.data.clear()
            self.refills.flushall()
            calls = []
            yield lambda at=at, calls=calls: self.interrupted(step, calls, at, interruption)
            if at > len(calls):
                return
            at += 1

    def interrupted(self, step, calls, at, interruption):
        with patch('core.repos.models.cache', Interrupting(self.cache, calls, at, interruption)), \
                patch('core.repos.models.get_redis_connection',
                      return_value=Interrupting(self.refills, calls, at, interruption)):
            step()
        if at > len(calls):
            interruption()

    def test_one_starts_while_the_other_ends(self):
        for run in self.interleave(lambda: RepoCache.end_index_refill('a'),
                                   lambda: RepoCache.start_index_refill('b')):
            RepoCache.start_index_refill('a')
            run()
            self.settle()
            self.assertFalse(self.is_saving())

            RepoCache.end_index_refill('b')
            self.assertFalse(self.is_saving())
            self.settle()
            self.assertTrue(self.is_saving())

    def test_both_end_at_once(self):
        for run in self.interleave(lambda: RepoCache.end_index_refill('a'),
                                   lambda: RepoCache.end_index_refill('b')):
            RepoCache.start_index_refill('a')
            RepoCache.start_index_refill('b')
            run()
            self.assertFalse(self.is_saving())
            self.settle()
            self.assertTrue(self.is_saving())

    def test_both_start_at_once(self):
        for run in self.interleave(lambda: RepoCache.start_index_refill('a'),
                                   lambda: RepoCache.start_index_refill('b')):
            run()
            RepoCache.end_index_refill('a')
            self.settle()
            self.assertFalse(self.is_saving())

            RepoCache.end_index_refill('b')
            self.settle()
            self.assertTrue(self.is_saving())

    def test_a_key_read_while_a_refill_starts_is_dropped_by_it(self):
        keys = []
        repo_cache = self.version.get_breakdown_cache('concepts')
        for run in self.interleave(lambda: keys.append(repo_cache.get_key()),
                                   lambda: RepoCache.start_index_refill('a')):
            keys.clear()
            run()
            self.settle()
            RepoCache.end_index_refill('a')
            self.settle()

            self.assertNotIn(repo_cache.get_key(), keys)

    def test_an_entry_lost_midway_is_kept_again_at_the_end(self):
        RepoCache.start_index_refill('a')
        self.refills.flushall()
        RepoCache.end_index_refill('a')

        self.assertFalse(self.is_saving())

    def test_a_refill_that_never_ended_is_given_up_on(self):
        RepoCache.start_index_refill('a')
        with patch('core.repos.models.time') as clock:
            clock.time.return_value = time.time() + RepoCache.REFILL_TIMEOUT + 1
            self.assertTrue(self.is_saving())

    def test_without_redis(self):
        with patch('core.repos.models.get_redis_connection', side_effect=ConnectionError):
            RepoCache.start_index_refill('a')
            self.assertFalse(self.is_saving())
            RepoCache.end_index_refill('a')


class SourceSummaryHardDeleteTest(SummaryCacheMixin, OCLTestCase):
    def setUp(self):
        super().setUp()
        self.concept = ConceptFactory(parent=self.source, retired=True)
        self.concept.get_latest_version().sources.add(self.version)
        self.mapping = MappingFactory(parent=self.source, retired=True)
        self.mapping.get_latest_version().sources.add(self.version)
        # the real counts, as a delete recounts them and drops the summary at once when they change
        Source.objects.filter(id=self.version.id).update(active_concepts=0, active_mappings=0)
        self.read()
        self.assert_computed(1)

    def read(self):
        version = Source.objects.get(id=self.version.id)
        return version.concepts_distribution, version.mappings_distribution

    def delete(self, deletable):
        with self.captureOnCommitCallbacks(execute=True):
            deletable.delete()

    def test_deleting_a_retired_concept_drops_the_summary_of_its_releases(self):
        self.delete(Concept.objects.get(id=self.concept.id))
        self.read()
        self.assertEqual((self.concepts.call_count, self.mappings.call_count), (2, 1))

        self.settle()
        self.read()
        self.read()
        self.assertEqual((self.concepts.call_count, self.mappings.call_count), (3, 1))

    def test_deleting_a_retired_mapping_drops_the_summary_of_its_releases(self):
        self.delete(Mapping.objects.get(id=self.mapping.id))
        self.read()

        self.assertEqual((self.concepts.call_count, self.mappings.call_count), (1, 2))

    def test_deleting_a_queryset_drops_it_once(self):
        queryset = Concept.objects.filter(versioned_object_id=self.concept.id)
        with patch.object(RepoCache, 'forget', autospec=True, side_effect=RepoCache.forget) as forget:
            self.delete(queryset)
        self.read()

        self.assertEqual(forget.call_count, 1)
        self.assertEqual(self.concepts.call_count, 2)

    def test_a_delete_retried_after_a_rollback_drops_it(self):
        for deletable in (
                Concept.objects.filter(versioned_object_id=self.concept.id), Concept.objects.get(id=self.concept.id)):
            with self.subTest(type(deletable).__name__), transaction.atomic():
                self.cache.data.clear()
                self.read()
                self.concepts.reset_mock()
                with self.captureOnCommitCallbacks(execute=True):
                    with self.assertRaises(ValueError), transaction.atomic():
                        deletable.delete()
                        raise ValueError
                    if isinstance(deletable, Concept):
                        deletable.pk = self.concept.id  # as before the delete
                    deletable.delete()
                self.read()

                self.assertEqual(self.concepts.call_count, 1)
                transaction.set_rollback(True)

    def test_a_delete_undone_drops_nothing(self):
        before = dict(self.cache.data)
        with self.captureOnCommitCallbacks(execute=True), self.assertRaises(ValueError), transaction.atomic():
            Concept.objects.get(id=self.concept.id).delete()
            raise ValueError

        self.assertEqual(self.cache.data, before)

    def test_not_dropped_before_the_delete_is_committed(self):
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            Concept.objects.get(id=self.concept.id).delete()
            self.read()
        self.assert_computed(1)

        for callback in callbacks:
            callback()
        self.read()
        self.assertEqual(self.concepts.call_count, 2)

    def test_one_saved_between_the_recount_and_the_commit_is_dropped(self):
        concept = ConceptFactory(parent=self.source)
        concept.get_latest_version().sources.add(self.version)
        Source.objects.filter(id=self.version.id).update(active_concepts=1)
        with self.captureOnCommitCallbacks(execute=True):
            Concept.objects.get(id=concept.id).delete()
            self.version.refresh_from_db()
            self.assertEqual(self.version.active_concepts, 0)
            self.read()
            self.assertEqual(self.concepts.call_count, 2)
        self.settle()
        self.read()

        self.assertEqual(self.concepts.call_count, 3)

    def test_not_saved_until_the_delete_is_searchable(self):
        self.delete(Concept.objects.get(id=self.concept.id))
        self.version.warm_breakdown('concepts')
        self.assertEqual(self.concepts.call_count, 1)

        self.read()
        self.read()
        self.assertEqual(self.concepts.call_count, 3)

    def test_a_clear_does_not_end_the_wait_after_a_delete(self):
        self.delete(Concept.objects.get(id=self.concept.id))
        self.version.clear_cache()
        self.read()
        self.read()

        self.assertEqual(self.concepts.call_count, 3)

    def test_a_summary_computed_during_the_delete_is_not_served_after_it(self):
        self.version.clear_cache()

        def computed_during_the_delete():
            self.concepts.side_effect = lambda: dict(CONCEPTS)
            self.delete(Concept.objects.get(id=self.concept.id))
            return {**CONCEPTS, 'retired': 99}
        self.concepts.side_effect = computed_during_the_delete
        self.read()
        self.settle()

        self.assertEqual(self.read()[0]['retired'], CONCEPTS['retired'])

    def test_deleting_a_member_of_head_alone_or_of_an_unreleased_version_drops_nothing(self):
        unreleased = OrganizationSourceFactory(
            mnemonic='MySource', organization=self.source.organization, version='v2', released=False)
        concept = ConceptFactory(parent=self.source)
        concept.get_latest_version().sources.add(unreleased)
        before = dict(self.cache.data)
        self.delete(Concept.objects.get(id=concept.id))

        self.assertEqual(self.cache.data, before)

    def test_a_delete_succeeds_without_the_cache(self):
        with patch('core.repos.models.cache', DownCache()):
            self.delete(Concept.objects.get(id=self.concept.id))

        self.assertFalse(Concept.objects.filter(id=self.concept.id).exists())


class PartialFacetsTest(OCLTestCase):
    def get_facets(self, **shards):
        source = OrganizationSourceFactory()
        response = Response(ConceptFacetedSearch()._s, {  # pylint: disable=protected-access
            '_shards': {'total': 2, 'successful': 2, **shards}, 'timed_out': shards.get('timed_out', False),
            'hits': {'hits': []}, 'facets': {'conceptClass': []}})
        with patch.object(ConceptFacetedSearch, 'execute', return_value=response):
            source.get_concept_facets(only=('conceptClass',))
        return source

    def test_an_answer_from_every_shard_is_complete(self):
        self.assertFalse(self.get_facets().has_partial_facets)

    def test_an_answer_missing_a_shard_is_partial(self):
        self.assertTrue(self.get_facets(successful=1).has_partial_facets)

    def test_an_answer_that_timed_out_is_partial(self):
        self.assertTrue(self.get_facets(timed_out=True).has_partial_facets)


class FacetedSearchOnlyTest(OCLTestCase):
    """The search behind a summary asks for its own breakdowns, over only the repository's documents"""
    FILTERS = {'source': 'CIEL', 'owner': 'CIEL', 'ownerType': 'Organization', 'retired': False}

    def test_only(self):
        search = ConceptFacetedSearch(query='', filters=self.FILTERS, only=('conceptClass', 'locale'))
        body = search._s.to_dict()  # pylint: disable=protected-access

        self.assertEqual(body['size'], 0)
        self.assertFalse(body['track_total_hits'])
        self.assertEqual(list(body['aggs']), ['_filter_conceptClass', '_filter_locale'])
        self.assertEqual(body['aggs']['_filter_locale']['filter'], {'match_all': {}})
        self.assertEqual(
            body['aggs']['_filter_locale']['aggs'], {'locale': {'terms': {'field': 'locale', 'size': 100}}})
        self.assertEqual(len(body['query']['bool']['filter']), 4)
        self.assertNotIn('post_filter', body)
        self.assertNotIn('highlight', body)
        self.assertEqual(list(search.facets), ['conceptClass', 'locale'])

    def test_only_refuses_a_facet_it_also_filters_on(self):
        with self.assertRaises(ValueError):
            MappingFacetedSearch(query='', filters={'mapType': 'SAME-AS'}, only=('mapType',))

    def test_without_only_every_facet_is_asked_for(self):
        body = MappingFacetedSearch(query='', filters=self.FILTERS)._s.to_dict()  # pylint: disable=protected-access

        self.assertEqual(len(body['aggs']), len(MappingFacetedSearch.facets))
        self.assertIn('post_filter', body)
        self.assertNotIn('size', body)
