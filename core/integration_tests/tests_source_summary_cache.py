from unittest.mock import patch, PropertyMock

from django.utils import timezone
from elasticsearch_dsl.response import Response

from core.common.constants import ACCESS_TYPE_NONE
from core.common.tasks import index_source_concepts, index_source_mappings
from core.common.tests import OCLAPITestCase, OCLTestCase
from core.concepts.search import ConceptFacetedSearch
from core.mappings.search import MappingFacetedSearch
from core.sources.models import Source
from core.sources.tests.factories import OrganizationSourceFactory
from core.tasks.models import Task
from core.users.tests.factories import UserProfileFactory

CONCEPTS = {
    'retired': 3, 'concept_class': [('Diagnosis', 2)], 'datatype': [('N/A', 2)], 'locale': [('en', 2)],
    'name_type': [], 'contributors': [('ocladmin', 2)]
}
MAPPINGS = {
    'retired': 4, 'map_type': [('SAME-AS', 1)], 'to_concept_source': [], 'from_concept_source': [],
    'contributors': [('ocladmin', 1)]
}


class FakeCache:
    """The cache calls repositories make, as Redis answers them"""
    def __init__(self):
        self.data = {}

    def get(self, key, default=None):
        return self.data.get(key, default)

    def set(self, key, value, timeout=None):
        assert timeout
        self.data[key] = value

    def delete(self, key):
        return self.data.pop(key, None) is not None

    def delete_pattern(self, pattern):
        keys = [key for key in self.data if key.startswith(pattern.rstrip('*'))]
        for key in keys:
            del self.data[key]
        return len(keys)


class SummaryCacheMixin:
    def setUp(self):
        super().setUp()
        self.source = OrganizationSourceFactory(mnemonic='MySource')
        self.version = OrganizationSourceFactory(
            mnemonic='MySource', organization=self.source.organization, version='v1', released=True,
            active_concepts=2, active_mappings=1)
        self.cache = FakeCache()
        for target, kwargs in (
                ('core.common.models.cache', {'new': self.cache}),
                ('core.sources.models.cache', {'new': self.cache}),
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
        self.assertEqual(self.cache.data, {})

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
        self.assertEqual(self.cache.data, {})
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
        for name in ('populate_indexes', 'rebuild_indexes'):
            task = Task.objects.create(id=name, name=f'core.common.tasks.{name}', state='STARTED')
            self.get_summary()
            self.assertEqual(self.cache.data, {})

            Task.objects.filter(id=task.id).update(state='SUCCESS')
        self.get_summary()
        self.get_summary()
        self.assert_computed(3)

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

    def test_a_clear_just_before_saving_removes_the_saved_copy(self):
        key, save = self.version.get_breakdown_cache_key('concepts'), self.cache.set

        def clear_then_save(saved_key, value, timeout=None):
            if saved_key == key:
                self.version.clear_cache()
            save(saved_key, value, timeout=timeout)
        with patch.object(self.cache, 'set', clear_then_save):
            self.get_summary()

        self.assertNotIn(key, self.cache.data)

    def test_an_incomplete_breakdown_is_shown_but_not_saved(self):
        def incomplete(source):
            source.has_partial_facets = True
            return {**CONCEPTS, 'retired': 99}
        with patch.object(Source, 'get_concepts_breakdown', incomplete):
            self.assertEqual(self.get_summary().data['concepts']['retired'], 99)

        self.assertEqual(self.get_summary().data['concepts']['retired'], CONCEPTS['retired'])
        self.assertEqual(self.mappings.call_count, 1)

    def test_saving_leaves_only_the_summaries(self):
        self.get_summary()
        self.assertEqual(
            set(self.cache.data),
            {self.version.get_breakdown_cache_key('concepts'), self.version.get_breakdown_cache_key('mappings')})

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
        self.cache.set(self.version.get_concepts_cache_keys()[0] + 'summary', {'stale': True}, timeout=1)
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

        self.assertEqual(self.cache.data, {})

    @patch('core.common.tasks.index_concepts')
    def test_a_failed_save_does_not_fail_the_index_task(self, _):
        self.concepts.side_effect = Exception('search is down')
        index_source_concepts(self.version.id)

        self.assertEqual(self.cache.data, {})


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
