"""
Tests for CodeSystem $subsumes on code systems a request carries (core.fhir.engine.subsumes), from the HL7
Terminology Ecosystem IG's simple-cases and tho subsumption cases (hl7.fhir.uv.tx-ecosystem 1.11.0), over small
fixtures written from its CC0 test resources.
"""
import copy
import unittest

from core.fhir.engine import subsumes
from core.fhir.engine.ig_fixtures import (
    act_class_part, simple_full, engine_context)
from core.fhir.engine.outcome import Issue
from core.fhir.parameters import FhirParameters

SIMPLE_URL = 'http://hl7.org/fhir/test/CodeSystem/simple'
ACT_CLASS = 'http://hl7.org/fhir/tests/CodeSystem/act-class'


def outcome(url, code_a, code_b, resources=(simple_full(), act_class_part())):
    parameters = FhirParameters([('tx-resource', copy.deepcopy(resource)) for resource in resources] + [
        ('system', url), ('codeA', code_a), ('codeB', code_b)])
    context = engine_context(parameters)
    provider = subsumes.code_system(context, url, None)
    return subsumes.outcome(context, provider, (code_a, 'codeA'), (code_b, 'codeB'))


class NestedHierarchyTest(unittest.TestCase):
    def test_outcomes(self):
        for code_a, code_b, expected in (
                ('code2', 'code2a', 'subsumes'), ('code2a', 'code2', 'subsumed-by'),
                ('code2a', 'code2a', 'equivalent'), ('code2', 'code2aI', 'subsumes'),
                ('code2aI', 'code2aII', 'not-subsumed'), ('code1', 'code3', 'not-subsumed'),
                ('code1', 'code2a', 'not-subsumed')):
            with self.subTest(a=code_a, b=code_b):
                self.assertEqual(outcome(SIMPLE_URL, code_a, code_b), expected)

    def test_an_unknown_code_names_the_code_the_code_system_and_the_input(self):
        with self.assertRaises(Issue) as raised:
            outcome(SIMPLE_URL, 'code9', 'code2')
        issue = raised.exception
        self.assertEqual((issue.status, issue.code, issue.tx_issue_type), (404, 'code-invalid', 'invalid-code'))
        self.assertEqual(issue.message_id, 'Unknown_Code_in_Version')
        self.assertIn('code9', issue.message)
        self.assertIn(SIMPLE_URL, issue.message)
        self.assertEqual(issue.expression, ['codeA'])


class PropertyHierarchyTest(unittest.TestCase):
    def test_outcomes(self):
        for code_a, code_b, expected in (
                ('_ActClassRecordOrganizer', 'COMPOSITION', 'subsumes'),
                ('COMPOSITION', '_ActClassRecordOrganizer', 'subsumed-by'),
                ('ACT', 'CDALVLONE', 'subsumes'), ('CDALVLONE', 'ACT', 'subsumed-by'), ('DOC', 'DOC', 'equivalent'),
                ('COMPOSITION', 'FOLDER', 'not-subsumed'), ('_ActClassContainer', 'COMPOSITION', 'not-subsumed'),
                ('_ActClassContainer', 'ENTRY', 'subsumes'), ('_ActContainer', 'ENTRY', 'subsumes'),
                ('_ActClassContainer', '_ActContainer', 'not-subsumed')):
            with self.subTest(a=code_a, b=code_b):
                self.assertEqual(outcome(ACT_CLASS, code_a, code_b), expected)

    def test_an_unknown_code_without_a_version(self):
        with self.assertRaises(Issue) as raised:
            outcome(ACT_CLASS, 'ACT', 'code9')
        self.assertEqual(raised.exception.message_id, 'Unknown_Code_in')
        self.assertEqual(raised.exception.expression, ['codeB'])


class CodeSystemTest(unittest.TestCase):
    def test_a_code_system_nobody_carries_is_left_to_the_stored_path(self):
        parameters = FhirParameters([('tx-resource', simple_full()), ('system', 'http://example.org/cs')])
        self.assertIsNone(subsumes.code_system(engine_context(parameters), 'http://example.org/cs', None))

    def test_a_version_the_carried_code_system_lacks_is_an_error(self):
        parameters = FhirParameters([('tx-resource', simple_full()), ('system', SIMPLE_URL)])
        with self.assertRaises(Issue):
            subsumes.code_system(engine_context(parameters), SIMPLE_URL, '9.9.9')

    def test_a_code_system_without_its_concepts_is_refused(self):
        not_present = {**simple_full(), 'content': 'not-present'}
        not_present.pop('concept')
        parameters = FhirParameters([('tx-resource', not_present), ('system', SIMPLE_URL)])
        with self.assertRaises(Issue):
            subsumes.code_system(engine_context(parameters), SIMPLE_URL, None)


class SupplementTest(unittest.TestCase):
    def test_a_global_supplement_of_the_code_system_is_refused(self):
        supplement = {'resourceType': 'CodeSystem', 'url': 'http://example.org/CodeSystem/simple-de', 'version': '1',
                      'status': 'active', 'content': 'supplement', 'supplements': SIMPLE_URL,
                      'extension': [{'url': 'http://hl7.org/fhir/StructureDefinition/codesystem-supplement-global',
                                     'valueBoolean': True}],
                      'concept': [{'code': 'code1', 'designation': [{'language': 'de', 'value': 'Eins'}]}]}
        with self.assertRaises(Issue) as raised:
            outcome(SIMPLE_URL, 'code2', 'code2a', (simple_full(), supplement))
        self.assertEqual(raised.exception.code, 'not-supported')
