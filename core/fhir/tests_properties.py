"""
CodeSystem.property, CodeSystem.filter and CodeSystem.concept.property in FHIR's shape, from the source version's
`properties` and `filters` and each concept's values (core.fhir.properties): the source's own declarations, then OCL's
(conceptclass, datatype, inactive and status); each value as its declared type's value[x]; FHIR's filter shape with R4's
operators; versioned with the source. OpenConceptLab/ocl_issues#2262, OpenConceptLab/ocl_online#452.
"""
from unittest.mock import Mock, patch

from django.conf import settings
from django.test import SimpleTestCase
from rest_framework.test import APIClient

from core.code_systems.serializers import CodeSystemConceptPropertySerializer, inactive_codes
from core.common.tests import OCLTestCase
from core.concepts.models import Concept
from core.concepts.tests.factories import ConceptFactory, ConceptNameFactory
from core.fhir.properties import (
    CONCEPT_PROPERTIES, as_type, code_system_filters, standard_meaning, typed_values)
from core.fhir.tests_search import source
from core.orgs.tests.factories import OrganizationFactory
from core.sources.models import Source
from core.users.tests.factories import UserProfileFactory

LOINC_PROPERTIES = [
    {'code': 'COMPONENT', 'type': 'Coding', 'description': 'First major axis: component or analyte'},
    {'code': 'STATUS', 'type': 'string', 'display': 'Status'},
    {'code': 'CLASSTYPE', 'type': 'integer'},
    {'code': 'parent', 'type': 'code'},
]
LOINC_FILTERS = [
    {'code': 'STATUS', 'value': 'ACTIVE,TRIAL,DISCOURAGED,DEPRECATED', 'operator': ['=', 'in'],
     'description': 'LOINC status'},
    {'code': 'CLASS', 'value': 'A LOINC class', 'operator': ['=', 'child-of']},
    {'code': 'LEAF', 'value': 'true or false', 'operator': ['descendent-leaf']},
]
CIEL_PROPERTIES = [
    {'code': 'concept_class', 'type': 'code', 'display': 'Class'},
    {'code': 'datatype', 'type': 'code'},
    {'code': 'is_set', 'type': 'boolean'},
    {'code': 'hi_normal', 'type': 'decimal'},
    {'code': 'units', 'type': 'string'},
]


class TypingTest(SimpleTestCase):
    def test_values_read_as_their_declared_type_or_not_at_all(self):
        cases = [
            ('boolean', True, True), ('boolean', 1, True), ('boolean', 0, False), ('boolean', 'TRUE', True),
            ('boolean', 'yes', None), ('boolean', 2, None),
            ('integer', 2, 2), ('integer', 2.0, 2), ('integer', '-12', -12), ('integer', 2.5, None),
            ('integer', True, None), ('integer', 2 ** 31, None), ('integer', 'x', None),
            ('decimal', 250.0, 250.0), ('decimal', '1.5', 1.5), ('decimal', 3, 3), ('decimal', 'NaN', None),
            ('decimal', float('inf'), None), ('decimal', False, None),
            ('string', 'mg/dL', 'mg/dL'), ('string', 2.0, '2.0'), ('string', True, 'true'), ('string', ' ', None),
            ('string', {'a': 1}, None),
            ('code', 'Numeric', 'Numeric'), ('code', 'Leaf Node', 'Leaf Node'), ('code', ' padded', None),
            ('code', 'two  spaces', None), ('code', 7, '7'),
            ('dateTime', '2026-11-29', '2026-11-29'), ('dateTime', '2026-11-29T10:00:00Z', '2026-11-29T10:00:00Z'),
            ('dateTime', '29/11/2026', None),
            ('Coding', 'HRTRATE.ATOM', {'code': 'HRTRATE.ATOM'}),
            ('Coding', {'system': 'http://loinc.org', 'code': 'LP1-1', 'display': 'Heart', 'other': 'x'},
             {'system': 'http://loinc.org', 'code': 'LP1-1', 'display': 'Heart'}),
            ('Coding', {'display': 'no code'}, None), ('Coding', ['a'], None),
        ]
        for type_, value, expected in cases:
            self.assertEqual(as_type(value, type_), expected, (type_, value))

    def test_a_list_gives_one_value_per_item_that_reads_as_the_type(self):
        self.assertEqual(typed_values('units', 'string', ['mg', {'x': 1}, 'g']), [
            {'code': 'units', 'valueString': 'mg'}, {'code': 'units', 'valueString': 'g'}])
        self.assertEqual(typed_values('n', 'dateTime', None), [])
        self.assertEqual(typed_values('n', None, 'text'), [{'code': 'n', 'valueString': 'text'}])
        self.assertEqual(typed_values('n', 'Quantity', 'text'), [])

    def test_a_standard_property_by_its_uri_whatever_its_code_or_by_its_code_without_a_uri(self):
        self.assertEqual(standard_meaning({'code': 'broader', 'uri': f'{CONCEPT_PROPERTIES}#parent'}), 'parent')
        self.assertEqual(standard_meaning({'code': 'parent'}), 'parent')
        self.assertIsNone(standard_meaning({'code': 'parent', 'uri': 'http://example.org/parent'}))
        self.assertIsNone(standard_meaning({'code': 'x', 'uri': f'{CONCEPT_PROPERTIES}#definition'}))
        self.assertIsNone(standard_meaning({'code': 'STATUS'}))

    def test_filters_in_fhir_shape_with_r4_operators(self):
        self.assertEqual(code_system_filters(LOINC_FILTERS), [
            {'code': 'STATUS', 'description': 'LOINC status', 'operator': ['=', 'in'],
             'value': 'ACTIVE,TRIAL,DISCOURAGED,DEPRECATED'},
            {'code': 'CLASS', 'operator': ['='], 'value': 'A LOINC class'}])
        self.assertEqual(code_system_filters(None), [])


def name(text, locale='en', preferred=True):
    return ConceptNameFactory.build(name=text, locale=locale, locale_preferred=preferred)


class CodeSystemPropertiesTest(OCLTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        regenstrief, ciel, plain = (OrganizationFactory(mnemonic=mnemonic) for mnemonic in ('Regenstrief', 'CIEL', 'X'))
        cls.loinc = source(regenstrief, 'LOINC', canonical_url='http://loinc.org', properties=LOINC_PROPERTIES,
                           filters=LOINC_FILTERS)
        cls.loinc_v1 = source(regenstrief, 'LOINC', '2.80', released=True, canonical_url='http://loinc.org',
                              properties=LOINC_PROPERTIES[:1], filters=[])
        cls.loinc_v2 = source(regenstrief, 'LOINC', '2.81', released=True, canonical_url='http://loinc.org',
                              properties=LOINC_PROPERTIES, filters=LOINC_FILTERS)
        heart_v1 = ConceptFactory(parent=cls.loinc, mnemonic='8867-4', names=[name('Heart rate')], extras={
            'COMPONENT': 'Heart beat', 'STATUS': 'TRIAL'}, sources=[cls.loinc_v1])
        ConceptFactory(parent=cls.loinc, mnemonic='8867-4', version='2', versioned_object=heart_v1.versioned_object,
                       names=[name('Heart rate')], sources=[cls.loinc_v2], extras={
                           'COMPONENT': {'value': 'Heart rate'}, 'STATUS': 'ACTIVE', 'CLASSTYPE': 2.0,
                           'parent': 'LP7787-7'})
        cls.ciel = source(ciel, 'CIEL', canonical_url='https://CIELterminology.org', properties=CIEL_PROPERTIES)
        cls.ciel_v1 = source(ciel, 'CIEL', 'v1', released=True, canonical_url='https://CIELterminology.org',
                             properties=CIEL_PROPERTIES)
        ConceptFactory(parent=cls.ciel, mnemonic='5089', concept_class='Finding', datatype='Numeric',
                       names=[name('Weight (kg)')], sources=[cls.ciel_v1],
                       extras={'is_set': 0, 'hi_normal': 250.0, 'units': 'kg', 'unknown': 'x'})
        ConceptFactory(parent=cls.ciel, mnemonic='1065', concept_class='Misc', datatype='N/A', retired=True,
                       names=[name('Yes')], sources=[cls.ciel_v1], extras={'is_set': 'not a boolean'})
        cls.plain = source(plain, 'plain', canonical_url='http://example.org/plain')
        cls.plain_v1 = source(plain, 'plain', 'v1', released=True, canonical_url='http://example.org/plain')
        ConceptFactory(parent=cls.plain, mnemonic='p1', concept_class='Misc', datatype='None',
                       names=[name('P one')], sources=[cls.plain_v1])

    def read(self, version):
        response = APIClient().get(f'/fhir/CodeSystem/{version.id}')
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    @staticmethod
    def concept(resource, code):
        return next(concept for concept in resource['concept'] if concept['code'] == code)

    def test_properties_and_filters_in_fhir_shape(self):
        resource = self.read(self.loinc_v2)
        self.assertEqual(resource['property'], [
            {'code': 'COMPONENT', 'description': 'First major axis: component or analyte', 'type': 'Coding'},
            {'code': 'STATUS', 'type': 'string'}, {'code': 'CLASSTYPE', 'type': 'integer'},
            {'code': 'parent', 'type': 'code'},
            {'code': 'conceptclass', 'uri': f'{settings.API_BASE_URL}/orgs/OCL/sources/Classes/concepts',
             'description': 'Standard list of concept classes.', 'type': 'string'},
            {'code': 'datatype', 'uri': f'{settings.API_BASE_URL}/orgs/OCL/sources/Datatypes/concepts',
             'description': 'Standard list of concept datatypes.', 'type': 'string'},
            {'code': 'inactive', 'uri': f'{CONCEPT_PROPERTIES}#inactive',
             'description': 'True if the concept is not considered active.', 'type': 'boolean'},
            {'code': 'status', 'uri': f'{CONCEPT_PROPERTIES}#status',
             'description': "The concept's status: active, or retired.", 'type': 'code'}])
        self.assertEqual(resource['filter'], code_system_filters(LOINC_FILTERS))
        self.assertNotIn('filters', resource)
        # parent comes from the hierarchy ($lookup), never the extras
        self.assertEqual(self.concept(resource, '8867-4')['property'], [
            {'code': 'COMPONENT', 'valueCoding': {'code': 'Heart rate'}}, {'code': 'STATUS', 'valueString': 'ACTIVE'},
            {'code': 'CLASSTYPE', 'valueInteger': 2}, {'code': 'conceptclass', 'valueString': 'Diagnosis'},
            {'code': 'datatype', 'valueString': 'None'}])

    def test_definitions_and_values_follow_the_version(self):
        resource = self.read(self.loinc_v1)
        self.assertEqual([item['code'] for item in resource['property']],
                         ['COMPONENT', 'conceptclass', 'datatype', 'inactive', 'status'])
        self.assertNotIn('filter', resource)
        self.assertEqual(self.concept(resource, '8867-4')['property'][0],
                         {'code': 'COMPONENT', 'valueCoding': {'code': 'Heart beat'}})

    def test_a_source_s_own_property_replaces_ocl_s_of_its_code_and_values_are_typed(self):
        resource = self.read(self.ciel_v1)
        self.assertEqual([item['code'] for item in resource['property']],
                         ['concept_class', 'datatype', 'is_set', 'hi_normal', 'units', 'conceptclass', 'inactive',
                          'status'])
        self.assertNotIn('filter', resource)
        self.assertEqual(self.concept(resource, '5089')['property'], [
            {'code': 'concept_class', 'valueCode': 'Finding'}, {'code': 'datatype', 'valueCode': 'Numeric'},
            {'code': 'is_set', 'valueBoolean': False}, {'code': 'hi_normal', 'valueDecimal': 250.0},
            {'code': 'units', 'valueString': 'kg'}, {'code': 'conceptclass', 'valueString': 'Finding'}])
        # a value that isn't of its type is left out; a retired concept is inactive with the status retired
        self.assertEqual(self.concept(resource, '1065')['property'], [
            {'code': 'concept_class', 'valueCode': 'Misc'}, {'code': 'datatype', 'valueCode': 'N/A'},
            {'code': 'conceptclass', 'valueString': 'Misc'}, {'code': 'inactive', 'valueBoolean': True},
            {'code': 'status', 'valueCode': 'retired'}])

    def test_a_source_without_properties_or_filters(self):
        resource = self.read(self.plain_v1)
        self.assertEqual([item['code'] for item in resource['property']],
                         ['conceptclass', 'datatype', 'inactive', 'status'])
        self.assertNotIn('filter', resource)
        self.assertEqual(self.concept(resource, 'p1')['property'], [
            {'code': 'conceptclass', 'valueString': 'Misc'}, {'code': 'datatype', 'valueString': 'None'}])


@patch('core.common.tasks.__handle_save', Mock(__name__='__handle_save'))
@patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
@patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
class CodeSystemFilterWriteTest(OCLTestCase):
    """A CodeSystem written with filter keeps it as the source's filters, and reads it back."""
    def test_a_written_filter_is_the_source_s_and_reads_back(self):
        user = UserProfileFactory()
        client = APIClient(HTTP_AUTHORIZATION='Token ' + user.get_token())
        filters = [{'code': 'STATUS', 'operator': ['='], 'value': 'ACTIVE or not', 'description': 'Status'}]
        response = client.post(f'/users/{user.mnemonic}/CodeSystem/', {
            'resourceType': 'CodeSystem', 'id': 'codes', 'url': 'http://example.org/codes', 'version': '1',
            'name': 'codes', 'status': 'active', 'content': 'complete', 'filter': filters,
            'concept': [{'code': 'a', 'display': 'A'}]}, format='json')

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(Source.objects.get(mnemonic='codes', version='HEAD', user=user).filters, filters)
        self.assertEqual(client.get(f'/users/{user.mnemonic}/CodeSystem/codes/').data['filter'], filters)
        response = client.post(f'/users/{user.mnemonic}/CodeSystem/', {
            'resourceType': 'CodeSystem', 'id': 'other', 'url': 'http://example.org/other', 'version': '1',
            'name': 'other', 'status': 'active', 'content': 'complete', 'filter': {'code': 'x'}}, format='json')
        self.assertEqual(response.status_code, 400)

    def test_a_read_written_back_keeps_what_r4_cannot_show(self):
        """The operators R4 has no code for, filters with only those, and a datatype read as a code."""
        user = UserProfileFactory()
        client = APIClient(HTTP_AUTHORIZATION='Token ' + user.get_token())
        path = f'/users/{user.mnemonic}/CodeSystem/'
        response = client.post(path, {
            'resourceType': 'CodeSystem', 'id': 'codes', 'url': 'http://example.org/codes', 'version': '1',
            'name': 'codes', 'status': 'active', 'content': 'complete',
            'concept': [{'code': 'a', 'display': 'A', 'property': [{'code': 'datatype', 'valueString': 'Numeric'}]}]},
            format='json')
        self.assertEqual(response.status_code, 201, response.data)
        head = Source.objects.get(mnemonic='codes', version='HEAD', user=user)
        native = [{'code': 'STATUS', 'operator': ['=', 'child-of'], 'value': 'any status'},
                  {'code': 'LEAF', 'operator': ['descendent-leaf'], 'value': 'true or false'}]
        Source.objects.filter(mnemonic='codes', user=user).update(
            filters=native, properties=[{'code': 'datatype', 'type': 'code'}])
        # HEAD has an operator the release hasn't: the write keeps HEAD's
        head_filters = [{**native[0], 'operator': ['=', 'child-of', 'descendent-leaf']}, native[1]]
        Source.objects.filter(id=head.id).update(filters=head_filters)
        read = client.get(f'{path}codes/').data
        self.assertEqual(read['filter'], [{'code': 'STATUS', 'operator': ['='], 'value': 'any status'}])
        self.assertEqual(read['concept'][0]['property'], [{'code': 'datatype', 'valueCode': 'Numeric'},
                                                          {'code': 'conceptclass', 'valueString': 'Misc'}])
        response = client.put(f'{path}codes/', {**read, 'version': '2', 'title': 'Codes'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        head.refresh_from_db()
        self.assertEqual(head.filters, head_filters)
        self.assertEqual(set(head.concepts.filter(mnemonic='a').values_list('datatype', flat=True)), {'Numeric'})

    def test_inactive_under_the_code_systems_own_code_reads_and_writes_back(self):
        """A code system that declares the standard inactive property under its own code: a read gives a retired
        concept's value under that code, and writing the read back keeps the concept retired."""
        user = UserProfileFactory()
        client = APIClient(HTTP_AUTHORIZATION='Token ' + user.get_token())
        path = f'/users/{user.mnemonic}/CodeSystem/'
        response = client.post(path, {
            'resourceType': 'CodeSystem', 'id': 'codes', 'url': 'http://example.org/codes', 'version': '1',
            'name': 'codes', 'status': 'active', 'content': 'complete', 'concept': [{'code': 'a', 'display': 'A'}]},
            format='json')
        self.assertEqual(response.status_code, 201, response.data)
        Source.objects.filter(mnemonic='codes', user=user).update(properties=[
            {'code': 'retirement', 'uri': 'http://hl7.org/fhir/concept-properties#inactive', 'type': 'boolean'}])
        Concept.objects.filter(parent__mnemonic='codes', mnemonic='a').update(retired=True)
        read = client.get(f'{path}codes/').data
        self.assertIn({'code': 'retirement', 'valueBoolean': True}, read['concept'][0]['property'])
        response = client.put(f'{path}codes/', {**read, 'version': '2'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        latest = Concept.objects.filter(parent__mnemonic='codes', mnemonic='a', is_latest_version=True)
        self.assertEqual(list(latest.values_list('retired', flat=True)), [True])

    def test_a_malformed_property_declaration_is_no_alias(self):
        self.assertEqual(inactive_codes([{'code': 'retirement', 'uri': True}, {'code': 7}, 'x', {'uri': 'u'}]),
                         {'inactive'})
        self.assertEqual(inactive_codes(None), {'inactive'})

    def test_a_datatype_read_as_a_coding_writes_back(self):
        """A code system that declares datatype as a Coding."""
        serializer = CodeSystemConceptPropertySerializer()
        self.assertEqual(serializer.to_internal_value([
            {'code': 'datatype', 'valueCoding': {'code': 'Numeric'}}, {'code': 'conceptclass', 'valueCode': 'Test'}]),
            {'datatype': 'Numeric', 'concept_class': 'Test'})
