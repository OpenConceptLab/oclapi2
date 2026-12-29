"""
Tests for which FHIR requests are the engine's, and what an engine operation is run with (core.fhir.engine.operations).
"""
import time
import unittest

from django.test import override_settings

from core.common.tests import OCLTestCase
from core.fhir import outcomes
from core.fhir.constants import FHIR_WORKSPACE_TOGGLE
from core.fhir.engine import messages, operations
from core.fhir.engine.context import GLOBAL_SUPPLEMENT, StoredRepository
from core.fhir.engine.ig_fixtures import NothingStored
from core.fhir.parameters import FhirParameters
from core.fhir.resolve import UnresolvedError
from core.toggles.models import Toggle

CARRIED = 'http://example.org/fhir/CodeSystem/carried'
STORED = 'http://example.org/fhir/CodeSystem/stored'
CODE_SYSTEM = {'resourceType': 'CodeSystem', 'url': CARRIED, 'status': 'active', 'content': 'complete'}


class StoredUrls:  # pylint: disable=too-few-public-methods
    """A resolver of a caller shown these canonicals only."""

    def __init__(self, *urls):
        self.urls = urls

    def resolve(self, resource_type, url, version=None):
        if url not in self.urls:
            raise UnresolvedError(resource_type, url, version, None)
        return url


def inputs(*items, headers=None):
    return FhirParameters(list(items), headers)


class TakesTest(unittest.TestCase):
    """The one rule for every operation: a request that carries resources, unless all it names is stored content"""

    def takes(self, *items, targets=(), inline=None):
        return operations.takes(inputs(*items), StoredUrls(STORED), 'CodeSystem', targets, inline)

    def test_a_request_that_carries_nothing_is_the_stored_path_s(self):
        self.assertFalse(self.takes(targets=[CARRIED]))
        self.assertFalse(self.takes(('codeSystem', 'text'), targets=[CARRIED]))

    def test_a_target_the_request_carries_or_nobody_stores_is_the_engine_s(self):
        carried = ('tx-resource', CODE_SYSTEM)
        self.assertTrue(self.takes(carried, targets=[f'{CARRIED}|1.0']))
        self.assertTrue(self.takes(carried, targets=['http://example.org/none']))
        self.assertTrue(self.takes(('tx-resource', dict(CODE_SYSTEM, url=STORED)), targets=[f'{STORED}|v1']))
        self.assertTrue(self.takes(carried, targets=[None, '', 7]))  # nothing named: the engine says what's missing
        self.assertTrue(self.takes(('codeSystem', CODE_SYSTEM), targets=[STORED], inline='codeSystem'))

    def test_a_target_ocl_stores_is_the_stored_path_s_whatever_else_is_carried(self):
        self.assertFalse(self.takes(('tx-resource', CODE_SYSTEM), targets=[f'{STORED}|v1']))
        container = {'resourceType': 'ValueSet', 'contained': [dict(CODE_SYSTEM, url=STORED)]}
        self.assertFalse(self.takes(('tx-resource', container), targets=[STORED]))  # found only from its container


class RequestInputsTest(unittest.TestCase):
    def test_the_code_systems_a_request_names(self):
        coding = {'system': STORED, 'code': 'a'}
        self.assertEqual(operations.coding_systems(inputs(('system', CARRIED), ('coding', coding))), [CARRIED, STORED])
        self.assertEqual(operations.coding_systems(inputs(('coding', f'{STORED}|a'), ('codeableConcept', {
            'coding': [coding, 'text']}))), [None, STORED, STORED, None])
        self.assertEqual(operations.coding_systems(inputs(('coding', 'a'), ('codeableConcept', {'coding': 'text'}))),
                         [None, None])

    def test_every_resource_carried_however_deep(self):
        inner = {'resourceType': 'CodeSystem', 'id': 'inner'}
        outer = {'resourceType': 'ValueSet', 'contained': [{'resourceType': 'ValueSet', 'contained': [inner]}, 'text']}
        found = list(operations.carried_resources(inputs(
            ('tx-resource', outer), ('valueSet', {'resourceType': 'ValueSet', 'contained': 'text'}), ('url', 'x'))))
        self.assertEqual(len(found), 4)
        self.assertIn(inner, found)

    def test_a_supplement_the_stored_path_would_ignore_is_refused(self):
        operations.refuse_supplements_on_stored(inputs(('tx-resource', CODE_SYSTEM)))
        supplement = dict(CODE_SYSTEM, content='supplement', supplements=STORED, extension=[
            {'url': GLOBAL_SUPPLEMENT, 'valueBoolean': True}])
        for item, expression in ((('useSupplement', CARRIED), 'useSupplement'),
                                 (('tx-resource', supplement), 'tx-resource')):
            with self.subTest(expression), self.assertRaises(outcomes.NotSupportedError) as raised:
                operations.refuse_supplements_on_stored(inputs(item))
            issue = raised.exception.outcome()['issue'][0]
            self.assertEqual((raised.exception.status_code, issue['expression']), (422, [expression]))

    def test_a_header_only_lowers_how_many_codes_an_expansion_returns(self):
        for threshold, limit in ((None, 100), ('10', 10), ('0010', 10), ('500', 100), ('9' * 5000, 100), ('0', 100),
                                 ('-5', 100), ('ten', 100), ('\u00b2', 100)):
            with self.subTest(threshold=str(threshold)[:10]):
                parameters = inputs(headers={operations.THRESHOLD_HEADER: threshold} if threshold else None)
                self.assertEqual(operations.expansion_limit(parameters, 100), limit)

    def test_the_stored_path_is_given_the_version_the_rules_chose(self):
        def named(version, *items):
            parameters = operations.for_stored_path(
                inputs(*items), StoredRepository(None, STORED, version), 'valueSetVersion')
            return parameters.get('url'), parameters.get('valueSetVersion')
        self.assertEqual(named('v2', ('url', STORED)), (STORED, 'v2'))
        self.assertEqual(named('v2', ('url', f'{STORED}|v1')), (STORED, 'v2'))
        self.assertEqual(named('v2', ('url', STORED), ('valueSetVersion', 'v1')), (STORED, 'v2'))
        self.assertEqual(named('v1', ('url', f'{STORED}|v1')), (f'{STORED}|v1', None))
        self.assertEqual(named(None, ('url', STORED)), (STORED, None))


class ContextForTest(unittest.TestCase):
    """What a request is refused with before any operation runs"""

    def refused(self, *items):
        with self.assertRaises(outcomes.FhirError) as raised:
            operations.context_for(inputs(*items), NothingStored())
        return raised.exception.status_code, raised.exception.outcome()['issue'][0]

    def test_a_malformed_resource_or_input_is_named(self):
        status, issue = self.refused(('tx-resource', dict(CODE_SYSTEM, concept=[{'code': 7}])))
        self.assertEqual((status, issue['expression']), (400, ['CodeSystem.concept[0].code']))

    @override_settings(FHIR_TX_CONCEPT_LIMIT=1)
    def test_too_much_carried_is_too_costly(self):
        status, issue = self.refused(('tx-resource', dict(CODE_SYSTEM, concept=[{'code': 'a'}, {'code': 'b'}])))
        self.assertEqual((status, issue['code']), (422, 'too-costly'))

    @override_settings(FHIR_TX_TIME_LIMIT_MS=-1)
    def test_past_its_deadline_reading_what_it_carries_is_too_costly(self):
        status, issue = self.refused(('tx-resource', CODE_SYSTEM))
        self.assertEqual((status, issue['code']), (422, 'too-costly'))

    def test_a_batch_s_deadline_bounds_its_entries(self):
        now = time.monotonic()
        self.assertEqual(operations.deadline_from(now, 5000), now + 5)
        token = operations.BATCH_DEADLINE.set(now + 1)
        self.addCleanup(operations.BATCH_DEADLINE.reset, token)
        self.assertEqual(operations.deadline_from(now, 5000), now + 1)
        self.assertEqual(operations.deadline_from(now, 500), now + 0.5)

    def test_an_issue_answers_with_its_own_status_and_the_issues_it_carries(self):
        issue = messages.issue('error', 'not-found', 'not-found', 'UNKNOWN_CODESYSTEM', system=STORED, http_status=404)
        issue.extra = [messages.issue('error', 'too-costly', 'too-costly', 'too_slow')]
        error = operations.EngineError(issue)
        self.assertEqual((error.status_code, [item['code'] for item in error.outcome()['issue']]),
                         (404, ['not-found', 'too-costly']))


class SwitchTest(OCLTestCase):
    """While FHIR_WORKSPACE_TOGGLE is absent or off, nothing is the engine's"""
    CODINGS = {'coding': [{'system': STORED, 'code': 'a'}, {'system': STORED, 'code': 'b'}]}

    @staticmethod
    def switch(value):
        Toggle.objects.update_or_create(name=FHIR_WORKSPACE_TOGGLE, defaults={'dev': value, 'is_active': True})

    def test_a_concept_of_several_codings_on_stored_content(self):
        def takes(concept, *more):
            return operations.takes_codeable_concept(inputs(('codeableConcept', concept), *more), 'CodeSystem')
        self.switch(True)
        self.assertTrue(takes(self.CODINGS))
        self.assertFalse(takes({'coding': self.CODINGS['coding'][:1]}))
        self.assertFalse(takes('text'))
        self.assertFalse(takes(self.CODINGS, ('url', '/orgs/O/CodeSystem/S/')))  # only the stored path reads one
        self.switch(False)
        self.assertFalse(takes(self.CODINGS))

    def test_carried_content_is_refused(self):
        self.switch(False)
        operations.refuse_when_off(inputs(('url', STORED)))
        with self.assertRaises(outcomes.NotSupportedError) as raised:
            operations.refuse_when_off(inputs(('tx-resource', CODE_SYSTEM)))
        self.assertEqual(raised.exception.status_code, 422)
        self.switch(True)
        operations.refuse_when_off(inputs(('tx-resource', CODE_SYSTEM)))
