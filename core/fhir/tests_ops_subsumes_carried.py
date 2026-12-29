"""
CodeSystem $subsumes on code systems a request carries (core.fhir.ops.subsumes: loaded in the request's workspace and
read through their loaded rows, as a stored code system's are), from the HL7 Terminology Ecosystem IG's simple-cases
and tho subsumption cases (hl7.fhir.uv.tx-ecosystem 1.11.0), over small fixtures written from its CC0 test resources.
"""
import copy
import time
from unittest.mock import patch

from django.test import override_settings

from core.common.tests import OCLTestCase
from core.fhir.engine import operations
from core.fhir.engine.ig_fixtures import act_class_part, simple_full
from core.fhir.engine.operations import EngineError
from core.fhir.ops import subsumes
from core.fhir.outcomes import NotFoundError
from core.fhir.parameters import FhirParameters
from core.fhir.resolve import FhirResolver

SIMPLE_URL = 'http://hl7.org/fhir/test/CodeSystem/simple'
ACT_CLASS = 'http://hl7.org/fhir/tests/CodeSystem/act-class'


def outcome(url, code_a, code_b, resources=(simple_full(), act_class_part()), version=None):
    parameters = FhirParameters([('tx-resource', copy.deepcopy(resource)) for resource in resources] + [
        ('system', url), ('codeA', code_a), ('codeB', code_b), *([('version', version)] if version else [])])
    return subsumes.subsumes(parameters, FhirResolver({}, None))['outcome']


class CarriedTestCase(OCLTestCase):
    def refusal(self, *args, **kwargs):
        """The engine's issue refusing the request"""
        with self.assertRaises(EngineError) as raised:
            outcome(*args, **kwargs)
        return raised.exception.issue


class NestedHierarchyTest(CarriedTestCase):
    def test_outcomes(self):
        for code_a, code_b, expected in (
                ('code2', 'code2a', 'subsumes'), ('code2a', 'code2', 'subsumed-by'),
                ('code2a', 'code2a', 'equivalent'), ('code2', 'code2aI', 'subsumes'),
                ('code2aI', 'code2aII', 'not-subsumed'), ('code1', 'code3', 'not-subsumed'),
                ('code1', 'code2a', 'not-subsumed')):
            with self.subTest(a=code_a, b=code_b):
                self.assertEqual(outcome(SIMPLE_URL, code_a, code_b), expected)

    def test_an_unknown_code_names_the_code_the_code_system_and_the_input(self):
        issue = self.refusal(SIMPLE_URL, 'code9', 'code2')
        self.assertEqual((issue.status, issue.code, issue.tx_issue_type), (404, 'code-invalid', 'invalid-code'))
        self.assertEqual(issue.message_id, 'Unknown_Code_in_Version')
        self.assertIn('code9', issue.message)
        self.assertIn(SIMPLE_URL, issue.message)
        self.assertEqual(issue.expression, ['codeA'])


class PropertyHierarchyTest(CarriedTestCase):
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
        issue = self.refusal(ACT_CLASS, 'ACT', 'code9')
        self.assertEqual(issue.message_id, 'Unknown_Code_in')
        self.assertEqual(issue.expression, ['codeB'])


class CodeSystemTest(CarriedTestCase):
    def test_a_code_system_nobody_carries_is_left_to_the_stored_path(self):
        with self.assertRaises(NotFoundError):  # which knows none either
            outcome('http://example.org/cs', 'code1', 'code2', (simple_full(),))

    def test_a_version_the_carried_code_system_lacks_is_an_error(self):
        issue = self.refusal(SIMPLE_URL, 'code1', 'code2', (simple_full(),), version='9.9.9')
        self.assertEqual(issue.tx_issue_type, 'not-found')

    def test_a_code_system_without_its_concepts_is_refused(self):
        not_present = {**simple_full(), 'content': 'not-present'}
        not_present.pop('concept')
        self.assertEqual(self.refusal(SIMPLE_URL, 'code1', 'code2', (not_present,)).code, 'business-rule')

    def test_the_outcome_is_read_from_the_loaded_rows(self):
        """The hierarchy $subsumes walks is the loaded code system's, as $cascade reads OCL's (not the resource's)"""
        with patch('core.fhir.engine.codesystem.InMemoryCodeSystem.subsumes', side_effect=AssertionError):
            self.assertEqual(outcome(SIMPLE_URL, 'code2', 'code2aI'), 'subsumes')


class LiteralCodesTest(CarriedTestCase):
    def test_a_code_and_its_percent_encoded_spelling_are_two_codes(self):
        twins = {'resourceType': 'CodeSystem', 'url': 'http://example.org/fhir/CodeSystem/twins', 'version': '1',
                 'status': 'active', 'content': 'complete', 'caseSensitive': True, 'concept': [
                     {'code': 'A%2FB'}, {'code': 'A/B'}]}
        self.assertEqual(outcome(twins['url'], 'A/B', 'A%2FB', (twins,)), 'not-subsumed')
        self.assertEqual(outcome(twins['url'], 'A/B', 'A/B', (twins,)), 'equivalent')


class CaseTest(CarriedTestCase):
    def test_a_code_system_that_is_not_case_sensitive_folds_case_as_unicode_does(self):
        street = {'resourceType': 'CodeSystem', 'url': 'http://example.org/fhir/CodeSystem/street', 'version': '1',
                  'status': 'active', 'content': 'complete', 'caseSensitive': False, 'concept': [{'code': 'Straße'}]}
        self.assertEqual(outcome(street['url'], 'Straße', 'STRASSE', (street,)), 'equivalent')


class SupplementTest(CarriedTestCase):
    def test_a_global_supplement_of_the_code_system_is_refused(self):
        supplement = {'resourceType': 'CodeSystem', 'url': 'http://example.org/CodeSystem/simple-de', 'version': '1',
                      'status': 'active', 'content': 'supplement', 'supplements': SIMPLE_URL,
                      'extension': [{'url': 'http://hl7.org/fhir/StructureDefinition/codesystem-supplement-global',
                                     'valueBoolean': True}],
                      'concept': [{'code': 'code1', 'designation': [{'language': 'de', 'value': 'Eins'}]}]}
        self.assertEqual(self.refusal(SIMPLE_URL, 'code2', 'code2a', (simple_full(), supplement)).code, 'not-supported')


class ClockTest(CarriedTestCase):
    def test_a_carried_code_system_is_loaded_and_walked_in_the_engine_s_time_not_a_search_s(self):
        with patch.object(subsumes, 'within_search_timeout', wraps=subsumes.within_search_timeout) as searched, \
                patch.object(subsumes, 'stored_outcome', side_effect=AssertionError('the stored path')), \
                patch.object(operations, 'within_search_timeout', wraps=operations.within_search_timeout) as timed:
            self.assertEqual(outcome(SIMPLE_URL, 'code2', 'code2a'), 'subsumes')
        self.assertEqual(searched.call_count, 1)  # deciding which path answers, which may ask what OCL stores
        (call,) = timed.call_args_list
        self.assertGreater(call.kwargs['deadline'], time.monotonic())
        self.assertEqual((call.kwargs['margin'], call.kwargs['parallel_hash']),
                         (operations.STATEMENT_TIMEOUT_MARGIN, False))

    def test_out_of_time_is_too_costly(self):
        with override_settings(FHIR_TX_TIME_LIMIT_MS=-1):
            self.assertEqual(self.refusal(SIMPLE_URL, 'code2', 'code2a').tx_issue_type, 'too-costly')
