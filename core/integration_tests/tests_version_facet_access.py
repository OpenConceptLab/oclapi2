import json
import uuid
from unittest.mock import patch

from django.test import tag
from elastic_transport import Transport

from core.collections.documents import CollectionDocument
from core.collections.models import Collection
from core.collections.tests.factories import OrganizationCollectionFactory, ExpansionFactory
from core.common.constants import ACCESS_TYPE_NONE, ACCESS_TYPE_VIEW, HEAD
from core.common.tests import OCLAPITestCase
from core.concepts.documents import ConceptDocument
from core.concepts.models import Concept
from core.concepts.tests.factories import ConceptFactory
from core.integration_tests.tests_access_control import AccessTestMixin
from core.mappings.documents import MappingDocument
from core.mappings.models import Mapping
from core.mappings.tests.factories import MappingFactory
from core.orgs.tests.factories import OrganizationFactory
from core.sources.models import Source
from core.sources.tests.factories import OrganizationSourceFactory, UserSourceFactory
from core.users.models import UserProfile


@tag('es')
class SourceVersionFacetAccessTest(AccessTestMixin, OCLAPITestCase):
    """
    The source_version facet of a concept or mapping search counts the matches in the source versions the requester can
    view. The org's public source has a public version 1 and a private version 2. Another org's public source has a
    public version 2, and the org's private source a version 3. Each version holds its source's one concept and mapping,
    and a public collection holds them all.
    """
    def setUp(self):
        super().setUp()
        self.patch_concept_es_mapping_for_ci()
        self.token = 'facet' + uuid.uuid4().hex[:8]  # what searches look for: only this test's content has it
        self.source = self.create_source('src', [('1', ACCESS_TYPE_VIEW), ('2', ACCESS_TYPE_NONE)])
        self.other_org = OrganizationFactory()
        self.other_source = self.create_source('other', [('2', ACCESS_TYPE_VIEW)], organization=self.other_org)
        self.private_source = self.create_source(
            'private', [('3', ACCESS_TYPE_NONE)], public_access=ACCESS_TYPE_NONE)
        self.collection = OrganizationCollectionFactory(
            organization=self.org, mnemonic=self.token + 'coll', public_access=ACCESS_TYPE_VIEW)
        self.expansion = ExpansionFactory(collection_version=self.collection)
        Collection.objects.filter(id=self.collection.id).update(expansion_uri=self.expansion.uri)
        sources = [self.source, self.other_source, self.private_source]
        self.expansion.concepts.set(Concept.objects.filter(parent__in=sources, is_latest_version=True))
        self.expansion.mappings.set(Mapping.objects.filter(parent__in=sources, is_latest_version=True))
        self.index(*sources)

    def create_source(self, name, versions, factory=OrganizationSourceFactory, **kwargs):
        kwargs = {'public_access': ACCESS_TYPE_VIEW, **(kwargs if factory == UserSourceFactory or 'organization' in (
            kwargs) else {'organization': self.org, **kwargs})}
        source = factory(mnemonic=self.token + name, **kwargs)
        concept = ConceptFactory(
            parent=source, mnemonic=self.token + name, public_access=kwargs['public_access'])
        mapping = MappingFactory(
            parent=source, mnemonic=self.token + name, from_concept=concept, to_concept=concept,
            public_access=kwargs['public_access'])
        for version, access in versions:
            release = factory(
                **{**kwargs, 'public_access': access}, mnemonic=source.mnemonic, version=version, released=True)
            for resource in (concept, mapping):
                resource.get_latest_version().sources.add(release)
        return source

    @staticmethod
    def index(*sources):
        CollectionDocument().update(
            Collection.objects.filter(organization__in=[source.organization for source in sources]), refresh=True)
        ConceptDocument().update(Concept.objects.filter(parent__in=sources), refresh=True)
        MappingDocument().update(Mapping.objects.filter(parent__in=sources), refresh=True)

    def get_facet(self, url, user, with_head=False, **headers):
        if user:
            headers['HTTP_AUTHORIZATION'] = 'Token ' + user.get_token()
        response = self.client.get(url, **headers)
        self.assertEqual(response.status_code, 200, url)
        return {name: count for name, count, _ in response.data['facets']['fields']['source_version']
                if with_head or name != HEAD}

    def test_a_search_of_every_source(self):
        for kind in ('concepts', 'mappings'):
            for user, counts in [(None, {'1': 1, '2': 1}), (self.outsider, {'1': 1, '2': 1}),
                                 (self.member, {'1': 1, '2': 2, '3': 1}), (self.admin, {'1': 1, '2': 2, '3': 1}),
                                 (self.staff, {'1': 1, '2': 2, '3': 1})]:
                url = f'/{kind}/?q={self.token}'
                with self.subTest(kind=kind, user=user):
                    self.assertEqual(self.get_facet(url + '&facetsOnly=true', user), counts)
                    self.assertEqual(self.get_facet(url, user, HTTP_INCLUDEFACETS='true'), counts)

    def test_private_sources_with_a_version_of_the_same_name(self):
        """
        A search outside a collection matches nothing in them, so they add no request, and nothing to the one that counts
        a name again without a public source's private version.
        """
        public_source = self.create_source('open', [('1', ACCESS_TYPE_VIEW)], organization=self.other_org)
        versions = [('1', ACCESS_TYPE_VIEW), ('2', ACCESS_TYPE_NONE)]
        private_sources = [
            self.create_source('hidden1', versions, public_access=ACCESS_TYPE_NONE, organization=OrganizationFactory()),
            self.create_source('hidden2', versions, public_access=ACCESS_TYPE_NONE, organization=self.other_org),
            self.create_source(
                'hidden3', versions, public_access=ACCESS_TYPE_NONE, factory=UserSourceFactory, user=self.owner)]
        self.index(public_source, *private_sources)
        for kind in ('concepts', 'mappings'):
            for user in (None, self.outsider):
                with self.subTest(kind=kind, user=user):
                    counts, requests = self.get_facet_and_requests(
                        f'/{kind}/?source={public_source.mnemonic}&facetsOnly=true', user)
                    self.assertEqual(counts, {'1': 1})
                    self.assertEqual(len(requests), 1)
                    counts, requests = self.get_facet_and_requests(f'/{kind}/?q={self.token}&facetsOnly=true', user)
                    self.assertEqual(counts, {'1': 2, '2': 1})
                    self.assertIn(self.source.mnemonic, requests[-1])
                    self.assertNotIn(self.token + 'hidden', ''.join(requests))

    def get_facet_and_requests(self, url, user):
        """The facet, and the requests to Elasticsearch it took."""
        with patch.object(
                Transport, 'perform_request', autospec=True, side_effect=Transport.perform_request) as perform_request:
            facet = self.get_facet(url, user)
        return facet, [json.dumps(call.kwargs['body']) for call in perform_request.call_args_list]

    def test_an_inactive_source_s_versions_aren_t_counted(self):
        """Its matches stay in the index, and it has no HEAD to tell whether the search matches them."""
        source = self.create_source('old', [('1', ACCESS_TYPE_VIEW)], organization=self.other_org)
        self.index(source)
        url = f'/concepts/?q={self.token}&facetsOnly=true'
        self.assertEqual(self.get_facet(url, None), {'1': 2, '2': 1})
        Source.objects.filter(mnemonic=source.mnemonic).update(is_active=False)
        self.assertEqual(self.get_facet(url, None), {'1': 1, '2': 1})

    def test_a_search_of_one_source_or_owner(self):
        for kind in ('concepts', 'mappings'):
            for params in (f'source={self.source.mnemonic}', f'owner={self.org.mnemonic}&ownerType=Organization'):
                for user, is_insider in [
                        (None, False), (self.outsider, False), (self.member, True), (self.staff, True)]:
                    with self.subTest(kind=kind, params=params, user=user):
                        counts = {'1': 1, '2': 1} if is_insider else {'1': 1}
                        if is_insider and 'owner' in params:
                            counts['3'] = 1
                        self.assertEqual(
                            self.get_facet(f'/{kind}/?q={self.token}&{params}&facetsOnly=true', user), counts)

    def test_a_collection_s_members(self):
        """Anyone who can view the collection sees its members, the private source's too, but not its versions."""
        for kind in ('concepts', 'mappings'):
            for path in ('', f'HEAD/expansions/{self.expansion.mnemonic}/'):
                for user, counts in [(None, {'1': 1, '2': 1}), (self.outsider, {'1': 1, '2': 1}),
                                     (self.member, {'1': 1, '2': 2, '3': 1}), (self.staff, {'1': 1, '2': 2, '3': 1})]:
                    with self.subTest(kind=kind, path=path, user=user):
                        self.assertEqual(
                            self.get_facet(f'{self.collection.uri}{path}{kind}/?facetsOnly=true', user), counts)

    def test_a_member_s_own_collection_of_another_owner_s_private_source(self):
        """They find its members there without access to the source, and none of its versions, HEAD included."""
        private_source = self.create_source(
            'theirs', [('6', ACCESS_TYPE_NONE)], organization=self.other_org, public_access=ACCESS_TYPE_NONE)
        for kind, model in [('concepts', Concept), ('mappings', Mapping)]:
            url = f'{self.collection.uri}{kind}/?facetsOnly=true'
            before = self.get_facet(url, self.member, with_head=True)
            getattr(self.expansion, kind).add(*model.objects.filter(parent=private_source, is_latest_version=True))
            self.index(private_source)
            with self.subTest(kind=kind):
                self.assertEqual(self.get_facet(url, self.member, with_head=True), before)
                self.assertEqual(
                    self.get_facet(url, self.staff, with_head=True), {**before, HEAD: before[HEAD] + 1, '6': 1})

    def test_a_search_of_the_latest_releases(self):
        """The org's source's latest release is public, and an older one, which holds the same matches, isn't."""
        newest = OrganizationSourceFactory(
            organization=self.org, mnemonic=self.source.mnemonic, version='7', released=True)
        for model in (Concept, Mapping):
            for revision in model.objects.filter(parent=self.source, is_latest_version=True):
                revision.sources.add(newest)
        self.index(self.source)
        for kind in ('concepts', 'mappings'):
            for user, counts in [(None, {'1': 1, '7': 1}), (self.outsider, {'1': 1, '7': 1}),
                                 (self.member, {'1': 1, '2': 1, '7': 1}), (self.staff, {'1': 1, '2': 1, '7': 1})]:
                with self.subTest(kind=kind, user=user):
                    self.assertEqual(self.get_facet(
                        f'/{kind}/?source={self.source.mnemonic}&facetsOnly=true', user,
                        HTTP_INCLUDESEARCHLATEST='true'), counts)

    def test_a_renamed_user_s_private_version(self):
        """The index and their repositories' URLs keep the old name."""
        source = self.create_source('own', [('2', ACCESS_TYPE_NONE)], factory=UserSourceFactory, user=self.owner)
        ConceptDocument().update(Concept.objects.filter(parent=source), refresh=True)
        UserProfile.objects.filter(id=self.owner.id).update(username='renamed')
        url = f'/concepts/?q={self.token}&facetsOnly=true'
        self.assertEqual(self.get_facet(url, None), {'1': 1, '2': 1})

    def test_a_version_the_index_still_names_after_it_s_gone_isn_t_counted(self):
        url = f'/concepts/?q={self.token}&facetsOnly=true'
        Source.objects.filter(mnemonic=self.private_source.mnemonic, version='3').delete()
        self.assertEqual(self.get_facet(url, self.member), {'1': 1, '2': 2})

    def test_retired_matches_are_counted_as_the_search_lists_them(self):
        for model in (Concept, Mapping):
            model.objects.filter(parent=self.other_source).update(retired=True)
        self.index(self.other_source)
        for kind in ('concepts', 'mappings'):
            url = f'/{kind}/?q={self.token}&facetsOnly=true'
            with self.subTest(kind=kind):
                self.assertEqual(self.get_facet(url, None), {'1': 1})
                self.assertEqual(self.get_facet(url + '&includeRetired=true', None), {'1': 1, '2': 1})

    def test_a_private_head_hides_its_versions_whatever_their_own_access(self):
        source = self.create_source('closed', [('4', ACCESS_TYPE_VIEW)], public_access=ACCESS_TYPE_NONE)
        self.expansion.concepts.add(*Concept.objects.filter(parent=source, is_latest_version=True))
        self.index(source)
        url = f'{self.collection.uri}concepts/?facetsOnly=true'
        for user, is_insider in [(None, False), (self.outsider, False), (self.member, True), (self.staff, True)]:
            with self.subTest(user=user):
                self.assertEqual('4' in self.get_facet(url, user), is_insider)

    def test_a_user_s_own_private_versions_are_counted_for_them(self):
        source = self.create_source('own', [('5', ACCESS_TYPE_NONE)], factory=UserSourceFactory, user=self.owner)
        ConceptDocument().update(Concept.objects.filter(parent=source), refresh=True)
        for user, counts in [(None, {}), (self.member, {}), (self.owner, {'5': 1}), (self.staff, {'5': 1})]:
            with self.subTest(user=user):
                self.assertEqual(self.get_facet(f'/concepts/?source={source.mnemonic}&facetsOnly=true', user), counts)
