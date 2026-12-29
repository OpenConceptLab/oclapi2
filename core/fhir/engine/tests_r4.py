"""
Tests for writing the engine's R5-shaped answers as R4 (core.fhir.engine.r4): each R5 element as the IG's
cross-version extension, as the IG's test runner reads it back.
"""
import copy
import unittest

from core.fhir.engine.r4 import (
    EXT_ADDITIONAL_USE, EXT_CONTAINS_PROPERTY, EXT_EXPANSION_PROPERTY, value_set_r4)
from core.fhir.engine.resources import EXT_COMPOSE_PROPERTY, EXT_FILTER_OP, EXT_VERSION_ALGORITHM, r5_shaped

SYSTEM = 'http://hl7.org/fhir/test/CodeSystem/simple'
UNCLOSED = {'url': 'http://hl7.org/fhir/StructureDefinition/valueset-unclosed', 'valueBoolean': True}
EXPANDED = {
    'resourceType': 'ValueSet', 'url': 'http://hl7.org/fhir/test/ValueSet/simple-all', 'status': 'active',
    'versionAlgorithmString': 'semver',
    'compose': {'property': ['prop'], 'include': [{'system': SYSTEM, 'filter': [
        {'property': 'concept', 'op': 'child-of', 'value': 'code2'},
        {'property': 'concept', 'op': 'is-a', 'value': 'code2'}]}]},
    'expansion': {
        'extension': [UNCLOSED],
        'identifier': 'urn:uuid:1', 'timestamp': '2026-11-28T00:00:00.000Z', 'total': 2,
        'parameter': [{'name': 'used-codesystem', 'valueUri': f'{SYSTEM}|0.1.0'}],
        'property': [{'code': 'status', 'uri': 'http://hl7.org/fhir/concept-properties#status'}, {'code': 'local'}],
        'contains': [{
            'system': SYSTEM, 'code': 'code2', 'display': 'Display 2',
            'designation': [{'value': 'Second', 'additionalUse': [{'system': 'http://example.org', 'code': 'x'}]}],
            'property': [{'code': 'status', 'valueCode': 'retired'}],
            'contains': [{'system': SYSTEM, 'code': 'code2a', 'property': [{'code': 'local', 'valueBoolean': True}]}],
        }],
    },
}


class ValueSetR4Test(unittest.TestCase):
    def setUp(self):
        self.written = value_set_r4(EXPANDED)

    def test_expansion_property(self):
        expansion = self.written['expansion']
        self.assertNotIn('property', expansion)
        self.assertEqual(expansion['extension'], [UNCLOSED, {'url': EXT_EXPANSION_PROPERTY, 'extension': [
            {'url': 'code', 'valueCode': 'status'},
            {'url': 'uri', 'valueUri': 'http://hl7.org/fhir/concept-properties#status'}]},
            {'url': EXT_EXPANSION_PROPERTY, 'extension': [{'url': 'code', 'valueCode': 'local'}]}])
        self.assertEqual(expansion['parameter'], EXPANDED['expansion']['parameter'])
        self.assertEqual(expansion['total'], 2)

    def test_contains_property_however_deep(self):
        code2 = self.written['expansion']['contains'][0]
        self.assertNotIn('property', code2)
        self.assertEqual(code2['extension'], [{'url': EXT_CONTAINS_PROPERTY, 'extension': [
            {'url': 'code', 'valueCode': 'status'}, {'url': 'value', 'valueCode': 'retired'}]}])
        self.assertEqual(code2['contains'][0]['extension'], [{'url': EXT_CONTAINS_PROPERTY, 'extension': [
            {'url': 'code', 'valueCode': 'local'}, {'url': 'value', 'valueBoolean': True}]}])
        self.assertEqual(code2['designation'], [{'value': 'Second', 'extension': [
            {'url': EXT_ADDITIONAL_USE, 'valueCoding': {'system': 'http://example.org', 'code': 'x'}}]}])

    def test_compose(self):
        compose = self.written['compose']
        self.assertNotIn('property', compose)
        self.assertEqual(compose['extension'], [{'url': EXT_COMPOSE_PROPERTY, 'valueCode': 'prop'}])
        child_of, is_a = compose['include'][0]['filter']
        self.assertEqual(child_of, {'property': 'concept', 'value': 'code2', '_op': {'extension': [
            {'url': EXT_FILTER_OP, 'valueCode': 'child-of'}]}})
        self.assertEqual(is_a, {'property': 'concept', 'op': 'is-a', 'value': 'code2'})

    def test_version_algorithm(self):
        self.assertNotIn('versionAlgorithmString', self.written)
        self.assertEqual(self.written['extension'], [{'url': EXT_VERSION_ALGORITHM, 'valueString': 'semver'}])

    def test_the_answer_is_not_changed(self):
        before = copy.deepcopy(EXPANDED)
        value_set_r4(EXPANDED)
        self.assertEqual(EXPANDED, before)

    def test_read_back_as_r5(self):
        """What the engine reads as R5 (resources.r5_shaped) is what it wrote."""
        read = r5_shaped(self.written)
        self.assertEqual(read['compose'], EXPANDED['compose'])
        self.assertEqual(read['versionAlgorithmString'], 'semver')

    def test_a_value_set_without_r5_elements_is_unchanged(self):
        plain = {'resourceType': 'ValueSet', 'status': 'active', 'expansion': {
            'identifier': 'urn:uuid:2', 'timestamp': '2026-11-28T00:00:00.000Z',
            'contains': [{'system': SYSTEM, 'code': 'code1'}]}}
        self.assertEqual(value_set_r4(plain), plain)


class NestedTest(unittest.TestCase):
    """What R5 adds to a listed code's designations, or to a contained value set, is written in R4 too"""

    def test_a_listed_code_s_designation_and_a_contained_value_set(self):
        use = {'system': 'http://example.org/uses', 'code': 'short'}
        written = value_set_r4({'resourceType': 'ValueSet', 'contained': [
            {'resourceType': 'ValueSet', 'versionAlgorithmString': 'semver'}, {'resourceType': 'CodeSystem'}],
            'compose': {'include': [{'system': 'http://example.org/cs', 'concept': [
                {'code': 'a', 'designation': [{'value': 'A', 'additionalUse': [use]}]}, {'code': 'b'}]}]}})
        listed = written['compose']['include'][0]['concept']
        self.assertNotIn('additionalUse', listed[0]['designation'][0])
        self.assertEqual([item['valueCoding'] for item in listed[0]['designation'][0]['extension']], [use])
        self.assertEqual(listed[1], {'code': 'b'})
        contained, other = written['contained']
        self.assertNotIn('versionAlgorithmString', contained)
        self.assertEqual([item['valueString'] for item in contained['extension']], ['semver'])
        self.assertEqual(other, {'resourceType': 'CodeSystem'})


if __name__ == '__main__':
    unittest.main()
