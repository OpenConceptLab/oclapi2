from io import StringIO
from urllib.parse import quote
from uuid import uuid4

from django.core.cache import cache
from django.core.management import call_command
from django.db.models import F
from django.test import override_settings, tag
from elasticsearch_dsl.connections import connections
from rest_framework.exceptions import ErrorDetail

from core.collections.tests.factories import OrganizationCollectionFactory, ExpansionFactory
from core.common.mixins import FACETS_CACHE_SUFFIX
from core.common.tests import OCLAPITestCase
from core.concepts.tests.factories import ConceptFactory, ConceptNameFactory
from core.integration_tests.test_utils import SourceChildListQueryCountMixin
from core.mappings.constants import SAME_AS
from core.mappings.documents import MappingDocument
from core.mappings.models import Mapping
from core.mappings.serializers import MappingListSerializer, MappingDetailSerializer
from core.mappings.tests.factories import MappingFactory
from core.orgs.tests.factories import OrganizationFactory
from core.sources.tests.factories import UserSourceFactory, OrganizationSourceFactory
from core.url_registry.factories import GlobalURLRegistryFactory
from core.users.models import UserProfile
from core.users.tests.factories import UserProfileFactory


@tag('es')
class MappingListPageSizeTest(OCLAPITestCase):
    @override_settings(LIST_MAX_LIMIT=1)
    def test_page_size_capped(self):
        mapping = MappingFactory()
        MappingFactory(parent=mapping.parent)
        MappingDocument().update(mapping.parent.mappings_set.all())

        for url in (mapping.parent.mappings_url, '/mappings/'):
            response = self.client.get(url + '?limit=1000')
            self.assertEqual(response.status_code, 200, url)
            self.assertEqual(len(response.data), 1, url)
            self.assertEqual(response['num_returned'], '1', url)
            self.assertEqual(response['pages'], '2', url)

        response = self.client.get(mapping.parent.mappings_url + '?limit=1000&page=2')
        self.assertEqual(len(response.data), 1)
        self.assertNotIn('next', response)


@tag('es')
class MappingRetiredFacetCountsTest(OCLAPITestCase):
    """
    Facet counts follow the retired rule the results follow, and the retired facet counts both values.
    See OpenConceptLab/ocl_issues#3057.
    """
    def setUp(self):
        super().setUp()
        org = OrganizationFactory()
        self.source = OrganizationSourceFactory(organization=org, mnemonic='RetiredFacetsSource')
        mappings = [
            MappingFactory(mnemonic='ActiveSameAs', parent=self.source, map_type=SAME_AS),
            MappingFactory(mnemonic='ActiveNarrower', parent=self.source, map_type='NARROWER-THAN'),
            MappingFactory(mnemonic='RetiredSameAs', parent=self.source, map_type=SAME_AS, retired=True),
        ]
        versions = [mapping.get_latest_version() for mapping in mappings]
        self.source.mappings.add(*versions)
        self.collection = OrganizationCollectionFactory(organization=org, mnemonic='RetiredFacetsCollection')
        self.expansion = ExpansionFactory(mnemonic='e1', collection_version=self.collection)
        self.collection.expansion_uri = self.expansion.uri
        self.collection.save()
        self.expansion.mappings.add(*versions)
        MappingDocument().update(self.source.mappings_set.all())

    def get_facet_counts(self, url):
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        facets = response.data['facets']['fields']
        return (
            {value: count for value, count, _ in facets['mapType']},
            {value: count for value, count, _ in facets['retired']}
        )

    def get_ids(self, url):
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        return sorted(mapping['id'] for mapping in response.data)

    def test_source(self):
        url = self.source.mappings_url
        both = {'false': 2, 'true': 1}

        self.assertEqual(
            self.get_facet_counts(url + '?facetsOnly=true'), ({'same-as': 1, 'narrower-than': 1}, both))
        self.assertEqual(
            self.get_facet_counts(url + '?facetsOnly=true&includeRetired=true'),
            ({'same-as': 2, 'narrower-than': 1}, both))
        self.assertEqual(
            self.get_facet_counts(url + '?facetsOnly=true&retired=false'), ({'same-as': 1, 'narrower-than': 1}, both))
        self.assertEqual(
            self.get_facet_counts(url + '?facetsOnly=true&includeRetired=false'),
            ({'same-as': 1, 'narrower-than': 1}, both))
        self.assertEqual(self.get_ids(url + f'?mapType={SAME_AS}'), ['ActiveSameAs'])
        self.assertEqual(
            self.get_ids(url + f'?mapType={SAME_AS}&includeRetired=true'), ['ActiveSameAs', 'RetiredSameAs'])

    def test_expansion(self):
        url = self.expansion.url + 'mappings/'
        both = {'false': 2, 'true': 1}

        self.assertEqual(
            self.get_facet_counts(url + '?facetsOnly=true'), ({'same-as': 2, 'narrower-than': 1}, both))
        self.assertEqual(
            self.get_facet_counts(url + '?facetsOnly=true&includeRetired=false'),
            ({'same-as': 1, 'narrower-than': 1}, both))
        self.assertEqual(
            self.get_facet_counts(url + '?facetsOnly=true&retired=false'), ({'same-as': 1, 'narrower-than': 1}, both))
        self.assertEqual(self.get_ids(url), ['ActiveNarrower', 'ActiveSameAs', 'RetiredSameAs'])
        self.assertEqual(self.get_ids(url + '?includeRetired=false'), ['ActiveNarrower', 'ActiveSameAs'])
        self.assertEqual(self.get_ids(url + f'?mapType={SAME_AS}&includeRetired=false'), ['ActiveSameAs'])

    def test_collection(self):
        url = self.collection.mappings_url
        both = {'false': 2, 'true': 1}

        self.assertEqual(self.get_ids(url), ['ActiveNarrower', 'ActiveSameAs', 'RetiredSameAs'])
        self.assertEqual(self.get_ids(url + '?includeRetired=false'), ['ActiveNarrower', 'ActiveSameAs'])
        self.assertEqual(self.get_ids(url + f'?mapType={SAME_AS}'), ['ActiveSameAs', 'RetiredSameAs'])
        self.assertEqual(self.get_ids(url + f'?mapType={SAME_AS}&retired=false'), ['ActiveSameAs'])
        self.assertEqual(
            self.get_facet_counts(url + '?facetsOnly=true'), ({'same-as': 2, 'narrower-than': 1}, both))
        self.assertEqual(
            self.get_facet_counts(url + '?facetsOnly=true&includeRetired=true'),
            ({'same-as': 2, 'narrower-than': 1}, both))
        self.assertEqual(
            self.get_facet_counts(url + '?facetsOnly=true&includeRetired=false'),
            ({'same-as': 1, 'narrower-than': 1}, both))
        self.assertEqual(
            self.get_facet_counts(url + '?facetsOnly=true&retired=false'), ({'same-as': 1, 'narrower-than': 1}, both))


class MappingListViewTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.user = UserProfileFactory()
        self.token = self.user.get_token()

    def test_get_200(self):
        response = self.client.get('/mappings/', format='json')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 0)

        mapping = MappingFactory()
        response = self.client.get('/mappings/', format='json')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)

        response = self.client.get('/mappings/?brief=true&checksums=true', format='json')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)

        response = self.client.get(mapping.parent.mappings_url, format='json')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)

        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        collection.expansion_uri = expansion.uri
        collection.save()

        response = self.client.get(collection.mappings_url, format='json')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 0)

        collection.add_expressions({'expressions': [mapping.uri]}, collection.created_by)

        response = self.client.get(collection.mappings_url + '?includeReferences=true', format='json')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(len(response.data[0]['references']), 1)
        self.assertEqual(response.data[0]['references'][0]['expression'], mapping.uri)
        self.assertEqual(response.data[0]['references'][0]['uri'], collection.references.first().uri)

        response = self.client.get(collection.mappings_url, format='json')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['references'], [collection.references.first().uri])

        response = self.client.get(
            mapping.parent.mappings_url + '?lookupConcepts=true',
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['from_concept']['id'], mapping.from_concept.mnemonic)
        self.assertEqual(response.data[0]['to_concept']['id'], mapping.to_concept.mnemonic)

    def test_post_400(self):
        source = UserSourceFactory(user=self.user)

        response = self.client.post(
            source.mappings_url,
            {'foo': 'bar'},
            HTTP_AUTHORIZATION='Token ' + self.token,
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.data,
            {
                'map_type': [ErrorDetail(string='This field is required.', code='required')]
            }
        )

    def test_post_201(self):
        source = UserSourceFactory(user=self.user)
        concept1 = ConceptFactory(parent=source)
        concept2 = ConceptFactory(parent=source)

        response = self.client.post(
            source.mappings_url,
            {
                'map_type': 'same as',
                'from_concept_url': concept2.uri,
                'to_concept_url': concept1.uri
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data['map_type'], 'same as')
        self.assertEqual(response.data['from_concept_code'], concept2.mnemonic)
        self.assertEqual(response.data['to_concept_code'], concept1.mnemonic)
        mapping = source.mappings.first()
        self.assertEqual(mapping.from_concept.id, concept2.id)
        self.assertEqual(mapping.from_source.id, concept2.parent.id)
        self.assertEqual(mapping.to_concept.id, concept1.id)
        self.assertEqual(mapping.to_source.id, concept1.parent.id)
        self.assertEqual(mapping.from_source_url, concept2.parent.uri)
        self.assertEqual(mapping.to_source_url, concept1.parent.uri)
        self.assertEqual(mapping.from_source_version, None)
        self.assertEqual(mapping.to_source_version, None)
        self.assertEqual(mapping.from_concept_name, None)
        self.assertEqual(mapping.to_concept_name, None)

        response = self.client.post(
            source.mappings_url,
            {
                'map_type': 'same as',
                'from_concept_url': concept2.uri,
                'to_concept_url': concept1.uri
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.data, {"__all__": ["Parent, map_type, from_concept, to_source, to_concept_code must be unique."]}
        )

        response = self.client.post(
            source.mappings_url,
            {'map_type': 'same as', 'from_concept_url': concept2.uri, 'to_concept_url': concept2.uri},
            HTTP_AUTHORIZATION='Token ' + self.token,
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data['map_type'], 'same as')
        self.assertEqual(response.data['from_concept_code'], concept2.mnemonic)
        self.assertEqual(response.data['to_concept_code'], concept2.mnemonic)

    def test_post_to_concept_does_not_exists_201(self):
        source = UserSourceFactory(user=self.user)
        concept = ConceptFactory(parent=source)

        response = self.client.post(
            source.mappings_url,
            {
                "map_type": "Same As",
                "from_concept_url": concept.get_latest_version().uri,
                "to_concept_url": "/orgs/WHO/sources/ICPC-2/concepts/A73/"
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data['from_source_url'], source.uri)
        self.assertEqual(response.data['from_source_version'], None)
        self.assertEqual(response.data['from_concept_code'], concept.mnemonic)
        self.assertEqual(response.data['from_concept_name'], None)
        self.assertEqual(response.data['to_source_url'], '/orgs/WHO/sources/ICPC-2/')
        self.assertEqual(response.data['to_source_version'], None)
        self.assertEqual(response.data['to_concept_code'], 'A73')
        self.assertEqual(response.data['to_concept_name'], None)
        mapping = source.mappings.first()
        self.assertIsNone(mapping.to_concept_id)

    def test_post_to_concept_exists_and_bad_to_concept_url(self):
        source = UserSourceFactory(user=self.user)
        concept = ConceptFactory(parent=source)
        to_concept = ConceptFactory(mnemonic='to-concept')

        response = self.client.post(
            source.mappings_url,
            {
                "map_type": "Same As",
                "from_concept_url": concept.get_latest_version().uri,
                "to_concept_url": to_concept.url.rstrip('/')  # removes last '/'
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data['from_source_url'], source.uri)
        self.assertEqual(response.data['from_source_version'], None)
        self.assertEqual(response.data['from_concept_code'], concept.mnemonic)
        self.assertEqual(response.data['from_concept_name'], None)
        self.assertEqual(response.data['to_source_url'], to_concept.parent.url)
        self.assertEqual(response.data['to_source_version'], None)
        self.assertEqual(response.data['to_concept_code'], 'to-concept')
        self.assertEqual(response.data['to_concept_name'], None)
        mapping = source.mappings.first()
        self.assertEqual(mapping.to_concept_id, to_concept.id)

    def test_post_everything_exists_201(self):
        source1 = UserSourceFactory(user=self.user)
        source2 = UserSourceFactory(user=self.user)
        concept1 = ConceptFactory(parent=source1)
        concept2 = ConceptFactory(parent=source2)

        response = self.client.post(
            source1.mappings_url,
            {
                "map_type": "Same As",
                "from_concept_url": concept1.get_latest_version().uri,
                "to_concept_url": concept2.get_latest_version().uri,
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data['from_source_url'], source1.uri)
        self.assertEqual(response.data['from_source_version'], None)
        self.assertEqual(response.data['from_concept_code'], concept1.mnemonic)
        self.assertEqual(response.data['from_concept_name'], None)
        self.assertEqual(response.data['to_source_url'], source2.uri)
        self.assertEqual(response.data['to_source_version'], None)
        self.assertEqual(response.data['to_concept_code'], concept2.mnemonic)
        self.assertEqual(response.data['to_concept_name'], None)
        mapping = source1.mappings.first()
        self.assertEqual(mapping.from_concept, concept1.get_latest_version())
        self.assertEqual(mapping.to_concept, concept2.get_latest_version())
        self.assertEqual(mapping.to_source, source2)
        self.assertEqual(mapping.from_source, source1)

    def test_post_to_concept_does_not_exists_with_resolved_payload_201(self):
        source = UserSourceFactory(user=self.user)
        concept = ConceptFactory(parent=source)

        response = self.client.post(
            source.mappings_url,
            {
                "map_type": "Same As",
                "from_concept_url": concept.get_latest_version().uri,
                "to_source_url": "/orgs/WHO/sources/ICPC-2/",
                "to_concept_code": "A73",
                "to_concept_name": "Malaria"
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data['from_source_url'], source.uri)
        self.assertEqual(response.data['from_source_version'], None)
        self.assertEqual(response.data['from_concept_code'], concept.mnemonic)
        self.assertEqual(response.data['from_concept_name'], None)
        self.assertEqual(response.data['to_source_url'], '/orgs/WHO/sources/ICPC-2/')
        self.assertEqual(response.data['to_source_version'], None)
        self.assertEqual(response.data['to_concept_code'], 'A73')
        self.assertEqual(response.data['to_concept_name'], 'Malaria')

    def test_post_with_source_versions_201(self):
        source1 = UserSourceFactory(user=self.user, mnemonic='source1')
        source1_v1 = UserSourceFactory(
            user=source1.parent, mnemonic=source1.mnemonic, version='v1.1'
        )
        concept1 = ConceptFactory(parent=source1, sources=[source1_v1])

        source2 = UserSourceFactory(user=self.user, mnemonic='source2')
        source2_v1 = UserSourceFactory(
            user=source2.parent, mnemonic=source1.mnemonic, version='v2.1'
        )
        concept2 = ConceptFactory(parent=source2, sources=[source2_v1])

        response = self.client.post(
            source1.mappings_url,
            {
                "map_type": "Same As",
                "from_concept_url": concept1.get_latest_version().uri,
                "from_source_version": "v1.1",
                "to_concept_url": concept2.get_latest_version().uri,
                "to_source_version": "v2.1"
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data['from_source_url'], source1.uri)
        self.assertEqual(response.data['from_source_version'], 'v1.1')
        self.assertEqual(response.data['from_concept_code'], concept1.mnemonic)
        self.assertEqual(response.data['from_concept_name'], None)
        self.assertEqual(response.data['to_source_url'], source2.uri)
        self.assertEqual(response.data['to_source_version'], 'v2.1')
        self.assertEqual(response.data['to_concept_code'], concept2.mnemonic)
        self.assertEqual(response.data['to_concept_name'], None)
        mapping = source1.mappings.first()
        self.assertEqual(mapping.from_concept, concept1.get_latest_version())
        self.assertEqual(mapping.to_concept, concept2.get_latest_version())
        self.assertEqual(mapping.to_source, source2)
        self.assertEqual(mapping.from_source, source1)

    def test_post_with_source_versions_without_to_concept_exists_201(self):
        source = UserSourceFactory(user=self.user, mnemonic='source')
        source_v1 = UserSourceFactory(
            user=source.parent, mnemonic=source.mnemonic, version='v1.1'
        )
        concept = ConceptFactory(parent=source, sources=[source_v1])

        response = self.client.post(
            source.mappings_url,
            {
                "map_type": "Same As",
                "from_concept_url": concept.get_latest_version().uri,
                "from_source_version": "v1.1",
                "to_source_url": "/orgs/WHO/sources/ICPC-2/",
                "to_source_version": "v11",
                "to_concept_code": "A73",
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data['from_source_url'], source.uri)
        self.assertEqual(response.data['from_source_version'], 'v1.1')
        self.assertEqual(response.data['from_concept_code'], concept.mnemonic)
        self.assertEqual(response.data['from_concept_name'], None)
        self.assertEqual(response.data['to_source_url'], "/orgs/WHO/sources/ICPC-2/")
        self.assertEqual(response.data['to_source_version'], 'v11')
        self.assertEqual(response.data['to_concept_code'], 'A73')
        self.assertEqual(response.data['to_concept_name'], None)
        mapping = source.mappings.first()
        self.assertEqual(mapping.from_concept, concept.get_latest_version())
        self.assertIsNone(mapping.to_concept_id)
        self.assertIsNone(mapping.to_source_id)

        concept2 = ConceptFactory(parent=source, sources=[source_v1], names=[ConceptNameFactory.build()])
        self.assertIsNotNone(concept2.display_name)

        response = self.client.post(
            source.mappings_url,
            {
                "map_type": "Same As",
                "from_concept_url": concept2.get_latest_version().uri,
                "from_source_version": "v1.1",
                "to_source_url": "/orgs/WHO/sources/ICPC-2/v11/",
                "to_concept_code": "A73",
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data['from_source_url'], source.uri)
        self.assertEqual(response.data['from_source_version'], 'v1.1')
        self.assertEqual(response.data['from_concept_code'], concept2.mnemonic)
        self.assertEqual(response.data['from_concept_name'], None)
        self.assertEqual(response.data['to_source_url'], "/orgs/WHO/sources/ICPC-2/")
        self.assertEqual(response.data['to_source_version'], 'v11')
        self.assertEqual(response.data['to_concept_code'], 'A73')
        self.assertEqual(response.data['to_concept_name'], None)
        mapping = source.mappings.last()
        self.assertEqual(mapping.from_concept, concept2.get_latest_version())
        self.assertIsNone(mapping.to_concept_id)
        self.assertIsNone(mapping.to_source_id)

        response = self.client.post(
            source.mappings_url,
            {
                "map_type": "Same As",
                "from_concept_url": concept2.get_latest_version().uri,
                "from_source_version": "v1.1",
                "to_source_url": "/orgs/WHO/sources/ICPC-2/v11/",
                "to_concept_code": "A73",
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.data, {'__all__': ['Parent, map_type, from_concept, to_source, to_concept_code must be unique.']}
        )

    def test_post_without_to_and_from_concept_url_201(self):
        source = UserSourceFactory(user=self.user, mnemonic='source')
        response = self.client.post(
            source.mappings_url,
            {
                "map_type": "Same As",
                "from_source_url": source.uri,
                "from_source_version": "2.46",
                "from_concept_code": "32700-7",
                "from_concept_name": "Microscopic observation [Identifier] in Blood by Malaria smear",
                "to_source_url": "/orgs/WHO/sources/ICPC-2/",
                "to_source_version": "v11",
                "to_concept_code": "A73",
                "to_concept_name": "Malaria"
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data['from_source_url'], source.uri)
        self.assertEqual(response.data['from_source_version'], '2.46')
        self.assertEqual(response.data['from_concept_code'], '32700-7')
        self.assertEqual(
            response.data['from_concept_name'], 'Microscopic observation [Identifier] in Blood by Malaria smear'
        )
        self.assertEqual(response.data['to_source_url'], "/orgs/WHO/sources/ICPC-2/")
        self.assertEqual(response.data['to_source_version'], 'v11')
        self.assertEqual(response.data['to_concept_code'], 'A73')
        self.assertEqual(response.data['to_concept_name'], 'Malaria')
        mapping = source.mappings.first()
        self.assertIsNone(mapping.from_concept_id)
        self.assertIsNone(mapping.to_concept_id)
        self.assertIsNone(mapping.to_source_id)

        org = OrganizationFactory(mnemonic='WHO')
        source = OrganizationSourceFactory(organization=org, mnemonic='ICPC-2')
        source.update_mappings()

        mapping.refresh_from_db()
        self.assertEqual(mapping.to_source_url, source.uri)
        self.assertEqual(mapping.to_source, source)
        self.assertIsNone(mapping.to_concept)

        concept = ConceptFactory(
            parent=source, mnemonic='A73', names=[ConceptNameFactory.build(name='Malaria Updated')])
        concept.update_mappings()
        mapping.refresh_from_db()
        self.assertEqual(mapping.to_concept_code, 'A73')
        self.assertEqual(mapping.to_concept_name, 'Malaria')
        self.assertEqual(mapping.to_source, source)
        self.assertEqual(mapping.to_source, concept.parent)
        self.assertEqual(mapping.to_concept, concept)

        org.members.add(self.user)
        response = self.client.post(
            source.mappings_url,
            {
                "map_type": "Same As",
                "from_concept_code": "foo",
                "from_concept_name": "foo",
                "to_concept_code": "bar",
                "to_concept_name": "bar"
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data['from_concept_code'], 'foo')
        self.assertEqual(response.data['from_concept_name'], 'foo')
        self.assertEqual(response.data['to_concept_code'], 'bar')
        self.assertEqual(response.data['to_concept_name'], 'bar')
        self.assertIsNone(response.data['to_source_name'])

    def test_post_using_canonical_url_201(self):  # pylint: disable=too-many-statements
        source = UserSourceFactory(user=self.user, mnemonic='source')
        response = self.client.post(
            source.mappings_url,
            {
                "map_type": "Same As",
                "from_source_url": "http://loinc.org",
                "from_source_version": "2.46",
                "from_concept_code": "32700-7",
                "from_concept_name": "Microscopic observation [Identifier] in Blood by Malaria smear",
                "to_source_url": "http://who.int/ICPC-2",
                "to_source_version": "v11",
                "to_concept_code": "A73",
                "to_concept_name": "Malaria"
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data['from_source_url'], 'http://loinc.org')
        self.assertEqual(response.data['from_source_version'], '2.46')
        self.assertEqual(response.data['from_concept_code'], '32700-7')
        self.assertEqual(
            response.data['from_concept_name'], 'Microscopic observation [Identifier] in Blood by Malaria smear'
        )
        self.assertEqual(response.data['to_source_url'], "http://who.int/ICPC-2")
        self.assertEqual(response.data['to_source_version'], 'v11')
        self.assertEqual(response.data['to_concept_code'], 'A73')
        self.assertEqual(response.data['to_concept_name'], 'Malaria')
        mapping = source.mappings.first()
        self.assertIsNone(mapping.from_concept_id)
        self.assertIsNone(mapping.to_concept_id)
        self.assertIsNone(mapping.to_source_id)

        to_source = OrganizationSourceFactory(canonical_url="http://who.int/ICPC-2")
        GlobalURLRegistryFactory(url=to_source.canonical_url, namespace=to_source.organization.uri)
        to_source.update_mappings()
        mapping.refresh_from_db()

        self.assertEqual(mapping.to_source_url, to_source.canonical_url)
        self.assertEqual(mapping.to_source, to_source)
        self.assertEqual(mapping.to_source_version, 'v11')

        concept = ConceptFactory(parent=to_source, mnemonic='A73', names=[ConceptNameFactory.build(name='foobar')])
        concept.update_mappings()

        mapping.refresh_from_db()
        self.assertEqual(mapping.to_concept, concept)
        self.assertTrue(mapping.to_concept_code == concept.mnemonic == 'A73')
        self.assertEqual(mapping.to_concept_name, 'Malaria')
        self.assertNotEqual(concept.display_name, 'Malaria')
        self.assertEqual(mapping.from_concept, None)
        self.assertEqual(mapping.from_source, None)

        from_source = OrganizationSourceFactory(canonical_url="http://loinc.org")
        GlobalURLRegistryFactory(url=from_source.canonical_url, namespace=from_source.organization.uri)
        from_source.update_mappings()
        mapping.refresh_from_db()

        self.assertTrue(mapping.from_source_url == from_source.canonical_url == "http://loinc.org")
        self.assertEqual(mapping.from_source_version, "2.46")
        self.assertEqual(mapping.from_source, from_source)

        concept = ConceptFactory(
            parent=from_source, mnemonic='32700-7', names=[ConceptNameFactory.build(name='foobar')])
        concept.update_mappings()

        mapping.refresh_from_db()
        self.assertEqual(mapping.from_concept, concept)
        self.assertTrue(mapping.from_concept_code == concept.mnemonic == '32700-7')
        self.assertEqual(mapping.from_concept_name, 'Microscopic observation [Identifier] in Blood by Malaria smear')
        self.assertNotEqual(concept.display_name, 'Microscopic observation [Identifier] in Blood by Malaria smear')

        # retrievals with lookups
        response = self.client.get(
            mapping.uri,
            HTTP_AUTHORIZATION='Token ' + self.token,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['url'], mapping.uri)
        self.assertTrue('from_concept' not in response.data)
        self.assertTrue('to_concept' not in response.data)
        self.assertTrue('from_source' not in response.data)
        self.assertTrue('to_source' not in response.data)

        response = self.client.get(
            mapping.uri + '?lookupConcepts=false',
            HTTP_AUTHORIZATION='Token ' + self.token,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['url'], mapping.uri)
        self.assertTrue('from_concept' not in response.data)
        self.assertTrue('to_concept' not in response.data)
        self.assertTrue('from_source' not in response.data)
        self.assertTrue('to_source' not in response.data)

        response = self.client.get(
            mapping.uri + '?lookupConcepts=true',
            HTTP_AUTHORIZATION='Token ' + self.token,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['url'], mapping.uri)
        self.assertIsNotNone(response.data['from_concept'])
        self.assertIsNotNone(response.data['to_concept'])
        self.assertTrue('from_source' not in response.data)
        self.assertTrue('to_source' not in response.data)

        response = self.client.get(
            mapping.uri + '?lookupFromConcept=true',
            HTTP_AUTHORIZATION='Token ' + self.token,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['url'], mapping.uri)
        self.assertIsNotNone(response.data['from_concept'])
        self.assertTrue('to_concept' not in response.data)
        self.assertTrue('from_source' not in response.data)
        self.assertTrue('to_source' not in response.data)

        response = self.client.get(
            mapping.uri + '?lookupToConcept=true',
            HTTP_AUTHORIZATION='Token ' + self.token,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['url'], mapping.uri)
        self.assertIsNotNone(response.data['to_concept'])
        self.assertTrue('from_concept' not in response.data)
        self.assertTrue('from_source' not in response.data)
        self.assertTrue('to_source' not in response.data)

        response = self.client.get(
            mapping.uri + '?lookupSources=true',
            HTTP_AUTHORIZATION='Token ' + self.token,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['url'], mapping.uri)
        self.assertTrue('from_concept' not in response.data)
        self.assertTrue('to_concept' not in response.data)
        self.assertIsNotNone(response.data['from_source'])
        self.assertIsNotNone(response.data['to_source'])

        response = self.client.get(
            mapping.uri + '?lookupFromSource=true',
            HTTP_AUTHORIZATION='Token ' + self.token,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['url'], mapping.uri)
        self.assertTrue('from_concept' not in response.data)
        self.assertTrue('to_concept' not in response.data)
        self.assertIsNotNone(response.data['from_source'])
        self.assertTrue('to_source' not in response.data)

        response = self.client.get(
            mapping.uri + '?lookupToSource=true',
            HTTP_AUTHORIZATION='Token ' + self.token,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['url'], mapping.uri)
        self.assertTrue('from_concept' not in response.data)
        self.assertTrue('to_concept' not in response.data)
        self.assertIsNotNone(response.data['to_source'])
        self.assertTrue('from_source' not in response.data)

        response = self.client.get(
            mapping.uri + '?lookupFromSource=true&lookupToSource=true',
            HTTP_AUTHORIZATION='Token ' + self.token,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['url'], mapping.uri)
        self.assertTrue('from_concept' not in response.data)
        self.assertTrue('to_concept' not in response.data)
        self.assertIsNotNone(response.data['from_source'])
        self.assertIsNotNone(response.data['to_source'])


class MappingRetrieveUpdateDestroyViewTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.user = UserProfileFactory()
        self.token = self.user.get_token()
        self.source = UserSourceFactory(user=self.user)
        self.mapping = MappingFactory(parent=self.source)

    def test_get_200(self):
        response = self.client.get(self.mapping.uri, format='json')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['uuid'], str(self.mapping.id))

    def test_get_404(self):
        response = self.client.get(
            self.source.mappings_url + '123/', format='json'
        )
        self.assertEqual(response.status_code, 404)

    def test_put_200(self):
        self.assertEqual(self.mapping.versions.count(), 1)
        self.assertEqual(self.mapping.get_latest_version().map_type, SAME_AS)

        response = self.client.put(
            self.mapping.uri,
            {'map_type': 'narrower than'},
            HTTP_AUTHORIZATION='Token ' + self.token,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['uuid'], str(self.mapping.get_latest_version().id))
        self.assertEqual(response.data['map_type'], 'narrower than')
        self.assertEqual(self.mapping.versions.count(), 2)
        self.assertEqual(self.mapping.get_latest_version().map_type, 'narrower than')

        self.mapping.refresh_from_db()
        self.assertEqual(self.mapping.map_type, 'narrower than')

    def test_put_200_sort_weight(self):
        self.assertEqual(self.mapping.versions.count(), 1)
        self.assertEqual(self.mapping.get_latest_version().sort_weight, None)

        response = self.client.put(
            self.mapping.uri,
            {'sort_weight': 1.67983},
            HTTP_AUTHORIZATION='Token ' + self.token,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['uuid'], str(self.mapping.get_latest_version().id))
        self.assertEqual(response.data['sort_weight'], 1.67983)
        self.assertEqual(self.mapping.versions.count(), 2)
        self.assertEqual(self.mapping.get_latest_version().sort_weight, 1.67983)

        self.mapping.refresh_from_db()
        self.assertEqual(self.mapping.sort_weight, 1.67983)

    def test_put_200_keeps_the_local_link_of_a_cloned_mapping(self):
        """A mapping cloned before clones fixed source URLs keeps its target URL on the origin; sending that URL and
        code back keeps the local link."""
        origin = OrganizationSourceFactory(mnemonic='CloneOrigin')
        ConceptFactory(parent=origin, mnemonic='To')
        local_from = ConceptFactory(parent=self.source, mnemonic='From')
        local_to = ConceptFactory(parent=self.source, mnemonic='To')
        cloned = MappingFactory.build(
            from_concept=local_from, to_concept=local_to, parent=self.source, map_type=SAME_AS)
        self.source.clone_mappings([cloned], self.user)
        Mapping.objects.filter(parent=self.source, from_concept_code='From').update(to_source_url=origin.uri)
        cloned = Mapping.objects.get(parent=self.source, from_concept_code='From', id=F('versioned_object_id'))
        self.assertEqual((cloned.from_concept_id, cloned.to_concept_id), (local_from.id, local_to.id))

        response = self.client.put(
            cloned.uri,
            {'to_source_url': origin.uri, 'to_concept_code': 'To', 'extras': {'edited': 'yes'}},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        cloned.refresh_from_db()
        self.assertEqual(cloned.extras, {'edited': 'yes'})
        self.assertEqual((cloned.from_concept_id, cloned.to_concept_id), (local_from.id, local_to.id))
        self.assertEqual(cloned.to_source_url, origin.uri)

    def test_put_400(self):
        self.assertEqual(self.mapping.versions.count(), 1)
        self.assertEqual(self.mapping.get_latest_version().map_type, SAME_AS)

        response = self.client.put(
            self.mapping.uri,
            {'map_type': ''},
            HTTP_AUTHORIZATION='Token ' + self.token,
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.data, {'map_type': [ErrorDetail(string='This field may not be blank.', code='blank')]}
        )
        self.assertEqual(self.mapping.versions.count(), 1)

    def test_delete_204(self):
        self.assertEqual(self.mapping.versions.count(), 1)
        self.assertFalse(self.mapping.get_latest_version().retired)

        response = self.client.delete(
            self.mapping.uri,
            HTTP_AUTHORIZATION='Token ' + self.token,
        )

        self.assertEqual(response.status_code, 204)
        self.assertEqual(self.mapping.versions.count(), 2)
        self.assertFalse(self.mapping.versions.first().retired)

        latest_version = self.mapping.get_latest_version()
        self.assertTrue(latest_version.retired)
        self.assertEqual(latest_version.comment, 'Mapping was retired')
        self.assertEqual(latest_version.retire_reason, None)

        self.mapping.refresh_from_db()
        self.assertTrue(self.mapping.retired)

    def test_hard_delete_403(self):
        response = self.client.delete(
            self.mapping.uri + '?hardDelete=true',
            HTTP_AUTHORIZATION='Token ' + self.token,
        )
        self.assertEqual(response.status_code, 403)

    def test_hard_delete_204(self):
        token = UserProfileFactory(is_superuser=True, is_staff=True).get_token()
        response = self.client.delete(
            self.mapping.uri + '?hardDelete=true',
            HTTP_AUTHORIZATION='Token ' + token,
        )

        self.assertEqual(response.status_code, 204)
        self.assertFalse(Mapping.objects.filter(id=self.mapping.id).exists())


class MappingSavedNameTest(OCLAPITestCase):
    """The name saved on a mapping for a concept is that concept's: it goes when that end becomes another one's."""
    def setUp(self):
        super().setUp()
        self.user = UserProfileFactory()
        self.source, self.other_source = [UserSourceFactory(user=self.user) for _ in range(2)]
        self.from_concept, self.concept, self.other_concept = [
            ConceptFactory(parent=source) for source in (self.source, self.other_source, self.source)]
        response = self.send('post', self.source.mappings_url, {
            'map_type': 'SAME-AS', 'from_concept_url': self.from_concept.uri, 'to_concept_url': self.concept.uri,
            'from_concept_name': 'From label', 'to_concept_name': 'Label'})
        self.assertEqual(response.status_code, 201, response.data)
        self.mapping = Mapping.objects.get(uri=response.data['url'])

    def send(self, method, url, data):
        return getattr(self.client, method)(url, data, HTTP_AUTHORIZATION=f'Token {self.user.get_token()}')

    def update(self, **data):
        response = self.send('put', self.mapping.uri, {'update_comment': 'Changed', **data})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['from_concept_name'], 'From label')
        return response.data['to_concept_name']

    def test_an_update_that_moves_the_mapping_drops_it(self):
        for data, name in [
                ({'map_type': 'BROADER-THAN'}, 'Label'),
                ({'map_type': 'SAME-AS', 'to_concept_url': self.concept.uri}, 'Label'),
                ({'map_type': 'NARROWER-THAN', 'to_source_url': self.other_source.uri,
                  'to_concept_code': self.concept.mnemonic}, 'Label'),
                ({'to_concept_url': self.other_concept.uri}, None),
                ({'to_concept_url': self.concept.uri, 'to_concept_name': 'New label'}, 'New label'),
                ({'to_concept_code': 'X'}, None),
                ({'to_concept_url': f'{self.other_source.uri}concepts/Y/', 'to_concept_name': 'Of Y'}, 'Of Y'),
                ({'to_concept_url': f'{self.source.uri}concepts/Y/'}, None)]:
            with self.subTest(data=data):
                self.assertEqual(self.update(**data), name)
        self.assertEqual(
            list(self.mapping.versions.order_by('id').values_list('to_concept_name', flat=True))[:4], ['Label'] * 4)

    def test_a_mapping_whose_saved_source_url_is_another_or_missing(self):
        """As a clone's was, and some old mappings' are: the linked concepts decide."""
        same_code = ConceptFactory(parent=self.source, mnemonic=self.concept.mnemonic)
        for url, concept, name in [
                ('/orgs/origin/sources/S/', self.concept, 'Label'), (None, self.concept, 'Label'),
                (None, same_code, None)]:
            with self.subTest(url=url, concept=concept.uri):
                Mapping.objects.filter(id=self.mapping.id).update(
                    to_source_url=url, to_concept=self.concept, to_concept_name='Label')
                self.assertEqual(self.update(to_concept_url=concept.uri, external_id=f'{url} {concept.id}'), name)

    def test_concepts_ocl_does_not_have(self):
        url = '/orgs/elsewhere/sources/S'
        self.assertEqual(self.update(to_source_url=f'{url}/v1/', to_concept_code='A+', to_concept_name='Of A'), 'Of A')
        for index, (source_url, code) in enumerate([(url, 'A+'), (f'{url}/', 'A%2B'), (f'{url}/v1', 'A+')]):
            with self.subTest(source_url=source_url, code=code):  # other spellings of the same
                self.assertEqual(
                    self.update(to_source_url=source_url, to_concept_code=code, external_id=str(index)), 'Of A')
        self.assertIsNone(self.update(to_source_url=f'{url}2', to_concept_code='A+'))

    def test_spellings_of_a_code(self):
        url = '/orgs/elsewhere/sources/S/'
        for stored, sent, name in [
                ('A+', 'A+', 'Of A'), ('A+', 'A%2B', 'Of A'), ('A%2B', 'A+', 'Of A'),
                ('A+B', 'A B', 'Of A'), ('A%20B', 'A B', 'Of A'), ('A+', 'A', None), ('A+B', 'AB', None)]:
            with self.subTest(stored=stored, sent=sent):
                Mapping.objects.filter(id=self.mapping.id).update(
                    to_concept=None, to_concept_code=stored, to_concept_name='Of A', to_source_url=url)
                self.assertEqual(self.update(
                    to_source_url=url, to_concept_code=sent, external_id=f'{stored} {sent}'), name)

    def test_two_concepts_whose_codes_read_the_same(self):
        concepts = [ConceptFactory(parent=self.source, mnemonic=mnemonic) for mnemonic in ('A%2fB', 'A%2FB')]
        self.assertEqual(self.update(to_concept_url=concepts[0].uri, to_concept_name='First'), 'First')
        self.assertIsNone(self.update(to_concept_url=concepts[1].uri, map_type='NARROWER-THAN'))

    def test_from_one_ocl_does_not_have_to_one_it_has_with_the_same_code(self):
        url, code = '/orgs/elsewhere/sources/S/', self.concept.mnemonic
        self.assertEqual(self.update(to_source_url=url, to_concept_code=code, to_concept_name='Elsewhere'), 'Elsewhere')
        self.assertIsNone(self.update(to_source_url=url, to_concept_url=self.concept.uri))
        self.assertEqual(self.update(to_concept_url=self.concept.uri, to_concept_name='Label'), 'Label')
        Mapping.objects.filter(id=self.mapping.id).update(to_source_url=None)
        self.assertIsNone(self.update(to_concept_url=f'{url}concepts/{code}/'))

    def test_a_source_that_s_in_ocl_since(self):
        url = 'https://terms.org'
        self.assertEqual(self.update(to_source_url=url, to_concept_code='A', to_concept_name='Of A'), 'Of A')
        source = UserSourceFactory(user=self.user, canonical_url=url)
        GlobalURLRegistryFactory(url=url, namespace=self.user.uri)
        concept = ConceptFactory(parent=source, mnemonic='A')
        self.assertEqual(self.update(to_concept_url=concept.uri), 'Of A')

    def test_the_other_end(self):
        response = self.send('put', self.mapping.uri, {
            'from_concept_url': self.other_concept.uri, 'update_comment': 'Changed'})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual((response.data['from_concept_name'], response.data['to_concept_name']), (None, 'Label'))

    def test_a_new_mapping_has_the_name_it_was_sent(self):
        response = self.send('post', self.source.mappings_url, {
            'map_type': 'NARROWER-THAN', 'from_concept_url': self.from_concept.uri,
            'to_concept_url': self.concept.uri, 'to_concept_code': 'X', 'to_concept_name': 'As sent'})
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['to_concept_name'], 'As sent')


class MappingVersionsViewTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.user = UserProfileFactory()
        self.token = self.user.get_token()
        self.source = UserSourceFactory(user=self.user)
        self.mapping = MappingFactory(parent=self.source)

    def test_get_200(self):
        latest_version = self.mapping.get_latest_version()

        response = self.client.get(self.mapping.url + 'versions/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertTrue(response.data[0]['is_latest_version'])
        self.assertEqual(response.data[0]['version_url'], latest_version.uri)
        self.assertEqual(response.data[0]['versioned_object_id'], self.mapping.id)


class MappingVersionRetrieveViewTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.user = UserProfileFactory()
        self.token = self.user.get_token()
        self.source = UserSourceFactory(user=self.user)
        self.mapping = MappingFactory(parent=self.source)

    def test_get_200(self):
        latest_version = self.mapping.get_latest_version()

        response = self.client.get(self.mapping.url + f'{latest_version.id}/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['is_latest_version'], True)
        self.assertEqual(response.data['version_url'], latest_version.uri)
        self.assertEqual(response.data['versioned_object_id'], self.mapping.id)

    def test_get_404(self):
        response = self.client.get(self.mapping.url + 'unknown/')

        self.assertEqual(response.status_code, 404)

    def test_soft_delete_204(self):
        admin_token = UserProfile.objects.get(username='ocladmin').get_token()
        mapping_v1 = MappingFactory(
            parent=self.source, version='v1', mnemonic=self.mapping.mnemonic, to_concept=self.mapping.to_concept,
            from_concept=self.mapping.from_concept, map_type=self.mapping.map_type
        )

        response = self.client.delete(
            self.mapping.url + f'{mapping_v1.version}/',
            HTTP_AUTHORIZATION=f'Token {admin_token}',
        )

        self.assertEqual(response.status_code, 204)
        self.assertTrue(Mapping.objects.filter(id=mapping_v1.id).exists())
        mapping_v1.refresh_from_db()
        self.assertFalse(mapping_v1.is_active)

    def test_hard_delete_204(self):
        admin_token = UserProfile.objects.get(username='ocladmin').get_token()
        mapping_v1 = MappingFactory(
            parent=self.source, version='v1', mnemonic=self.mapping.mnemonic, to_concept=self.mapping.to_concept,
            from_concept=self.mapping.from_concept, map_type=self.mapping.map_type
        )

        response = self.client.delete(
            f'{self.mapping.url}{mapping_v1.version}/?hardDelete=true',
            HTTP_AUTHORIZATION=f'Token {admin_token}',
        )

        self.assertEqual(response.status_code, 204)
        self.assertFalse(Mapping.objects.filter(id=mapping_v1.id).exists())


class MappingExtrasViewTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.extras = {'foo': 'bar', 'tao': 'ching'}
        self.concept = MappingFactory(extras=self.extras)
        self.user = UserProfileFactory(organizations=[self.concept.parent.organization])
        self.token = self.user.get_token()

    def test_get_200(self):
        response = self.client.get(self.concept.uri + 'extras/', format='json')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, self.extras)


class MappingExtraRetrieveUpdateDestroyViewTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.extras = {'foo': 'bar', 'tao': 'ching'}
        self.mapping = MappingFactory(extras=self.extras)
        self.user = UserProfileFactory(organizations=[self.mapping.parent.organization])
        self.token = self.user.get_token()

    def test_get_200(self):
        response = self.client.get(self.mapping.uri + 'extras/foo/', format='json')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {'foo': 'bar'})

    def test_get_404(self):
        response = self.client.get(self.mapping.uri + 'extras/bar/', format='json')

        self.assertEqual(response.status_code, 404)

    def test_put_200(self):
        self.assertEqual(self.mapping.versions.count(), 1)
        self.assertEqual(self.mapping.get_latest_version().extras, self.extras)
        self.assertEqual(self.mapping.extras, self.extras)

        response = self.client.put(
            self.mapping.uri + 'extras/foo/',
            {'foo': 'foobar'},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {'foo': 'foobar'})
        self.assertEqual(self.mapping.versions.count(), 2)
        self.assertEqual(self.mapping.get_latest_version().extras, {'foo': 'foobar', 'tao': 'ching'})
        self.mapping.refresh_from_db()
        self.assertEqual(self.mapping.extras, {'foo': 'foobar', 'tao': 'ching'})

    def test_put_400(self):
        self.assertEqual(self.mapping.versions.count(), 1)
        self.assertEqual(self.mapping.get_latest_version().extras, self.extras)
        self.assertEqual(self.mapping.extras, self.extras)

        response = self.client.put(
            self.mapping.uri + 'extras/foo/',
            {'tao': 'foobar'},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, ['Must specify foo param in body.'])
        self.assertEqual(self.mapping.versions.count(), 1)
        self.assertEqual(self.mapping.get_latest_version().extras, self.extras)
        self.mapping.refresh_from_db()
        self.assertEqual(self.mapping.extras, self.extras)

    def test_delete_204(self):
        self.assertEqual(self.mapping.versions.count(), 1)
        self.assertEqual(self.mapping.get_latest_version().extras, self.extras)
        self.assertEqual(self.mapping.extras, self.extras)

        response = self.client.delete(
            self.mapping.uri + 'extras/foo/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 204)
        self.assertEqual(self.mapping.versions.count(), 2)
        self.assertEqual(self.mapping.get_latest_version().extras, {'tao': 'ching'})
        self.assertEqual(self.mapping.versions.first().extras, {'foo': 'bar', 'tao': 'ching'})
        self.mapping.refresh_from_db()
        self.assertEqual(self.mapping.extras, {'tao': 'ching'})


class MappingReactivateViewTest(OCLAPITestCase):
    def test_put(self):
        mapping = MappingFactory(retired=True)
        self.assertTrue(mapping.retired)
        self.assertTrue(mapping.get_latest_version().retired)
        token = mapping.created_by.get_token()

        response = self.client.put(
            mapping.url + 'reactivate/',
            HTTP_AUTHORIZATION='Token ' + token,
        )

        self.assertEqual(response.status_code, 204)
        mapping.refresh_from_db()
        self.assertFalse(mapping.retired)
        self.assertFalse(mapping.get_latest_version().retired)
        self.assertTrue(mapping.get_latest_version().prev_version.retired)

        response = self.client.put(
            mapping.url + 'reactivate/',
            HTTP_AUTHORIZATION='Token ' + token,
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {'__all__': 'Mapping is already not retired'})


class MappingCollectionMembershipViewTest(OCLAPITestCase):
    def test_get_200(self):
        parent = OrganizationSourceFactory()
        mapping1 = MappingFactory(parent=parent)
        mapping2 = MappingFactory()  # random owner/parent
        collection1 = OrganizationCollectionFactory(organization=parent.organization)
        expansion1 = ExpansionFactory(collection_version=collection1)
        collection1.expansion_uri = expansion1.uri
        collection1.save()
        collection2 = OrganizationCollectionFactory(organization=parent.organization)
        expansion2 = ExpansionFactory(collection_version=collection2)
        collection2.expansion_uri = expansion2.uri
        collection2.save()
        collection3 = OrganizationCollectionFactory()  # random owner/parent
        expansion3 = ExpansionFactory(collection_version=collection3)
        collection3.expansion_uri = expansion3.uri
        collection3.save()
        expansion1.mappings.add(mapping1)
        expansion2.mappings.add(mapping1)
        expansion3.mappings.add(mapping1)
        expansion1.mappings.add(mapping2)
        expansion2.mappings.add(mapping2)
        expansion3.mappings.add(mapping2)

        response = self.client.get(mapping1.url + 'collection-versions/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 2)
        self.assertEqual(
            sorted([data['url'] for data in response.data]),
            sorted([collection2.url, collection1.url])
        )

        response = self.client.get(mapping2.url + 'collection-versions/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 0)


@tag('es')
@override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}})
class MappingListCacheTest(OCLAPITestCase):
    """
    Only a default (unsearched/unfiltered) listing of a non-HEAD repo version is cached -- a version is
    frozen in time so anything is safe to cache, but caching is kept narrow on purpose (fast landing page,
    bounded redis footprint). See ListWithHeadersMixin.__can_cache and
    BaseAPIView.is_repo_version_children_request_without_any_search.
    """

    def setUp(self):
        super().setUp()
        self.source = OrganizationSourceFactory(mnemonic='MapCacheSource')
        self.org = self.source.parent.mnemonic
        self.source_v1 = OrganizationSourceFactory(
            version='v1', mnemonic='MapCacheSource', organization=self.source.parent, released=True
        )
        self.mapping = MappingFactory(mnemonic='MyMapping1', parent=self.source)
        self.source.mappings.add(self.mapping.get_latest_version())
        self.source_v1.mappings.add(self.mapping.get_latest_version())
        MappingDocument().update(self.source.mappings_set.all())
        cache.clear()

    def test_head_version_mappings_are_not_cached(self):
        body_key, headers_key = self.source.get_mappings_cache_keys()

        response = self.client.get(f'/orgs/{self.org}/sources/MapCacheSource/HEAD/mappings/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertIsNone(cache.get(body_key))
        self.assertIsNone(cache.get(headers_key))

    def test_implicit_head_mappings_are_not_cached(self):
        body_key, headers_key = self.source.get_mappings_cache_keys()

        response = self.client.get(f'/orgs/{self.org}/sources/MapCacheSource/mappings/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertIsNone(cache.get(body_key))
        self.assertIsNone(cache.get(headers_key))

    def test_repo_version_mappings_are_cached(self):
        body_key, headers_key = self.source_v1.get_mappings_cache_keys()
        self.assertIsNone(cache.get(body_key))

        response = self.client.get(f'/orgs/{self.org}/sources/MapCacheSource/v1/mappings/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(len(cache.get(body_key)), 1)
        self.assertEqual(cache.get(body_key)[0]['id'], 'MyMapping1')
        self.assertIsNotNone(cache.get(headers_key))

    def test_repo_version_mappings_are_served_from_cache(self):
        url = f'/orgs/{self.org}/sources/MapCacheSource/v1/mappings/'
        body_key, _ = self.source_v1.get_mappings_cache_keys()

        self.assertEqual(self.client.get(url).status_code, 200)

        cache.set(body_key, [{'id': 'FromCache'}])
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, [{'id': 'FromCache'}])

    def test_repo_version_mappings_facets_are_cached(self):
        body_key, _ = self.source_v1.get_mappings_cache_keys()
        facets_key = body_key + '?facetsOnly=true' + FACETS_CACHE_SUFFIX

        response = self.client.get(f'/orgs/{self.org}/sources/MapCacheSource/v1/mappings/?facetsOnly=true')

        self.assertEqual(response.status_code, 200)
        self.assertIn('facets', response.data)
        # cached as anyone sees them; answered as this requester (signed out: no updatedBy) sees them
        cached = cache.get(facets_key)['facets']['fields']
        self.assertLessEqual(response.data['facets']['fields'].items(), cached.items())
        self.assertIsNone(cache.get(body_key))  # facets do not collide with the plain listing

    def test_repo_version_mappings_facets_are_served_from_cache(self):
        url = f'/orgs/{self.org}/sources/MapCacheSource/v1/mappings/?facetsOnly=true'
        body_key, _ = self.source_v1.get_mappings_cache_keys()

        self.assertEqual(self.client.get(url).status_code, 200)

        cache.set(body_key + '?facetsOnly=true' + FACETS_CACHE_SUFFIX, {'facets': {'fields': {'fromCache': []}}})
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {'facets': {'fields': {'fromCache': []}}})

    def test_head_version_mappings_facets_are_not_cached(self):
        body_key, _ = self.source.get_mappings_cache_keys()

        response = self.client.get(f'/orgs/{self.org}/sources/MapCacheSource/mappings/?facetsOnly=true')

        self.assertEqual(response.status_code, 200)
        self.assertIn('facets', response.data)
        self.assertIsNone(cache.get(body_key + '?facetsOnly=true' + FACETS_CACHE_SUFFIX))

    def test_repo_version_mappings_with_search_are_not_cached(self):
        body_key, headers_key = self.source_v1.get_mappings_cache_keys()

        response = self.client.get(f'/orgs/{self.org}/sources/MapCacheSource/v1/mappings/?q=123')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 0)
        self.assertIsNone(cache.get(body_key))
        self.assertIsNone(cache.get(headers_key))
        self.assertIsNone(cache.get(body_key + '?q=123'))


class MappingListQueryCountTest(SourceChildListQueryCountMixin, OCLAPITestCase):
    """A page of mappings costs the same number of queries whatever its size, and serializes as row by row did."""
    model = Mapping
    relation = 'mappings'
    list_serializer = MappingListSerializer
    detail_serializer = MappingDetailSerializer

    def setUp(self):
        super().setUp()
        self.source = OrganizationSourceFactory()
        target = OrganizationSourceFactory()
        for index in range(4):  # external, internal, external, internal
            from_concept = ConceptFactory(parent=self.source, names=[ConceptNameFactory.build(locale_preferred=True)])
            if index % 2:
                to_concept = ConceptFactory(parent=target, names=[ConceptNameFactory.build(locale_preferred=True)])
                MappingFactory(
                    parent=self.source, from_concept=from_concept, from_source=self.source, to_concept=to_concept,
                    to_source=target)
            else:
                MappingFactory(
                    parent=self.source, from_concept=from_concept, from_source=self.source, to_concept=None,
                    to_source=target, to_concept_code=f'X{index}', to_source_url=target.uri)
        mappings = Mapping.objects.filter(parent=self.source)
        for mapping in mappings:
            mapping.set_checksums()  # a GET calculates and saves missing checksums, one row at a time
        self.set_released_versions(mappings)


@tag('es')
class MappingConceptCodeFilterTest(OCLAPITestCase):
    """to_concept / from_concept filters match the whole code, in any case, and never a word of the name."""

    def setUp(self):
        super().setUp()
        # a source of its own per test: docs of earlier tests stay in the index
        self.source = OrganizationSourceFactory(mnemonic=f'CodeFilter{uuid4().hex[:12]}')
        self.from_concept = ConceptFactory(parent=self.source, mnemonic='140987')
        self.codes = ['BA00.Z', '2345-7', '8500/3', 'E11.9', '1234']
        for code in self.codes:
            MappingFactory(
                parent=self.source, from_concept=self.from_concept, from_source=self.source,
                from_concept_code='140987', to_concept=None, to_concept_code=code,
                to_concept_name='Essential hypertension', to_source_url='/orgs/WHO/sources/ICD-11-WHO/')
        MappingDocument().update(Mapping.objects.filter(parent=self.source))

    def get_to_codes(self, query):
        response = self.client.get(self.source.mappings_url + query)
        self.assertEqual(response.status_code, 200)
        return sorted(data['to_concept_code'] for data in response.data)

    def test_to_concept_matches_whole_code_in_any_case(self):
        for code in self.codes:
            self.assertEqual(self.get_to_codes(f'?to_concept={code}'), [code])
            self.assertEqual(self.get_to_codes(f'?to_concept={code.lower()}'), [code])

    def test_to_concept_does_not_match_part_of_code_or_name(self):
        self.assertEqual(self.get_to_codes('?to_concept=BA00'), [])
        self.assertEqual(self.get_to_codes('?to_concept=hypertension'), [])

    def test_to_concept_multiple_negated_and_prefix(self):
        self.assertEqual(self.get_to_codes('?to_concept=ba00.z,8500/3'), ['8500/3', 'BA00.Z'])
        self.assertEqual(self.get_to_codes('?to_concept=!BA00.Z'), ['1234', '2345-7', '8500/3', 'E11.9'])
        self.assertEqual(self.get_to_codes('?to_concept=ba00*'), ['BA00.Z'])

    def test_from_concept(self):
        self.assertEqual(len(self.get_to_codes('?from_concept=140987')), 5)
        self.assertEqual(self.get_to_codes('?from_concept=hypertension'), [])

    def test_code_created_through_api_matches_as_returned(self):
        user = UserProfile.objects.filter(is_superuser=True).first()
        # the API stores codes URL-encoded and returns them decoded: input 'QA%252FB' reads 'QA%2FB'
        returned = {
            '6C44/Z': '6C44/Z', 'XA&B': 'XA&B', 'QA/B': 'QA/B', 'QA%252FB': 'QA%2FB', 'CAFÉ': 'CAFÉ', 'ΟΣ': 'ΟΣ'}
        for code, returned_code in returned.items():
            response = self.client.post(
                self.source.mappings_url,
                {'map_type': 'same as', 'from_concept_url': self.from_concept.uri, 'to_concept_code': code,
                 'to_source_url': '/orgs/WHO/sources/ICD-11-WHO/'},
                HTTP_AUTHORIZATION='Token ' + user.get_token(), format='json')
            self.assertEqual(response.status_code, 201)
            self.assertEqual(response.data['to_concept_code'], returned_code)
        # indexed as saved; not left to the save signal, which an earlier test's paused indexing can turn off
        MappingDocument().update(Mapping.objects.filter(parent=self.source))
        connections.get_connection().indices.refresh(index='mappings')

        for code in returned.values():
            self.assertEqual(self.get_to_codes(f'?to_concept={quote(code)}'), [code])  # copied as returned
        for code in ['6c44/z', 'xa&b', 'qa/b', 'qa%2fb', 'café', 'οσ']:
            self.assertEqual(len(self.get_to_codes(f'?to_concept={quote(code)}')), 1, code)
        self.assertEqual(self.get_to_codes(f'?to_concept={quote("QA%")}*'), ['QA%2FB'])  # a literal % prefix
        self.assertEqual(self.get_to_codes(f'?to_concept={quote("qa/")}*'), ['QA/B'])

    def test_unfilled_docs_fall_back_until_filled(self):
        es = connections.get_connection()
        es.indices.refresh(index='mappings')
        es.update_by_query(
            index='mappings', query={'term': {'source': self.source.mnemonic.lower()}}, refresh=True,
            script={'source': "ctx._source.remove('to_concept_code'); ctx._source.remove('from_concept_code')"})

        self.assertEqual(self.get_to_codes('?to_concept=1234'), ['1234'])  # matched as before
        self.assertEqual(self.get_to_codes('?to_concept=BA00.Z'), [])

        call_command('mapping_concept_code_fields', fill=True, source=[self.source.uri], stdout=StringIO())

        self.assertEqual(self.get_to_codes('?to_concept=BA00.Z'), ['BA00.Z'])
        self.assertEqual(self.get_to_codes('?to_concept=ba00.z'), ['BA00.Z'])
        self.assertEqual(self.get_to_codes('?to_concept=8500/3'), ['8500/3'])
        self.assertEqual(len(self.get_to_codes('?from_concept=140987')), 5)

    def test_fill_stays_in_source_namespace_and_marks_docs_without_code(self):
        user_source = UserSourceFactory(
            mnemonic=self.source.mnemonic, user=UserProfileFactory(username=self.source.parent.mnemonic))
        user_concept = ConceptFactory(parent=user_source, mnemonic='1')
        user_mapping = MappingFactory(
            parent=user_source, from_concept=user_concept, from_source=user_source, from_concept_code='1',
            to_concept=None, to_concept_code='BA00.Z', to_source_url='/orgs/WHO/sources/ICD-11-WHO/')
        no_code = MappingFactory(
            parent=self.source, from_concept=self.from_concept, from_source=self.source, from_concept_code='140987',
            to_concept=None, to_concept_code=None, to_concept_name='Essential hypertension',
            to_source_url='/orgs/WHO/sources/ICD-11-WHO/')
        MappingDocument().update(Mapping.objects.filter(id__in=[user_mapping.id, no_code.id]))
        es = connections.get_connection()
        es.indices.refresh(index='mappings')
        es.update_by_query(
            index='mappings', query={'term': {'source': self.source.mnemonic.lower()}}, refresh=True,
            script={'source': "ctx._source.remove('to_concept_code'); ctx._source.remove('from_concept_code')"})

        def unfilled(mapping_id):
            return es.count(index='mappings', query={'bool': {
                'filter': [{'term': {'_id': str(mapping_id)}}],
                'must_not': [{'exists': {'field': 'to_concept_code'}}]}})['count']

        out = StringIO()
        call_command('mapping_concept_code_fields', fill=True, source=[self.source.uri], stdout=out)

        self.assertRegex(
            out.getvalue(), r'[1-9]\d* docs filled in .*, 0 changed meanwhile, 0 failures, 0 of other sources')
        self.assertEqual(unfilled(user_mapping.id), 1)  # the user's source of the same names is left alone
        self.assertEqual(unfilled(no_code.id), 0)
        self.assertEqual(self.get_to_codes('?to_concept=hypertension'), [])

        out = StringIO()
        call_command('mapping_concept_code_fields', fill=True, source=[self.source.uri], stdout=out)
        self.assertIn(' 0 docs filled', out.getvalue())

    def test_fill_leaves_source_whose_name_differs_only_in_case(self):
        other = OrganizationSourceFactory(mnemonic=self.source.mnemonic.lower(), organization=self.source.parent)
        other_concept = ConceptFactory(parent=other, mnemonic='1')
        other_mapping = MappingFactory(
            parent=other, from_concept=other_concept, from_source=other, from_concept_code='1',
            to_concept=None, to_concept_code='BA00.Z', to_source_url='/orgs/WHO/sources/ICD-11-WHO/')
        MappingDocument().update(Mapping.objects.filter(id=other_mapping.id))
        es = connections.get_connection()
        es.indices.refresh(index='mappings')
        es.update_by_query(
            index='mappings', query={'term': {'source': self.source.mnemonic.lower()}}, refresh=True,
            script={'source': "ctx._source.remove('to_concept_code'); ctx._source.remove('from_concept_code')"})

        out = StringIO()
        call_command('mapping_concept_code_fields', fill=True, source=[self.source.uri], stdout=out)

        self.assertRegex(out.getvalue(), r'0 failures, [1-9]\d* of other sources left as is')
        self.assertEqual(es.count(index='mappings', query={'bool': {
            'filter': [{'term': {'_id': str(other_mapping.id)}}],
            'must_not': [{'exists': {'field': 'to_concept_code'}}]}})['count'], 1)
        self.assertEqual(self.get_to_codes('?to_concept=BA00.Z'), ['BA00.Z'])
