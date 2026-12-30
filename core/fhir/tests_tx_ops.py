"""
$expand, $lookup, $subsumes and $translate on terminology resources a request carries (tx-resource), through the FHIR
endpoints: the request-scoped engine answers (core.fhir.engine), its answer written as R4, its failures as
OperationOutcomes; a request about content OCL stores is the stored path's. OpenConceptLab/ocl_online#452.
"""
from django.test import override_settings

from core.common.tests import OCLTestCase
from core.fhir.engine import ig_fixtures
from core.fhir.engine.r4 import EXT_CONTAINS_PROPERTY, EXT_EXPANSION_PROPERTY
from core.fhir.tests_ops_hierarchy import HierarchyCorpusMixin, SIMPLE as STORED_SIMPLE

SIMPLE = 'http://hl7.org/fhir/test/CodeSystem/simple'
SOURCE = 'http://hl7.org/fhir/test/CodeSystem/source'
TARGET = 'http://hl7.org/fhir/test/CodeSystem/target'


def carried(*resources):
    return [{'name': 'tx-resource', 'resource': resource} for resource in resources]


def parameter(name, **value):
    return {'name': name, **value}


class TxOperationsTest(HierarchyCorpusMixin, OCLTestCase):
    def test_expand_answers_an_r4_value_set_with_its_properties_as_extensions(self):
        response = self.post('$expand', [
            *carried(ig_fixtures.simple_full(), ig_fixtures.simple_all()),
            parameter('url', valueUri='http://hl7.org/fhir/test/ValueSet/simple-all'),
            parameter('excludeNested', valueBoolean=True), parameter('property', valueString='prop')],
            resource='ValueSet')
        self.assertEqual(response.status_code, 200, response.data)
        expansion = response.data['expansion']
        self.assertEqual(expansion['total'], 7)
        self.assertNotIn('property', expansion)
        self.assertIn(EXT_EXPANSION_PROPERTY, [ext['url'] for ext in expansion['extension']])
        code1 = expansion['contains'][0]
        self.assertEqual(code1['code'], 'code1')
        self.assertEqual([ext['url'] for ext in code1['extension']], [EXT_CONTAINS_PROPERTY])

    def test_expand_of_too_many_codes_is_too_costly(self):
        response = self.client_for().post(
            '/fhir/ValueSet/$expand', {'resourceType': 'Parameters', 'parameter': [
                *carried(ig_fixtures.simple_full(), ig_fixtures.simple_all()),
                parameter('url', valueUri='http://hl7.org/fhir/test/ValueSet/simple-all')]},
            format='json', HTTP_X_TOO_COSTLY_THRESHOLD='3')
        self.assert_outcome(response, 422, 'too-costly', 'too-costly')

    def test_lookup_answers_from_the_carried_code_system(self):
        response = self.post('$lookup', [
            *carried(ig_fixtures.simple_full()), parameter('system', valueUri=SIMPLE),
            parameter('code', valueCode='code2a'), parameter('property', valueCode='parent')])
        self.assertEqual(response.status_code, 200, response.data)
        found = self.by_name(response)
        self.assertEqual(found['display']['valueString'], 'Display 2a')
        self.assertEqual(found['property']['part'][1], {'name': 'value', 'valueCode': 'code2'})

    def test_a_carried_code_system_s_version_may_spell_a_nul(self):
        """'%00' in it is three characters, not a NUL to refuse (core.fhir.parameters.refuse_nul)"""
        response = self.post('$lookup', [
            *carried({**ig_fixtures.simple_full(), 'version': '1%00'}), parameter('system', valueUri=SIMPLE),
            parameter('code', valueCode='code2a')])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.by_name(response)['version']['valueString'], '1%00')

    def test_lookup_of_an_unknown_code_is_not_found(self):
        response = self.post('$lookup', [
            *carried(ig_fixtures.simple_full()), parameter('system', valueUri=SIMPLE),
            parameter('code', valueCode='code9')])
        self.assert_outcome(response, 404, 'code-invalid', 'invalid-code')

    def test_lookup_of_a_stored_code_system_is_the_stored_paths(self):
        response = self.post('$lookup', [
            *carried(ig_fixtures.simple_full()), parameter('system', valueUri=STORED_SIMPLE),
            parameter('code', valueCode='code2'), parameter('version', valueString='v1')])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.by_name(response)['display']['valueString'], 'Display code2')

    # it proves an answer, not a speed: a generous time limit keeps a busy machine from making it too-costly
    @override_settings(FHIR_TX_TIME_LIMIT_MS=120000)
    def test_subsumes_of_a_carried_code_system(self):
        response = self.post('$subsumes', [
            *carried(ig_fixtures.act_class_part()),
            parameter('system', valueUri='http://hl7.org/fhir/tests/CodeSystem/act-class'),
            parameter('codeA', valueCode='_ActClassContainer'), parameter('codeB', valueCode='ENTRY')])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.by_name(response)['outcome']['valueCode'], 'subsumes')

    def test_translate_answers_in_r4(self):
        response = self.post('$translate', [
            *carried(ig_fixtures.translate_source(), ig_fixtures.translate_target(), ig_fixtures.concept_map_full(),
                     ig_fixtures.translate_source_vs(), ig_fixtures.translate_target_vs()),
            parameter('system', valueUri=SOURCE), parameter('code', valueCode='code-3'),
            parameter('targetsystem', valueUri=TARGET)], resource='ConceptMap')
        self.assertEqual(response.status_code, 200, response.data)
        found = self.by_name(response)
        self.assertTrue(found['result']['valueBoolean'])
        parts = {part['name']: part for part in found['match']['part']}
        self.assertEqual(parts['equivalence']['valueCode'], 'wider')
        self.assertNotIn('relationship', parts)
        self.assertEqual(parts['source']['valueCanonical'], 'http://hl7.org/fhir/test/ConceptMap/full|0.1.0')
