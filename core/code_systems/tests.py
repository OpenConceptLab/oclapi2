import json

from django.http import QueryDict
from django.test import override_settings
from django.utils import timezone
from fhir.resources.R4B.codesystem import CodeSystem
from mock.mock import patch, Mock
from rest_framework.test import APIClient

from core.code_systems.converter import CodeSystemConverter
from core.code_systems.serializers import CodeSystemDetailSerializer
from core.common.constants import ACCESS_TYPE_NONE
from core.common.tests import OCLTestCase
from core.concepts.constants import ANY_LANGUAGE
from core.concepts.models import Concept, ConceptName
from core.concepts.tests.factories import ConceptFactory
from core.fhir.serializers import SUBSETTED
from core.orgs.tests.factories import OrganizationFactory
from core.sources.models import Source
from core.sources.tests.factories import OrganizationSourceFactory, UserSourceFactory
from core.url_registry.tests_resolution import set_registry_toggle
from core.users.tests.factories import UserProfileFactory

SYSTEM = 'http://some/url'
PRIVATE = 'http://private.example/url'
SHARED = 'http://shared.example/url'


class CodeSystemTest(OCLTestCase):
    @patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
    @patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
    def setUp(self):
        set_registry_toggle(False)  # the operations resolve through core.fhir.resolve: no registry, as in production
        super().setUp()
        self.org = OrganizationFactory()

        self.org_source = OrganizationSourceFactory(organization=self.org, canonical_url=SYSTEM,
                                                    full_name='source name')
        self.org_source_v1 = OrganizationSourceFactory.build(
            version='v1', mnemonic=self.org_source.mnemonic, organization=self.org_source.parent)
        Source.persist_new_version(self.org_source_v1, self.org_source.created_by)
        self.concept_1 = ConceptFactory(parent=self.org_source, names=1, names__name="concept_1_name")
        self.concept_2 = ConceptFactory(parent=self.org_source)
        self.org_source_v2 = OrganizationSourceFactory.build(
            version='v2', mnemonic=self.org_source.mnemonic, organization=self.org_source.parent, released=True)
        Source.persist_new_version(self.org_source_v2, self.org_source.created_by)

        self.user = UserProfileFactory()
        self.user_token = self.user.get_token()
        self.user_source = UserSourceFactory(user=self.user, public_access='None', canonical_url=SYSTEM)
        self.user_source_v1 = UserSourceFactory.build(
            version='v1', mnemonic=self.user_source.mnemonic, user=self.user_source.parent, released=True)
        Source.persist_new_version(self.user_source_v1, self.user_source.created_by)

        self.client = APIClient()

    def test_public_can_view(self):
        response = self.client.get(f'/fhir/CodeSystem/?url={SYSTEM}')

        self.assertEqual(len(response.data['entry']), 1)
        self.assertEqual(response.data['total'], 1)

        resource = response.data['entry'][0]['resource']
        self.assertEqual(
            resource['identifier'][0]['value'],
            '/orgs/' + self.org.mnemonic + '/CodeSystem/' + self.org_source.mnemonic + '/'
        )
        self.assertEqual(resource['version'], 'v2')
        self.assertNotIn('concept', resource)  # a search entry is a summary; the read has the concepts

        resource = self.client.get(response.data['entry'][0]['fullUrl']).data
        self.assertEqual(len(resource['concept']), 2)
        self.assertEqual(resource['concept'][0]['code'], self.concept_1.mnemonic)
        self.assertEqual(resource['concept'][1]['code'], self.concept_2.mnemonic)

    def test_private_can_view(self):
        # the global base shows public repositories only, whoever asks; the owner base shows the owner its own
        response = self.client.get(f'/fhir/CodeSystem/?url={SYSTEM}', HTTP_AUTHORIZATION='Token ' + self.user_token)

        self.assertEqual(response.data['total'], 1)
        resource = response.data['entry'][0]['resource']
        self.assertEqual(
            resource['identifier'][0]['value'],
            '/orgs/' + self.org.mnemonic + '/CodeSystem/' + self.org_source.mnemonic + '/'
        )
        self.assertEqual(resource['version'], 'v2')

        response = self.client.get(
            f'/users/{self.user.mnemonic}/CodeSystem/?url={SYSTEM}', HTTP_AUTHORIZATION='Token ' + self.user_token)

        self.assertEqual(response.data['total'], 1)
        resource = response.data['entry'][0]['resource']
        self.assertEqual(
            resource['identifier'][0]['value'],
            '/users/' + self.user.mnemonic + '/CodeSystem/' + self.user_source.mnemonic + '/'
        )
        self.assertEqual(resource['version'], 'v1')
        self.assertEqual(self.client.get(f'/users/{self.user.mnemonic}/CodeSystem/?url={SYSTEM}').data['total'], 0)

    def test_public_can_list(self):
        response = self.client.get('/fhir/CodeSystem/')

        self.assertEqual(len(response.data['entry']), 1)
        resource = response.data['entry'][0]['resource']
        self.assertEqual(
            resource['identifier'][0]['value'],
            '/orgs/' + self.org.mnemonic + '/CodeSystem/' + self.org_source.mnemonic + '/'
        )
        self.assertEqual(resource['version'], 'v2')

    def test_public_can_list_with_optional_property_metadata(self):
        source = Source.objects.get(mnemonic=self.org_source.mnemonic, version='v2', organization=self.org)
        source.properties = [{'code': 'source_property', 'type': 'string'}]
        source.released = True
        source.save()

        response = self.client.get('/fhir/CodeSystem/?status=active')

        self.assertEqual(response.status_code, 200)
        resource = response.data['entry'][0]['resource']
        self.assertIn({'code': 'source_property', 'type': 'string'}, resource['property'])

    def test_find_by_title(self):
        response = self.client.get('/fhir/CodeSystem/?title=source name')

        self.assertEqual(len(response.data['entry']), 1)
        resource = response.data['entry'][0]['resource']
        self.assertEqual(
            resource['identifier'][0]['value'],
            '/orgs/' + self.org.mnemonic + '/CodeSystem/' + self.org_source.mnemonic + '/'
        )
        self.assertEqual(resource['version'], 'v2')

    def test_find_by_code(self):
        response = self.client.get('/fhir/CodeSystem/?code=' + self.concept_1.mnemonic)

        self.assertEqual(len(response.data['entry']), 1)
        resource = response.data['entry'][0]['resource']
        self.assertEqual(
            resource['identifier'][0]['value'],
            '/orgs/' + self.org.mnemonic + '/CodeSystem/' + self.org_source.mnemonic + '/'
        )
        self.assertEqual(resource['version'], 'v2')

    def test_find_by_non_supported_param(self):
        response = self.client.get('/fhir/CodeSystem/?non_supported_param=' + self.concept_1.mnemonic)

        self.assertEqual(response.status_code, 400)

    def test_private_can_list(self):
        response = self.client.get('/fhir/CodeSystem/', HTTP_AUTHORIZATION='Token ' + self.user_token)

        self.assertEqual(len(response.data['entry']), 1)
        resource = response.data['entry'][0]['resource']
        self.assertEqual(
            resource['identifier'][0]['value'],
            '/orgs/' + self.org.mnemonic + '/CodeSystem/' + self.org_source.mnemonic + '/'
        )
        self.assertEqual(resource['version'], 'v2')

        response = self.client.get(
            f'/users/{self.user.mnemonic}/CodeSystem/', HTTP_AUTHORIZATION='Token ' + self.user_token)

        self.assertEqual(len(response.data['entry']), 1)
        resource = response.data['entry'][0]['resource']
        self.assertEqual(
            resource['identifier'][0]['value'],
            '/users/' + self.user.mnemonic + '/CodeSystem/' + self.user_source.mnemonic + '/'
        )
        self.assertEqual(resource['version'], 'v1')

    def test_get_code_system(self):
        response = self.client.get(f'/orgs/{self.org.mnemonic}/CodeSystem/{self.org_source.mnemonic}/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['id'], self.org_source.mnemonic)
        self.assertEqual(response.data['version'], 'v2')

    def test_the_release_date_is_fhir_s_date(self):
        """A CodeSystem's date is its revision_date, as FHIR's `date`, as ValueSet and ConceptMap give it"""
        Source.objects.filter(id=self.org_source_v2.id).update(revision_date='2020-01-02T03:04:05Z')

        read = self.client.get(f'/orgs/{self.org.mnemonic}/CodeSystem/{self.org_source.mnemonic}/').data
        entry = self.client.get(f'/fhir/CodeSystem/?url={SYSTEM}').data['entry'][0]['resource']

        for resource in (read, entry):
            self.assertEqual(resource['date'], '2020-01-02T03:04:05Z')
            self.assertNotIn('revisionDate', resource)

    @patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
    @patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
    def test_a_write_takes_the_date_as_date_or_as_revision_date(self):
        """`revisionDate`, OCL's name before FHIR's `date`, is still read on create and update; `date` wins"""
        url = f'/users/{self.user.mnemonic}/CodeSystem/'
        for version, (method, mnemonic, dates) in enumerate((
                ('post', 'dated', {'date': '2020-01-02T03:04:05Z'}),
                ('post', 'revision_dated', {'revisionDate': '2020-01-02T03:04:05Z'}),
                ('post', 'both', {'date': '2020-01-02T03:04:05Z', 'revisionDate': '1999-01-01T00:00:00Z'}),
                ('put', self.user_source.mnemonic, {'date': '2020-01-02T03:04:05Z'}),
                ('put', self.user_source.mnemonic, {'revisionDate': '2020-01-02T03:04:05Z'})), start=10):
            with self.subTest(method, dates=dates):
                Source.objects.filter(user=self.user, mnemonic=mnemonic).update(revision_date=None)
                response = getattr(self.client, method)(
                    url + (f'{mnemonic}/' if method == 'put' else ''),
                    {'resourceType': 'CodeSystem', 'id': mnemonic, 'version': str(version), 'name': mnemonic,
                     'status': 'active', 'content': 'fragment', **dates},
                    HTTP_AUTHORIZATION='Token ' + self.user_token, format='json')

                self.assertEqual(response.status_code, 201 if method == 'post' else 200, response.content)
                self.assertEqual(response.data['date'], '2020-01-02T03:04:05Z')
                self.assertNotIn('revisionDate', response.data)
                self.assertEqual(
                    [source.revision_date.isoformat() for source in Source.objects.filter(
                        user=self.user, mnemonic=mnemonic, version__in=['HEAD', str(version)])],
                    ['2020-01-02T03:04:05+00:00'] * 2)

    def test_a_blank_revision_date_in_a_form_is_left_out(self):
        form = QueryDict(
            'id=formed&name=formed&version=1&status=active&content=fragment&revisionDate=', mutable=True)
        serializer = CodeSystemDetailSerializer(data=form)

        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertNotIn('revision_date', serializer.validated_data)
        for value in ('', None):  # in JSON it's a date, so refused
            serializer = CodeSystemDetailSerializer(data={**form.dict(), 'revisionDate': value})
            self.assertFalse(serializer.is_valid())
            self.assertEqual(list(serializer.errors), ['revisionDate'])

    @patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
    @patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
    def test_a_date_fhir_allows_without_a_day_or_time_is_read_as_its_first_day(self):
        for given, stored in (('2020', '2020-01-01'), ('2020-02', '2020-02-01'), ('2020-02-03', '2020-02-03')):
            with self.subTest(given):
                mnemonic = f'dated_{given}'.replace('-', '_')
                response = self.client.post(
                    f'/users/{self.user.mnemonic}/CodeSystem/',
                    {'resourceType': 'CodeSystem', 'id': mnemonic, 'version': '9', 'name': mnemonic,
                     'status': 'active', 'content': 'fragment', 'date': given},
                    HTTP_AUTHORIZATION='Token ' + self.user_token, format='json')

                self.assertEqual(response.status_code, 201, response.content)
                self.assertEqual(response.data['date'], f'{stored}T00:00:00Z')

    def test_a_date_that_isnt_one_is_refused_and_an_offset_is_read_in_utc(self):
        serializer = CodeSystemDetailSerializer(data={'date': '2020-13'})
        self.assertFalse(serializer.is_valid())
        self.assertIn('Use YYYY, YYYY-MM or one of these formats', str(serializer.errors['date']))
        self.assertEqual(
            str(CodeSystemDetailSerializer().fields['date'].to_internal_value('2020-02-03T10:00:00+05:00')),
            '2020-02-03 05:00:00+00:00')

    def test_a_bad_revision_date_is_refused_with_the_other_fields_errors(self):
        serializer = CodeSystemDetailSerializer(data={'revisionDate': '2020-13'})  # and no id, name or status
        self.assertFalse(serializer.is_valid())
        self.assertIn('revisionDate', serializer.errors)
        self.assertGreater(len(serializer.errors), 1, serializer.errors)
        for data in ([], 'text', 7):  # not an object: DRF's own refusal
            with self.subTest(data):
                serializer = CodeSystemDetailSerializer(data=data)
                self.assertFalse(serializer.is_valid())
                self.assertIn('non_field_errors', serializer.errors)

    def test_languages_are_bcp_47_tags_in_fhir_only(self):
        """
        OCL's pt_BR is pt-BR in the CodeSystem's language and its designations; OCL's own API still shows the locale as
        it's stored (OpenConceptLab/ocl_issues#3031).
        """
        Source.objects.filter(id=self.org_source_v2.id).update(default_locale='pt_BR')
        concept = self.org_source_v2.concepts.get(mnemonic=self.concept_1.mnemonic)
        concept.names.create(name='Cólera', locale='pt_BR', locale_preferred=True)

        resource = self.client.get(f'/orgs/{self.org.mnemonic}/CodeSystem/{self.org_source.mnemonic}/').data
        self.assertEqual(resource['language'], 'pt-BR')
        designations = next(item for item in resource['concept'] if item['code'] == concept.mnemonic)['designation']
        self.assertIn({'language': 'pt-BR', 'value': 'Cólera'}, designations)

        self.assertEqual(self.client.get(self.org_source_v2.uri).data['default_locale'], 'pt_BR')
        self.assertIn('pt_BR', [name['locale'] for name in self.client.get(concept.uri).data['names']])

    def test_designations_and_the_definition_are_in_the_order_written(self):
        """Whichever of a concept's names and descriptions was saved last: its rows move in their table."""
        concept = self.org_source_v2.concepts.get(mnemonic=self.concept_1.mnemonic)
        concept.names.all().delete()
        for text in ('Cholera', 'Asiatic cholera', 'Epidemic cholera'):
            concept.names.create(name=text, locale='en', type='Synonym')
        concept.descriptions.all().delete()
        for text in ('An infection of the gut', 'A water-borne infection'):
            concept.descriptions.create(name=text, locale='en')

        def read():
            resource = self.client.get(f'/orgs/{self.org.mnemonic}/CodeSystem/{self.org_source.mnemonic}/').data
            found = next(item for item in resource['concept'] if item['code'] == concept.mnemonic)
            return found['definition'], [designation['value'] for designation in found['designation']]
        written = ('An infection of the gut', ['Cholera', 'Asiatic cholera', 'Epidemic cholera'])
        self.assertEqual(read(), written)
        concept.names.filter(name='Cholera').update(created_at=timezone.now())
        concept.descriptions.filter(name='An infection of the gut').update(created_at=timezone.now())
        self.assertEqual(read(), written)

    def valid(self, concept):
        """$validate-code's answer for a valid code of the org source, at the version resolved (v2)."""
        return {'resourceType': 'Parameters', 'parameter': [
            {'name': 'result', 'valueBoolean': True},
            {'name': 'display', 'valueString': concept.display_name},
            {'name': 'code', 'valueCode': concept.mnemonic},
            {'name': 'system', 'valueUri': SYSTEM},
            {'name': 'version', 'valueString': 'v2'}]}

    def assert_issues(self, response, *issues):
        """The answer is result false, with these issues (code, tx-issue-type, expression)."""
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['parameter'][0], {'name': 'result', 'valueBoolean': False})
        outcome = next(item['resource'] for item in response.data['parameter'] if item['name'] == 'issues')
        self.assertEqual([(item['code'], item['details']['coding'][0]['code'], item['expression'])
                          for item in outcome['issue']], list(issues))

    def test_validate_code_for_code_system(self):
        response = self.client.get(f'/fhir/CodeSystem/$validate-code/'
                                   f'?url={self.org_source.canonical_url}&code={self.concept_1.mnemonic}')

        self.assertEqual(response.status_code, 200)
        self.assertJSONEqual(json.dumps(response.data), json.dumps(self.valid(self.concept_1)))

    def test_validate_code_for_code_system_via_post(self):
        response = self.client.post(
            '/fhir/CodeSystem/$validate-code/',
            data={
                'resourceType': 'Parameters',
                'parameter': [
                    {'name': 'url', 'valueUri': self.org_source.canonical_url},
                    {'name': 'code', 'valueCode': self.concept_1.mnemonic}
                ]
            },
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertJSONEqual(json.dumps(response.data), json.dumps(self.valid(self.concept_1)))

    def test_validate_code_for_code_system_negative(self):
        response = self.client.get(f'/fhir/CodeSystem/$validate-code/'
                                   f'?url={self.org_source.canonical_url}&code=non_existing_code')

        self.assert_issues(response, ('code-invalid', 'invalid-code', ['code']))

    def test_validate_code_for_code_system_with_invalid_url_negative(self):
        response = self.client.get(f'/fhir/CodeSystem/$validate-code/'
                                   f'?url=non_existing_url&code=${self.concept_1.mnemonic}')

        self.assert_issues(response, ('not-found', 'not-found', ['system']))

    def test_validate_code_with_display_for_code_system(self):
        response = self.client.get(f'/fhir/CodeSystem/$validate-code/'
                                   f'?url={self.org_source.canonical_url}'
                                   f'&code={self.concept_1.mnemonic}'
                                   f'&display={self.concept_1.display_name}')

        self.assertEqual(response.status_code, 200)
        self.assertJSONEqual(json.dumps(response.data), json.dumps(self.valid(self.concept_1)))

    def test_validate_code_with_display_for_code_system_negative(self):
        response = self.client.get(f'/fhir/CodeSystem/$validate-code/'
                                   f'?url={self.org_source.canonical_url}'
                                   f'&code={self.concept_1.mnemonic}'
                                   f'&display=wrong_display')

        self.assert_issues(response, ('invalid', 'invalid-display', ['display']))

    def test_lookup_for_code_system(self):
        response = self.client.get(f'/fhir/CodeSystem/$lookup/'
                                   f'?system={self.org_source.canonical_url}'
                                   f'&code={self.concept_1.mnemonic}')

        self.assertEqual(response.status_code, 200)
        self.assertJSONEqual(json.dumps(response.data), json.dumps(
            {'resourceType': 'Parameters', 'parameter': [
                {'name': 'name', 'valueString': Source.objects.get(id=self.org_source_v2.id).name},
                {'name': 'version', 'valueString': self.org_source_v2.version},
                {'name': 'display', 'valueString': self.concept_1.display_name},
                {'name': 'code', 'valueCode': self.concept_1.mnemonic},
                {'name': 'system', 'valueUri': SYSTEM},
                {'name': 'abstract', 'valueBoolean': False},
                {'name': 'designation', 'part': [
                    {'name': 'language', 'valueCode': 'en'},
                    {'name': 'use', 'valueCoding': {'code': 'FULLY_SPECIFIED'}},
                    {'name': 'value', 'valueString': 'concept_1_name'}]},
                {'name': 'property', 'part': [
                    {'name': 'code', 'valueCode': 'inactive'}, {'name': 'value', 'valueBoolean': False}]}]}))

    def test_lookup_for_empty_code_system(self):
        response = self.client.get('/fhir/CodeSystem/$lookup/?system=&code=')

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data['issue'][0]['expression'], ['code'])

    def test_lookup_for_code_system_with_new_canonical(self):
        """A code system is found by its repository's current canonical URL, not by one a version recorded."""
        self.org_source.canonical_url = 'http://new/url'
        Source.save(self.org_source)

        response = self.client.get(f'/fhir/CodeSystem/$lookup/'
                                   f'?system={self.org_source_v1.canonical_url}'
                                   f'&code={self.concept_1.mnemonic}')

        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.data['issue'][0]['code'], 'not-found')

        response = self.client.get(f'/fhir/CodeSystem/$lookup/?system=http://new/url&code={self.concept_1.mnemonic}')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['parameter'][1], {'name': 'version', 'valueString': self.org_source_v2.version})
        self.assertEqual(response.data['parameter'][2], {'name': 'display', 'valueString': self.concept_1.display_name})

    @patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
    @patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
    def test_private_code_system_answers_as_missing_for_non_viewers(self):  # pylint: disable=too-many-locals
        """
        A code system the requester can't view answers exactly as one that doesn't exist: at the global base, which
        shows public code systems only, and at its owner's base to anyone but the owner's members and staff.
        """
        private_org = OrganizationFactory()
        private_source = OrganizationSourceFactory(
            organization=private_org, canonical_url=PRIVATE, public_access=ACCESS_TYPE_NONE)
        concept = ConceptFactory(parent=private_source, names=1, names__name='private_concept_name')
        Source.persist_new_version(OrganizationSourceFactory.build(
            version='v1', mnemonic=private_source.mnemonic, organization=private_org,
            public_access=ACCESS_TYPE_NONE, released=True), private_source.created_by)
        member = UserProfileFactory()
        private_org.members.add(member)
        outsider = {'HTTP_AUTHORIZATION': 'Token ' + self.user_token}
        member_headers = {'HTTP_AUTHORIZATION': 'Token ' + member.get_token()}
        owner_base = f'/orgs/{private_org.mnemonic}'
        validate_url = '{}/CodeSystem/$validate-code/?url={}&code={}'
        lookup_url = '{}/CodeSystem/$lookup/?system={}&code={}'

        public_concept = ConceptFactory()
        selector = (f'&org={public_concept.parent.organization.mnemonic}&source={public_concept.parent.mnemonic}'
                    f'&concept={public_concept.mnemonic}')
        hidden = []
        for base, headers in [('/fhir', {}), ('/fhir', outsider), ('/fhir', member_headers), (owner_base, {}),
                              (owner_base, outsider)]:
            # without a code, a code system the requester can't view still answers as one that doesn't exist
            response = self.client.get(f'{base}/CodeSystem/$validate-code/?url={PRIVATE}{selector}', **headers)
            self.assertFalse(response.data['parameter'][0]['valueBoolean'], (base, headers))
            hidden.append((f'{base}/CodeSystem/$validate-code/?url={PRIVATE}{selector}', headers, response))
            for code in [concept.mnemonic, 'missing']:
                for url in [validate_url.format(base, PRIVATE, code),
                            validate_url.format(base, PRIVATE, code) + f'&display={concept.display_name}']:
                    response = self.client.get(url, **headers)
                    self.assertEqual(response.status_code, 200, (url, headers))
                    self.assertFalse(response.data['parameter'][0]['valueBoolean'], (url, headers))
                    hidden.append((url, headers, response))
                response = self.client.get(lookup_url.format(base, PRIVATE, code), **headers)
                self.assertEqual(response.status_code, 422, (code, headers))
                hidden.append((lookup_url.format(base, PRIVATE, code), headers, response))

        response = self.client.get(validate_url.format(owner_base, PRIVATE, concept.mnemonic), **member_headers)
        self.assertTrue(response.data['parameter'][0]['valueBoolean'])
        response = self.client.get(lookup_url.format(owner_base, PRIVATE, concept.mnemonic), **member_headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['parameter'][2]['valueString'], concept.display_name)

        private_source.is_active = False  # now it doesn't exist
        private_source.save()
        for url, headers, response in hidden:  # each against the same request, at the same base, once it's missing
            not_found = self.client.get(url, **headers)
            self.assertEqual((response.status_code, response.content), (not_found.status_code, not_found.content))

    @patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
    @patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
    def test_private_code_system_does_not_hide_public_one_with_same_url(self):
        private_source = UserSourceFactory(user=self.user, public_access=ACCESS_TYPE_NONE, canonical_url=SHARED)
        Source.persist_new_version(UserSourceFactory.build(
            version='v1', mnemonic=private_source.mnemonic, user=self.user, released=True), private_source.created_by)
        public_source = OrganizationSourceFactory(canonical_url=SHARED)
        concept = ConceptFactory(parent=public_source)
        Source.persist_new_version(OrganizationSourceFactory.build(
            version='v1', mnemonic=public_source.mnemonic, organization=public_source.organization, released=True),
            public_source.created_by)

        response = self.client.get(f'/fhir/CodeSystem/$lookup/?system={SHARED}&code={concept.mnemonic}')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['parameter'][0]['valueString'], public_source.mnemonic)

        response = self.client.get(f'/fhir/CodeSystem/$validate-code/?url={SHARED}&code={concept.mnemonic}')
        self.assertTrue(response.data['parameter'][0]['valueBoolean'])

    @patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
    @patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
    def test_post_code_system_without_concepts(self):
        response = self.client.post(
            f'/users/{self.user.mnemonic}/CodeSystem/',
            HTTP_AUTHORIZATION='Token ' + self.user_token,
            data={
                'url': 'http://localhost/url',
                'title': 'test',
                'language': 'en',
                'identifier': [{
                                   'value': f'/users/{self.user.mnemonic}/CodeSystem/test',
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
                'content': 'fragment'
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
        # check if version persisted
        sources = Source.objects.filter(mnemonic='test', version='1.0', user=self.user)
        self.assertEqual(len(sources), 1)
        source = sources.first()
        self.assertEqual(source.canonical_url, 'http://localhost/url')
        self.assertEqual(source.retired, True)
        self.assertEqual(source.name, 'test')

    @patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
    @patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
    def test_put_code_system_without_concepts(self):
        response = self.client.put(
            f'/users/{self.user.mnemonic}/CodeSystem/{self.user_source.mnemonic}/',
            HTTP_AUTHORIZATION='Token ' + self.user_token,
            data={
                'url': 'http://localhost/url',
                'title': 'test',
                'language': 'en',
                'identifier': [{
                                   'value': f'/users/{self.user.mnemonic}/CodeSystem/{self.user_source.mnemonic}/',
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
                'status': 'draft',
                'content': 'fragment'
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

    @patch('core.common.tasks.__handle_save', Mock(__name__='__handle_save'))
    @patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
    @patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
    def test_post_code_system_with_concepts(self):
        response = self.client.post(
            f'/users/{self.user.mnemonic}/CodeSystem',
            HTTP_AUTHORIZATION='Token ' + self.user_token,
            data={
                'url': 'http://localhost/url',
                'title': 'test',
                'language': 'en',
                'identifier': [{
                                   'value': f'/users/{self.user.mnemonic}/CodeSystem/test',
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
                'content': 'fragment',
                'concept': [{
                                'code': 'test',
                                'display': 'Test',
                                'property': [{
                                                 'code': 'conceptclass',
                                                 'valueString': 'Locale'
                                             }, {
                                                 'code': 'datatype',
                                                 'valueString': 'N/A'
                                             }],
                                'designation': [{
                                                    'value': 'Testing',
                                                    'language': 'en',
                                                    'use': {
                                                        'code': 'fully qualified'
                                                    }
                                                }]
                            }]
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
        self.assertEqual(len(source.get_concepts_queryset().all()), 1)
        concept = source.get_concepts_queryset().first()
        self.assertEqual(concept.is_head, True)
        self.assertEqual(concept.mnemonic, 'test')
        self.assertEqual(concept.display_name, 'Test')
        self.assertEqual(len(concept.names.all()), 2)
        # check if version persisted
        sources = Source.objects.filter(mnemonic='test', version='1.0', user=self.user)
        self.assertEqual(len(sources), 1)
        source = sources.first()
        self.assertEqual(source.canonical_url, 'http://localhost/url')
        self.assertEqual(source.retired, True)
        self.assertEqual(source.name, 'test')
        self.assertEqual(len(source.concepts.all()), 1)
        concept = source.concepts.first()
        self.assertEqual(concept.mnemonic, 'test')
        self.assertEqual(concept.display_name, 'Test')
        self.assertEqual(concept.is_head, False)
        self.assertEqual(len(concept.names.all()), 2)

    @patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
    @patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
    def test_put_code_system_new_version_does_not_carry_verification(self):
        verification = {
            'verified_at': '2026-11-20T14:02:11Z', 'process': 'ocl-verification-v1', 'hash': f'sha256:{"a" * 64}'
        }
        Source.objects.filter(mnemonic=self.user_source.mnemonic, user=self.user).exclude(version='HEAD').update(
            verification=verification)

        response = self.client.put(
            f'/users/{self.user.mnemonic}/CodeSystem/{self.user_source.mnemonic}/',
            HTTP_AUTHORIZATION='Token ' + self.user_token,
            data={
                'url': 'http://localhost/url',
                'title': 'test',
                'language': 'en',
                'version': '2.0',
                'name': 'test',
                'id': self.user_source.mnemonic,
                'status': 'draft',
                'content': 'fragment'
            },
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        versions = Source.objects.filter(mnemonic=self.user_source.mnemonic, user=self.user)
        self.assertIsNone(versions.get(version='HEAD').verification)
        self.assertIsNone(versions.get(version='2.0').verification)

    @patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
    @patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
    def test_put_code_system_keeps_the_version_algorithm_head_declares(self):
        Source.objects.filter(mnemonic=self.user_source.mnemonic, user=self.user, version='HEAD').update(
            version_algorithm='semver')

        response = self.client.put(
            f'/users/{self.user.mnemonic}/CodeSystem/{self.user_source.mnemonic}/',
            HTTP_AUTHORIZATION='Token ' + self.user_token,
            data={
                'url': 'http://localhost/url', 'title': 'test', 'language': 'en', 'version': '2.0', 'name': 'test',
                'id': self.user_source.mnemonic, 'status': 'draft', 'content': 'fragment'
            },
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        versions = Source.objects.filter(mnemonic=self.user_source.mnemonic, user=self.user)
        self.assertEqual(versions.get(version='HEAD').version_algorithm, 'semver')
        self.assertEqual(versions.get(version='2.0').version_algorithm, 'semver')

    @patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
    @patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
    def test_put_code_system_with_all_new_concepts(self):
        response = self.client.put(
            f'/users/{self.user.mnemonic}/CodeSystem/{self.user_source.mnemonic}/',
            HTTP_AUTHORIZATION='Token ' + self.user_token,
            data={
                'url': 'http://localhost/url',
                'title': 'test',
                'language': 'en',
                'identifier': [{
                                   'value': f'/users/{self.user.mnemonic}/CodeSystem/{self.user_source.mnemonic}/',
                                   'type': {
                                       'coding': [{
                                                      'code': 'ACSN',
                                                      'system': 'http://hl7.org/fhir/v2/0203'
                                                  }]
                                   }
                               }],
                'version': '2.0',
                'name': 'test',
                'id': self.user_source.mnemonic,
                'status': 'draft',
                'content': 'fragment',
                'concept': [{
                                'code': 'test',
                                'display': 'Test',
                                'property': [{
                                                 'code': 'conceptclass',
                                                 'valueString': 'Locale'
                                             }, {
                                                 'code': 'datatype',
                                                 'valueString': 'N/A'
                                             }]
                            }]
            },
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['id'], self.user_source.mnemonic)
        self.assertEqual(response.data['version'], '2.0')
        self.assertEqual(response.data['status'], 'draft')

        # check if HEAD persisted
        sources = Source.objects.filter(mnemonic=self.user_source.mnemonic, version='HEAD', user=self.user)
        self.assertEqual(len(sources), 1)
        source = sources.first()
        self.assertEqual(source.canonical_url, 'http://localhost/url')
        self.assertEqual(source.retired, False)
        self.assertEqual(source.name, 'test')
        self.assertEqual(len(source.get_concepts_queryset().all()), 1)
        concept = source.get_concepts_queryset().first()
        self.assertEqual(concept.is_head, True)
        self.assertEqual(concept.mnemonic, 'test')
        self.assertEqual(concept.display_name, 'Test')
        self.assertEqual(len(concept.names.all()), 1)
        # check if version persisted
        sources = Source.objects.filter(mnemonic=self.user_source.mnemonic, version='2.0', user=self.user)
        self.assertEqual(len(sources), 1)
        source = sources.first()
        self.assertEqual(source.canonical_url, 'http://localhost/url')
        self.assertEqual(source.retired, False)
        self.assertEqual(source.name, 'test')
        self.assertEqual(len(source.concepts.all()), 1)
        concept = source.concepts.first()
        self.assertEqual(concept.mnemonic, 'test')
        self.assertEqual(concept.display_name, 'Test')
        self.assertEqual(concept.is_head, False)
        self.assertEqual(len(concept.names.all()), 1)

    @patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
    @patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
    def test_put_code_system_with_existing_concepts(self):
        response = self.client.put(
            f'/users/{self.user.mnemonic}/CodeSystem/{self.user_source.mnemonic}/',
            HTTP_AUTHORIZATION='Token ' + self.user_token,
            data={
                'url': 'http://localhost/url',
                'title': 'test',
                'language': 'en',
                'identifier': [{
                    'value': f'/users/{self.user.mnemonic}/CodeSystem/{self.user_source.mnemonic}/',
                    'type': {
                        'coding': [{
                            'code': 'ACSN',
                            'system': 'http://hl7.org/fhir/v2/0203'
                        }]
                    }
                }],
                'version': '2.0',
                'name': 'test',
                'id': self.user_source.mnemonic,
                'status': 'draft',
                'content': 'fragment',
                'concept': [{
                    'code': 'test',
                    'display': 'Test',
                    'property': [
                        {
                            'code': 'conceptclass',
                            'valueString': 'Locale'
                        },
                        {
                            'code': 'datatype',
                            'valueString': 'N/A'
                        }]
                }]
            },
            format='json'
        )

        self.assertEqual(response.status_code, 200)

        response = self.client.put(
            f'/users/{self.user.mnemonic}/CodeSystem/{self.user_source.mnemonic}/',
            HTTP_AUTHORIZATION='Token ' + self.user_token,
            data={
                'url': 'http://localhost/url',
                'title': 'test',
                'language': 'en',
                'identifier': [{
                                   'value': f'/users/{self.user.mnemonic}/CodeSystem/{self.user_source.mnemonic}/',
                                   'type': {
                                       'coding': [{
                                                      'code': 'ACSN',
                                                      'system': 'http://hl7.org/fhir/v2/0203'
                                                  }]
                                   }
                               }],
                'version': '3.0',
                'name': 'test',
                'id': self.user_source.mnemonic,
                'status': 'draft',
                'content': 'fragment',
                'concept': [{
                                'code': 'test',
                                'display': 'Test',
                                'property': [{
                                                 'code': 'conceptclass',
                                                 'valueString': 'Locale'
                                             }, {
                                                 'code': 'datatype',
                                                 'valueString': 'N/A'
                                             }]
                            }, {
                                'code': 'test2',
                                'display': 'Test2',
                                'property': [{
                                                 'code': 'conceptclass',
                                                 'valueString': 'Locale'
                                             }, {
                                                 'code': 'datatype',
                                                 'valueString': 'N/A'
                                             }]
                            }]
            },
            format='json'
        )

        self.assertEqual(response.status_code, 200)

        self.assertEqual(response.data['id'], self.user_source.mnemonic)
        self.assertEqual(response.data['version'], '3.0')

        # check if HEAD persisted
        sources = Source.objects.filter(mnemonic=self.user_source.mnemonic, version='HEAD', user=self.user)
        self.assertEqual(len(sources), 1)
        source = sources.first()
        self.assertEqual(source.canonical_url, 'http://localhost/url')
        self.assertEqual(source.retired, False)
        self.assertEqual(source.name, 'test')
        self.assertEqual(len(source.get_concepts_queryset().all()), 2)
        concepts = source.get_concepts_queryset().order_by('mnemonic').all()
        self.assertEqual(concepts[0].is_head, True)
        self.assertEqual(concepts[0].mnemonic, 'test')
        self.assertEqual(concepts[0].display_name, 'Test')
        self.assertEqual(len(concepts[0].names.all()), 1)
        self.assertEqual(concepts[1].is_head, True)
        self.assertEqual(concepts[1].mnemonic, 'test2')
        self.assertEqual(concepts[1].display_name, 'Test2')
        self.assertEqual(len(concepts[1].names.all()), 1)
        # check if version persisted
        sources = Source.objects.filter(mnemonic=self.user_source.mnemonic, version='3.0', user=self.user)
        self.assertEqual(len(sources), 1)
        source = sources.first()
        self.assertEqual(source.canonical_url, 'http://localhost/url')
        self.assertEqual(source.retired, False)
        self.assertEqual(source.name, 'test')
        concepts = Concept.objects.filter(sources__id=source.id).order_by('mnemonic').all()
        self.assertEqual(len(concepts), 2)
        self.assertEqual(concepts[0].mnemonic, 'test')
        self.assertEqual(concepts[0].display_name, 'Test')
        self.assertEqual(concepts[0].is_head, False)
        self.assertEqual(len(concepts[0].names.all()), 1)
        self.assertEqual(concepts[1].mnemonic, 'test2')
        self.assertEqual(concepts[1].display_name, 'Test2')
        self.assertEqual(concepts[1].is_head, False)
        self.assertEqual(len(concepts[1].names.all()), 1)

    def test_a_release_without_a_canonical_url_of_its_own_shows_its_repositorys(self):
        """As a read and a search show it, wherever the serializer is used."""
        head = OrganizationSourceFactory(canonical_url='https://example.org/codes')
        release = OrganizationSourceFactory(
            organization=head.organization, mnemonic=head.mnemonic, version='v1', released=True, canonical_url=None)

        self.assertEqual(CodeSystemDetailSerializer(instance=release).data['url'], 'https://example.org/codes')

    def test_unable_to_represent_as_fhir(self):
        instance = Source(id='1', uri='/invalid/uri')
        serialized = CodeSystemDetailSerializer(instance=instance).data
        self.assertDictEqual(serialized, {
            'resourceType': 'OperationOutcome',
            'issue': [{'severity': 'error', 'details': 'Failed to represent "/invalid/uri" as CodeSystem'}]})

    def test_conversion_from_fhir(self):
        code_system = CodeSystem(**{
            'resourceType': 'CodeSystem',
            'id': 'test',
            'content': 'complete',
            'status': 'draft'
        })
        can_convert = CodeSystemConverter.can_convert_from_fhir(code_system)
        self.assertTrue(can_convert)
        source = CodeSystemConverter.from_fhir(code_system)
        self.assertEqual(source['mnemonic'], 'test')

    def test_conversion_to_fhir(self):
        source = OrganizationSourceFactory.build(mnemonic='test')
        can_convert = CodeSystemConverter.can_convert_to_fhir(source)
        self.assertTrue(can_convert)
        code_system = CodeSystemConverter.to_fhir(source)
        self.assertEqual(code_system['id'], 'test')


SUPPLEMENTED = 'http://hl7.org/fhir/sid/icd-10|2019-covid-expanded'
LANG_PACK = [
    {'url': 'http://hl7.org/fhir/StructureDefinition/codesystem-supplement-type', 'valueCode': 'lang-pack'},
    {'url': 'http://hl7.org/fhir/StructureDefinition/codesystem-supplement-global', 'valueBoolean': True}]


@patch('core.common.tasks.__handle_save', Mock(__name__='__handle_save'))
@patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
@patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
class CodeSystemSupplementTest(OCLTestCase):
    """
    A supplement written and read as FHIR shows one, like HL7 Denmark's published ICD-10 supplement: content
    supplement, supplements, and concepts that are a code and their designations (OpenConceptLab/ocl_issues#3030).
    """
    def setUp(self):
        super().setUp()
        self.user = UserProfileFactory()
        self.client = APIClient(HTTP_AUTHORIZATION='Token ' + self.user.get_token())
        self.path = f'/users/{self.user.mnemonic}/CodeSystem/'

    def write(self, method='post', **resource):
        body = {
            'resourceType': 'CodeSystem', 'id': 'icd10-fr', 'url': 'http://example.org/CodeSystem/icd10-fr',
            'version': '1', 'name': 'icd10-fr', 'title': 'ICD-10 fr', 'status': 'active', 'language': 'fr',
            'content': 'supplement', 'supplements': SUPPLEMENTED, **resource}
        path = self.path + ('icd10-fr/' if method == 'put' else '')
        return getattr(self.client, method)(
            path, {key: value for key, value in body.items() if value is not None}, format='json')

    def read(self):
        response = self.client.get(self.path + 'icd10-fr/')
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def head(self):
        return Source.objects.get(mnemonic='icd10-fr', version='HEAD', user=self.user)

    def names(self, code):
        concept = self.head().get_concepts_queryset().get(mnemonic=code)
        return sorted((name.locale, name.name, name.locale_preferred) for name in concept.names.all())

    def test_a_supplement_is_written_and_read_without_anything_added(self):
        response = self.write(extension=LANG_PACK, concept=[
            {'code': 'A00', 'designation': [{'language': 'fr', 'value': 'Choléra'}]},
            {'code': 'A01', 'designation': [{'language': 'fr', 'value': 'Fièvres typhoïde et paratyphoïde'}]}])
        self.assertEqual(response.status_code, 201, response.data)

        head = self.head()
        self.assertEqual(
            [head.content_type, head.supplements, head.supplement_type, head.supplement_global],
            ['supplement', SUPPLEMENTED, 'lang-pack', True])
        self.assertEqual(self.names('A00'), [('fr', 'Choléra', False)])  # no name made up from the code

        resource = self.read()
        self.assertEqual(
            [resource['content'], resource['supplements'], resource['extension']],
            ['supplement', SUPPLEMENTED, LANG_PACK])
        self.assertEqual(
            resource['concept'][0], {'code': 'A00', 'designation': [{'language': 'fr', 'value': 'Choléra'}]})
        self.assertEqual([prop['code'] for prop in resource['property']], ['inactive'])

    def test_a_supplements_display_is_its_name_in_the_code_systems_language(self):
        """FHIR: the display is a designation in the resource's language with the use 'primary'."""
        response = self.write(concept=[{'code': 'A00', 'display': 'Choléra', 'designation': [
            {'language': 'fr', 'value': 'Choléra, sans précision'}, {'language': 'en', 'value': 'Cholera'}]}])
        self.assertEqual(response.status_code, 201, response.data)

        self.assertEqual(
            self.names('A00'),
            [('en', 'Cholera', False), ('fr', 'Choléra', True), ('fr', 'Choléra, sans précision', False)])
        concept = {'code': 'A00', 'display': 'Choléra', 'designation': [
            {'language': 'fr', 'value': 'Choléra, sans précision'}, {'language': 'en', 'value': 'Cholera'}]}
        self.assertEqual(self.read()['concept'][0], concept)
        ConceptName.objects.filter(name='Choléra, sans précision').update(created_at=timezone.now())
        self.assertEqual(self.read()['concept'][0], concept)  # as written, wherever its names' rows now are

    def test_a_designation_with_a_use_is_kept_when_it_is_also_the_display(self):
        designation = {'language': 'fr', 'value': 'Choléra', 'use': {'code': 'synonym'}}
        response = self.write(concept=[{'code': 'A00', 'display': 'Choléra', 'designation': [designation]}])
        self.assertEqual(response.status_code, 201, response.data)

        self.assertEqual(
            self.read()['concept'][0], {'code': 'A00', 'display': 'Choléra', 'designation': [designation]})

    def test_a_supplement_concept_without_a_name_is_kept(self):
        """A supplement concept may add only properties or extensions to its code: it's kept with no name"""
        response = self.write(concept=[
            {'code': 'A00', 'designation': [{'language': 'fr', 'value': 'Choléra'}]},
            {'code': 'A01', 'property': [{'code': 'inactive', 'valueBoolean': False}]}])
        self.assertEqual(response.status_code, 201, response.data)

        self.assertEqual(self.names('A01'), [])
        self.assertEqual(self.read()['concept'][1], {'code': 'A01'})

    def test_a_supplement_concepts_properties_are_kept(self):
        response = self.write(concept=[{'code': 'A01', 'property': [
            {'code': 'weight', 'valueDecimal': 1.2}, {'code': 'label', 'valueString': 'a.'}]}])
        self.assertEqual(response.status_code, 201, response.data)

        for source in (self.head(), Source.objects.get(mnemonic='icd10-fr', version='1', user=self.user)):
            concept = source.get_concepts_queryset().get(mnemonic='A01')
            self.assertEqual(concept.extras, {'weight': 1.2, 'label': 'a.'})

    def test_an_update_writes_a_supplement_concepts_properties_again(self):
        declared = [{'code': 'weight', 'type': 'decimal'}]
        weight = [{'code': 'weight', 'valueDecimal': 1.2}]
        response = self.write(property=declared, concept=[{'code': 'A01', 'property': weight}])
        self.assertEqual(response.status_code, 201, response.data)
        response = self.write('put', version='2', property=declared, concept=[{'code': 'A01', 'property': []}])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual((self.extras('1'), self.extras('2'), self.extras('HEAD')), ({'weight': 1.2}, {}, {}))

    def extras(self, version, code='A01'):
        return Source.objects.get(mnemonic='icd10-fr', version=version, user=self.user).get_concepts_queryset().get(
            mnemonic=code).extras

    def test_an_update_keeps_a_supplement_concepts_other_extras(self):
        declared = [{'code': 'weight', 'type': 'decimal'}]
        response = self.write(property=declared, concept=[
            {'code': 'A01', 'display': 'Choléra', 'property': [{'code': 'weight', 'valueDecimal': 1.2}]}])
        self.assertEqual(response.status_code, 201, response.data)
        Concept.objects.filter(parent__mnemonic='icd10-fr', mnemonic='A01').update(
            extras={'weight': 1.2, 'ui': {'color': 'blue'}})
        response = self.write('put', version='2', property=declared, concept=[{'code': 'A01', 'display': 'Kolera'}])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.extras('HEAD'), {'ui': {'color': 'blue'}})

    def test_an_update_that_drops_a_declaration_clears_its_values(self):
        declared = [{'code': 'weight', 'type': 'decimal'}]
        weight = [{'code': 'weight', 'valueDecimal': 1.2}]
        self.assertEqual(self.write(property=declared, concept=[{'code': 'A01', 'property': weight}]).status_code, 201)
        Concept.objects.filter(parent__mnemonic='icd10-fr', mnemonic='A01').update(
            extras={'weight': 1.2, 'ui': {'color': 'blue'}})
        response = self.write('put', version='2', property=[], concept=[{'code': 'A01', 'property': []}])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.extras('HEAD'), {'ui': {'color': 'blue'}})

    def test_an_update_keeps_an_extra_named_as_a_property_only_the_release_declared(self):
        """HEAD, onto which an update saves, dropped the declaration the release has, and an OCL edit used the name for
        an extra of its own: the update doesn't write it as a property's value"""
        declared = [{'code': 'weight', 'type': 'decimal'}]
        response = self.write(property=declared, concept=[
            {'code': 'A01', 'display': 'Choléra', 'property': [{'code': 'weight', 'valueDecimal': 1.2}]}])
        self.assertEqual(response.status_code, 201, response.data)
        Source.objects.filter(mnemonic='icd10-fr', version='HEAD', user=self.user).update(properties=[])
        Concept.objects.filter(parent__mnemonic='icd10-fr', parent__version='HEAD', mnemonic='A01').update(
            extras={'weight': 'heavy'})
        response = self.write('put', version='2', concept=[{'code': 'A01', 'display': 'Kolera'}])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.extras('HEAD'), {'weight': 'heavy'})

    def test_an_update_reads_a_concepts_inactive_value_under_the_code_head_declares_for_it(self):
        """A PUT that says nothing of the declarations keeps HEAD's, so it reads a value under its inactive code"""
        declared = [{'code': 'obsolete', 'uri': 'http://hl7.org/fhir/concept-properties#inactive', 'type': 'boolean'}]
        response = self.write(property=declared, concept=[{'code': 'A01', 'display': 'Choléra'}])
        self.assertEqual(response.status_code, 201, response.data)
        response = self.write('put', version='2', concept=[
            {'code': 'A01', 'display': 'Choléra', 'property': [{'code': 'obsolete', 'valueBoolean': True}]}])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(self.head().get_concepts_queryset().get(mnemonic='A01').retired)

    def test_an_update_that_says_nothing_of_properties_keeps_the_supplements_declarations(self):
        declared = [{'code': 'weight', 'type': 'decimal'}]
        weight = [{'code': 'weight', 'valueDecimal': 1.2}]
        self.assertEqual(self.write(property=declared, concept=[{'code': 'A01', 'property': weight}]).status_code, 201)
        response = self.write('put', version='2', title='ICD-10 fr, 2')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([item['code'] for item in self.head().properties], ['weight'])
        self.assertEqual(self.read()['concept'][0]['property'], weight)

    def test_a_supplement_read_and_written_back_keeps_its_concepts_properties(self):
        declared = [{'code': 'weight', 'type': 'decimal'}, {'code': 'label', 'type': 'string'}]
        values = [{'code': 'weight', 'valueDecimal': 1.2}, {'code': 'label', 'valueString': 'a.'}]
        response = self.write(property=declared, concept=[{'code': 'A01', 'display': 'Choléra', 'property': values}])
        self.assertEqual(response.status_code, 201, response.data)
        resource = self.read()
        self.assertEqual([item['code'] for item in resource['property'] if item['code'] != 'inactive'],
                         ['weight', 'label'])
        self.assertEqual(resource['concept'][0]['property'], values)

        response = self.write('put', version='2', property=resource['property'], concept=resource['concept'])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(Source.objects.get(mnemonic='icd10-fr', version='2', user=self.user).get_concepts_queryset(
            ).get(mnemonic='A01').extras, {'weight': 1.2, 'label': 'a.'})
        self.assertEqual(self.read()['concept'][0]['property'], values)

    def test_a_supplement_read_lists_only_the_properties_it_declares(self):
        self.assertEqual(self.write(concept=[{'code': 'A01', 'display': 'Choléra'}]).status_code, 201)
        Concept.objects.filter(parent__mnemonic='icd10-fr', mnemonic='A01').update(extras={'ui': {'color': 'blue'}})
        self.assertNotIn('property', self.read()['concept'][0])

    def test_a_metadata_edit_keeps_a_supplement_with_no_language_so(self):
        self.assertEqual(self.write(language=None, concept=[{'code': 'A00', 'display': 'Kolera'}]).status_code, 201)
        response = self.client.put(
            f'/users/{self.user.mnemonic}/sources/icd10-fr/', {'description': 'Danish names'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual((self.head().description, self.head().default_locale, self.head().supported_locales),
                         ('Danish names', ANY_LANGUAGE, []))

    def test_a_name_with_no_language_takes_the_supplements_language(self):
        response = self.write(concept=[{'code': 'A00', 'display': 'Choléra', 'designation': [
            {'value': 'Choléra, sans précision'}, {'language': 'en', 'value': 'Cholera'}]}])
        self.assertEqual(response.status_code, 201, response.data)

        self.assertEqual(
            self.names('A00'),
            [('en', 'Cholera', False), ('fr', 'Choléra', True), ('fr', 'Choléra, sans précision', False)])

    def test_in_a_supplement_with_no_language_a_name_with_none_has_none(self):
        """FHIR: a supplement that doesn't say its language gives displays valid in any language"""
        response = self.write(language=None, concept=[{'code': 'A00', 'display': 'Kid', 'designation': [
            {'value': 'Youngster'}, {'language': 'fr', 'value': 'Enfant'}]}])
        self.assertEqual(response.status_code, 201, response.data)

        self.assertEqual(self.head().default_locale, ANY_LANGUAGE)
        self.assertEqual(
            self.names('A00'),
            [(ANY_LANGUAGE, 'Kid', True), (ANY_LANGUAGE, 'Youngster', False), ('fr', 'Enfant', False)])
        resource = self.read()
        self.assertNotIn('language', resource)
        self.assertEqual(resource['concept'][0], {'code': 'A00', 'display': 'Kid', 'designation': [
            {'value': 'Youngster'}, {'language': 'fr', 'value': 'Enfant'}]})

    def test_a_code_system_that_isnt_a_supplement_keeps_every_rule(self):
        """Its designations need a language, and a concept with no name is named by its code"""
        response = self.write(content='complete', supplements=None, concept=[
            {'code': 'A00', 'designation': [{'value': 'Choléra'}]}])
        self.assertEqual(response.status_code, 400)
        self.assertIn('This field is required', str(response.data))

        response = self.write(content='complete', supplements=None, concept=[{'code': 'A00'}])
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(self.names('A00'), [('en', 'A00', True)])

    def test_a_supplement_must_name_what_it_supplements(self):
        response = self.write(supplements=None)

        self.assertEqual(response.status_code, 400)
        self.assertIn('supplements', str(response.data))
        self.assertFalse(Source.objects.filter(mnemonic='icd10-fr').exists())

    def test_an_update_carries_supplements_and_its_extensions(self):
        self.assertEqual(self.write(extension=LANG_PACK).status_code, 201)

        response = self.write(
            'put', version='2', supplements='http://hl7.org/fhir/sid/icd-10', extension=LANG_PACK[:1],
            concept=[{'code': 'A00', 'designation': [{'language': 'fr', 'value': 'Choléra'}]}])
        self.assertEqual(response.status_code, 200, response.data)

        for version in ('HEAD', '2'):
            source = Source.objects.get(mnemonic='icd10-fr', version=version, user=self.user)
            self.assertEqual(
                [source.supplements, source.supplement_type, source.supplement_global],
                ['http://hl7.org/fhir/sid/icd-10', 'lang-pack', None], version)
        self.assertEqual(self.names('A00'), [('fr', 'Choléra', False)])
        resource = self.read()
        self.assertEqual(
            [resource['supplements'], resource['extension']], ['http://hl7.org/fhir/sid/icd-10', LANG_PACK[:1]])

    @override_settings(FHIR_CODE_SYSTEM_CONCEPT_LIMIT=1)
    def test_a_supplement_over_the_concept_limit_is_still_a_supplement(self):
        """Its concepts are left out (SUBSETTED), but it can't be not-present: it would no longer be a supplement."""
        response = self.write(concept=[
            {'code': 'A00', 'designation': [{'language': 'fr', 'value': 'Choléra'}]},
            {'code': 'A01', 'designation': [{'language': 'fr', 'value': 'Fièvres typhoïde et paratyphoïde'}]}])
        self.assertEqual(response.status_code, 201, response.data)

        resource = self.read()
        self.assertEqual([resource['content'], resource['count']], ['supplement', 2])
        self.assertNotIn('concept', resource)
        self.assertIn(SUBSETTED, resource['meta']['tag'])

    def test_a_supplement_stored_without_supplements_stays_editable(self):
        """A FHIR PUT that doesn't change content or supplements isn't refused for a supplement stored without one."""
        self.assertEqual(self.write().status_code, 201)
        Source.objects.filter(mnemonic='icd10-fr').update(supplements=None)

        response = self.write('put', version='2', supplements=None, title='ICD-10 fr, edited')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.head().full_name, 'ICD-10 fr, edited')

    def test_a_put_keeps_head_s_supplements_whatever_the_release_s(self):
        """A FHIR PUT starts from HEAD: a release stored without supplements doesn't clear the one HEAD has."""
        self.assertEqual(self.write().status_code, 201)
        Source.objects.filter(mnemonic='icd10-fr').exclude(version='HEAD').update(supplements=None)

        response = self.write('put', version='2', supplements=None)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.head().supplements, SUPPLEMENTED)
        self.assertEqual(Source.objects.get(mnemonic='icd10-fr', version='2').supplements, SUPPLEMENTED)

    def test_a_supplement_without_a_language_keeps_its_display_with_none(self):
        """
        HL7 Denmark's ICD-10 supplement has no language. FHIR then takes its display as valid in any language: it's
        stored with none (ANY_LANGUAGE), and a read shows it again, the supplement still with no language. An update
        that doesn't say keeps it so.
        """
        response = self.write(language=None, concept=[{'code': 'A00', 'display': 'Kolera'}])
        self.assertEqual(response.status_code, 201, response.data)

        self.assertEqual(self.names('A00'), [(ANY_LANGUAGE, 'Kolera', True)])
        self.assertEqual(self.read()['concept'][0], {'code': 'A00', 'display': 'Kolera'})

        response = self.write('put', language=None, version='2', concept=[{'code': 'A00', 'display': 'Kolera'}])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual((self.head().default_locale, self.head().supported_locales), (ANY_LANGUAGE, []))
        self.assertEqual(self.names('A00'), [(ANY_LANGUAGE, 'Kolera', True)])

    def test_a_retired_supplement_concept_is_read_inactive(self):
        inactive = [{'code': 'inactive', 'valueBoolean': True}]
        response = self.write(concept=[{'code': 'A00', 'display': 'Choléra', 'property': inactive}])
        self.assertEqual(response.status_code, 201, response.data)

        self.assertEqual(self.read()['concept'][0], {'code': 'A00', 'display': 'Choléra', 'property': inactive})

    def test_extension_must_be_a_list(self):
        response = self.write(extension=LANG_PACK[0])

        self.assertEqual(response.status_code, 400)
        self.assertIn('extension', str(response.data))
        self.assertFalse(Source.objects.filter(mnemonic='icd10-fr').exists())

    def test_a_put_without_extension_keeps_the_stored_ones(self):
        """As for any field a FHIR PUT leaves out (SourceCreateOrUpdateSerializer.prepare_object); [] clears them."""
        self.assertEqual(self.write(extension=LANG_PACK).status_code, 201)

        self.assertEqual(self.write('put', version='2').status_code, 200)
        self.assertEqual([self.head().supplement_type, self.head().supplement_global], ['lang-pack', True])
        self.assertEqual(self.write('put', version='3', extension=[]).status_code, 200)
        self.assertEqual([self.head().supplement_type, self.head().supplement_global], [None, None])

    def test_a_display_with_a_type_is_also_a_designation_with_that_use(self):
        """
        A name's type is its designation's use, so the display is repeated when it has one: a FULLY_SPECIFIED name from
        REST, TBv3 or a bulk import, as for a FHIR designation written with a use (a CodeSystem's read lists them all).
        """
        self.assertEqual(self.write(concept=[{'code': 'A00', 'display': 'Choléra'}]).status_code, 201)
        ConceptName.objects.filter(name='Choléra').update(type='FULLY_SPECIFIED')

        self.assertEqual(self.read()['concept'][0], {
            'code': 'A00', 'display': 'Choléra',
            'designation': [{'language': 'fr', 'value': 'Choléra', 'use': {'code': 'FULLY_SPECIFIED'}}]})

    def test_a_concept_with_designations_but_no_display_loads(self):
        response = self.write(content='complete', supplements=None, concept=[
            {'code': 'A00', 'designation': [{'language': 'fr', 'value': 'Choléra'}]}])

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(self.names('A00'), [('fr', 'Choléra', False)])
        concept = self.read()['concept'][0]
        self.assertEqual([prop['code'] for prop in concept['property']], ['conceptclass', 'datatype'])
