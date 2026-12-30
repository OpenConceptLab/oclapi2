import json
import uuid

from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.db import connection
from django.test import tag, override_settings
from django.test.utils import CaptureQueriesContext
from mock import patch

from core.common.constants import ACCESS_TYPE_NONE, ACCESS_TYPE_VIEW
from core.common.exceptions import BatchIndexingError
from core.common.tests import OCLAPITestCase
from core.concepts.tests.factories import ConceptFactory, ConceptNameFactory
from core.integration_tests.tests_access_control import AccessTestMixin
from core.mappings.documents import MappingDocument
from core.mappings.models import Mapping
from core.mappings.serializers import MappingDetailSerializer, MappingListSerializer, MappingMinimalSerializer
from core.mappings.tests.factories import MappingFactory
from core.sources.models import Source
from core.sources.tests.factories import OrganizationSourceFactory


class MappingLookupMixin(AccessTestMixin):
    """
    A public source, and its latest release, with a mapping to a concept of a private source and one from it. Neither
    has a name saved on it, so what they show of the concepts is looked up.
    """
    def setUp(self):
        super().setUp()
        self.name = f'private{uuid.uuid4().hex}'
        self.public_name = f'public{uuid.uuid4().hex}'
        self.saved_name = f'saved{uuid.uuid4().hex}'
        self.source = OrganizationSourceFactory(organization=self.org, public_access=ACCESS_TYPE_VIEW)
        self.release = OrganizationSourceFactory(
            organization=self.org, mnemonic=self.source.mnemonic, version='v1', released=True,
            public_access=ACCESS_TYPE_VIEW)
        Source.objects.filter(id=self.release.id).update(is_latest_version=True)
        self.private_source = OrganizationSourceFactory(organization=self.org, public_access=ACCESS_TYPE_NONE)
        self.private_concept = self.create_concept(self.private_source, self.name, public_access=ACCESS_TYPE_NONE)
        self.concept = self.create_concept(self.source, self.public_name)
        self.add_to_release(self.concept)
        self.to_mapping = self.create_mapping(self.concept, self.private_concept)
        self.from_mapping = self.create_mapping(self.private_concept, self.concept)

    @staticmethod
    def create_concept(source, name, **kwargs):
        return ConceptFactory(
            parent=source, names=[ConceptNameFactory.build(name=name, locale_preferred=True)], **kwargs)

    def add_to_release(self, resource):
        resource.sources.add(self.release)
        resource.get_latest_version().sources.add(self.release)

    def create_mapping(self, from_concept, to_concept, **saved):
        mapping = MappingFactory(parent=self.source, from_concept=from_concept, to_concept=to_concept)
        self.add_to_release(mapping)
        Mapping.objects.filter(versioned_object_id=mapping.id).update(**{
            'from_concept_name': None, 'to_concept_name': None,
            'from_concept_code': from_concept.mnemonic, 'to_concept_code': to_concept.mnemonic,
            'from_source': from_concept.parent, 'to_source': to_concept.parent, **saved})
        mapping.refresh_from_db()
        return mapping

    def users(self):
        """Each requester, and whether they can view the private source."""
        return [(None, False), (self.outsider, False), (self.member, True), (self.staff, True)]

    def get_json(self, url, user=None):
        response = self.request('get', url, user)
        self.assertEqual(response.status_code, 200, url)
        return json.loads(response.content)


class MappingLookupAccessTest(MappingLookupMixin, OCLAPITestCase):
    """
    What a mapping looks up from a concept or source it links follows the requester's access to it. What's saved on
    the mapping shows to whoever can view the mapping.
    """
    def assert_name_follows_access(self, *urls):
        for url in urls:
            for user, can_view in self.users():
                with self.subTest(url=url, user=user):
                    self.assertEqual(self.name in json.dumps(self.get_json(url, user)), can_view)

    def test_mapping(self):
        for mapping in (self.to_mapping, self.from_mapping):
            self.assert_name_follows_access(
                mapping.uri, mapping.uri + '?verbose=true', mapping.uri + '?lookupConcepts=true',
                mapping.uri + 'versions/', mapping.uri + 'versions/?verbose=true', mapping.get_latest_version().uri)

    def test_lists(self):
        for repo in (self.source, self.release):
            self.assert_name_follows_access(*[
                f'{repo.uri}mappings/{query}' for query in (
                    '', '?verbose=true', '?brief=true', '?lookupConcepts=true', '?lookupFromConcept=true',
                    '?lookupToConcept=true')])

    def test_mappings_of_a_concept(self):
        self.assert_name_follows_access(*[
            url + query for url in (self.concept.uri, f'{self.source.uri}concepts/', f'{self.release.uri}concepts/')
            for query in ('?includeMappings=true', '?includeMappings=true&mappingBrief=true',
                          '?includeInverseMappings=true', '?includeMappings=true&verbose=true')])

    def test_cascade(self):
        self.assert_name_follows_access(*[
            f'{self.concept.uri}$cascade/?{query}' for query in (
                'method=sourceToConcepts', 'method=sourceToConcepts&view=hierarchy',
                'method=sourceToConcepts&reverse=true', 'method=sourceToConcepts&view=hierarchy&reverse=true')])

    def test_lookups_are_empty_for_who_cannot_view_them(self):
        for mapping, end, other in [(self.to_mapping, 'to', 'from'), (self.from_mapping, 'from', 'to')]:
            for user, can_view in self.users():
                with self.subTest(end=end, user=user):
                    data = self.get_json(mapping.uri + '?lookupConcepts=true&lookupSources=true', user)
                    self.assertEqual(data[f'{end}_concept_name_resolved'], self.name if can_view else None)
                    self.assertEqual(data[f'{other}_concept_name_resolved'], self.public_name)
                    self.assertIsNone(data[f'{end}_concept_name'])
                    self.assertEqual(data[f'{end}_concept_code'], self.private_concept.mnemonic)
                    self.assertEqual(data[f'{end}_concept'] is not None, can_view)
                    self.assertEqual(data[f'{end}_source'] is not None, can_view)
                    self.assertEqual(data[f'{other}_concept']['display_name'], self.public_name)
                    self.assertEqual(data[f'{other}_source']['short_code'], self.source.mnemonic)

    def test_a_saved_name_shows_to_everyone(self):
        mappings = [
            ('to', self.create_mapping(self.concept, self.private_concept, to_concept_name=self.saved_name)),
            ('from', self.create_mapping(self.private_concept, self.concept, from_concept_name=self.saved_name))]
        for end, mapping in mappings:
            for user, can_view in self.users():
                with self.subTest(end=end, user=user):
                    data = self.get_json(mapping.uri, user)
                    self.assertEqual(data[f'{end}_concept_name'], self.saved_name)
                    self.assertEqual(data[f'{end}_concept_name_resolved'], self.name if can_view else None)

        for user, _ in self.users():
            with self.subTest(user=user):
                names = {item['url']: item['cascade_target_concept_name']
                         for item in self.get_json(f'{self.source.uri}mappings/?brief=true&limit=100', user)}
                self.assertEqual(
                    [name for name in names.values() if name == self.saved_name], [self.saved_name])

    def test_a_public_concept_is_looked_up_for_everyone(self):
        other = self.create_concept(self.source, 'Other')
        mapping = self.create_mapping(self.concept, other)
        for user, _ in self.users():
            with self.subTest(user=user):
                data = self.get_json(mapping.uri, user)
                self.assertEqual(data['from_concept_name_resolved'], self.public_name)
                self.assertEqual(data['to_concept_name_resolved'], 'Other')

    def test_lookups_follow_a_change_of_access(self):
        self.assertIsNone(self.get_json(self.to_mapping.uri)['to_concept_name_resolved'])
        Source.objects.filter(id=self.private_source.id).update(public_access=ACCESS_TYPE_VIEW)
        self.assertEqual(self.get_json(self.to_mapping.uri)['to_concept_name_resolved'], self.name)

    def test_one_instance_serialized_for_several_requesters(self):
        """Each gets their own answer, whether it was loaded for one mapping or for a list, or for an export"""
        mapping = Mapping.objects.get(id=self.to_mapping.id)
        for serializer in (MappingListSerializer, MappingDetailSerializer, MappingMinimalSerializer):
            field = 'cascade_target_concept_name' if serializer is MappingMinimalSerializer else \
                'to_concept_name_resolved'
            for user, name in [(self.member, self.name), (None, None), (self.member, self.name),
                               (self.outsider, None), (AnonymousUser(), None), (self.staff, self.name)]:
                with self.subTest(serializer=serializer.__name__, user=user):
                    self.assertEqual(serializer(mapping, context={'user': user}).data[field], name)
                    self.assertEqual(serializer([mapping], many=True, context={'user': user}).data[0][field], name)

        Mapping.load_export_links([mapping], {self.private_concept.id: hash(self.name)})
        self.assertEqual(mapping.get_looked_up_name('to_concept'), self.name)
        self.assertIsNone(
            MappingListSerializer(mapping, context={'user': self.outsider}).data['to_concept_name_resolved'])

    def test_access_is_loaded_once_for_a_requester(self):
        mapping = Mapping.objects.get(id=self.to_mapping.id)
        for user in (None, self.member):
            Mapping.load_viewable_links([mapping], user)
            with self.subTest(user=user), patch.object(Mapping, 'load_viewable_links') as load_mock:
                self.assertTrue(MappingListSerializer(mapping, context={'user': user}).data)
                load_mock.assert_not_called()

    def test_a_list_checks_access_in_the_same_number_of_queries_for_more_rows(self):
        def count(url, user):
            with CaptureQueriesContext(connection) as queries:
                items = self.get_json(url, user)
            return len(items), len(queries)

        urls = [f'{repo.uri}mappings/?limit=100{query}' for repo in (self.source, self.release)
                for query in ('', '&brief=true')]
        users = (None, self.member)
        for url in urls:
            for user in users:
                self.get_json(url, user)  # a row's first read saves its checksums, a user's makes their token
        before = {(url, user): count(url, user) for url in urls for user in users}
        for index in range(4):
            source = OrganizationSourceFactory(organization=self.org, public_access=ACCESS_TYPE_NONE)
            concept = self.create_concept(source, f'{self.name}{index}', public_access=ACCESS_TYPE_NONE)
            self.create_mapping(self.concept, concept)
            self.create_mapping(concept, self.concept)
        for url in urls:
            self.get_json(url)
        for (url, user), (rows, queries) in before.items():
            with self.subTest(url=url, user=user):
                more_rows, more_queries = count(url, user)
                self.assertGreater(more_rows, rows)
                self.assertEqual(more_queries, queries)


@override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}})
class MappingLookupCacheTest(MappingLookupMixin, OCLAPITestCase):
    """A release's first page is cached for anyone; each requester gets the names they can view, whoever came first."""
    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)

    def has_name(self, path, user):
        return self.name in json.dumps(self.get_json(self.release.uri + path, user))

    def assert_cached(self, path):
        resources, _, query = path.partition('?')
        key, _ = getattr(self.release, f'get_{resources[:-1]}_cache_keys')()
        self.assertIsNotNone(cache.get(key + (f'?{query}' if query else '')), path)

    def test_a_cached_page_follows_each_requester_s_access(self):
        for path in ('mappings/', 'mappings/?brief=true', 'concepts/?includeMappings=true',
                     'concepts/?includeMappings=true&mappingBrief=true', 'concepts/?includeInverseMappings=true'):
            for first, second in [(None, self.member), (self.member, None), (self.staff, self.outsider)]:
                cache.clear()
                for user in (first, second):
                    with self.subTest(path=path, first=first, user=user):
                        self.assertEqual(self.has_name(path, user), user in (self.member, self.staff))
                        self.assert_cached(path)

    def test_a_cached_page_keeps_saved_and_public_names(self):
        self.create_mapping(self.concept, self.private_concept, to_concept_name=self.saved_name)
        for path in ('mappings/', 'mappings/?brief=true'):
            for first, second in [(None, self.member), (self.member, None)]:
                cache.clear()
                for user in (first, second):
                    with self.subTest(path=path, first=first, user=user):
                        page = json.dumps(self.get_json(self.release.uri + path, user))
                        self.assertIn(self.saved_name, page)
                        self.assertIn(self.public_name, page)

    def test_a_cached_page_follows_a_change_of_access(self):
        for path in ('mappings/', 'mappings/?brief=true'):
            with self.subTest(path=path):
                self.assertFalse(self.has_name(path, None))
                Source.objects.filter(id=self.private_source.id).update(public_access=ACCESS_TYPE_VIEW)
                self.assertTrue(self.has_name(path, None))
                Source.objects.filter(id=self.private_source.id).update(public_access=ACCESS_TYPE_NONE)
                self.assertFalse(self.has_name(path, None))

    def test_a_page_with_lookups_is_not_shared(self):
        for param in ('lookupConcepts', 'lookupFromConcept', 'lookupToConcept', 'lookupSources', 'lookupFromSource',
                      'lookupToSource'):
            path = f'mappings/?{param}=true'
            for first, second in [(None, self.member), (self.member, None)]:
                cache.clear()
                for user in (first, second):
                    with self.subTest(param=param, first=first, user=user):
                        items = self.get_json(self.release.uri + path, user)
                        looked_up = [item[link] for item in items for link in (
                            'from_concept', 'to_concept', 'from_source', 'to_source') if link in item]
                        self.assertTrue(looked_up)
                        self.assertEqual(None in looked_up, user is None)


class MappingLookupDocumentTest(MappingLookupMixin, OCLAPITestCase):
    """The index is one for all requesters, so it holds a looked-up name only while anyone can view the concept."""
    def documents(self):
        document = MappingDocument()
        return [
            (document.prepare_from_concept(mapping), document.prepare_to_concept(mapping))
            for mapping in Mapping.objects.filter(id__in=[self.to_mapping.id, self.from_mapping.id]).order_by('id')]

    def test_documents_hold_public_and_saved_names_only(self):
        code = self.private_concept.mnemonic
        public = [self.concept.mnemonic, self.public_name]
        self.assertEqual(self.documents(), [(public, [code, None]), ([code, None], public)])

        Mapping.objects.filter(id=self.to_mapping.id).update(to_concept_name=self.saved_name)
        Mapping.objects.filter(id=self.from_mapping.id).update(from_concept_name=self.saved_name)
        self.assertEqual(self.documents(), [(public, [code, self.saved_name]), ([code, self.saved_name], public)])

    def test_documents_follow_the_source_s_access(self):
        Source.objects.filter(id=self.private_source.id).update(public_access=ACCESS_TYPE_VIEW)
        named = [self.private_concept.mnemonic, self.name]
        public = [self.concept.mnemonic, self.public_name]
        self.assertEqual(self.documents(), [(public, named), (named, public)])

    def index_names(self, fail_on=()):
        """Runs index_names_in_mappings with pages of 2 ids; each page's bulk actions. Page numbers in fail_on fail."""
        pages = []

        def bulk(_, actions, *__, **___):
            pages.append(list(actions))
            if len(pages) in fail_on:
                raise ConnectionError('search is down')

        with override_settings(TEST_MODE=False), patch('core.common.models.INDEX_BATCH_SIZE', 2), \
                patch('core.common.models.BatchIndexRun.refresh'), \
                patch('core.common.models.BatchIndexRun.bulk', side_effect=bulk):
            try:
                self.private_source.index_names_in_mappings()
                self.assertFalse(fail_on)
            except BatchIndexingError:
                self.assertTrue(fail_on)
        return pages

    def test_a_source_s_names_are_updated_once_in_each_mapping_that_looks_them_up(self):
        other = self.create_concept(self.private_source, 'Other', public_access=ACCESS_TYPE_NONE)
        both_ends = self.create_mapping(self.private_concept, other)
        half_saved = self.create_mapping(self.private_concept, other, from_concept_name=self.saved_name)
        saved = self.create_mapping(self.concept, self.private_concept, to_concept_name=self.saved_name)
        unlinked = self.create_mapping(self.concept, self.concept)
        expected = set(Mapping.objects.filter(versioned_object_id__in=[
            mapping.id for mapping in (self.to_mapping, self.from_mapping, both_ends, half_saved)
        ]).values_list('id', flat=True))

        pages = self.index_names()

        ids = [action['_id'] for page in pages for action in page]
        self.assertGreater(len(pages), 2)
        self.assertLessEqual(max(map(len, pages)), 2)
        self.assertEqual(sorted(ids), sorted(expected))  # each once
        self.assertFalse({saved.id, unlinked.id} & set(ids))
        for page in range(1, len(pages) + 1):
            with self.subTest(failed_page=page):  # every other page is still sent
                self.assertEqual(len(self.index_names(fail_on=(page, ))), len(pages))

    def test_the_names_updated_follow_the_source_s_access(self):
        code, public = self.private_concept.mnemonic, [self.concept.mnemonic, self.public_name]
        for public_access, name in [(ACCESS_TYPE_NONE, None), (ACCESS_TYPE_VIEW, self.name)]:
            Source.objects.filter(id=self.private_source.id).update(public_access=public_access)
            with self.subTest(public_access=public_access):
                actions = {action['_id']: action for page in self.index_names() for action in page}
                self.assertEqual({action['_op_type'] for action in actions.values()}, {'update'})
                self.assertEqual(
                    actions[self.to_mapping.id]['doc'], {'from_concept': public, 'to_concept': [code, name]})
                self.assertEqual(
                    actions[self.from_mapping.id]['doc'], {'from_concept': [code, name], 'to_concept': public})


@tag('es')
class MappingLookupSearchTest(MappingLookupMixin, OCLAPITestCase):
    def found(self, name, user):
        return {item['id'] for item in self.get_json(f'/mappings/?q={name}', user)}

    @staticmethod
    def index():
        MappingDocument().update(Mapping.objects.all(), refresh=True)

    def test_search_finds_a_mapping_by_public_and_saved_names_only(self):
        saved = self.create_mapping(self.concept, self.private_concept, to_concept_name=self.saved_name)
        self.index()
        for user, _ in self.users():
            with self.subTest(user=user):
                self.assertEqual(self.found(self.name, user), set())
                self.assertEqual(self.found(self.saved_name, user), {saved.mnemonic})
                self.assertEqual(
                    self.found(self.public_name, user),
                    {saved.mnemonic, self.to_mapping.mnemonic, self.from_mapping.mnemonic})

        Source.objects.filter(id=self.private_source.id).update(public_access=ACCESS_TYPE_VIEW)
        self.index()
        self.assertEqual(self.found(self.name, None), {self.to_mapping.mnemonic, self.from_mapping.mnemonic})
