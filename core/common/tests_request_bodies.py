"""
Tests for JSON request bodies that aren't objects, which views can't read fields from, and for the extras endpoints'
values that are present but falsy.
"""
import io
import json

from django.test import SimpleTestCase
from rest_framework.exceptions import ParseError

from core.collections.tests.factories import OrganizationCollectionFactory
from core.common.parsers import JSONObjectParser
from core.common.tests import OCLAPITestCase
from core.concepts.tests.factories import ConceptFactory, ConceptNameFactory
from core.fhir.negotiation import FhirJsonParser
from core.mappings.tests.factories import MappingFactory
from core.sources.tests.factories import OrganizationSourceFactory
from core.users.models import UserProfile

NOT_OBJECTS = [['foo'], [], [{'foo': 'bar'}], 'foo', 5, None, True]


class JSONObjectParserTest(SimpleTestCase):
    @staticmethod
    def parse(content, parser_class=JSONObjectParser):
        return parser_class().parse(io.BytesIO(content.encode()), 'application/json', {})

    def test_parses_an_object(self):
        self.assertEqual(self.parse('{"foo": ["bar"]}'), {'foo': ['bar']})
        self.assertEqual(self.parse('{}'), {})

    def test_refuses_json_that_is_not_an_object(self):
        for parser_class in (JSONObjectParser, FhirJsonParser):
            for body in NOT_OBJECTS:
                with self.subTest(parser=parser_class.__name__, body=body):
                    with self.assertRaises(ParseError) as context:
                        self.parse(json.dumps(body), parser_class)
                    self.assertEqual(str(context.exception.detail), 'Send a JSON object.')

    def test_malformed_json_keeps_its_own_error(self):
        with self.assertRaises(ParseError) as context:
            self.parse('{foo')
        self.assertIn('JSON parse error', str(context.exception.detail))


class RequestBodiesTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.admin = UserProfile.objects.get(username='ocladmin')
        self.source = OrganizationSourceFactory(extras={'foo': 'bar'})
        self.organization = self.source.organization
        self.collection = OrganizationCollectionFactory(organization=self.organization, extras={'foo': 'bar'})
        self.concept = ConceptFactory(
            parent=self.source, names=[ConceptNameFactory.build()], extras={'foo': 'bar'})
        self.mapping = MappingFactory(parent=self.source, extras={'foo': 'bar'})

    def send(self, method, url, content):
        return self.client.generic(
            method, url, content, content_type='application/json',
            HTTP_AUTHORIZATION='Token ' + self.admin.get_token())

    def test_a_body_that_is_not_an_object_is_a_400(self):
        source, collection, organization = self.source.uri, self.collection.uri, self.organization.uri
        requests = [
            ('PUT', self.concept.uri + 'extras/foo/'),
            ('PUT', self.mapping.uri + 'extras/foo/'),
            ('PUT', source + 'extras/foo/'),
            ('PUT', collection + 'extras/foo/'),
            ('PUT', organization + 'extras/foo/'),
            ('PUT', self.admin.uri + 'extras/foo/'),
            ('PUT', collection + 'references/'),
            ('DELETE', collection + 'references/'),
            ('POST', collection + 'references/preview/'),
            ('POST', source + 'concepts/'),
            ('PUT', self.concept.uri),
            ('DELETE', self.concept.uri),
            ('POST', self.concept.uri + 'names/'),
            ('POST', source + 'mappings/'),
            ('DELETE', self.mapping.uri),
            ('PUT', source),
            ('POST', source + 'versions/'),
            ('POST', collection + 'versions/'),
            ('POST', organization + 'sources/'),
            ('POST', self.admin.uri + 'pins/'),
            ('POST', '/users/login/'),
            ('POST', '/concepts/$match/'),
            ('POST', '/sources/$compare/'),
            ('POST', '/feedback/'),
            ('POST', '/importers/bulk-import/'),
            ('DELETE', '/importers/bulk-import/'),
        ]
        for method, url in requests:
            for body in NOT_OBJECTS:
                with self.subTest(method=method, url=url, body=body):
                    response = self.send(method, url, json.dumps(body))

                    self.assertEqual(response.status_code, 400)
                    self.assertEqual(response.data, {'detail': 'Send a JSON object.'})

        self.concept.refresh_from_db()
        self.assertEqual(self.concept.extras, {'foo': 'bar'})
        self.assertFalse(self.concept.retired)
        self.assertEqual(self.concept.versions.count(), 1)

    def test_malformed_json_for_a_references_preview_is_a_400(self):
        response = self.send('POST', self.collection.uri + 'references/preview/', '{foo')

        self.assertEqual(response.status_code, 400)
        self.assertIn('JSON parse error', response.data['detail'])

    def test_checksums_of_a_list(self):
        for checksum_type in ('standard', 'smart'):
            with self.subTest(checksum_type=checksum_type):
                response = self.send(
                    'POST', f'/$checksum/{checksum_type}/?resource=concept', json.dumps([{'id': '1'}, {'id': '2'}]))

                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.data)

    def test_an_extra_is_set_to_any_value_it_is_sent(self):
        resources = [
            self.concept, self.mapping, self.source, self.collection, self.organization, self.admin]
        for resource in resources:
            for value in (False, 0, '', None, [], {}):
                with self.subTest(resource=resource.__class__.__name__, value=value):
                    response = self.send('PUT', resource.uri + 'extras/foo/', json.dumps({'foo': value}))

                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.data, {'foo': value})
                    resource.refresh_from_db()
                    self.assertIs(type(resource.extras['foo']), type(value))  # 0 == False
                    self.assertEqual(resource.extras['foo'], value)

    def test_an_extra_missing_from_the_body_is_a_400(self):
        resources = [
            self.concept, self.mapping, self.source, self.collection, self.organization, self.admin]
        for resource in resources:
            with self.subTest(resource=resource.__class__.__name__):
                response = self.send('PUT', resource.uri + 'extras/foo/', json.dumps({'tao': 'ching'}))

                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.data, ['Must specify foo param in body.'])
