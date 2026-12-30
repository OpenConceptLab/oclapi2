from itertools import product

from mock.mock import patch, Mock

from django.db import connection
from django.test import tag
from django.test.utils import CaptureQueriesContext
from core.collections.models import CollectionReference, Collection, Expansion
from core.collections.tests.tests_filters import set_fhir_rules
from core.collections.tests.factories import OrganizationCollectionFactory, ExpansionFactory, UserCollectionFactory
from core.common.constants import ACCESS_TYPE_NONE
from core.common.tests import OCLAPITestCase
from core.concepts.documents import ConceptDocument
from core.concepts.models import Concept
from core.concepts.tests.factories import ConceptFactory
from core.orgs.tests.factories import OrganizationFactory
from core.sources.models import Source
from core.sources.tests.factories import OrganizationSourceFactory, UserSourceFactory
from core.url_registry.tests_resolution import set_registry_toggle
from core.users.models import UserProfile
from core.url_registry.factories import OrganizationURLRegistryFactory
from core.users.tests.factories import UserProfileFactory
from core.fhir.serializers import SUBSETTED
from core.value_sets.serializers import ValueSetDetailSerializer


@tag('es')
class ValueSetTest(OCLAPITestCase):
    @patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
    @patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
    def setUp(self):
        set_registry_toggle(False)  # the operations resolve through core.fhir.resolve: no registry, as in production
        super().setUp()
        self.org = OrganizationFactory()
        self.org_source = OrganizationSourceFactory(organization=self.org, canonical_url='http://some/url')
        self.org_source_v1 = OrganizationSourceFactory.build(
            version='v1', mnemonic=self.org_source.mnemonic, organization=self.org_source.parent)
        Source.persist_new_version(self.org_source_v1, self.org_source.created_by)

        self.concept_1 = ConceptFactory(parent=self.org_source)
        self.concept_2 = ConceptFactory(parent=self.org_source)
        self.org_source_v2 = OrganizationSourceFactory.build(
            version='v2', mnemonic=self.org_source.mnemonic, organization=self.org_source.parent)
        Source.persist_new_version(self.org_source_v2, self.org_source.created_by)

        self.user = UserProfileFactory()
        self.user_token = self.user.get_token()
        self.user_source = UserSourceFactory(user=self.user, public_access='None', canonical_url='http://some/url')
        self.user_source_v1 = UserSourceFactory.build(
            version='v1', mnemonic=self.user_source.mnemonic, user=self.user_source.parent)
        Source.persist_new_version(self.user_source_v1, self.user_source.created_by)

        self.collection = OrganizationCollectionFactory(
            organization=self.org, mnemonic='c1', canonical_url='http://c1.com', version='HEAD')
        self.collection_v1 = OrganizationCollectionFactory(
            mnemonic='c1', canonical_url='http://c1.com', version='v1', organization=self.collection.organization,
            released=True)
        expansion = ExpansionFactory(mnemonic='e1', collection_version=self.collection)
        self.collection.expansion_uri = expansion.uri
        self.collection.save()
        expansion_v2 = ExpansionFactory(mnemonic='e2', collection_version=self.collection_v1)
        self.collection_v1.expansion_uri = expansion_v2.uri
        self.collection_v1.save()

    def test_public_can_find_globally_without_compose(self):
        response = self.client.get('/fhir/ValueSet/?url=http://c1.com')

        self.assertEqual(len(response.data['entry']), 1)
        self.assertEqual(response.data['total'], 1)

        resource = response.data['entry'][0]['resource']

        self.assertEqual(
            resource['identifier'][0]['value'], f'/orgs/{self.org.mnemonic}/ValueSet/{self.collection.mnemonic}/')
        self.assertFalse('compose' in resource)

    def test_public_can_find_globally(self):
        self.collection.add_references([
            CollectionReference(
                expression=self.concept_1.uri, collection=self.collection, code=self.concept_1.mnemonic,
                system=self.concept_1.parent.uri, version='v2'),
            CollectionReference(
                expression=self.concept_2.uri, collection=self.collection, code=self.concept_2.mnemonic,
                system=self.concept_2.parent.uri, version='v2')
        ])
        self.collection_v1.seed_references()

        response = self.client.get('/fhir/ValueSet/?url=http://c1.com')

        self.assertEqual(len(response.data['entry']), 1)
        self.assertNotIn('compose', response.data['entry'][0]['resource'])  # a search entry is a summary
        resource = self.client.get(response.data['entry'][0]['fullUrl']).data
        self.assertEqual(
            resource['identifier'][0]['value'], f'/orgs/{self.org.mnemonic}/ValueSet/{self.collection.mnemonic}/')
        self.assertEqual(len(resource['compose']['include']), 1)
        self.assertEqual(resource['compose']['include'][0]['system'],
                         f'/orgs/{self.org.mnemonic}/ValueSet/{self.org_source_v2.mnemonic}/')
        self.assertEqual(resource['compose']['include'][0]['version'], self.org_source_v2.version)
        self.assertEqual(len(resource['compose']['include'][0]['concept']), 2)

    def test_public_can_view(self):
        self.collection.add_references([
            CollectionReference(
                expression=self.concept_1.uri, collection=self.collection, code=self.concept_1.mnemonic,
                system=self.concept_1.parent.uri, version='v2'),
            CollectionReference(
                expression=self.concept_2.uri, collection=self.collection, code=self.concept_2.mnemonic,
                system=self.concept_2.parent.uri, version='v2'),
        ])
        self.collection_v1.seed_references()

        response = self.client.get('/orgs/' + self.org.mnemonic + '/ValueSet/c1/')

        resource = response.data
        self.assertEqual(
            resource['identifier'][0]['value'], f'/orgs/{self.org.mnemonic}/ValueSet/{self.collection.mnemonic}/')
        self.assertEqual(len(resource['compose']['include']), 1)
        self.assertEqual(resource['compose']['include'][0]['system'],
                         f'/orgs/{self.org.mnemonic}/ValueSet/{self.org_source_v2.mnemonic}/')
        self.assertEqual(resource['compose']['include'][0]['version'], self.org_source_v2.version)
        self.assertEqual(len(resource['compose']['include'][0]['concept']), 2)

    def test_can_create_empty(self):
        response = self.client.post(
            f'/users/{self.user.mnemonic}/ValueSet/',
            HTTP_AUTHORIZATION='Token ' + self.user_token,
            data={
                'resourceType': 'ValueSet',
                'id': 'c2',
                'version': 'v1',
                'url': 'http://c2.com',
                'status': 'draft',
                'name': 'collection1',
                'description': 'This is a test collection'
            },
            format='json'
        )

        resource = response.data
        self.assertEqual(resource['version'], 'v1')
        self.assertEqual(resource['identifier'][0]['value'], f'/users/{self.user.username}/ValueSet/c2/')
        self.assertFalse('compose' in resource)

    def test_can_create_with_compose(self):
        response = self.client.post(
            f'/users/{self.user.mnemonic}/ValueSet/',
            HTTP_AUTHORIZATION='Token ' + self.user_token,
            data={
                'resourceType': 'ValueSet',
                'id': 'c2',
                'url': 'http://c2.com',
                'status': 'draft',
                'name': 'collection1',
                'description': 'This is a test collection',
                'compose': {
                    'include': [
                        {
                            'system': 'http://some/url',
                            'version': self.org_source_v2.version,
                            'concept': [
                                {
                                    'code': self.concept_1.mnemonic
                                }
                            ]
                        }
                    ]
                }
            },
            format='json'
        )

        resource = response.data
        self.assertEqual(resource['version'], '0.1')
        self.assertEqual(resource['identifier'][0]['value'], f'/users/{self.user.username}/ValueSet/c2/')
        self.assertEqual(len(resource['compose']['include']), 1)
        self.assertEqual(resource['compose']['include'][0]['system'], 'http://some/url')
        self.assertEqual(resource['compose']['include'][0]['version'], self.org_source_v2.version)
        self.assertEqual(len(resource['compose']['include'][0]['concept']), 1)

    def test_create_with_filter_and_system(self):
        ConceptDocument().update(self.org_source_v2.head.concepts_set.all())

        response = self.client.post(
            f'/users/{self.user.username}/ValueSet/',
            HTTP_AUTHORIZATION='Token ' + self.user_token,
            data={
                'resourceType': 'ValueSet',
                'id': 'c2',
                'url': 'http://c2.com',
                'status': 'draft',
                'name': 'collection1',
                'description': 'This is a test collection',
                'compose': {
                    'include': [
                        {
                            'system': 'http://some/url',
                            'version': self.org_source_v2.version,
                            'filter': [
                                {
                                    'property': 'q',
                                    'op': '=',
                                    'value': self.concept_1.mnemonic
                                }
                            ]
                        }
                    ]
                }
            },
            format='json'
        )

        resource = response.data
        self.assertEqual(resource['version'], '0.1')
        self.assertEqual(resource['identifier'][0]['value'], f'/users/{self.user.username}/ValueSet/c2/')
        self.assertEqual(len(resource['compose']['include']), 1)
        self.assertEqual(resource['compose']['include'][0]['system'], 'http://some/url')
        self.assertEqual(resource['compose']['include'][0]['version'], self.org_source_v2.version)
        self.assertIsNone(resource['compose']['include'][0].get('concept'))

    def test_create_with_is_a_filter_and_system(self):
        """Under FHIR's expansion rules, which apply is-a (without them it's refused, as the API refuses it)"""
        set_fhir_rules(True)
        ConceptDocument().update(self.org_source_v2.head.concepts_set.all())

        response = self.client.post(
            f'/users/{self.user.username}/ValueSet/',
            HTTP_AUTHORIZATION='Token ' + self.user_token,
            data={
               "resourceType": "ValueSet",
              "id": "v3-ActEncounterCode",
              "language": "en",
              "text": {
                "status": "extensions",
                "div": "<div xmlns=\"http://www.w3.org/1999/xhtml\" xml:lang=\"en\" lang=\"en\"><p>This value set includes codes based on the following rules:</p><ul><li>Include codes from <a href=\"CodeSystem-v3-ActCode.html\"><code>http://terminology.hl7.org/CodeSystem/v3-ActCode</code></a> where concept  is-a  <a href=\"CodeSystem-v3-ActCode.html#v3-ActCode-_ActEncounterCode\">_ActEncounterCode</a></li></ul><p>This value set excludes codes based on the following rules:</p><ul><li>Exclude these codes as defined in <a href=\"CodeSystem-v3-ActCode.html\"><code>http://terminology.hl7.org/CodeSystem/v3-ActCode</code></a><table class=\"none\"><tr><td style=\"white-space:nowrap\"><b>Code</b></td><td><b>Display</b></td><td><b>Definition</b></td></tr><tr><td><a href=\"CodeSystem-v3-ActCode.html#v3-ActCode-_ActEncounterCode\">_ActEncounterCode</a></td><td>ActEncounterCode</td><td>Domain provides codes that qualify the ActEncounterClass (ENC)</td></tr></table></li></ul></div>"  # pylint: disable=line-too-long
              },
              "url": "http://terminology.hl7.org/ValueSet/v3-ActEncounterCode",
              "identifier": [
                {
                  "system": "urn:ietf:rfc:3986",
                  "value": "urn:oid:2.16.840.1.113883.1.11.13955"
                }
              ],
              "version": "2.0.0",
              "name": "ActEncounterCode",
              "title": "ActEncounterCode",
              "status": "active",
              "date": "2014-03-26",
              "description": "Domain provides codes that qualify the ActEncounterClass (ENC)",
              "compose": {
                "include": [
                  {
                    "system": "http://terminology.hl7.org/CodeSystem/v3-ActCode",
                    "filter": [
                      {
                        "property": "concept",
                        "op": "is-a",
                        "value": "_ActEncounterCode"
                      }
                    ]
                  }
                ],
                "exclude": [
                  {
                    "system": "http://terminology.hl7.org/CodeSystem/v3-ActCode",
                    "concept": [
                      {
                        "code": "_ActEncounterCode"
                      }
                    ]
                  }
                ]
              }
            },
            format='json'
        )

        self.assertEqual(response.status_code, 201)
        resource = response.data
        self.assertEqual(resource['version'], '2.0.0')
        self.assertEqual(
            resource['identifier'][0],
            {'system': 'urn:ietf:rfc:3986', 'value': 'urn:oid:2.16.840.1.113883.1.11.13955'}
        )
        self.assertEqual(
            resource['identifier'][1]['value'],
            f'/users/{self.user.username}/ValueSet/v3-ActEncounterCode/'
        )
        self.assertEqual(len(resource['compose']['include']), 1)
        self.assertEqual(
            resource['compose']['include'][0]['system'],
            'http://terminology.hl7.org/CodeSystem/v3-ActCode'
        )
        self.assertEqual(
            resource['compose']['include'][0]['filter'][0],
            {'property': 'concept', 'op': 'is-a', 'value': '_ActEncounterCode'}
        )
        self.assertIsNone(resource['compose']['include'][0].get('concept'))
        self.assertEqual(
            resource['compose']['exclude'],
            [{
                 'system': 'http://terminology.hl7.org/CodeSystem/v3-ActCode',
                 'concept': [{'code': '_ActEncounterCode'}]
             }]
        )

    def test_create_with_a_filter_it_cant_apply_is_refused(self):
        """Not saved to add nothing: refused, as adding the reference through the API refuses it"""
        response = self.client.post(
            f'/users/{self.user.username}/ValueSet/',
            HTTP_AUTHORIZATION='Token ' + self.user_token,
            data={
                'resourceType': 'ValueSet',
                'id': 'c2',
                'url': 'http://c2.com',
                'status': 'draft',
                'name': 'collection1',
                'description': 'This is a test collection',
                'compose': {'include': [{
                    'system': 'http://some/url',
                    'version': self.org_source_v2.version,
                    'filter': [{'property': 'concept', 'op': 'is-a', 'value': self.concept_1.mnemonic}]
                }]}
            },
            format='json'
        )

        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("Filter op 'is-a' is not supported", str(response.data))
        self.assertFalse(Collection.objects.filter(user=self.user, mnemonic='c2').exists())

    def test_create_with_filter_and_system_and_no_filter(self):
        ConceptDocument().update(self.org_source_v2.head.concepts_set.all())

        response = self.client.post(
            f'/users/{self.user.username}/ValueSet/',
            HTTP_AUTHORIZATION='Token ' + self.user_token,
            data={
                'resourceType': 'ValueSet',
                'id': 'c2',
                'url': 'http://c2.com',
                'status': 'draft',
                'name': 'collection1',
                'description': 'This is a test collection',
                'compose': {
                    'include': [
                        {
                            'system': 'http://some/url',
                        }
                    ]
                }
            },
            format='json'
        )

        resource = response.data
        self.assertEqual(resource['version'], '0.1')
        self.assertEqual(resource['identifier'][0]['value'], f'/users/{self.user.username}/ValueSet/c2/')
        self.assertEqual(len(resource['compose']['include']), 1)
        self.assertEqual(resource['compose']['include'][0]['system'], 'http://some/url')
        self.assertIsNone(resource['compose']['include'][0].get('concept'))

    def test_create_with_filter_and_concept(self):
        ConceptDocument().update(self.org_source_v2.head.concepts_set.all())

        response = self.client.post(
            f'/users/{self.user.mnemonic}/ValueSet/',
            HTTP_AUTHORIZATION='Token ' + self.user_token,
            data={
                'resourceType': 'ValueSet',
                'id': 'c2',
                'url': 'http://c2.com',
                'status': 'draft',
                'name': 'collection1',
                'description': 'This is a test collection',
                'compose': {
                    'include': [
                        {
                            'system': 'http://some/url',
                            'version': self.org_source_v2.version,
                            'filter': [
                                {
                                    'property': 'q',
                                    'op': '=',
                                    'value': self.concept_2.mnemonic
                                }
                            ]
                        }
                    ]
                }
            },
            format='json'
        )

        resource = response.data
        self.assertEqual(resource['version'], '0.1')
        self.assertEqual(resource['identifier'][0]['value'], f'/users/{self.user.username}/ValueSet/c2/')
        self.assertEqual(len(resource['compose']['include']), 1)
        self.assertEqual(resource['compose']['include'][0]['system'], 'http://some/url')
        self.assertEqual(resource['compose']['include'][0]['version'], self.org_source_v2.version)
        self.assertEqual(len(resource['compose']['include'][0]['filter']), 1)
        self.assertEqual(resource['compose']['include'][0]['filter'][0]['property'], 'q')
        self.assertEqual(resource['compose']['include'][0]['filter'][0]['value'], self.concept_2.mnemonic)
        self.assertIsNone(resource['compose']['include'][0].get('concept'))

    def test_can_update_empty(self):
        self.org.members.add(self.user)  # changing an org's value set needs membership
        response = self.client.put(
            f'/orgs/{self.org.mnemonic}/ValueSet/c1/',
            HTTP_AUTHORIZATION='Token ' + self.user_token,
            data={
                'resourceType': 'ValueSet',
                'id': 'c1',
                'version': 'v2',
                'url': 'http://c2.com',
                'status': 'draft',
                'name': 'collection1',
                'description': 'This is a test collection'
            },
            format='json'
        )

        resource = response.data
        self.assertEqual(resource['version'], 'v2')
        self.assertEqual(resource['identifier'][0]['value'], f'/orgs/{self.org.mnemonic}/ValueSet/c1/')
        self.assertFalse('compose' in resource)

    def test_update_with_compose(self):
        self.org.members.add(self.user)  # changing an org's value set needs membership
        self.collection.add_references([
            CollectionReference(
                expression=self.concept_1.uri, collection=self.collection, code=self.concept_1.mnemonic,
                system=self.concept_1.parent.uri, version='v2'
            )
        ])
        self.collection_v1.seed_references()

        response = self.client.put(
            f'/orgs/{self.org.mnemonic}/ValueSet/c1/',
            HTTP_AUTHORIZATION='Token ' + self.user_token,
            data={
                'resourceType': 'ValueSet',
                'id': 'c1',
                'version': 'v2',
                'url': 'http://c2.com',
                'status': 'draft',
                'name': 'collection1',
                'description': 'This is a test collection',
                'compose': {
                    'include': [
                        {
                            'system': 'http://some/url',
                            'version': self.org_source_v2.version,
                            'concept': [
                                {
                                    'code': self.concept_2.mnemonic
                                }
                            ]
                        }
                    ]
                }
            },
            format='json'
        )

        # the update's compose is what the value set says now: the reference it leaves out goes
        resource = response.data
        self.assertEqual(resource['version'], 'v2')
        self.assertEqual(resource['identifier'][0]['value'], f'/orgs/{self.org.mnemonic}/ValueSet/c1/')
        self.assertEqual(len(resource['compose']['include']), 1)
        self.assertEqual(resource['compose']['include'][0]['system'], 'http://some/url')
        self.assertEqual(resource['compose']['include'][0]['version'], self.org_source_v2.version)
        self.assertEqual(len(resource['compose']['include'][0]['concept']), 1)
        self.assertEqual(resource['compose']['include'][0]['concept'][0]['code'], self.concept_2.mnemonic)
        self.assertFalse(self.collection.references.filter(code=self.concept_1.mnemonic).exists())

    def release_system(self):
        """FHIR shows code systems with a release: the org source's v2 is one."""
        Source.objects.filter(id=self.org_source_v2.id).update(released=True)

    def expand(self, collection, *concepts):
        """The concepts, as the org source's v2 holds them, in the collection version's default expansion."""
        collection.expansion.concepts.add(*Concept.objects.filter(
            sources=self.org_source_v2, mnemonic__in=[concept.mnemonic for concept in concepts]))

    def test_validate_code(self):
        self.collection.add_references([
            CollectionReference(
                expression=self.concept_1.uri, collection=self.collection, code=self.concept_1.mnemonic,
                system=self.concept_1.parent.uri, version='v2'
            ),
            CollectionReference(
                expression=self.concept_2.uri, collection=self.collection, code=self.concept_2.mnemonic,
                system=self.concept_2.parent.uri, version='v2'
            ),
        ])
        self.collection_v1.seed_references()
        self.release_system()
        self.expand(self.collection_v1, self.concept_1, self.concept_2)

        response = self.client.get(
            f'/orgs/{self.org.mnemonic}/ValueSet/{self.collection.mnemonic}/$validate-code/'
            f'?system=http://some/url&systemVersion={self.org_source_v2.version}&code={self.concept_1.mnemonic}'
        )

        resource = response.data
        self.assertEqual(resource['parameter'][0]['name'], 'result')
        self.assertEqual(resource['parameter'][0]['valueBoolean'], True)

    def test_validate_code_negative(self):
        self.collection.add_references([
            CollectionReference(
                expression=self.concept_1.uri, collection=self.collection, code=self.concept_1.mnemonic,
                system=self.concept_1.parent.uri, version='v2'
            ),
            CollectionReference(
                expression=self.concept_2.uri, collection=self.collection, code=self.concept_2.mnemonic,
                system=self.concept_2.parent.uri, version='v2'
            ),
        ])
        self.collection_v1.seed_references()

        response = self.client.get(
            f'/orgs/{self.org.mnemonic}/ValueSet/{self.collection.mnemonic}/$validate-code/'
            f'?system=http://non/existing&systemVersion={self.org_source_v2.version}&code={self.concept_1.mnemonic}'
        )

        resource = response.data
        self.assertEqual(resource['parameter'][0]['name'], 'result')
        self.assertEqual(resource['parameter'][0]['valueBoolean'], False)

    def test_validate_code_globally(self):
        self.collection.add_references([
            CollectionReference(
                expression=self.concept_1.uri, collection=self.collection, code=self.concept_1.mnemonic,
                system=self.concept_1.parent.uri, version='v2'
            ),
            CollectionReference(
                expression=self.concept_2.uri, collection=self.collection, code=self.concept_2.mnemonic,
                system=self.concept_2.parent.uri, version='v2'
            ),
        ])
        self.collection_v1.seed_references()
        self.release_system()
        self.expand(self.collection_v1, self.concept_1, self.concept_2)

        response = self.client.get(
            f'/fhir/ValueSet/$validate-code/'
            f'?url=http://c1.com&system=http://some/url&systemVersion={self.org_source_v2.version}'
            f'&code={self.concept_1.mnemonic}'
        )

        resource = response.data
        self.assertEqual(resource['parameter'][0]['name'], 'result')
        self.assertEqual(resource['parameter'][0]['valueBoolean'], True)

    def test_validate_code_globally_via_post(self):
        self.collection.add_references([
            CollectionReference(
                expression=self.concept_1.uri, collection=self.collection, code=self.concept_1.mnemonic,
                system=self.concept_1.parent.uri, version='v2'
            ),
            CollectionReference(
                expression=self.concept_2.uri, collection=self.collection, code=self.concept_2.mnemonic,
                system=self.concept_2.parent.uri, version='v2'
            ),
        ])
        self.collection_v1.seed_references()
        self.release_system()
        self.expand(self.collection_v1, self.concept_1, self.concept_2)

        response = self.client.post(
            '/fhir/ValueSet/$validate-code/',
            data={
                'resourceType': 'Parameters',
                'parameter': [
                    {'name': 'url', 'valueUri': 'http://c1.com'},
                    {'name': 'system', 'valueUri': 'http://some/url'},
                    {'name': 'systemVersion', 'valueString': self.org_source_v2.version},
                    {'name': 'code', 'valueCode': self.concept_1.mnemonic}
                ]
            },
            format='json'
        )

        resource = response.data
        self.assertEqual(resource['parameter'][0]['name'], 'result')
        self.assertEqual(resource['parameter'][0]['valueBoolean'], True)

    def test_validate_code_globally_negative(self):
        self.collection.add_references([
            CollectionReference(
                expression=self.concept_1.uri, collection=self.collection, code=self.concept_1.mnemonic,
                system=self.concept_1.parent.uri, version='v2'
            ),
            CollectionReference(
                expression=self.concept_2.uri, collection=self.collection, code=self.concept_2.mnemonic,
                system=self.concept_2.parent.uri, version='v2'
            ),
        ])
        self.collection_v1.seed_references()

        response = self.client.get(
            f'/fhir/ValueSet/$validate-code/'
            f'?url=http://c1.com&system=http://some/url&systemVersion={self.org_source_v2.version}'
            f'&code=non_existing'
        )

        resource = response.data
        self.assertEqual(resource['parameter'][0]['name'], 'result')
        self.assertEqual(resource['parameter'][0]['valueBoolean'], False)

    def test_validate_code_private_value_set_only_for_members_and_staff(self):
        """A private value set: at its owner's base for members and staff; anyone else, and anyone at the global base
        (which shows public value sets only), is answered as for a value set that doesn't exist."""
        self.release_system()
        self.expand(self.collection_v1, self.concept_1)
        Collection.objects.filter(mnemonic='c1', organization=self.org).update(public_access=ACCESS_TYPE_NONE)
        member = UserProfileFactory()
        self.org.members.add(member)
        admin = UserProfile.objects.get(username='ocladmin')
        query = f'system=http://some/url&systemVersion={self.org_source_v2.version}&code={self.concept_1.mnemonic}'
        route = f'/orgs/{self.org.mnemonic}/ValueSet/{self.collection.mnemonic}/$validate-code/?{query}'
        by_url = f'/fhir/ValueSet/$validate-code/?url=http://c1.com&{query}'

        for headers, expected in [
                ({}, 404),
                ({'HTTP_AUTHORIZATION': 'Token ' + self.user_token}, 404),
                ({'HTTP_AUTHORIZATION': 'Token ' + member.get_token()}, True),
                ({'HTTP_AUTHORIZATION': 'Token ' + admin.get_token()}, True),
        ]:
            response = self.client.get(route, **headers)
            if expected is True:
                self.assertEqual(response.status_code, 200, headers)
                self.assertTrue(response.data['parameter'][0]['valueBoolean'], headers)
            else:
                self.assertEqual(response.status_code, expected, headers)
                self.assertEqual(response.data['issue'][0]['code'], 'not-found')
            response = self.client.get(by_url, **headers)
            self.assertEqual(response.status_code, 422, headers)
            self.assertEqual(response.data['issue'][0]['code'], 'not-found')

    def add_reference(self, collection, concept):
        if not collection.expansion_uri:
            collection.expansion_uri = ExpansionFactory(collection_version=collection).uri
            collection.save()
        collection.add_references([
            CollectionReference(
                expression=concept.uri, collection=collection, code=concept.mnemonic,
                system=concept.parent.uri, version='v2'
            ),
        ])

    def released(self, collection, concept):
        """A release of a collection, whose default expansion holds the concept."""
        owner = {'user': collection.user} if collection.user_id else {'organization': collection.organization}
        factory = UserCollectionFactory if collection.user_id else OrganizationCollectionFactory
        release = factory(mnemonic=collection.mnemonic, version='v1', released=True,
                          public_access=collection.public_access, **owner)
        self.add_reference(release, concept)
        self.expand(release, concept)
        return release

    def test_validate_code_reads_only_value_sets_the_requester_can_view(self):
        """
        Only the value set the request names is read (`url`, or the route's), never one other query params pick; one
        the requester can't view answers as one that doesn't exist. Without `url`, the global route checks the code
        system alone.
        """
        self.release_system()
        self.expand(self.collection_v1, self.concept_1)
        private_org = OrganizationFactory()
        member = UserProfileFactory()
        private_org.members.add(member)
        priv = self.released(OrganizationCollectionFactory(
            organization=private_org, mnemonic='priv', public_access=ACCESS_TYPE_NONE), self.concept_2)
        self.released(OrganizationCollectionFactory(organization=private_org, mnemonic='pub'), self.concept_1)
        owner = UserProfileFactory()
        upriv = self.released(
            UserCollectionFactory(user=owner, mnemonic='upriv', public_access=ACCESS_TYPE_NONE), self.concept_2)
        query = f'system=http://some/url&systemVersion={self.org_source_v2.version}&code='
        private_org_params = f'org={private_org.mnemonic}&collection=priv'

        for headers in [{}, {'HTTP_AUTHORIZATION': 'Token ' + self.user_token}]:
            for url in [
                    f'/orgs/{self.org.mnemonic}/ValueSet/c1/$validate-code/?{private_org_params}&{query}',
                    f'/orgs/{private_org.mnemonic}/ValueSet/pub/$validate-code/?collection=priv&{query}',
                    f'/fhir/ValueSet/{self.collection_v1.id}/$validate-code/?user={owner.username}&collection=upriv&'
                    f'{query}',
            ]:
                response = self.client.get(url + self.concept_2.mnemonic, **headers)
                self.assertEqual(response.status_code, 200, (url, headers))
                self.assertFalse(response.data['parameter'][0]['valueBoolean'], (url, headers))
            for url in [
                    f'/orgs/{private_org.mnemonic}/ValueSet/priv/$validate-code/?{query}',
                    f'/users/{owner.username}/ValueSet/upriv/$validate-code/?{query}',
                    f'/fhir/ValueSet/{priv.id}/$validate-code/?{query}',
                    f'/fhir/ValueSet/{upriv.id}/$validate-code/?user={owner.username}&{query}',
            ]:
                response = self.client.get(url + self.concept_2.mnemonic, **headers)
                self.assertEqual(response.status_code, 404, (url, headers))

            # Without `url`, the global route checks the code system alone; other params don't pick a value set
            for concept in [self.concept_1, self.concept_2]:
                response = self.client.get(
                    f'/fhir/ValueSet/$validate-code/?{private_org_params}&{query}{concept.mnemonic}', **headers)
                self.assertTrue(response.data['parameter'][0]['valueBoolean'], (concept.mnemonic, headers))

        for url, user in [
                (f'/orgs/{private_org.mnemonic}/ValueSet/priv/$validate-code/?{query}', member),
                (f'/users/{owner.username}/ValueSet/upriv/$validate-code/?{query}', owner),
        ]:
            response = self.client.get(url + self.concept_2.mnemonic, HTTP_AUTHORIZATION='Token ' + user.get_token())
            self.assertTrue(response.data['parameter'][0]['valueBoolean'], url)
        response = self.client.get(f'/fhir/ValueSet/{self.collection_v1.id}/$validate-code/?{query}'
                                   f'{self.concept_1.mnemonic}')
        self.assertTrue(response.data['parameter'][0]['valueBoolean'])

    def test_validate_code_with_display_for_code_not_in_value_set(self):
        self.add_reference(self.collection, self.concept_1)

        response = self.client.get(
            f'/orgs/{self.org.mnemonic}/ValueSet/c1/$validate-code/'
            f'?system=http://some/url&systemVersion={self.org_source_v2.version}&code=missing&display=x'
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.data['parameter'][0]['valueBoolean'])

    def test_expand(self):
        """$expand reads the released version's stored expansion, by GET or POST, and a POST never makes another."""
        self.client.post(
            f'/users/{self.user.mnemonic}/ValueSet/',
            HTTP_AUTHORIZATION='Token ' + self.user_token,
            data={
                'resourceType': 'ValueSet',
                'id': 'c2',
                'url': 'http://c2.com',
                'status': 'active',
                'version': '1',
                'name': 'collection1',
                'description': 'This is a test collection',
                'compose': {
                    'include': [
                        {
                            'system': 'http://some/url',
                            'version': self.org_source_v2.version,
                            'namespace': self.org.uri,
                            'concept': [
                                {
                                    'code': self.concept_1.mnemonic
                                }
                            ]
                        }
                    ]
                }
            },
            format='json'
        )
        expansions = list(Expansion.objects.values_list('id', flat=True))

        posted = self.client.post(
            '/users/' + self.user.mnemonic + '/ValueSet/c2/$expand/',
            HTTP_AUTHORIZATION='Token ' + self.user_token,
            data={
                'resourceType': 'Parameters',
                'parameter': [
                    {
                        'name': 'filter',
                        'valueString': self.concept_1.mnemonic
                    }
                ]
            },
            format='json'
        )
        response = self.client.get(
            f'/users/{self.user.mnemonic}/ValueSet/c2/$expand/', {'filter': self.concept_1.mnemonic},
            HTTP_AUTHORIZATION='Token ' + self.user_token)

        for resource in (posted.data, response.data):
            self.assertEqual(resource['resourceType'], 'ValueSet')
            expansion = resource['expansion']
            self.assertIsNotNone(expansion['timestamp'])
            self.assertIn('/users/' + self.user.mnemonic + '/collections/c2/1/expansions', expansion['identifier'])
            self.assertEqual(len(expansion['contains']), 1)
            self.assertEqual(expansion['contains'][0]['code'], self.concept_1.mnemonic)
        self.assertEqual(posted.content, response.content)
        self.assertEqual(list(Expansion.objects.values_list('id', flat=True)), expansions)

    def test_unable_to_represent_as_fhir(self):
        instance = Collection(id='1', uri='/invalid/uri')
        serialized = ValueSetDetailSerializer(instance=instance).data
        self.assertDictEqual(serialized, {
            'resourceType': 'OperationOutcome',
            'issue': [{'severity': 'error', 'details': 'Failed to represent "/invalid/uri" as ValueSet'}]})


class ValueSetComposeWriteTest(OCLAPITestCase):
    """A ValueSet written through FHIR keeps what its compose says: each include and exclude as written"""
    @patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
    @patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
    def setUp(self):
        set_registry_toggle(False)
        super().setUp()
        self.user = UserProfileFactory()
        self.source = OrganizationSourceFactory(canonical_url='http://example.org/cs')
        self.concept = ConceptFactory(parent=self.source, mnemonic='A')
        ConceptFactory(parent=self.source, mnemonic='R', retired=True)
        for version in ('1', '2'):  # the concept, unchanged, is in both
            Source.persist_new_version(
                OrganizationSourceFactory.build(
                    version=version, mnemonic=self.source.mnemonic, organization=self.source.organization,
                    released=True),
                self.source.created_by)

    def write(self, compose):
        return self.client.post(
            f'/users/{self.user.mnemonic}/ValueSet/', {
                'resourceType': 'ValueSet', 'id': 'vs', 'url': 'http://example.org/vs', 'version': '1',
                'status': 'active', 'name': 'vs', 'compose': compose
            }, HTTP_AUTHORIZATION='Token ' + self.user.get_token(), format='json')

    def head(self):
        return Collection.objects.get(user=self.user, mnemonic='vs', version='HEAD')

    def test_a_listed_code_keeps_the_version_its_include_names_or_none(self):
        """Not the newest version holding the same concept version, as a transform would make it: with none, OCL's
        version rules pick one wherever it's evaluated, not one fixed when it was written"""
        for version in ('1', None):
            with self.subTest(version=version):
                include = {'system': self.source.canonical_url, 'concept': [{'code': 'A'}]}
                response = self.write({'include': [{**include, 'version': version} if version else include]})

                self.assertEqual(response.status_code, 201, response.data)
                reference = self.head().references.get()
                self.assertEqual(
                    [reference.version, reference.resource_version, reference.transform], [version, None, None])
                self.assertEqual(response.data['compose']['include'][0].get('version'), version)
                Collection.objects.filter(user=self.user, mnemonic='vs').delete()

    def test_an_exclude_is_kept_as_written_too(self):
        response = self.write({
            'include': [{'system': self.source.canonical_url}],
            'exclude': [{'system': self.source.canonical_url, 'version': '1', 'concept': [{'code': 'A'}]}]})

        self.assertEqual(response.status_code, 201, response.data)
        exclusion = self.head().references.get(include=False)
        self.assertEqual(
            [exclusion.version, exclusion.code, exclusion.resource_version, exclusion.transform],
            ['1', 'A', None, None])

    def test_only_fhir_s_elements_of_an_include_are_read(self):
        """An OCL expression's own keys (cascade, transform; a listed code's resource_version, a pinned concept
        version) aren't elements of a FHIR include"""
        response = self.write({'include': [{
            'system': self.source.canonical_url, 'concept': [{'code': 'A', 'resource_version': '123'}],
            'transform': 'resourceversions', 'cascade': 'sourcemappings'}]})

        self.assertEqual(response.status_code, 201, response.data)
        reference = self.head().references.get()
        self.assertEqual(
            [reference.transform, reference.cascade, reference.version, reference.resource_version],
            [None, None, None, None])

    def test_a_filter_ocl_cant_apply_is_refused(self):
        """As adding the reference through the API refuses it: nothing is saved"""
        response = self.write({'include': [
            {'system': self.source.canonical_url, 'concept': [{'code': 'A'}]},
            {'system': self.source.canonical_url, 'filter': [{'property': 'no-such-property', 'op': '=', 'value': 'x'}]}
        ]})

        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('include[1].filter', str(response.data))
        self.assertIn('no-such-property', str(response.data))
        self.assertFalse(Collection.objects.filter(user=self.user, mnemonic='vs').exists())

    def version(self):
        return Collection.objects.get(user=self.user, mnemonic='vs', version='1')

    def members(self, collection):
        return set(collection.expansion.concepts.values_list('mnemonic', flat=True))

    def test_compose_inactive_false_is_the_value_set_s_own_rule(self):
        """Its expansions leave retired concepts out, while their activeOnly stays as given"""
        response = self.write({'inactive': False, 'include': [{'system': self.source.canonical_url}]})

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual([self.head().include_retired, self.version().include_retired], [False, False])
        self.assertEqual(self.members(self.version()), {'A'})
        self.assertFalse(self.version().expansion.parameters.get('activeOnly'))  # not set by the rule
        self.assertIs(response.data['compose']['inactive'], False)

    def test_without_compose_inactive_retired_concepts_stay(self):
        response = self.write({'include': [{'system': self.source.canonical_url}]})

        self.assertEqual(response.status_code, 201, response.data)
        self.assertIsNone(self.version().include_retired)
        self.assertEqual(self.members(self.version()), {'A', 'R'})
        self.assertNotIn('inactive', response.data['compose'])

    def test_a_listed_code_keeps_its_designations_and_extensions(self):
        concept = {
            'code': 'A', 'display': 'Alpha',
            'designation': [{'language': 'fr', 'value': 'Alpha (fr)', 'use': {'system': 'http://snomed.info/sct',
                                                                               'code': '900000000000013009'}}],
            'extension': [{'url': 'http://hl7.org/fhir/StructureDefinition/valueset-deprecated', 'valueBoolean': True}]
        }
        response = self.write({'include': [{'system': self.source.canonical_url, 'concept': [concept]}]})

        self.assertEqual(response.status_code, 201, response.data)
        details = {key: concept[key] for key in ('designation', 'extension')}
        self.assertEqual(self.head().references.get().concept_details, details)
        self.assertEqual(self.version().references.get().concept_details, details)
        self.assertEqual(response.data['compose']['include'][0]['concept'], [concept])

    def test_a_modifier_extension_is_refused_wherever_it_is(self):
        """It changes what its element means, and OCL knows none, so the value set can't be read as written"""
        modifier = [{'url': 'http://example.org/modifier', 'valueBoolean': True}]
        include = {'system': self.source.canonical_url, 'concept': [{'code': 'A'}],
                   'filter': [{'property': 'concept_class', 'op': '=', 'value': 'Misc'}]}
        for path, compose in (
                ('compose', {'modifierExtension': modifier, 'include': [include]}),
                ('compose.include[0]', {'include': [{**include, 'modifierExtension': modifier}]}),
                ('compose.exclude[0]', {'include': [include], 'exclude': [{**include, 'modifierExtension': modifier}]}),
                ('compose.include[0].concept[0]', {
                    'include': [{**include, 'concept': [{'code': 'A', 'modifierExtension': modifier}]}]}),
                ('compose.include[0].filter[0]', {
                    'include': [{**include, 'filter': [{**include['filter'][0], 'modifierExtension': modifier}]}]}),
                ('compose.include[0].concept[0].designation[0]', {'include': [{**include, 'concept': [
                    {'code': 'A', 'designation': [{'value': 'Alpha', 'modifierExtension': modifier}]}]}]}),
        ):
            with self.subTest(path):
                response = self.write(compose)

                self.assertEqual(response.status_code, 400, response.data)
                self.assertIn(f"{path}: the modifier extension 'http://example.org/modifier'", str(response.data))
                self.assertFalse(Collection.objects.filter(user=self.user, mnemonic='vs').exists())

    def test_a_compose_with_no_include_or_an_inactive_that_isnt_a_boolean_is_refused(self):
        """FHIR R4 makes compose.include 1..*, and compose.inactive a boolean: "false", a string, isn't read as False"""
        include = [{'system': self.source.canonical_url}]
        for message, compose in (
                ('compose.include: a compose includes at least one', {'inactive': False}),
                ('compose.include: a compose includes at least one', {'include': [], 'inactive': False}),
                ('compose.include: a compose includes at least one', {'include': None, 'inactive': False}),
                ('compose.include[0]: it names a code system (system) or value sets', {'include': [{}]}),
                ('compose.include[0]: it names a code system (system) or value sets', {'include': [{'valueSet': []}]}),
                ('compose.exclude[0]: it names a code system (system) or value sets', {
                    'include': include, 'exclude': [{}]}),
                ('compose.exclude[1]: it names a code system (system) or value sets', {
                    'include': include, 'exclude': [*include, {'valueSet': []}]}),
                ('compose.inactive: it must be a boolean', {'include': include, 'inactive': 'false'}),
                ('compose.inactive: it must be a boolean', {'include': include, 'inactive': 'yes'}),
        ):
            with self.subTest(compose):
                response = self.write(compose)

                self.assertEqual(response.status_code, 400, response.data)
                self.assertIn(message, str(response.data))
                self.assertNotIn('include_retired', str(response.data))
                self.assertFalse(Collection.objects.filter(user=self.user, mnemonic='vs').exists())

        self.assertEqual(self.write({'include': include}).status_code, 201)
        response = self.update({'inactive': True})  # an update's compose replaces HEAD's, so it includes too
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('compose.include: a compose includes at least one', str(response.data))

    def test_a_filter_with_no_value_or_codes_with_no_system_are_refused(self):
        for message, include in (
                ("compose.include[0].filter[0]: the filter on 'concept_class' (=) has no value",
                 {'system': self.source.canonical_url, 'filter': [{'property': 'concept_class', 'op': '='}]}),
                ('compose.include[0]: codes and filters need the code system',
                 {'valueSet': ['http://example.org/other'], 'concept': [{'code': 'A'}]}),
                ('compose.include[0].filter: it must be a list of objects', {'system': 'http://x.org', 'filter': 7}),
                ('compose.include[0].concept[0].designation: it must be a list of objects',
                 {'system': 'http://x.org', 'concept': [{'code': 'A', 'designation': 'Alpha'}]}),
                ('compose.include[0].modifierExtension: it must be a list of objects',
                 {'system': 'http://x.org', 'modifierExtension': 7}),
                ('compose.include[0]: it lists codes or has filters, not both', {
                    'system': 'http://x.org', 'concept': [{'code': 'A'}],
                    'filter': [{'property': 'concept_class', 'op': '=', 'value': 'Misc'}]}),
                ('compose.exclude[0].concept[0]: a listed code needs its code', {
                    'system': 'http://x.org', 'concept': [{'display': 'Alpha'}]}),
                ('compose.include[0].concept: it must be a list of objects',
                 {'system': 'http://x.org', 'concept': None}),
        ):
            with self.subTest(message):
                exclusion = message.startswith('compose.exclude')
                response = self.write({'include': [{'system': self.source.canonical_url}], 'exclude': [include]}
                                      if exclusion else {'include': [include]})

                self.assertEqual(response.status_code, 400, response.data)
                self.assertIn(message, str(response.data))
                self.assertFalse(Collection.objects.filter(user=self.user, mnemonic='vs').exists())

    def update(self, compose, version='2', path=None):
        return self.client.put(
            path or f'/users/{self.user.mnemonic}/ValueSet/vs/', {
                'resourceType': 'ValueSet', 'id': 'vs', 'url': 'http://example.org/vs', 'version': version,
                'status': 'active', 'name': 'vs', 'compose': compose
            }, HTTP_AUTHORIZATION='Token ' + self.user.get_token(), format='json')

    def test_an_update_reads_head_s_references_and_saves_the_changed_ones_in_a_fixed_number_of_statements(self):
        """However many listed codes it changes: their displays are saved together, and each reference is read once"""
        system = self.source.canonical_url
        queries = []
        for codes in (['A'], ['A', 'B', 'C']):
            with self.subTest(codes):
                Collection.objects.filter(user=self.user, mnemonic='vs').delete()
                self.assertEqual(self.write({'include': [{'system': system, 'concept': [
                    {'code': code, 'display': code} for code in codes]}]}).status_code, 201)
                with patch.object(Expansion, 'queue_rebuild', autospec=True, return_value=None), \
                        CaptureQueriesContext(connection) as context:
                    head = Collection.objects.get(user=self.user, mnemonic='vs', version='HEAD')
                    self.assertEqual(ValueSetDetailSerializer.update_references(head, [
                        CollectionReference(expression=reference.expression, include=True, display=f'{code} again',
                                            valueset=reference.valueset, concept_details=reference.concept_details)
                        for code, reference in zip(codes, head.references.order_by('id'))]), ([], []))
                queries.append(len(context.captured_queries))
                self.assertEqual(sorted(head.references.values_list('display', flat=True)),
                                 [f'{code} again' for code in codes])
        self.assertEqual(queries[0], queries[1])

    def test_an_update_whose_id_names_another_value_set_is_refused(self):
        """As a CodeSystem's or ConceptMap's is: HEAD keeps its own id, so the update would be read as this one's"""
        include = [{'system': self.source.canonical_url}]
        self.assertEqual(self.write({'include': include}).status_code, 201)
        response = self.client.put(f'/users/{self.user.mnemonic}/ValueSet/vs/', {
            'resourceType': 'ValueSet', 'id': 'other', 'url': 'http://example.org/vs', 'version': '2',
            'status': 'active', 'name': 'vs', 'compose': {'include': include}
        }, HTTP_AUTHORIZATION='Token ' + self.user.get_token(), format='json')

        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('The id must be vs', str(response.data))
        self.assertFalse(Collection.objects.filter(user=self.user, mnemonic='vs', version='2').exists())

    def test_an_update_changes_a_listed_code_s_display_designations_and_extensions(self):
        system = self.source.canonical_url
        designation = [{'language': 'fr', 'value': 'Alpha (fr)'}]
        self.assertEqual(self.write({'include': [{'system': system, 'concept': [
            {'code': 'A', 'display': 'Alpha', 'designation': designation}]}]}).status_code, 201)

        corrected = [{'language': 'fr', 'value': 'Alpha, corrigé'}]
        response = self.update({'include': [{'system': system, 'concept': [
            {'code': 'A', 'display': 'Alpha!', 'designation': corrected}]}]})
        self.assertEqual(response.status_code, 200, response.data)
        for version in ('HEAD', '2'):
            reference = Collection.objects.get(user=self.user, mnemonic='vs', version=version).references.get()
            self.assertEqual([reference.display, reference.concept_details], ['Alpha!', {'designation': corrected}])

        response = self.update({'include': [{'system': system, 'concept': [{'code': 'A'}]}]}, version='3')
        self.assertEqual(response.status_code, 200, response.data)
        reference = Collection.objects.get(user=self.user, mnemonic='vs', version='3').references.get()
        self.assertEqual([reference.display, reference.concept_details], [None, None])

    def test_each_clause_is_read_back_as_its_own_include(self):
        """A whole code system, a filter and listed codes of the same code system version stay apart"""
        set_fhir_rules(True)  # filters in the database, as FHIR's rules apply them
        system = self.source.canonical_url
        includes = [
            {'system': system},
            {'system': system, 'filter': [{'property': 'concept_class', 'op': '=', 'value': 'Misc'}]},
            {'system': system, 'concept': [{'code': 'A', 'designation': [{'language': 'fr', 'value': 'Alpha'}]}]},
        ]
        response = self.write({'include': includes})

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(self.client.get(f'/users/{self.user.mnemonic}/ValueSet/vs/').data['compose']['include'],
                         includes)

    def test_an_update_that_changes_compose_inactive_rebuilds_head_s_expansion(self):
        """Its members were evaluated under the old rule; an import that reads HEAD's stored expansion reads them"""
        whole = {'include': [{'system': self.source.canonical_url}]}
        self.assertEqual(self.write(whole).status_code, 201)
        self.assertEqual(self.members(self.head()), {'A', 'R'})
        removal_before = self.head().last_child_removal_at

        response = self.update({**whole, 'inactive': False})

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.members(self.head()), {'A'})
        self.assertEqual(
            self.members(Collection.objects.get(user=self.user, mnemonic='vs', version='2')), {'A'})
        # its export, which lists R, is no longer current
        self.assertNotEqual(self.head().last_child_removal_at, removal_before)

    def test_an_update_that_rebuilds_head_s_expansion_clears_a_failed_build(self):
        """Rebuilt whole, it's no longer an expansion whose last build failed, as after a re-evaluation"""
        whole = {'include': [{'system': self.source.canonical_url}]}
        self.assertEqual(self.write(whole).status_code, 201)
        self.head().expansion.record_build_failed()

        with patch.object(Expansion, 'reindex_former_members') as reindex_former_members:
            self.assertEqual(self.update({**whole, 'inactive': False}).status_code, 200)

        self.assertIsNone(self.head().expansion.build_failed_at)
        self.assertEqual(self.members(self.head()), {'A'})
        reindex_former_members.assert_called_once_with()  # what the failed build left in the index

    def test_an_update_whose_rebuild_fails_records_that_head_s_expansion_failed_to_build(self):
        """Its members may be partial, so FHIR $expand refuses it until a re-evaluation succeeds"""
        whole = {'include': [{'system': self.source.canonical_url}]}
        self.assertEqual(self.write(whole).status_code, 201)

        with patch.object(Expansion, 'seed_children', side_effect=ValueError('rebuild failed')):
            self.assertNotEqual(self.update({**whole, 'inactive': False}).status_code, 200)

        self.assertIsNotNone(self.head().expansion.build_failed_at)

    def test_an_update_that_rebuilds_head_s_expansion_recounts_head(self):
        """Dropping an exclude brings back the member it left out, which only the rebuild does"""
        whole = {'include': [{'system': self.source.canonical_url}]}
        self.assertEqual(self.write({
            **whole, 'exclude': [{'system': self.source.canonical_url, 'concept': [{'code': 'A'}]}]}).status_code, 201)
        self.assertEqual([self.members(self.head()), self.head().active_concepts], [{'R'}, 0])  # R is retired

        self.assertEqual(self.update(whole).status_code, 200)

        self.assertEqual([self.members(self.head()), self.head().active_concepts], [{'A', 'R'}, 1])

    @patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
    @patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
    def test_a_rebuild_after_head_s_default_expansion_is_switched_keeps_the_references_the_new_default_s(self):
        """The references hold what the expansion that is now HEAD's default evaluates them to, after the switch and
        after an update rebuilds it, whichever rules are on at each step"""
        ConceptFactory(parent=self.source, mnemonic='B')  # in the newest release alone
        Source.persist_new_version(OrganizationSourceFactory.build(
            version='3', mnemonic=self.source.mnemonic, organization=self.source.organization, released=True),
            self.source.created_by)
        system, v1 = self.source.canonical_url, Source.objects.get(mnemonic=self.source.mnemonic, version='1')
        whole = {'include': [{'system': system}]}

        def found():
            head = self.head()
            return head.expansion.mnemonic, self.members(head), [
                (reference.include, set(reference.concepts.values_list('mnemonic', flat=True)))
                for reference in head.references.order_by('-include')]

        for built, switched, rebuilt in product((False, True), repeat=3):
            with self.subTest(fhir_rules=(built, switched, rebuilt)):
                set_fhir_rules(built)
                self.assertEqual(self.write({
                    **whole, 'exclude': [{'system': system, 'concept': [{'code': 'A'}]}]}).status_code, 201)
                self.assertEqual(found()[1:], ({'B', 'R'}, [(True, {'A', 'B', 'R'}), (False, {'A'})]))
                of_v1 = Expansion.persist(
                    index=False, collection_version=self.head(), mnemonic='v1', parameters={'system-version': v1.uri})

                set_fhir_rules(switched)
                response = self.client.put(
                    f'/users/{self.user.mnemonic}/collections/vs/HEAD/', {'expansion_url': of_v1.uri},
                    HTTP_AUTHORIZATION='Token ' + self.user.get_token(), format='json')
                self.assertEqual(response.status_code, 200, response.data)
                self.assertEqual(found(), ('v1', {'R'}, [(True, {'A', 'R'}), (False, {'A'})]))

                set_fhir_rules(rebuilt)
                self.assertEqual(self.update(whole).status_code, 200)
                self.assertEqual(found(), ('v1', {'A', 'R'}, [(True, {'A', 'R'})]))
                Collection.objects.filter(user=self.user, mnemonic='vs').delete()

    def test_an_update_s_filters_are_checked_in_its_head_s_namespace(self):
        """As adding a reference through the API checks them in the collection's: the code system its owner's URL
        registry names declares the property"""
        set_fhir_rules(True)
        set_registry_toggle(True)
        org = OrganizationFactory()
        org.members.add(self.user)
        url = 'http://example.org/CodeSystem/units'
        declared = OrganizationSourceFactory(
            organization=org, canonical_url=url, properties=[{'code': 'units', 'type': 'string'}])
        OrganizationSourceFactory(
            organization=org, mnemonic=declared.mnemonic, canonical_url=url, version='1', released=True,
            properties=declared.properties)
        OrganizationURLRegistryFactory(organization=org, url=url, namespace=org.uri)
        path = f'/orgs/{org.mnemonic}/ValueSet/'
        response = self.client.post(path, {
            'resourceType': 'ValueSet', 'id': 'vs', 'url': 'http://example.org/vs', 'version': '1', 'status': 'active',
            'name': 'vs', 'compose': {'include': [{'system': url}]}
        }, HTTP_AUTHORIZATION='Token ' + self.user.get_token(), format='json')
        self.assertEqual(response.status_code, 201, response.data)

        response = self.update(
            {'include': [{'system': url, 'filter': [{'property': 'units', 'op': '=', 'value': 'mg'}]}]},
            path=f'{path}vs/')

        self.assertEqual(response.status_code, 200, response.data)

    def test_a_modifier_extension_on_the_value_set_itself_is_refused(self):
        response = self.client.post(
            f'/users/{self.user.mnemonic}/ValueSet/', {
                'resourceType': 'ValueSet', 'id': 'vs', 'url': 'http://example.org/vs', 'version': '1',
                'status': 'active', 'name': 'vs', 'compose': {'include': [{'system': self.source.canonical_url}]},
                'modifierExtension': [{'url': 'http://example.org/modifier', 'valueBoolean': True}]
            }, HTTP_AUTHORIZATION='Token ' + self.user.get_token(), format='json')

        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("ValueSet: the modifier extension 'http://example.org/modifier'", str(response.data))
        self.assertFalse(Collection.objects.filter(user=self.user, mnemonic='vs').exists())

    def test_clauses_that_share_an_expression_are_kept_apart(self):
        """All of a code system but what a value set holds: the include and the exclude both say the code system"""
        system, imported = self.source.canonical_url, 'http://example.org/ValueSet/other'
        compose = {'include': [{'system': system}], 'exclude': [{'system': system, 'valueSet': [imported]}]}
        response = self.write(compose)

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(self.head().references.count(), 2)
        self.assertEqual(
            {key: value for key, value in response.data['compose'].items() if key in ('include', 'exclude')}, compose)

    def test_an_update_s_compose_replaces_head_s(self):
        """What it leaves out goes, from HEAD and the new version: a code listed from another version is not kept"""
        system = self.source.canonical_url
        self.assertEqual(self.write({'include': [
            {'system': system, 'version': '1', 'concept': [{'code': 'A'}]}]}).status_code, 201)

        response = self.update({'include': [{'system': system, 'version': '2', 'concept': [{'code': 'A'}]}]})

        self.assertEqual(response.status_code, 200, response.data)
        for version in ('HEAD', '2'):
            references = Collection.objects.get(user=self.user, mnemonic='vs', version=version).references
            self.assertEqual(list(references.values_list('version', 'code')), [('2', 'A')], version)
        self.assertEqual(response.data['compose']['include'], [{'system': system, 'version': '2', 'concept': [
            {'code': 'A'}]}])
        self.assertEqual(self.members(self.head()), {'A'})

    def set_autoexpand_head(self, autoexpand_head):
        """Of each of its versions: an update takes it from the version it reads"""
        Collection.objects.filter(user=self.user, mnemonic='vs').update(autoexpand_head=autoexpand_head)

    def references(self, version='HEAD'):
        return sorted(Collection.objects.get(user=self.user, mnemonic='vs', version=version).references.values_list(
            'code', 'include', 'expression'), key=str)

    def test_an_update_can_exclude_a_code_head_includes_and_keeps_both_as_submitted(self):
        """The include and the exclude say the same address (OpenConceptLab/ocl_issues#3169): the exclude is added
        beside the include, and takes the code out"""
        system = self.source.canonical_url
        listed = [{'system': system, 'version': '1', 'concept': [{'code': code}]} for code in ('A', 'R')]
        address = f'{system}|1/concepts/A/'
        for autoexpand_head in (True, False):
            with self.subTest(autoexpand_head=autoexpand_head):
                Collection.objects.filter(user=self.user, mnemonic='vs').delete()
                self.assertEqual(self.write({'include': listed}).status_code, 201)
                self.set_autoexpand_head(autoexpand_head)

                response = self.update({'include': listed, 'exclude': listed[:1]})

                self.assertEqual(response.status_code, 200, response.data)
                for version in ('HEAD', '2'):
                    self.assertEqual(self.references(version), [
                        ('A', False, address), ('A', True, address), ('R', True, f'{system}|1/concepts/R/')], version)
                self.assertEqual(response.data['compose']['exclude'], listed[:1])
                self.assertEqual(self.members(Collection.objects.get(
                    user=self.user, mnemonic='vs', version='2')), {'R'})

                before = list(self.head().references.order_by('id').values_list('id', flat=True))
                response = self.update({'include': listed, 'exclude': listed[:1]}, version='3')

                self.assertEqual(response.status_code, 200, response.data)
                self.assertEqual(list(self.head().references.order_by('id').values_list('id', flat=True)), before)
                self.assertEqual(self.references('3'), self.references('2'))

    def test_sending_the_same_compose_again_adds_nothing(self):
        system = self.source.canonical_url
        compose = {'include': [{'system': system}, {'system': system, 'version': '1', 'concept': [{'code': 'R'}]}],
                   'exclude': [{'system': system, 'version': '1', 'concept': [{'code': 'A'}]}]}
        for autoexpand_head in (True, False):
            with self.subTest(autoexpand_head=autoexpand_head):
                Collection.objects.filter(user=self.user, mnemonic='vs').delete()
                self.assertEqual(self.write(compose).status_code, 201)
                self.set_autoexpand_head(autoexpand_head)
                before = list(self.head().references.order_by('id').values_list('id', flat=True))

                response = self.update(compose)

                self.assertEqual(response.status_code, 200, response.data)
                self.assertEqual(list(self.head().references.order_by('id').values_list('id', flat=True)), before)
                self.assertEqual(self.references('2'), self.references())
                self.assertEqual(len(before), 3)

    def test_an_inclusion_added_through_the_api_is_kept_by_an_update_that_lists_it(self):
        """As the reference it was added as, and once"""
        system = self.source.canonical_url
        for autoexpand_head in (True, False):
            with self.subTest(autoexpand_head=autoexpand_head):
                Collection.objects.filter(user=self.user, mnemonic='vs').delete()
                self.assertEqual(self.write({'include': [
                    {'system': system, 'version': '1', 'concept': [{'code': 'R'}]}]}).status_code, 201)
                self.set_autoexpand_head(autoexpand_head)
                added = self.client.put(
                    f'/users/{self.user.mnemonic}/collections/vs/references/', {
                        'data': {'system': system, 'version': '1', 'code': 'A'}},
                    HTTP_AUTHORIZATION='Token ' + self.user.get_token(), format='json')
                self.assertEqual(added.status_code, 200, added.data)
                before = dict(self.head().references.values_list('code', 'id'))
                self.assertEqual(set(before), {'A', 'R'})

                response = self.update({'include': [
                    {'system': system, 'version': '1', 'concept': [{'code': 'R'}, {'code': 'A'}]}]})

                self.assertEqual(response.status_code, 200, response.data)
                self.assertEqual(sorted(self.head().references.values_list('code', 'id')), sorted(before.items()))
                self.assertEqual([code for code, _, _ in self.references('2')], ['A', 'R'])

    def test_two_includes_that_share_an_expression_are_both_kept(self):
        """All of a code system, and what of it a value set holds: both include, and both say the code system"""
        system = self.source.canonical_url
        compose = {'include': [{'system': system}, {'system': system, 'valueSet': ['http://example.org/ValueSet/v']}]}
        response = self.write(compose)

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(self.head().references.count(), 2)
        self.assertEqual(response.data['compose']['include'], compose['include'])

    def test_an_update_that_rebuilds_head_s_expansion_queues_it_as_a_re_evaluation(self):
        """Through Expansion.queue_rebuild, keeping its version locks, inside the update's transaction, so a refusal
        undoes the update too; and the references it removed queue no re-add, which the rebuild makes needless"""
        whole = {'include': [{'system': self.source.canonical_url}]}
        # the listed code's include is removed: what it selected, A, the whole code system's selects too
        self.assertEqual(self.write({'include': [
            *whole['include'], {'system': self.source.canonical_url, 'concept': [{'code': 'A'}]}]}).status_code, 201)

        with patch.object(Expansion, 'queue_rebuild', autospec=True, return_value=None) as queue_rebuild, \
                patch('core.collections.models.readd_references_to_expansion_on_references_removal') as readd:
            self.assertEqual(self.update(whole).status_code, 200)

        queue_rebuild.assert_called_once_with(self.head().expansion, keep_locks=True, user=self.user)
        readd.assert_not_called()
        readd.apply_async.assert_not_called()

    def test_an_update_of_a_head_whose_last_build_failed_rebuilds_it(self):
        """A rebuild that couldn't be sent is recorded as a failed build; the next update rebuilds, whatever it says"""
        whole = {'include': [{'system': self.source.canonical_url}]}
        self.assertEqual(self.write(whole).status_code, 201)
        self.head().expansion.record_build_failed()

        with patch.object(Expansion, 'queue_rebuild', autospec=True, return_value=None) as queue_rebuild:
            self.assertEqual(self.update(whole).status_code, 200)

        queue_rebuild.assert_called_once_with(self.head().expansion, keep_locks=True, user=self.user)

    def test_an_update_whose_expansion_is_being_built_or_exported_is_refused_and_leaves_head_as_it_was(self):
        """As the API's re-evaluate route refuses: HEAD keeps its references and its rule on retired concepts, and the
        mark isn't taken off a build this update didn't start"""
        whole = {'include': [{'system': self.source.canonical_url}]}
        for busy in ('processing', 'exporting'):
            with self.subTest(busy):
                self.assertEqual(self.write(whole).status_code, 201)
                expansion = self.head().expansion
                before = list(self.head().references.values_list('id', flat=True))
                if busy == 'processing':
                    Expansion.objects.filter(id=expansion.id).update(is_processing=True)
                exporting = patch.object(Collection, 'is_exporting', new=busy == 'exporting')

                with exporting:
                    response = self.update({'inactive': False, 'include': [{'system': 'http://example.org/other'}]})
                    # one that only adds is refused too: the build would miss what it adds, an export list some of it
                    added = self.update({**whole, 'exclude': [
                        {'system': self.source.canonical_url, 'concept': [{'code': 'A'}]}]}, version='3')
                    self.assertEqual(added.status_code, 400, added.data)
                    self.assertIn('being processed' if busy == 'processing' else 'being exported', str(added.data))
                    # and one whose compose and rule are as they were goes on, as before
                    unchanged = self.update(whole, version='4')
                    self.assertEqual(unchanged.status_code, 200, unchanged.data)

                self.assertEqual(response.status_code, 400, response.data)
                self.assertIn('being processed' if busy == 'processing' else 'being exported', str(response.data))
                self.assertEqual(list(self.head().references.values_list('id', flat=True)), before)
                self.assertIsNone(self.head().include_retired)
                self.assertEqual(self.members(self.head()), {'A', 'R'})
                self.assertEqual(Expansion.objects.get(id=expansion.id).is_processing, busy == 'processing')
                self.assertFalse(Collection.objects.filter(
                    user=self.user, mnemonic='vs', version__in=['2', '3']).exists())
                Collection.objects.filter(user=self.user, mnemonic='vs').delete()

    def test_a_refused_update_leaves_head_as_it_was(self):
        """Its compose would import the value set itself, a loop: refused, after it would have removed HEAD's
        references and cleared its rule on retired concepts (no inactive given): HEAD keeps both"""
        set_fhir_rules(True)
        self.assertEqual(self.write({'inactive': False, 'include': [
            {'system': self.source.canonical_url}]}).status_code, 201)
        before = list(self.head().references.values_list('id', flat=True))

        response = self.update({'include': [{'valueSet': ['http://example.org/vs|HEAD']}]})

        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(list(self.head().references.values_list('id', flat=True)), before)
        self.assertIs(self.head().include_retired, False)
        self.assertEqual(self.members(self.head()), {'A'})

    def test_a_subsetted_read_can_t_replace_the_compose(self):
        self.assertEqual(self.write({'include': [{'system': self.source.canonical_url}]}).status_code, 201)

        response = self.client.put(
            f'/users/{self.user.mnemonic}/ValueSet/vs/', {
                'resourceType': 'ValueSet', 'id': 'vs', 'url': 'http://example.org/vs', 'version': '2',
                'status': 'active', 'name': 'vs', 'meta': {'tag': [SUBSETTED]},
                'compose': {'include': [{'system': self.source.canonical_url, 'concept': [{'code': 'A'}]}]}
            }, HTTP_AUTHORIZATION='Token ' + self.user.get_token(), format='json')

        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('SUBSETTED', str(response.data))
        self.assertEqual(self.head().references.get().code, None)

    def test_a_compose_given_without_inactive_clears_the_rule(self):
        """An update's compose is the value set's: one that gives no inactive keeps OCL's default"""
        whole = {'include': [{'system': self.source.canonical_url}]}
        self.assertEqual(self.write({**whole, 'inactive': False}).status_code, 201)

        self.assertEqual(self.update(whole).status_code, 200)

        version = Collection.objects.get(user=self.user, mnemonic='vs', version='2')
        self.assertEqual([self.head().include_retired, version.include_retired], [None, None])
        self.assertEqual(self.members(version), {'A', 'R'})

    def test_an_update_replaces_a_reference_its_compose_shows_but_that_s_evaluated_otherwise(self):
        """One the API added with a cascade, which a compose can't show: the update's listed code replaces it"""
        self.assertEqual(self.write({'include': [{'system': self.source.canonical_url}]}).status_code, 201)
        head = self.head()
        head.references.all().delete()
        reference = CollectionReference(
            collection=head, system=self.source.canonical_url, code='A', cascade='sourcetoconcepts')
        reference.expression = reference.build_expression()
        reference.save()

        response = self.update({'include': [{'system': self.source.canonical_url, 'concept': [{'code': 'A'}]}]})

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(list(self.head().references.values_list('code', 'cascade')), [('A', None)])

    def test_a_clause_listing_no_code_takes_the_concepts_of_the_release_it_s_evaluated_in(self):
        """A is active in the releases and retired in HEAD since: the filter, unversioned, is evaluated in the latest
        release, and the value set's own rule leaves out what's retired there, not in HEAD (the concepts are the
        release's, with INTENSIONAL_REFERENCE_RESOURCE_VERSIONS_TOGGLE on, as it is everywhere)"""
        set_fhir_rules(True)
        Concept.objects.filter(id=self.concept.id).update(retired=True)  # A's HEAD row

        response = self.write({'inactive': False, 'include': [{'system': self.source.canonical_url, 'filter': [
            {'property': 'concept_class', 'op': '=', 'value': self.concept.concept_class}]}]})

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(self.members(self.version()), {'A'})
