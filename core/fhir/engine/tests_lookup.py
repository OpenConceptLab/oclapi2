"""
Tests for CodeSystem $lookup on code systems a request carries (core.fhir.engine.lookup: loaded in the request's
workspace, found in its loaded rows), from the HL7 Terminology
Ecosystem IG's simple-cases and parameters lookup cases (hl7.fhir.uv.tx-ecosystem 1.11.0), over small fixtures
written from its CC0 test resources.
"""
import copy

from core.common.tests import OCLTestCase
from core.fhir.engine import lookup
from core.fhir.engine.ig_fixtures import (
    extensions_cs, simple_full, engine_context)
from core.fhir.engine.outcome import Issue
from core.fhir.parameters import FhirParameters

SIMPLE_URL = 'http://hl7.org/fhir/test/CodeSystem/simple'
OLDE_ENGLISH = {'system': 'http://hl7.org/fhir/test/CodeSystem/designations', 'code': 'olde-english'}


def run(inputs, resources=(simple_full(), extensions_cs())):
    parameters = FhirParameters([('tx-resource', copy.deepcopy(resource)) for resource in resources] + list(inputs))
    return lookup.lookup(parameters, engine_context(parameters))


def single(answer, name):
    found = [item for item in answer if item['name'] == name]
    return next(value for key, value in found[0].items() if key != 'name') if found else None


def properties(answer):
    """The property parameters as (code, value) pairs."""
    found = []
    for item in answer:
        if item['name'] == 'property':
            parts = {part['name']: next(v for k, v in part.items() if k != 'name') for part in item['part']}
            found.append((parts['code'], parts['value']))
    return sorted(found, key=str)


def designations(answer):
    return [{part['name']: next(v for k, v in part.items() if k != 'name') for part in item['part']}
            for item in answer if item['name'] == 'designation']


class EverythingTest(OCLTestCase):
    def test_every_property_of_a_child(self):
        answer = run([('system', SIMPLE_URL), ('code', 'code2a'), ('property', '*')])
        self.assertEqual(single(answer, 'display'), 'Display 2a')
        self.assertEqual(single(answer, 'name'), 'SimpleTestCodeSystem')
        self.assertEqual(single(answer, 'version'), '0.1.0')
        self.assertEqual(single(answer, 'code'), 'code2a')
        self.assertEqual(single(answer, 'system'), SIMPLE_URL)
        self.assertIs(single(answer, 'abstract'), False)
        self.assertEqual(single(answer, 'definition'), 'My first second level code')
        self.assertEqual(properties(answer), sorted([
            ('child', 'code2aI'), ('child', 'code2aII'), ('inactive', False), ('notSelectable', False),
            ('parent', 'code2'), ('prop', 'new')], key=str))
        self.assertIn({'use': OLDE_ENGLISH, 'value': "mine own first code yond's issue of the second code"},
                      designations(answer))

    def test_every_property_of_an_inactive_abstract_parent(self):
        answer = run([('system', SIMPLE_URL), ('code', 'code2'), ('property', '*')])
        self.assertIs(single(answer, 'abstract'), True)
        self.assertEqual(properties(answer), sorted([
            ('child', 'code2a'), ('child', 'code2b'), ('inactive', True), ('notSelectable', True), ('prop', 'new'),
            ('status', 'retired')], key=str))


class AskedTest(OCLTestCase):
    def test_a_property_asked_for_and_an_unknown_one(self):
        answer = run([('system', SIMPLE_URL), ('code', 'code1'), ('property', 'prop'),
                      ('property', 'x-unknown-property')])
        self.assertEqual(properties(answer), [('prop', 'old')])
        self.assertEqual(sorted(item['name'] for item in answer),
                         ['code', 'display', 'name', 'property', 'system', 'version'])

    def test_only_an_unknown_property(self):
        answer = run([('system', SIMPLE_URL), ('code', 'code1'), ('property', 'x-unknown-property')])
        self.assertEqual(sorted(item['name'] for item in answer), ['code', 'display', 'name', 'system', 'version'])

    def test_an_abstract_code_says_so_whatever_was_asked(self):
        answer = run([('system', SIMPLE_URL), ('code', 'code2'), ('property', 'definition')])
        self.assertIs(single(answer, 'abstract'), True)
        self.assertEqual(properties(answer), [('notSelectable', True)])
        self.assertEqual(single(answer, 'definition'), 'My second code, with children')

    def test_a_language_the_code_system_has_nothing_in_is_a_warning(self):
        answer = run([('system', SIMPLE_URL), ('code', 'code2'), ('property', 'definition'),
                      ('displayLanguage', 'zxx')])
        self.assertEqual(single(answer, 'display'), 'Display 2')
        self.assertIn('zxx', single(answer, 'warning'))


class DefaultsTest(OCLTestCase):
    def test_with_no_property_asked_the_definition_designations_and_inactive(self):
        answer = run([('system', 'http://hl7.org/fhir/test/CodeSystem/extensions'), ('code', 'code1')])
        self.assertEqual(single(answer, 'definition'), 'My first code')
        self.assertIsNone(single(answer, 'version'))
        self.assertIsNone(single(answer, 'abstract'))
        self.assertEqual(properties(answer), [('inactive', False)])
        found = designations(answer)
        self.assertIn({'language': 'de', 'value': 'Mein erster Code'}, found)
        self.assertIn('Display 1', [item['value'] for item in found if item.get('language') == 'en'])


class ErrorsTest(OCLTestCase):
    def test_an_unknown_code_is_not_found(self):
        with self.assertRaises(Issue) as raised:
            run([('system', SIMPLE_URL), ('code', 'code9')])
        self.assertEqual(raised.exception.status, 404)
        self.assertIn('code9', raised.exception.message)

    def test_no_code_or_no_system_is_a_bad_request(self):
        for inputs in ([('system', SIMPLE_URL)], [('code', 'code1')]):
            with self.subTest(inputs=inputs), self.assertRaises(Issue) as raised:
                run(inputs)
            self.assertEqual(raised.exception.status, 400)

    def test_a_coding(self):
        answer = run([('coding', {'system': SIMPLE_URL, 'code': 'code3'})])
        self.assertEqual(single(answer, 'display'), 'Display 3')


class AliasTest(OCLTestCase):
    def test_a_standard_property_asked_for_by_the_code_the_code_system_declares_it_under(self):
        system = simple_full()
        for item in system['property']:
            if item['code'] == 'status':
                item['code'] = 'lifecycle'
        for concept in system['concept']:
            for value in concept.get('property', []):
                if value['code'] == 'status':
                    value['code'] = 'lifecycle'
        answer = run([('system', SIMPLE_URL), ('code', 'code2'), ('property', 'lifecycle')], (system,))
        self.assertEqual(properties(answer), [('notSelectable', True), ('status', 'retired')])


class LiteralCodesTest(OCLTestCase):
    def test_a_code_and_its_percent_encoded_spelling_are_two_codes(self):
        twins = {'resourceType': 'CodeSystem', 'url': 'http://example.org/fhir/CodeSystem/twins', 'version': '1',
                 'status': 'active', 'content': 'complete', 'caseSensitive': True, 'concept': [
                     {'code': 'A%2FB', 'display': 'Encoded'}, {'code': 'A/B', 'display': 'Slash'}]}
        for code, display in (('A/B', 'Slash'), ('A%2FB', 'Encoded')):
            with self.subTest(code):
                answer = run([('system', twins['url']), ('code', code)], [twins])
                self.assertEqual(single(answer, 'display'), display)

    def test_case_folded_as_unicode_folds_it(self):
        street = {'resourceType': 'CodeSystem', 'url': 'http://example.org/fhir/CodeSystem/street', 'version': '1',
                  'status': 'active', 'content': 'complete', 'caseSensitive': False,
                  'concept': [{'code': 'Straße', 'display': 'Street'}]}
        self.assertEqual(single(run([('system', street['url']), ('code', 'STRASSE')], [street]), 'display'), 'Street')

    def test_a_case_the_resource_does_not_fold_to_is_unknown(self):
        """Only the code system's own matching of case counts (dotless i is no i), never a database comparison"""
        dotless = {'resourceType': 'CodeSystem', 'url': 'http://example.org/fhir/CodeSystem/dotless', 'version': '1',
                   'status': 'active', 'content': 'complete', 'caseSensitive': False, 'concept': [{'code': 'ı'}]}
        with self.assertRaises(Issue) as raised:
            run([('system', dotless['url']), ('code', 'i')], [dotless])
        self.assertEqual(raised.exception.status, 404)
