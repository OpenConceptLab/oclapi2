"""
ValueSet and CodeSystem $batch-validate-code (core.fhir.ops.batch_validate), as the HL7 Terminology Ecosystem IG's
batch tests send them: one validation per `validation` parameter, every top-level input applying to each unless the
entry gives its own, one answer per entry in order, and one bad entry never failing the batch.
OpenConceptLab/ocl_online#452.
"""
import json

from django.test import override_settings
from rest_framework.test import APIClient

from core.common.tests import OCLTestCase
from core.fhir.outcomes import MESSAGE_ID_EXTENSION

SIMPLE = 'http://hl7.org/fhir/test/CodeSystem/simple'
UNKNOWN = 'http://hl7.org/fhir/test/CodeSystem/unknown'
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

    @override_settings(FHIR_TX_BATCH_LIMIT=2)
    def test_more_validations_than_the_server_takes_are_too_costly(self):
        response = self.batch(
            'CodeSystem', {'name': 'tx-resource', 'resource': CS_SIMPLE}, {'name': 'url', 'valueUri': SIMPLE},
            *[validation({'name': 'code', 'valueCode': 'code1'}) for _ in range(3)])
        self.assertEqual(response.status_code, 422, response.data)
        self.assertEqual(response.data['issue'][0]['details']['coding'][0]['code'], 'too-costly')

    def test_a_batch_is_posted(self):
        self.assertEqual(APIClient().get('/fhir/ValueSet/$batch-validate-code').status_code, 405)
