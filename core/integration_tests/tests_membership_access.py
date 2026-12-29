import uuid
from datetime import timedelta

from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.test import tag, override_settings

from core.collections.documents import CollectionDocument
from core.collections.models import Collection
from core.collections.tests.factories import OrganizationCollectionFactory, UserCollectionFactory, ExpansionFactory
from core.common.constants import ACCESS_TYPE_NONE, ACCESS_TYPE_VIEW
from core.common.tests import OCLAPITestCase
from core.concepts.documents import ConceptDocument
from core.concepts.models import Concept
from core.concepts.tests.factories import ConceptFactory
from core.integration_tests.tests_access_control import AccessTestMixin, SourceVersionReadAccessMixin
from core.integration_tests.tests_repo_verification import VALID
from core.mappings.documents import MappingDocument
from core.mappings.models import Mapping
from core.mappings.tests.factories import MappingFactory
from core.orgs.tests.factories import OrganizationFactory
from core.sources.documents import SourceDocument
from core.sources.models import Source
from core.sources.tests.factories import OrganizationSourceFactory, UserSourceFactory
from core.users.tests.factories import UserProfileFactory


@tag('es')
class SearchMembershipAccessTest(AccessTestMixin, OCLAPITestCase):
    """
    Searches outside the requester's own scope show a private repository's sources, collections, concepts and mappings
    to its current members, its owner and staff, as lists and reads do: not to who created them once they've left.
    """
    def setUp(self):
        super().setUp()
        self.patch_concept_es_mapping_for_ci()
        self.token = 'member' + uuid.uuid4().hex[:8]
        self.former = UserProfileFactory(organizations=[self.org])  # creates everything, then leaves the org
        self.source = self.create_private_content(self.org, self.token)
        self.former.organizations.remove(self.org)
        self.own_source = UserSourceFactory(
            user=self.owner, mnemonic=self.token + 'ownsrc', public_access=ACCESS_TYPE_NONE)
        UserCollectionFactory(user=self.owner, mnemonic=self.token + 'owncoll', public_access=ACCESS_TYPE_NONE)
        self.own_concept = ConceptFactory(
            parent=self.own_source, mnemonic=self.token + 'ownconcept', public_access=ACCESS_TYPE_NONE)
        self.index(self.own_source)

    def create_private_content(self, org, token, **kwargs):
        created = {'created_by': self.former, 'updated_by': self.former}
        source = OrganizationSourceFactory(
            organization=org, mnemonic=token + 'src', public_access=ACCESS_TYPE_NONE, **created, **kwargs)
        OrganizationCollectionFactory(
            organization=org, mnemonic=token + 'coll', public_access=ACCESS_TYPE_NONE, **created)
        concept = ConceptFactory(
            parent=source, mnemonic=token + 'concept', concept_class=token + 'class', public_access=ACCESS_TYPE_NONE,
            **created)
        MappingFactory(
            parent=source, mnemonic=token + 'map', map_type=token + 'type', from_concept=concept,
            to_concept=concept, public_access=ACCESS_TYPE_NONE, **created)
        for model in (Concept, Mapping):  # the factories' latest version rows too
            model.objects.filter(parent=source).update(**created)
        self.index(source)
        return source

    @staticmethod
    def index(source):
        SourceDocument().update([source], refresh=True)
        CollectionDocument().update(Collection.objects.filter(organization=source.organization_id), refresh=True)
        ConceptDocument().update(Concept.objects.filter(parent=source), refresh=True)
        MappingDocument().update(Mapping.objects.filter(parent=source), refresh=True)

    def searches(self, token=None):
        """Each global search's URL, and the id its hit has."""
        token = token or self.token
        return [(f'/sources/?q={token}src', f'{token}src'), (f'/collections/?q={token}coll', f'{token}coll'),
                (f'/repos/?q={token}src', f'{token}src'), (f'/repos/?q={token}coll', f'{token}coll'),
                (f'/concepts/?q={token}concept', f'{token}concept'), (f'/mappings/?q={token}map', f'{token}map')]

    def search(self, url, user):
        response = self.request('get', url, user)
        self.assertEqual(response.status_code, 200, url)
        return [item.get('id') or item.get('short_code') for item in response.data], response['num_found']

    def test_current_members_and_staff_find_a_private_repository_s_content_its_former_member_doesn_t(self):
        for url, _id in self.searches():
            for user, found in [(None, False), (self.outsider, False), (self.former, False), (self.member, True),
                                (self.admin, True), (self.staff, True)]:
                with self.subTest(url=url, user=user):
                    ids, num_found = self.search(url, user)
                    self.assertEqual(_id in ids, found)
                    self.assertEqual(num_found, '1' if found else '0')
                    head = self.request('head', url, user)
                    self.assertEqual(head['num_found'], '1' if found else '0')

    def test_facets_count_a_private_repository_s_content_for_current_members_only(self):
        token = self.token
        searches = [(f'/concepts/?q={token}concept', 'conceptClass', f'{token}class'),
                    (f'/mappings/?q={token}map', 'mapType', f'{token}type'),
                    (f'/repos/?q={token}src', 'owner', self.org.mnemonic.lower()),
                    (f'/repos/?q={token}coll', 'owner', self.org.mnemonic.lower())]
        for url, facet, name in searches:
            for user, found in [(None, False), (self.outsider, False), (self.former, False), (self.member, True),
                                (self.staff, True)]:
                with self.subTest(url=url, user=user):
                    response = self.request('get', url + '&facetsOnly=true', user)
                    self.assertEqual(response.status_code, 200)
                    names = {str(bucket[0]).lower() for bucket in response.data['facets']['fields'].get(facet, [])}
                    self.assertEqual(name in names, found)

    def test_a_user_finds_their_own_private_content(self):
        for path, name in [('concepts', 'ownconcept'), ('repos', 'ownsrc'), ('repos', 'owncoll')]:
            url = f'/{path}/?q={self.token}{name}'
            for user, found in [(None, False), (self.outsider, False), (self.member, False), (self.owner, True),
                                (self.staff, True)]:
                with self.subTest(url=url, user=user):
                    self.assertEqual(self.search(url, user), ([self.token + name], '1') if found else ([], '0'))
                    facets = self.request('get', url + '&facetsOnly=true', user).data['facets']['fields']
                    self.assertEqual([bucket[:2] for bucket in facets['owner']],
                                     [(self.owner.username.lower(), 1)] if found else [])

    def test_an_org_whose_name_another_org_has_in_another_case_doesn_t_match_the_other_s_content(self):
        """
        The index matches owner names in any case, so outside its own scope such an org's private content shows to no
        one but staff.
        """
        upper = OrganizationFactory(mnemonic=self.org.mnemonic.upper(), public_access=ACCESS_TYPE_VIEW)
        token = self.token + 'twin'
        self.create_private_content(upper, token)

        for url, _id in self.searches(token):
            with self.subTest(url=url):
                self.assertEqual(self.search(url, self.member), ([], '0'))
        twin_member = UserProfileFactory(organizations=[upper])
        for url, _id in self.searches(token):
            with self.subTest(url=url):
                self.assertEqual(self.search(url, twin_member), ([], '0'))
                self.assertIn(_id, self.search(url, self.staff)[0])


class PublicReleaseMixin(SourceVersionReadAccessMixin):
    """SourceVersionReadAccessMixin's fixture, and a public v0, older than the private v1, holding the same revisions"""
    def setUp(self):
        super().setUp()
        self.public_release = OrganizationSourceFactory(
            organization=self.org, mnemonic=self.source.mnemonic, version='v0', released=True,
            public_access=ACCESS_TYPE_VIEW)
        Source.objects.filter(id=self.public_release.id).update(created_at=self.release.created_at - timedelta(days=1))
        self.add_to_version(self.mapping, self.public_release)
        self.concept.sources.add(self.public_release)
        self.released_revision.sources.add(self.public_release)
        self.former = UserProfileFactory(organizations=[self.org])
        self.former.organizations.remove(self.org)

    def users(self):
        """Each requester, and whether they can view the private release."""
        return [(None, False), (self.outsider, False), (self.former, False), (self.member, True), (self.staff, True)]

    @staticmethod
    def labelled(response):
        """{(id, version): (source_versions, latest_source_version)} of each item `response` serializes."""
        items = response.data if isinstance(response.data, list) else [response.data]
        return {(item['id'], item.get('version')): (item.get('source_versions'), item.get('latest_source_version'))
                for item in items}

    def labels(self, url, user=None):
        """The latest_source_version names `url` answers, its embedded concepts' and mappings' included."""
        response = self.request('get', url, user)
        self.assertEqual(response.status_code, 200, url)
        names = set()

        def collect(value):
            if isinstance(value, dict):
                if 'latest_source_version' in value:
                    names.add(value['latest_source_version'])
                for child in value.values():
                    collect(child)
            elif isinstance(value, list):
                for child in value:
                    collect(child)
        collect(response.data)
        return names


@tag('es')
class ReleaseLabelAccessTest(PublicReleaseMixin, OCLAPITestCase):
    """
    Under a public HEAD every revision stays visible, but the source versions named beside it (source_versions,
    latest_source_version) are only those the requester can view.
    """
    def setUp(self):
        super().setUp()
        self.patch_concept_es_mapping_for_ci()
        ConceptDocument().update(Concept.objects.filter(parent=self.source), refresh=True)
        MappingDocument().update(Mapping.objects.filter(parent=self.source), refresh=True)


    def test_revisions_name_only_the_releases_the_requester_can_view(self):
        concept, mapping = self.concept.uri, self.mapping.uri
        revision = self.released_revision
        mapping_revision = self.mapping.get_latest_version()
        for user, can_view in self.users():
            releases = [self.public_release.uri, self.release.uri] if can_view else [self.public_release.uri]
            latest = 'v1' if can_view else 'v0'
            for url, key in [(f'{concept}versions/?includeSourceVersions=true', (revision.mnemonic, revision.version)),
                             (f'{concept}{revision.version}/', (revision.mnemonic, revision.version)),
                             (f'{mapping}versions/?includeSourceVersions=true',
                              (mapping_revision.mnemonic, mapping_revision.version)),
                             (f'{mapping}{mapping_revision.version}/',
                              (mapping_revision.mnemonic, mapping_revision.version))]:
                with self.subTest(url=url, user=user):
                    response = self.request('get', url, user)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(self.labelled(response)[key], (releases, latest))

    def test_latest_source_version_names_the_latest_release_the_requester_can_view(self):
        for user, can_view in self.users():
            for url in [self.concept.uri, self.mapping.uri, f'{self.source.uri}concepts/?limit=100',
                        f'{self.source.uri}mappings/?limit=100', f'/mappings/?q={self.name}map']:
                with self.subTest(url=url, user=user):
                    response = self.request('get', url, user)
                    self.assertEqual(response.status_code, 200)
                    labels = {label for _, label in self.labelled(response).values()}
                    self.assertEqual('v1' in labels, can_view, labels)
                    self.assertEqual('v0' in labels, not can_view, labels)

    def test_a_revision_only_a_private_release_holds_names_no_release_for_the_public(self):
        self.released_revision.sources.remove(self.public_release)
        url = f'{self.concept.uri}{self.released_revision.version}/'
        for user, can_view in self.users():
            with self.subTest(user=user):
                response = self.request('get', url, user)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.data['source_versions'], [self.release.uri] if can_view else [])
                self.assertEqual(response.data['latest_source_version'], 'v1' if can_view else None)

    def test_a_collection_names_the_release_it_resolved_to_only_to_who_can_view_it(self):
        collection = OrganizationCollectionFactory(organization=self.org, public_access=ACCESS_TYPE_VIEW)
        expansion = ExpansionFactory(collection_version=collection)
        Collection.objects.filter(id=collection.id).update(expansion_uri=expansion.uri)
        expansion.concepts.add(self.released_revision)
        expansion.explicit_source_versions.add(self.release)
        for user, can_view in self.users():
            with self.subTest(user=user):
                response = self.request('get', f'{collection.uri}concepts/', user)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    [item['latest_source_version'] for item in response.data], ['v1' if can_view else None])

    def test_a_release_s_embedded_concepts_and_mappings_name_the_requester_s_releases(self):
        url = f'{self.public_release.uri}?includeConcepts=true&includeMappings=true'
        for user, can_view in self.users():
            with self.subTest(user=user):
                labels = self.labels(url, user)
                self.assertEqual('v1' in labels, can_view, labels)
                self.assertEqual('v0' in labels, not can_view, labels)

    def test_a_source_s_hierarchy_root_names_the_requester_s_releases(self):
        Source.objects.filter(id=self.source.id).update(hierarchy_root=self.concept)
        for user, can_view in self.users():
            with self.subTest(user=user):
                labels = self.labels(f'{self.source.uri}?includeHierarchyRoot=true', user)
                self.assertEqual(labels, {'v1' if can_view else 'v0'})

    def test_concepts_and_mappings_embedded_in_another_name_the_requester_s_releases(self):
        """A concept's mappings and parents. The parent here, the mapping's other concept, is held by v1 only."""
        self.concept.parent_concepts.add(self.mapping.to_concept)
        concept, mapping = self.concept.uri, self.mapping.uri
        for user, can_view in self.users():
            for url, field in [(f'{concept}?includeMappings=true', 'mappings'),
                               (f'{concept}?includeInverseMappings=true', 'mappings'),
                               (f'{concept}?includeParentConcepts=true', 'parent_concepts'),
                               (f'{mapping}?lookupConcepts=true', 'to_concept')]:
                with self.subTest(url=url, user=user):
                    response = self.request('get', url, user)
                    self.assertEqual(response.status_code, 200)
                    embedded = response.data[field]
                    labels = {item['latest_source_version'] for item in (
                        embedded if isinstance(embedded, list) else [embedded])}
                    self.assertTrue(labels)
                    self.assertEqual('v1' in labels, can_view, labels)


@override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}})
class ReleaseLabelCacheTest(PublicReleaseMixin, OCLAPITestCase):
    """
    The first page of the latest release's concepts or mappings is cached for anyone, so it's cached only where it
    names the same source versions for everyone.
    """
    def setUp(self):
        super().setUp()
        Source.objects.filter(id=self.public_release.id).update(is_latest_version=True)
        Source.objects.filter(id=self.release.id).update(is_latest_version=False)
        cache.clear()

    def test_one_requester_s_page_isn_t_served_to_another(self):
        for path in ['concepts/', 'mappings/', 'mappings/?lookupConcepts=true']:
            url = self.public_release.uri + path
            for first, second in [(self.member, None), (None, self.member), (self.staff, self.outsider)]:
                cache.clear()
                for user in (first, second):
                    can_view = user in (self.member, self.staff)
                    with self.subTest(url=url, first=first, user=user):
                        labels = self.labels(url, user)
                        self.assertEqual('v1' in labels, can_view, labels)

    def test_a_cached_page_names_each_requester_s_releases_as_they_are_now(self):
        body_key, _ = self.public_release.get_concepts_cache_keys()
        url = self.public_release.uri + 'concepts/'
        self.assertIn('v1', self.labels(url, self.member))
        self.assertIsNotNone(cache.get(body_key))  # one page, cached for anyone
        self.assertNotIn('v1', self.labels(url))
        Source.objects.filter(id=self.release.id).update(public_access=ACCESS_TYPE_VIEW)
        self.assertIn('v1', self.labels(url))
        Source.objects.filter(id=self.release.id).update(public_access=ACCESS_TYPE_NONE)
        self.assertNotIn('v1', self.labels(url))

    def test_a_cached_page_names_the_verified_release_only_to_those_who_can_view_it(self):
        """The private v1, verified: its name goes to the member, never to an anonymous request, whoever came first"""
        Source.objects.filter(id=self.release.id).update(verification=VALID)
        url = self.public_release.uri + 'concepts/'
        for first, second in [(self.member, None), (None, self.member)]:
            cache.clear()
            for user in (first, second):
                with self.subTest(first=first, user=user):
                    response = self.request('get', url, user)
                    self.assertEqual(response.status_code, 200)
                    self.assertTrue(response.data)
                    self.assertEqual(
                        {(item['verified'], item['verified_source_version']) for item in response.data},
                        {(True, 'v1' if user else None)})

    def test_a_cached_page_s_labels_are_read_again_in_one_query(self):
        """Concepts and the mappings they embed alike."""
        url = self.public_release.uri + 'concepts/?includeMappings=true'
        self.labels(url)
        with CaptureQueriesContext(connection) as queries:
            self.assertIn('v1', self.labels(url, self.member))
        label_queries = [query['sql'] for query in queries.captured_queries if '_sources' in query['sql']]
        self.assertEqual(len(label_queries), 1, label_queries)
        self.assertIn('concepts_sources', label_queries[0])
        self.assertIn('mappings_sources', label_queries[0])

    def test_a_cached_page_keeps_extras_as_they_are(self):
        extras = {'latest_source_version': 'theirs', 'type': {'Concept': 1}, 'uuid': 'x'}
        Mapping.objects.filter(versioned_object_id=self.mapping.id).update(extras=extras)
        url = self.public_release.uri + 'mappings/?includeExtras=true'
        for user in (self.member, None):
            with self.subTest(user=user):
                response = self.request('get', url, user)
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.data)
                self.assertEqual([item['extras'] for item in response.data], [extras] * len(response.data))
