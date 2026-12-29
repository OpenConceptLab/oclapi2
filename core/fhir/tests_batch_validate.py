"""
ValueSet and CodeSystem $batch-validate-code (core.fhir.ops.batch_validate), as the HL7 Terminology Ecosystem IG's
batch tests send them: one validation per `validation` parameter, every top-level input applying to each unless the
entry gives its own, one answer per entry in order, and one bad entry never failing the batch.
OpenConceptLab/ocl_online#452.
"""
import json
import time
from unittest import mock

from django.test import override_settings
from rest_framework.test import APIClient

from core.common.tests import OCLTestCase
from core.concepts.tests.factories import ConceptFactory
from core.fhir.constants import FHIR_WORKSPACE_TOGGLE
from core.fhir.ops import batch_validate, validate_code
from core.fhir.outcomes import MESSAGE_ID_EXTENSION
from core.fhir.parameters import FhirParameters
from core.fhir.workspace.tests import set_toggle
from core.sources.tests.factories import OrganizationSourceFactory
from core.url_registry.tests_resolution import set_registry_toggle

SIMPLE = 'http://hl7.org/fhir/test/CodeSystem/simple'
UNKNOWN = 'http://hl7.org/fhir/test/CodeSystem/unknown'
STORED = 'http://example.org/fhir/CodeSystem/stored'
VS_URL = 'urn:uuid:80458796-b204-4d17-ac1c-8443dd8cb35b'
CS_SIMPLE = {
    'resourceType': 'CodeSystem', 'url': SIMPLE, 'version': '0.1.0', 'status': 'active', 'language': 'en',
    'caseSensitive': True, 'content': 'complete',
    'property': [{'code': 'status', 'uri': 'http://hl7.org/fhir/concept-properties#status', 'type': 'code'}],
    'concept': [{'code': 'code1', 'display': 'Display 1'},
                {'code': 'code2', 'display': 'Display 2', 'property': [{'code': 'status', 'valueCode': 'retired'}]},
                {'code': 'code3', 'display': 'Display 3'}]}
VS_ENUMERATED = {'resourceType': 'ValueSet', 'url': VS_URL, 'status': 'active', 'compose': {
    'include': [{'system': SIMPLE, 'concept': [{'code': 'code1'}, {'code': 'code2'}]}]}}


def validation(*parameters):
    return {'name': 'validation', 'resource': {'resourceType': 'Parameters', 'parameter': list(parameters)}}


def coding(code, display=None, system=SIMPLE):
    value = {'system': system, 'code': code, **({'display': display} if display else {})}
    return {'name': 'coding', 'valueCoding': value}


def answer_of(resource):
    """One validation's answer: ('Parameters', {name: value}, [(severity, tx-issue-type, message id)]) or
    ('OperationOutcome', None, [(severity, tx-issue-type, text)])."""
    if resource['resourceType'] == 'OperationOutcome':
        return 'OperationOutcome', None, [
            (issue['severity'], issue['details']['coding'][0]['code'], issue['details']['text'])
            for issue in resource['issue']]
    values, issues = {}, []
    for parameter in resource['parameter']:
        if parameter['name'] == 'issues':
            issues = sorted((issue['severity'], issue['details']['coding'][0]['code'], next(
                (ext['valueString'] for ext in issue.get('extension', []) if ext['url'] == MESSAGE_ID_EXTENSION),
                None)) for issue in parameter['resource']['issue'])
        else:
            values[parameter['name']] = next(value for key, value in parameter.items() if key != 'name')
    return 'Parameters', values, issues


def answers(response):
    """Each validation's answer, in order (answer_of)."""
    return [answer_of(item['resource']) for item in response.data['parameter']]


class BatchValidateCodeTest(OCLTestCase):
    def batch(self, resource, *parameters):
        response = APIClient().post(
            f'/fhir/{resource}/$batch-validate-code',
            json.dumps({'resourceType': 'Parameters', 'parameter': list(parameters)}),
            content_type='application/fhir+json')
        return response

    def test_each_validation_is_answered_in_order_and_a_bad_one_does_not_fail_the_batch(self):
        response = self.batch(
            'ValueSet', {'name': 'tx-resource', 'resource': CS_SIMPLE},
            {'name': 'tx-resource', 'resource': VS_ENUMERATED},
            {'name': 'url', 'valueUri': VS_URL}, {'name': 'lenient-display-validation', 'valueBoolean': True},
            validation(coding('code1', 'xx'), {'name': 'lenient-display-validation', 'valueBoolean': False}),
            validation({'name': 'codingX', 'valueCoding': {'system': SIMPLE, 'code': 'code2'}}),
            validation(coding('code3', 'xx')))
        self.assertEqual(response.status_code, 200, response.data)
        first, second, third = answers(response)
        self.assertEqual(first[1]['result'], False)  # the entry's own lenient-display-validation wins
        self.assertEqual(first[2], [('error', 'invalid-display', 'Display_Name_for__should_be_one_of__instead_of')])
        self.assertEqual(second[0], 'OperationOutcome')
        self.assertIn('Unable to find code to validate', second[2][0][2])
        self.assertEqual(third[1]['result'], False)  # not in the value set; its wrong display only a warning
        self.assertEqual(third[2], [
            ('error', 'not-in-vs', 'None_of_the_provided_codes_are_in_the_value_set_one'),
            ('warning', 'invalid-display', 'Display_Name_for__should_be_one_of__instead_of')])

    def test_a_code_system_batch_validates_each_code_in_the_code_system_given_once(self):
        response = self.batch(
            'CodeSystem', {'name': 'tx-resource', 'resource': CS_SIMPLE}, {'name': 'url', 'valueUri': SIMPLE},
            validation({'name': 'code', 'valueCode': 'code1'}), validation({'name': 'code', 'valueCode': 'code2'}),
            validation({'name': 'code', 'valueCode': 'code9'}))
        self.assertEqual(response.status_code, 200, response.data)
        good, retired, unknown = answers(response)
        self.assertEqual((good[1]['result'], good[1]['display']), (True, 'Display 1'))
        self.assertEqual((retired[1]['result'], retired[1]['inactive']), (True, True))
        self.assertEqual(retired[2], [('warning', 'code-comment', 'INACTIVE_CONCEPT_FOUND')])
        self.assertEqual((unknown[1]['result'], unknown[2]), (False, [
            ('error', 'invalid-code', 'Unknown_Code_in_Version')]))

    def test_without_a_url_each_coding_names_its_own_code_system(self):
        response = self.batch(
            'CodeSystem', {'name': 'tx-resource', 'resource': CS_SIMPLE}, validation(coding('code1')),
            validation(coding('code1', system=UNKNOWN)))
        self.assertEqual(response.status_code, 200, response.data)
        known, unknown = answers(response)
        self.assertTrue(known[1]['result'])
        self.assertEqual((unknown[1]['result'], unknown[1]['x-caused-by-unknown-system']), (False, UNKNOWN))

    def test_a_value_set_batch_entry_without_a_value_set_validates_in_the_code_system(self):
        response = self.batch(
            'ValueSet', {'name': 'tx-resource', 'resource': CS_SIMPLE},
            validation({'name': 'code', 'valueCode': 'code1'}, {'name': 'system', 'valueUri': SIMPLE}))
        self.assertEqual(response.status_code, 200, response.data)
        (only,) = answers(response)
        self.assertEqual((only[1]['result'], only[1]['display']), (True, 'Display 1'))

    def test_an_entry_that_is_not_a_parameters_resource_is_answered_with_an_outcome(self):
        response = self.batch(
            'CodeSystem', {'name': 'tx-resource', 'resource': CS_SIMPLE}, {'name': 'url', 'valueUri': SIMPLE},
            {'name': 'validation', 'resource': {'resourceType': 'Basic'}},
            validation({'name': 'code', 'valueCode': 'code1'}))
        self.assertEqual(response.status_code, 200, response.data)
        bad, good = answers(response)
        self.assertEqual(bad[0], 'OperationOutcome')
        self.assertTrue(good[1]['result'])

    def test_an_entry_of_several_codings_on_stored_content_is_a_400_of_its_own_while_the_workspace_is_off(self):
        """With FHIR_WORKSPACE_TOGGLE off, the stored path answers, one coding an entry: the entry is refused, not the
        batch"""
        set_toggle(FHIR_WORKSPACE_TOGGLE, False)
        set_registry_toggle(False)
        source = OrganizationSourceFactory(canonical_url=STORED)
        release = OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=source.organization, version='1', released=True,
            canonical_url=STORED)
        for code in ('a', 'b'):
            ConceptFactory(parent=source, mnemonic=code, sources=[release])

        def concept(*codes):
            return validation({'name': 'codeableConcept', 'valueCodeableConcept': {
                'coding': [{'system': STORED, 'code': code} for code in codes]}})
        response = self.batch(
            'CodeSystem', {'name': 'url', 'valueUri': STORED}, concept('a', 'b'), concept('b'))
        self.assertEqual(response.status_code, 200, response.data)
        several, one = answers(response)
        self.assertEqual(several[0], 'OperationOutcome')
        self.assertEqual(several[2], [('error', 'not-supported', (
            'A codeableConcept is supported with one coding: send each coding on its own.'))])
        self.assertTrue(one[1]['result'], one)
        # sent on its own, that entry is the 400
        alone = APIClient().post('/fhir/CodeSystem/$validate-code', json.dumps({
            'resourceType': 'Parameters', 'parameter': [
                {'name': 'url', 'valueUri': STORED}, *concept('a', 'b')['resource']['parameter']]}),
            content_type='application/fhir+json')
        self.assertEqual(alone.status_code, 400, alone.data)

    @override_settings(FHIR_TX_BATCH_LIMIT=2)
    def test_more_validations_than_the_server_takes_are_too_costly(self):
        response = self.batch(
            'CodeSystem', {'name': 'tx-resource', 'resource': CS_SIMPLE}, {'name': 'url', 'valueUri': SIMPLE},
            *[validation({'name': 'code', 'valueCode': 'code1'}) for _ in range(3)])
        self.assertEqual(response.status_code, 422, response.data)
        self.assertEqual(response.data['issue'][0]['details']['coding'][0]['code'], 'too-costly')

    def test_an_entry_past_the_batch_s_deadline_is_too_costly_and_the_others_stand(self):
        clock = [time.monotonic()]

        def slow(parameters, resolver):
            answer = validate_code.validate_code_system(parameters, resolver)
            clock[0] += 3600  # the first entry used up the batch's time
            return answer
        with mock.patch.object(batch_validate, 'time', mock.Mock(monotonic=lambda: clock[0])), \
                mock.patch.object(batch_validate, 'validate_code_system', slow):
            response = self.batch(
                'CodeSystem', {'name': 'tx-resource', 'resource': CS_SIMPLE}, {'name': 'url', 'valueUri': SIMPLE},
                *[validation({'name': 'code', 'valueCode': 'code1'}) for _ in range(3)])
        self.assertEqual(response.status_code, 200, response.data)
        first, *others = answers(response)
        self.assertTrue(first[1]['result'])
        for answer in others:
            self.assertEqual((answer[0], answer[2][0][1]), ('OperationOutcome', 'too-costly'))

    def test_a_batch_s_deadline_is_checked_as_its_resources_are_counted(self):
        many = {'resourceType': 'ValueSet', 'compose': {'include': [{'system': SIMPLE}] * 1000}}
        clock = mock.Mock(monotonic=mock.Mock(side_effect=[0, 1]))  # once before they're counted, once as they are
        with mock.patch.object(batch_validate, 'time', clock):
            self.assertFalse(batch_validate.check_batch_resources(
                FhirParameters([('tx-resource', many)]), [], deadline=0.5))
        self.assertEqual(clock.monotonic.call_count, 2)

    @override_settings(FHIR_TX_TIME_LIMIT_MS=-1)
    def test_a_batch_out_of_time_while_its_resources_are_counted_answers_each_entry_too_costly(self):
        response = self.batch(
            'CodeSystem', {'name': 'tx-resource', 'resource': CS_SIMPLE}, {'name': 'url', 'valueUri': SIMPLE},
            *[validation({'name': 'code', 'valueCode': 'code1'}) for _ in range(2)])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([(answer[0], answer[2][0][1]) for answer in answers(response)],
                         [('OperationOutcome', 'too-costly')] * 2)

    @override_settings(FHIR_TX_CONCEPT_LIMIT=5)
    def test_the_whole_batch_s_resources_count_a_malformed_entry_s_included(self):
        def carrying(number):
            listed = {'resourceType': 'ValueSet', 'url': f'http://example.org/ValueSet/{number}', 'compose': {
                'include': [{'system': SIMPLE, 'concept': [{'code': 'code1'}, {'code': 7}, 'x']}]}}
            return validation({'name': 'tx-resource', 'resource': listed}, {'name': 'code', 'valueCode': 'code1'})
        self.assertEqual(self.batch('CodeSystem', carrying(1)).status_code, 200)
        response = self.batch('CodeSystem', carrying(1), carrying(2))
        self.assertEqual(response.status_code, 422, response.data)
        self.assertEqual(response.data['issue'][0]['details']['coding'][0]['code'], 'too-costly')

    def test_a_batch_is_posted(self):
        self.assertEqual(APIClient().get('/fhir/ValueSet/$batch-validate-code').status_code, 405)
