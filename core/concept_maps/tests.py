from mock.mock import patch, Mock
from rest_framework.test import APIClient

from core.common.tests import OCLTestCase
from core.concept_maps.constants import MAP_TYPE_EXTENSION
from core.concept_maps.serializers import ConceptMapDetailSerializer
from core.concepts.tests.factories import ConceptFactory, ConceptNameFactory
from core.fhir.xml import to_xml
from core.mappings.tests.factories import MappingFactory
from core.orgs.tests.factories import OrganizationFactory
from core.sources.models import Source
from core.sources.tests.factories import OrganizationSourceFactory, UserSourceFactory
from core.users.tests.factories import UserProfileFactory


def map_type(value):
    """OCL's map-type extension carrying a map type."""
    return {'url': MAP_TYPE_EXTENSION, 'valueString': value}


def same_as(code):
    """A group target a SAME-AS mapping reads as."""
    return {'extension': [map_type('SAME-AS')], 'code': code, 'equivalence': 'equivalent'}


class ConceptMapTest(OCLTestCase):
    maxDiff = None

    @patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
    @patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
    def setUp(self):
        super().setUp()
        self.org = OrganizationFactory()

        self.org_source = OrganizationSourceFactory(organization=self.org, canonical_url='/some/url',
                                                    full_name='source name')
        self.org_source_v1 = OrganizationSourceFactory.build(
            version='v1', mnemonic=self.org_source.mnemonic, organization=self.org_source.parent)
        Source.persist_new_version(self.org_source_v1, self.org_source.created_by)
        self.concept_1 = ConceptFactory(parent=self.org_source, mnemonic='concept_1',
                                        names=[ConceptNameFactory.build(name="concept_1_name")])
        self.concept_2 = ConceptFactory(parent=self.org_source, mnemonic='concept_2')

        self.user = UserProfileFactory()
        self.user_token = self.user.get_token()
        self.user_source = UserSourceFactory(user=self.user, public_access='None', canonical_url='/some/url')
        self.user_source_v1 = UserSourceFactory.build(
            version='v1', mnemonic=self.user_source.mnemonic, user=self.user_source.parent, released=True)
        Source.persist_new_version(self.user_source_v1, self.user_source.created_by)

        self.org_source_B = OrganizationSourceFactory(organization=self.org, canonical_url='/some/url/B',
                                                       full_name='source name B')
        self.concept_B_1 = ConceptFactory(parent=self.org_source_B, mnemonic='concept_B_1',
                                          names=[ConceptNameFactory.build(name="concept_B_1_name")])
        self.concept_B_2 = ConceptFactory(parent=self.org_source_B, mnemonic='concept_B_2')
        self.org_source_B_v1 = OrganizationSourceFactory.build(
            version='v1', mnemonic=self.org_source_B.mnemonic, organization=self.org_source_B.parent, released=True)
        Source.persist_new_version(self.org_source_B_v1, self.org_source_B.created_by)

        self.mapping_1 = MappingFactory(parent=self.org_source, to_concept=self.concept_1,
                                        from_concept=self.concept_B_1)
        self.mapping_1.populate_fields_from_relations({})
        self.mapping_1.save()
        self.mapping_2 = MappingFactory(parent=self.org_source, to_concept=self.concept_2,
                                        from_concept=self.concept_B_2)
        self.mapping_2.populate_fields_from_relations({})
        self.mapping_2.save()
        self.mapping_3 = MappingFactory(parent=self.org_source, to_concept=self.concept_1,
                                        from_concept=self.concept_B_2)
        self.mapping_3.populate_fields_from_relations({})
        self.mapping_3.save()

        self.org_source_v2 = OrganizationSourceFactory.build(
            version='v2', mnemonic=self.org_source.mnemonic, organization=self.org_source.parent, released=True)
        Source.persist_new_version(self.org_source_v2, self.org_source.created_by)

        for mapping in self.org_source_v2.get_mappings_queryset().all():
            mapping.populate_fields_from_relations({})
            mapping.save()

        self.client = APIClient()

    def test_public_can_view(self):
        response = self.client.get('/fhir/ConceptMap/?url=/some/url')

        self.assertEqual(len(response.data['entry']), 1)
        self.assertEqual(response.data['total'], 1)

        resource = response.data['entry'][0]['resource']
        self.assertEqual(
            resource['identifier'][0]['value'],
            '/orgs/' + self.org.mnemonic + '/ConceptMap/' + self.org_source.mnemonic + '/'
        )
        self.assertEqual(resource['version'], 'v2')
        self.assertNotIn('group', resource)  # a search entry is a summary; the read has the groups

        resource = self.client.get(response.data['entry'][0]['fullUrl']).data
        self.assertEqual(len(resource['group']), 1)
        self.assertEqual(resource['group'], [{'source': self.org_source_B_v1.canonical_url,
                                     'target': self.org_source.canonical_url,
                                     'element': [
                                         {'code': 'concept_B_1',
                                          'target': [same_as('concept_1')]},
                                         {'code': 'concept_B_2',  # one element per code, each of its targets
                                          'target': [same_as('concept_2'), same_as('concept_1')]}]}])

    def test_private_can_view(self):
        # the global base shows public repositories only, whoever asks; the owner base shows the owner its own
        response = self.client.get('/fhir/ConceptMap/?url=/some/url', HTTP_AUTHORIZATION='Token ' + self.user_token)

        self.assertEqual(len(response.data['entry']), 1)
        self.assertEqual(response.data['total'], 1)

        resource = response.data['entry'][0]['resource']
        self.assertEqual(
            resource['identifier'][0]['value'],
            '/orgs/' + self.org.mnemonic + '/ConceptMap/' + self.org_source.mnemonic + '/'
        )
        self.assertEqual(resource['version'], 'v2')

        response = self.client.get(
            f'/users/{self.user.mnemonic}/ConceptMap/?url=/some/url', HTTP_AUTHORIZATION='Token ' + self.user_token)
        resource2 = response.data['entry'][0]['resource']
        self.assertEqual(
            resource2['identifier'][0]['value'],
            '/users/' + self.user.mnemonic + '/ConceptMap/' + self.user_source.mnemonic + '/'
        )
        self.assertEqual(resource2['version'], 'v1')

    def test_public_can_list(self):
        response = self.client.get('/fhir/ConceptMap/')

        self.assertEqual(len(response.data['entry']), 2)
        resource = response.data['entry'][0]['resource']
        self.assertEqual(
            resource['identifier'][0]['value'],
            '/orgs/' + self.org.mnemonic + '/ConceptMap/' + self.org_source.mnemonic + '/'
        )
        self.assertEqual(resource['version'], 'v2')

        resource2 = response.data['entry'][1]['resource']
        self.assertEqual(
            resource2['identifier'][0]['value'],
            '/orgs/' + self.org.mnemonic + '/ConceptMap/' + self.org_source_B.mnemonic + '/'
        )
        self.assertEqual(resource2['version'], 'v1')

    def test_find_by_title(self):
        response = self.client.get('/fhir/ConceptMap/?title:exact=source name')  # title alone is 'starts with'

        self.assertEqual(len(response.data['entry']), 1)
        resource = response.data['entry'][0]['resource']
        self.assertEqual(
            resource['identifier'][0]['value'],
            '/orgs/' + self.org.mnemonic + '/ConceptMap/' + self.org_source.mnemonic + '/'
        )
        self.assertEqual(resource['version'], 'v2')

    def test_private_can_list(self):
        response = self.client.get('/fhir/ConceptMap/', HTTP_AUTHORIZATION='Token ' + self.user_token)

        self.assertEqual(len(response.data['entry']), 2)  # public only at the global base
        response = self.client.get(
            f'/users/{self.user.mnemonic}/ConceptMap/', HTTP_AUTHORIZATION='Token ' + self.user_token)
        self.assertEqual(len(response.data['entry']), 1)

    def test_get_concept_map(self):
        response = self.client.get(f'/orgs/{self.org.mnemonic}/ConceptMap/{self.org_source.mnemonic}/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['id'], self.org_source.mnemonic)
        self.assertEqual(response.data['version'], 'v2')

    def test_language_is_a_bcp_47_tag(self):
        """OCL's pt_BR is pt-BR in FHIR (OpenConceptLab/ocl_issues#3031)."""
        Source.objects.filter(id=self.org_source_v2.id).update(default_locale='pt_BR')

        response = self.client.get(f'/orgs/{self.org.mnemonic}/ConceptMap/{self.org_source.mnemonic}/')
        self.assertEqual(response.data['language'], 'pt-BR')

    @patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
    @patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
    def test_post_concept_map_without_mappings(self):
        response = self.client.post(
            f'/users/{self.user.mnemonic}/ConceptMap/',
            HTTP_AUTHORIZATION='Token ' + self.user_token,
            data={
                'url': 'http://localhost/url',
                'title': 'test',
                'language': 'en',
                'identifier': [{
                                   'value': f'/users/{self.user.mnemonic}/ConceptMap/test',
                                   'type': {
                                       'coding': [{
                                                      'code': 'ACSN',
                                                      'system': 'http://hl7.org/fhir/v2/0203'
                                                  }]
                                   }
                               }],
                'version': '1.0',
                'name': 'test',
                'id': 'test',
                'status': 'active'
            },
            format='json'
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data['id'], 'test')
        self.assertEqual(response.data['version'], '1.0')
        self.assertFalse('group' in response.data)

        # check if HEAD persisted
        sources = Source.objects.filter(mnemonic='test', version='HEAD', user=self.user)
        self.assertEqual(len(sources), 1)
        source = sources.first()
        self.assertEqual(source.canonical_url, 'http://localhost/url')
        self.assertEqual(source.name, 'test')
        # check if version persisted
        sources = Source.objects.filter(mnemonic='test', version='1.0', user=self.user)
        self.assertEqual(len(sources), 1)
        source = sources.first()
        self.assertEqual(source.canonical_url, 'http://localhost/url')
        self.assertEqual(source.name, 'test')

    @patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
    @patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
    def test_put_concept_map_without_mappings(self):
        response = self.client.put(
            f'/users/{self.user.mnemonic}/ConceptMap/{self.user_source.mnemonic}/',
            HTTP_AUTHORIZATION='Token ' + self.user_token,
            data={
                'url': 'http://localhost/url',
                'title': 'test',
                'language': 'en',
                'identifier': [{
                                   'value': f'/users/{self.user.mnemonic}/ConceptMap/{self.user_source.mnemonic}/',
                                   'type': {
                                       'coding': [{
                                                      'code': 'ACSN',
                                                      'system': 'http://hl7.org/fhir/v2/0203'
                                                  }]
                                   }
                               }],
                'version': '1.0',
                'name': 'test',
                'id': self.user_source.mnemonic,
                'status': 'draft'
            },
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['id'], self.user_source.mnemonic)
        self.assertEqual(response.data['version'], '1.0')
        self.assertEqual(response.data['status'], 'draft')

        # check if HEAD persisted
        sources = Source.objects.filter(mnemonic=self.user_source.mnemonic, version='HEAD', user=self.user)
        self.assertEqual(len(sources), 1)
        source = sources.first()
        self.assertEqual(source.canonical_url, 'http://localhost/url')
        self.assertEqual(source.retired, False)
        self.assertEqual(source.name, 'test')
        # check if version persisted
        sources = Source.objects.filter(mnemonic=self.user_source.mnemonic, version='1.0', user=self.user)
        self.assertEqual(len(sources), 1)
        source = sources.first()
        self.assertEqual(source.canonical_url, 'http://localhost/url')
        self.assertEqual(source.retired, False)
        self.assertEqual(source.name, 'test')

    @patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
    @patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
    def test_post_concept_map_with_mappings(self):
        response = self.client.post(
            f'/users/{self.user.mnemonic}/ConceptMap/',
            HTTP_AUTHORIZATION='Token ' + self.user_token,
            data={
                'url': 'http://localhost/url',
                'title': 'test',
                'language': 'en',
                'identifier': [{
                                   'value': f'/users/{self.user.mnemonic}/ConceptMap/test',
                                   'type': {
                                       'coding': [{
                                                      'code': 'ACSN',
                                                      'system': 'http://hl7.org/fhir/v2/0203'
                                                  }]
                                   }
                               }],
                'version': '1.0',
                'name': 'test',
                'id': 'test',
                'status': 'retired',
                'group': [{'source': self.org_source_B_v1.canonical_url,
                           'target': self.org_source.canonical_url,
                           'element': [
                               {'code': 'concept_B_1',
                                'target': [{'code': 'concept_1', 'equivalence': 'equivalent'}]},
                               {'code': 'concept_B_2',
                                'target': [{'code': 'concept_2', 'equivalence': 'equivalent'}]},
                               {'code': 'concept_B_2',
                                'target': [{'code': 'concept_1', 'equivalence': 'equivalent'}]}]}]
            },
            format='json'
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data['id'], 'test')
        self.assertEqual(response.data['version'], '1.0')

        # check if HEAD persisted
        sources = Source.objects.filter(mnemonic='test', version='HEAD', user=self.user)
        self.assertEqual(len(sources), 1)
        source = sources.first()
        self.assertEqual(source.canonical_url, 'http://localhost/url')
        self.assertEqual(source.retired, True)
        self.assertEqual(source.name, 'test')
        self.assertEqual(len(source.get_mappings_queryset().all()), 3)
        # check if version persisted
        sources = Source.objects.filter(mnemonic='test', version='1.0', user=self.user)
        self.assertEqual(len(sources), 1)
        source = sources.first()
        self.assertEqual(source.canonical_url, 'http://localhost/url')
        self.assertEqual(source.retired, True)
        self.assertEqual(source.name, 'test')
        self.assertEqual(len(source.get_mappings_queryset().all()), 3)

    @patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
    @patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
    def test_post_concept_map_with_mappings_without_canonicals(self):
        response = self.client.post(
            f'/users/{self.user.mnemonic}/ConceptMap/',
            HTTP_AUTHORIZATION='Token ' + self.user_token,
            data={
                'url': 'http://localhost/url',
                'title': 'test',
                'language': 'en',
                'identifier': [{
                    'value': f'/users/{self.user.mnemonic}/ConceptMap/test',
                    'type': {
                        'coding': [{
                            'code': 'ACSN',
                            'system': 'http://hl7.org/fhir/v2/0203'
                        }]
                    }
                }],
                'version': '1.0',
                'name': 'test',
                'id': 'test',
                'status': 'retired',
                'group': [{'source': self.org_source_B_v1.url,
                           'target': self.org_source.url,
                           'element': [
                               {'code': 'concept_B_1',
                                'target': [{'code': 'concept_1', 'equivalence': 'equivalent'}]},
                               {'code': 'concept_B_2',
                                'target': [{'code': 'concept_2', 'equivalence': 'equivalent'}]},
                               {'code': 'concept_B_2',
                                'target': [{'code': 'concept_1', 'equivalence': 'equivalent'}]}]}]
            },
            format='json'
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data['id'], 'test')
        self.assertEqual(response.data['version'], '1.0')

        # check if HEAD persisted
        sources = Source.objects.filter(mnemonic='test', version='HEAD', user=self.user)
        self.assertEqual(len(sources), 1)
        source = sources.first()
        self.assertEqual(source.canonical_url, 'http://localhost/url')
        self.assertEqual(source.retired, True)
        self.assertEqual(source.name, 'test')
        self.assertEqual(len(source.get_mappings_queryset().all()), 3)
        # check if version persisted
        sources = Source.objects.filter(mnemonic='test', version='1.0', user=self.user)
        self.assertEqual(len(sources), 1)
        source = sources.first()
        self.assertEqual(source.canonical_url, 'http://localhost/url')
        self.assertEqual(source.retired, True)
        self.assertEqual(source.name, 'test')
        self.assertEqual(len(source.get_mappings_queryset().all()), 3)

    @patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
    @patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
    def test_put_concept_map_with_all_new_concepts(self):
        response = self.putConceptMap()
        self.assertEqual(response.data['id'], self.user_source.mnemonic)
        self.assertEqual(response.data['version'], '1.0')
        self.assertEqual(response.data['status'], 'draft')

        # check if HEAD persisted
        sources = Source.objects.filter(mnemonic=self.user_source.mnemonic, version='HEAD', user=self.user)
        self.assertEqual(len(sources), 1)
        source = sources.first()
        self.assertEqual(source.canonical_url, 'http://localhost/url')
        self.assertEqual(source.retired, False)
        self.assertEqual(source.name, 'test')
        self.assertEqual(len(source.get_mappings_queryset().all()), 1)
        mapping = source.get_mappings_queryset().first()
        self.assertEqual(mapping.is_head, True)
        self.assertEqual(mapping.from_source_url, self.org_source_B_v1.canonical_url)
        self.assertEqual(mapping.to_source_url,  self.org_source.canonical_url)
        self.assertEqual(mapping.from_concept_code, 'concept_B_1')
        self.assertEqual(mapping.to_concept_code, 'concept_1')
        # check if version persisted
        sources = Source.objects.filter(mnemonic=self.user_source.mnemonic, version='1.0', user=self.user)
        self.assertEqual(len(sources), 1)
        source = sources.first()
        self.assertEqual(source.canonical_url, 'http://localhost/url')
        self.assertEqual(source.retired, False)
        self.assertEqual(source.name, 'test')
        self.assertEqual(len(source.get_mappings_queryset().all()), 1)
        mapping = source.get_mappings_queryset().first()
        self.assertEqual(mapping.is_head, False)
        self.assertEqual(mapping.from_source_url, self.org_source_B_v1.canonical_url)
        self.assertEqual(mapping.to_source_url,  self.org_source.canonical_url)
        self.assertEqual(mapping.from_concept_code, 'concept_B_1')
        self.assertEqual(mapping.to_concept_code, 'concept_1')

    @patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
    @patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
    def test_put_concept_map_with_modified_mappings(self):
        response = self.client.put(
            f'/users/{self.user.mnemonic}/ConceptMap/test2/',
            HTTP_AUTHORIZATION='Token ' + self.user_token,
            data=self.newConceptMap(self.user.mnemonic, 'test2', '1.0',
                                    [{'source': self.org_source_B_v1.url,
                                      'target': self.org_source.url,
                                      'element': [
                                           {'code': 'concept_B_1',
                                            'target': [{'code': 'concept_1', 'equivalence': 'equivalent'}]},
                                           {'code': 'concept_B_2',
                                            'target': [{'code': 'concept_2', 'equivalence': 'equivalent'}]},
                                           {'code': 'concept_B_2',
                                            'target': [{'code': 'concept_1', 'equivalence': 'equivalent'}]}]}])
            ,
            format='json'
        )
        self.assertEqual(response.data['id'], 'test2')
        self.assertEqual(response.data['version'], '1.0')
        self.assertEqual(response.data['status'], 'draft')

        response = self.client.put(
            f'/users/{self.user.mnemonic}/ConceptMap/test2/',
            HTTP_AUTHORIZATION='Token ' + self.user_token,
            data=self.newConceptMap(self.user.mnemonic, 'test2', '1.1',
                                    [{'source': self.org_source_B_v1.url,
                                      'target': self.org_source.url,
                                      'element': [
                                       {'code': 'concept_B_1',
                                        'target': [{'code': 'concept_1', 'equivalence': 'equivalent'}]},
                                       {'code': 'concept_B_2',
                                        'target': [{'code': 'concept_1', 'equivalence': 'equivalent'}]}]}]
                                    ),
            format='json'
        )

        # check if HEAD persisted
        sources = Source.objects.filter(mnemonic='test2', version='HEAD', user=self.user)
        self.assertEqual(len(sources), 1)
        source = sources.first()
        self.assertEqual(source.canonical_url, 'http://localhost/url')
        self.assertEqual(source.retired, False)
        self.assertEqual(source.name, 'test2')
        mappings = source.get_mappings_queryset().filter(retired=False).order_by('id')
        self.assertEqual(len(mappings), 2)
        mapping = mappings[0]
        self.assertEqual(mapping.is_head, True)
        self.assertEqual(mapping.from_concept_code, 'concept_B_1')
        self.assertEqual(mapping.to_concept_code, 'concept_1')
        mapping = mappings[1]
        self.assertEqual(mapping.is_head, True)
        self.assertEqual(mapping.from_concept_code, 'concept_B_2')
        self.assertEqual(mapping.to_concept_code, 'concept_1')
        # check if version persisted
        sources = Source.objects.filter(mnemonic='test2', version='1.1', user=self.user)
        self.assertEqual(len(sources), 1)
        source = sources.first()
        self.assertEqual(source.canonical_url, 'http://localhost/url')
        self.assertEqual(source.retired, False)
        self.assertEqual(source.name, 'test2')
        mappings = source.get_mappings_queryset().filter(retired=False).order_by('id')
        self.assertEqual(len(mappings), 2)
        mapping = mappings[0]
        self.assertEqual(mapping.is_head, False)
        self.assertEqual(mapping.from_concept_code, 'concept_B_1')
        self.assertEqual(mapping.to_concept_code, 'concept_1')
        mapping = mappings[1]
        self.assertEqual(mapping.is_head, False)
        self.assertEqual(mapping.from_concept_code, 'concept_B_2')
        self.assertEqual(mapping.to_concept_code, 'concept_1')


    @patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
    @patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
    def test_put_concept_map_overwriting_version(self):
        response = self.client.put(
            f'/users/{self.user.mnemonic}/ConceptMap/test2/',
            HTTP_AUTHORIZATION='Token ' + self.user_token,
            data=self.newConceptMap(self.user.mnemonic, 'test2', '1.0',
                                    [{'source': self.org_source_B_v1.url,
                                      'target': self.org_source.url,
                                      'element': [
                                          {'code': 'concept_B_1',
                                           'target': [{'code': 'concept_1', 'equivalence': 'equivalent'}]},
                                          {'code': 'concept_B_2',
                                           'target': [{'code': 'concept_2', 'equivalence': 'equivalent'}]},
                                          {'code': 'concept_B_2',
                                           'target': [{'code': 'concept_1', 'equivalence': 'equivalent'}]}]}])
            ,
            format='json'
        )
        self.assertEqual(response.data['id'], 'test2')
        self.assertEqual(response.data['version'], '1.0')
        self.assertEqual(response.data['status'], 'draft')

        response = self.client.put(
            f'/users/{self.user.mnemonic}/ConceptMap/test2/',
            HTTP_AUTHORIZATION='Token ' + self.user_token,
            data=self.newConceptMap(self.user.mnemonic, 'test2', '1.0',
                                    [{'source': self.org_source_B_v1.url,
                                      'target': self.org_source.url,
                                      'element': [
                                          {'code': 'concept_B_1',
                                           'target': [{'code': 'concept_1', 'equivalence': 'equivalent'}]},
                                          {'code': 'concept_B_2',
                                           'target': [{'code': 'concept_1', 'equivalence': 'equivalent'}]}]}]
                                    ),
            format='json'
        )

        # check if bad request
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data['resourceType'], 'OperationOutcome')
        self.assertEqual(
            [(issue['code'], issue['expression'], issue['details']['text']) for issue in response.data['issue']],
            [('invalid', ['version'], 'Version 1.0 already exists for CodeSystem test2.')])

    def translate(self, base, token=True, **params):
        """$translate at a base, as the user (or anonymously), after the user's PUT of their ConceptMap, released."""
        if not Source.objects.filter(mnemonic=self.user_source.mnemonic, user=self.user, version='1.0').exists():
            self.putConceptMap(status='active')
        headers = {'HTTP_AUTHORIZATION': 'Token ' + self.user_token} if token else {}
        return self.client.get(f'{base}/ConceptMap/$translate', params, **headers)

    def assertTranslation(self, response, matches):  # pylint: disable=invalid-name
        """result, a message only when there is no match, and each match: (code, system, equivalence)."""
        self.assertEqual(response.status_code, 200, response.data)
        parameters = response.data['parameter']
        self.assertEqual(parameters[0], {'name': 'result', 'valueBoolean': bool(matches)})
        self.assertEqual([item['name'] for item in parameters[1:]], ['match'] * len(matches) or ['message'])
        found = [item['part'] for item in parameters[1:] if item['name'] == 'match']
        self.assertEqual(
            [(part[1]['valueCoding']['code'], part[1]['valueCoding']['system'], part[0]['valueCode'],
              part[2]['valueUri']) for part in found],
            [(*match, 'http://localhost/url|1.0') for match in matches])

    @patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
    @patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
    def test_translate_positive(self):
        """The ConceptMap the user PUT, read back by $translate: the mapping its group wrote."""
        self.assertTranslation(
            self.translate(f'/users/{self.user.mnemonic}', url='http://localhost/url',
                           system=self.org_source_B_v1.canonical_url, code='concept_B_1'),
            [('concept_1', '/some/url', 'equivalent')])

    @patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
    @patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
    def test_public_translate_negative(self):
        """The user's ConceptMap is private: anonymous, it is not found, and no code system has the mapping."""
        response = self.translate(f'/users/{self.user.mnemonic}', token=False, url='http://localhost/url',
                                  system=self.org_source_B_v1.canonical_url, code='concept_B_1')
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.data['issue'][0]['expression'], ['url'])
        self.assertTranslation(self.translate(f'/users/{self.user.mnemonic}', token=False,
                                              system=self.org_source_B_v1.canonical_url, code='concept_B_1'), [])

    @patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
    @patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
    def test_translate_negative(self):
        self.assertTranslation(
            self.translate(f'/users/{self.user.mnemonic}', url='http://localhost/url',
                           system=self.org_source_B_v1.canonical_url, code='concept_1'), [])

    @patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
    @patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
    def test_translate_with_url(self):
        """The global base shows public repositories only: the user's private ConceptMap isn't found there."""
        response = self.translate('/fhir', url='http://localhost/url', system=self.org_source_B_v1.canonical_url,
                                  code='concept_B_1')
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.data['issue'][0]['code'], 'not-found')

    @patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
    @patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
    def test_translate_with_url_negative(self):
        response = self.translate(f'/users/{self.user.mnemonic}', url='http://unknown-concept-map/url',
                                  system=self.org_source_B_v1.canonical_url, code='concept_B_1')
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.data['issue'][0]['expression'], ['url'])

    @patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
    @patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
    def test_translate_with_target(self):
        self.assertTranslation(
            self.translate(f'/users/{self.user.mnemonic}', url='http://localhost/url',
                           system=self.org_source_B_v1.canonical_url, code='concept_B_1',
                           targetsystem=self.org_source.canonical_url),
            [('concept_1', '/some/url', 'equivalent')])

    @patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
    @patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
    def test_translate_with_target_negative(self):
        self.assertTranslation(
            self.translate(f'/users/{self.user.mnemonic}', url='http://localhost/url',
                           system=self.org_source_B_v1.canonical_url, code='concept_B_1',
                           targetsystem=self.org_source_B_v1.canonical_url), [])

    def newConceptMap(self, owner, identifier, version, group):
        if not owner:
            owner = self.user.mnemonic
        return {
            'url': 'http://localhost/url',
            'title': 'test',
            'language': 'en',
            'identifier': [{
                'value': f'/users/{owner}/ConceptMap/{identifier}/',
                'type': {
                    'coding': [{
                        'code': 'ACSN',
                        'system': 'http://hl7.org/fhir/v2/0203'
                    }]
                }
            }],
            'version': version,
            'name': identifier,
            'id': identifier,
            'status': 'draft',
            'group': group

        }

    def putConceptMap(self, status='draft'):
        response = self.client.put(
            f'/users/{self.user.mnemonic}/ConceptMap/{self.user_source.mnemonic}/',
            HTTP_AUTHORIZATION='Token ' + self.user_token,
            data={
                'url': 'http://localhost/url',
                'title': 'test',
                'language': 'en',
                'identifier': [{
                    'value': f'/users/{self.user.mnemonic}/ConceptMap/{self.user_source.mnemonic}/',
                    'type': {
                        'coding': [{
                            'code': 'ACSN',
                            'system': 'http://hl7.org/fhir/v2/0203'
                        }]
                    }
                }],
                'version': '1.0',
                'name': 'test',
                'id': self.user_source.mnemonic,
                'status': status,
                'group': [{'source': self.org_source_B_v1.canonical_url,
                           'target': self.org_source.canonical_url,
                           'element': [
                               {'code': 'concept_B_1',
                                'target': [{'code': 'concept_1', 'equivalence': 'equivalent'}]}]
                           }]

            },
            format='json'
        )
        self.assertEqual(response.status_code, 200)
        return response

    @patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
    @patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
    def test_an_update_by_an_import_keeps_its_claim_on_the_source(self):
        """An update an import makes (holds_import_claim in its context) passes the claim to the new version's copy of
        HEAD, as a create does; any other update doesn't"""
        for context, held in (({'holds_import_claim': True}, True), ({}, False)):
            with self.subTest(held=held), patch.object(
                    Source, 'persist_new_version', wraps=Source.persist_new_version) as persist:
                serializer = ConceptMapDetailSerializer(
                    self.user_source, context={'request': Mock(user=self.user), **context}, data={
                        'url': 'http://localhost/url', 'id': self.user_source.mnemonic, 'name': 'test',
                        'status': 'draft', 'version': f'claim-{held}',
                        'group': [{'source': self.org_source_B_v1.canonical_url,
                                   'target': self.org_source.canonical_url,
                                   'element': [{'code': 'concept_B_1',
                                                'target': [{'code': 'concept_1', 'equivalence': 'equivalent'}]}]}]})
                self.assertTrue(serializer.is_valid(), serializer.errors)
                serializer.save()

                self.assertEqual(serializer.errors, {})
                persist.assert_called_once()
                self.assertEqual(persist.call_args.kwargs.get('holds_import_claim', False), held)
                self.assertTrue(Source.objects.filter(
                    mnemonic=self.user_source.mnemonic, user=self.user, version=f'claim-{held}').exists())

    @patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
    @patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
    def test_an_exported_concept_map_imports_with_the_map_types_it_had(self):
        """A ConceptMap read, then written back: each map type with an R4 equivalence is stored as it was."""
        map_types = ['SAME-AS', 'NARROWER-THAN', 'BROADER-THAN', 'NOT-SAME-AS']
        auth = {'HTTP_AUTHORIZATION': 'Token ' + self.user_token}
        group = [{'source': self.org_source_B_v1.canonical_url, 'target': self.org_source.canonical_url,
                  'element': [{'code': 'concept_B_1', 'target': [
                      {'code': f'concept_{index}', 'equivalence': equivalence}
                      for index, equivalence in enumerate(['equivalent', 'wider', 'narrower', 'disjoint'])]}]}]
        for identifier in ('exported', 'imported'):
            response = self.client.post(f'/users/{self.user.mnemonic}/ConceptMap/', data={
                **self.newConceptMap(None, identifier, '1.0', group), 'status': 'active'}, format='json', **auth)
            self.assertEqual(response.status_code, 201, response.data)
            version = Source.objects.get(mnemonic=identifier, version='1.0', user=self.user)
            self.assertEqual(
                list(version.get_mappings_queryset().order_by('id').values_list('map_type', flat=True)), map_types)
            group = self.client.get(f'/users/{self.user.mnemonic}/ConceptMap/{identifier}/', **auth).data['group']

    @patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
    @patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
    def test_group_equivalence_is_the_map_type_relationship(self):
        """
        A group target's equivalence is its map type's relationship in R4 ($translate's table), and a written
        equivalence is stored as the map type it is, so it reads back the same; one with no map type (relatedto,
        inexact) is kept as it is.
        One element per code, whatever the number of its targets.
        """
        written = ['equivalent', 'wider', 'narrower', 'disjoint', 'relatedto', 'equal', 'subsumes', 'specializes',
                   'inexact', 'unmatched']
        stored = ['SAME-AS', 'NARROWER-THAN', 'BROADER-THAN', 'NOT-SAME-AS', 'relatedto', 'SAME-AS', 'NARROWER-THAN',
                  'BROADER-THAN', 'inexact', 'NOT-SAME-AS']
        read = ['equivalent', 'wider', 'narrower', 'disjoint', 'relatedto', 'equivalent', 'wider', 'narrower',
                'relatedto', 'disjoint']
        group = [{'source': self.org_source_B_v1.canonical_url, 'target': self.org_source.canonical_url,
                  'element': [{'code': 'concept_B_1', 'target': [
                      {'code': f'concept_{index}', 'equivalence': equivalence}
                      for index, equivalence in enumerate(written)]}]}]
        response = self.client.post(
            f'/users/{self.user.mnemonic}/ConceptMap/', HTTP_AUTHORIZATION='Token ' + self.user_token,
            data={**self.newConceptMap(None, 'equivalences', '1.0', group), 'status': 'active'}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        version = Source.objects.get(mnemonic='equivalences', version='1.0', user=self.user)
        self.assertEqual(list(version.get_mappings_queryset().order_by('id').values_list('map_type', flat=True)),
                         stored)

        resource = self.client.get(f'/users/{self.user.mnemonic}/ConceptMap/equivalences/',
                                   HTTP_AUTHORIZATION='Token ' + self.user_token).data
        [element] = resource['group'][0]['element']
        self.assertEqual(element['code'], 'concept_B_1')
        self.assertEqual([target['equivalence'] for target in element['target']], read)

    def post_map_types(self, identifier, targets, content_type=None):
        """A released ConceptMap of the user's, its one element concept_B_1 with the targets given; the response."""
        group = [{'source': self.org_source_B_v1.canonical_url, 'target': self.org_source.canonical_url,
                  'element': [{'code': 'concept_B_1', 'target': targets}]}]
        resource = {**self.newConceptMap(None, identifier, '1.0', group), 'status': 'active',
                    'resourceType': 'ConceptMap'}
        if content_type:  # R4's ConceptMap has one identifier: FHIR XML carries the first of OCL's list
            resource = to_xml(resource)
        return self.client.post(
            f'/users/{self.user.mnemonic}/ConceptMap/', resource, format=None if content_type else 'json',
            content_type=content_type, HTTP_AUTHORIZATION='Token ' + self.user_token)

    def stored_map_types(self, identifier):
        version = Source.objects.get(mnemonic=identifier, version='1.0', user=self.user)
        return list(version.get_mappings_queryset().order_by('id').values_list('map_type', flat=True))

    def translation(self, **params):
        """$translate at the user's base, with the ConceptMap http://localhost/url: each match whole."""
        response = self.client.get(f'/users/{self.user.mnemonic}/ConceptMap/$translate',
                                   {'url': 'http://localhost/url', **params},
                                   HTTP_AUTHORIZATION='Token ' + self.user_token)
        self.assertEqual(response.status_code, 200, response.data)
        return [item for item in response.data['parameter'] if item['name'] == 'match']

    @staticmethod
    def match(map_type_value, equivalence, system, code):
        return {'name': 'match', 'extension': [map_type(map_type_value)], 'part': [
            {'name': 'equivalence', 'valueCode': equivalence},
            {'name': 'concept', 'valueCoding': {'system': system, 'code': code}},
            {'name': 'source', 'valueUri': 'http://localhost/url|1.0'}]}

    @patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
    @patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
    def test_the_ocl_map_type_rides_beside_the_equivalence(self):
        """
        OpenConceptLab/ocl_issues#2960: a target written with OCL's map-type extension stores that map type, custom
        ones included; a ConceptMap read and $translate, forward and reverse, give each target and match the map type
        as stored, beside the same equivalence as without it; read and written back, every map type is kept.
        """
        written = [
            {'extension': [map_type('MAPS TO')], 'code': 'concept_1', 'equivalence': 'relatedto'},
            {'extension': [map_type('Narrower Than')], 'code': 'concept_2', 'equivalence': 'wider'},
            {'extension': [map_type('REPLACED BY')], 'code': 'concept_3', 'equivalence': 'inexact'},
            {'code': 'concept_4', 'equivalence': 'narrower'},  # none: the equivalence's map type, as before
            {'extension': [map_type('Q-AND-A')], 'code': 'concept_5'},  # no equivalence: the map type alone
        ]
        stored = ['MAPS TO', 'Narrower Than', 'REPLACED BY', 'BROADER-THAN', 'Q-AND-A']
        read = [('MAPS TO', 'relatedto'), ('Narrower Than', 'wider'), ('REPLACED BY', 'relatedto'),
                ('BROADER-THAN', 'narrower'), ('Q-AND-A', 'relatedto')]
        response = self.post_map_types('custom', written)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(self.stored_map_types('custom'), stored)

        resource = self.client.get(f'/users/{self.user.mnemonic}/ConceptMap/custom/',
                                   HTTP_AUTHORIZATION='Token ' + self.user_token).data
        [element] = resource['group'][0]['element']
        self.assertEqual(element['target'], [
            {'extension': [map_type(value)], 'code': f'concept_{index}', 'equivalence': equivalence}
            for index, (value, equivalence) in enumerate(read, start=1)])

        source, target = self.org_source_B_v1.canonical_url, self.org_source.canonical_url
        self.assertEqual(self.translation(system=source, code='concept_B_1'), [
            self.match(value, equivalence, target, f'concept_{index}')
            for index, (value, equivalence) in enumerate(read, start=1)])
        # reverse: the map type as the mapping stores it, while the equivalence reads from the code named
        for code, value, equivalence in (('concept_1', 'MAPS TO', 'relatedto'),
                                         ('concept_2', 'Narrower Than', 'narrower'),
                                         ('concept_4', 'BROADER-THAN', 'wider')):
            self.assertEqual(self.translation(system=target, code=code, reverse='true'),
                             [self.match(value, equivalence, source, 'concept_B_1')], code)

        response = self.post_map_types('written-back', element['target'])
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(self.stored_map_types('written-back'), stored)

    @patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
    @patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
    def test_the_ocl_map_type_in_xml(self):
        """The extension written and read in FHIR XML, on a ConceptMap's targets and a $translate match."""
        response = self.post_map_types('in-xml', [
            {'extension': [map_type('MAPS TO')], 'code': 'concept_1', 'equivalence': 'relatedto'}],
            content_type='application/fhir+xml')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(self.stored_map_types('in-xml'), ['MAPS TO'])
        extension = f'<extension url="{MAP_TYPE_EXTENSION}"><valueString value="MAPS TO"/></extension>'
        auth = {'HTTP_AUTHORIZATION': 'Token ' + self.user_token}
        for path, params in (
                (f'/users/{self.user.mnemonic}/ConceptMap/in-xml/', {}),
                (f'/users/{self.user.mnemonic}/ConceptMap/$translate',
                 {'url': 'http://localhost/url', 'system': self.org_source_B_v1.canonical_url, 'code': 'concept_B_1'})):
            response = self.client.get(path, {**params, '_format': 'xml'}, **auth)
            self.assertEqual(response.status_code, 200)
            content = response.content.decode()
            self.assertIn(extension, content, path)
            self.assertIn('<equivalence value="relatedto"/>' if not params else '<valueCode value="relatedto"/>',
                          content, path)

        # the XML read, written back as a new version: its one identifier and its map type kept
        content = self.client.get(f'/users/{self.user.mnemonic}/ConceptMap/in-xml/', {'_format': 'xml'},
                                  **auth).content.decode().replace('<version value="1.0"/>', '<version value="2.0"/>')
        self.assertIn('<identifier>', content)
        response = self.client.put(f'/users/{self.user.mnemonic}/ConceptMap/in-xml/', content,
                                   content_type='application/fhir+xml', **auth)
        self.assertEqual(response.status_code, 200, response.content)
        version = Source.objects.get(mnemonic='in-xml', version='2.0', user=self.user)
        self.assertEqual(list(version.get_mappings_queryset().values_list('map_type', flat=True)), ['MAPS TO'])

    @patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
    @patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
    def test_a_map_type_that_is_not_its_equivalence_is_refused(self):
        """A map type that reads as another equivalence than the target's, or an extension with none, is a 400."""
        for index, target in enumerate((
                {'extension': [map_type('MAPS TO')], 'code': 'concept_1', 'equivalence': 'equivalent'},
                {'extension': [map_type('SAME-AS')], 'code': 'concept_1', 'equivalence': 'wider'},
                {'extension': [{'url': MAP_TYPE_EXTENSION}], 'code': 'concept_1', 'equivalence': 'relatedto'},
                {'extension': [{'url': MAP_TYPE_EXTENSION, 'valueCode': 'MAPS-TO'}], 'code': 'concept_1',
                 'equivalence': 'relatedto'},
                {'extension': [map_type(' ')], 'code': 'concept_1', 'equivalence': 'relatedto'},
                {'extension': [map_type('MAPS TO'), map_type('Q-AND-A')], 'code': 'concept_1',
                 'equivalence': 'relatedto'},
                {'extension': True, 'code': 'concept_1', 'equivalence': 'relatedto'},
                {'extension': [map_type('MAPS\x00TO')], 'code': 'concept_1', 'equivalence': 'relatedto'})):
            response = self.post_map_types(f'refused-{index}', [target])
            self.assertEqual(response.status_code, 400, (target, response.data))
            self.assertFalse(Source.objects.filter(mnemonic=f'refused-{index}').exists(), target)

    def test_unable_to_represent_as_fhir(self):
        instance = Source(id='1', uri='/invalid/uri')
        serialized = ConceptMapDetailSerializer(instance=instance).data
        self.assertDictEqual(serialized, {
            'resourceType': 'OperationOutcome',
            'issue': [{'severity': 'error', 'details': 'Failed to represent "/invalid/uri" as ConceptMap'}]})
