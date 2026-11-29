"""
Requests that carry terminology resources (tx-resource) and are about content OCL stores: they get the stored path's
answer, as they would without the carried resources, unless a carried resource is about that content; a carried
global supplement that would be used is refused, never ignored. OpenConceptLab/ocl_online#452.
"""
import time
from unittest.mock import patch

from django.test import override_settings

from core.collections.tests.factories import ExpansionFactory
from core.common.tests import OCLTestCase
from core.fhir import capabilities
from core.fhir.engine.context import GLOBAL_SUPPLEMENT, StoredContent, TxContext
from core.fhir.engine.params import TxParameters
from core.fhir.engine.resources import RequestResources
from core.fhir.parameters import FhirParameters
from core.fhir.resolve import FhirResolver
from core.fhir.tests_ops_hierarchy import HierarchyCorpusMixin, OTHER, SIMPLE, head_concept, release
from core.fhir.tests_search import collection, source

STORED_VS = 'http://example.org/fhir/ValueSet/stored-two'
CARRIED_VS = 'http://example.org/fhir/ValueSet/carried'
MAP = 'http://example.org/fhir/ConceptMap/simple-to-other'
GENDER = 'http://hl7.org/fhir/administrative-gender'


def supplement(of):
    """A global supplement of the code system `of` (a canonical, with |version to supplement one release)."""
    return {'resourceType': 'CodeSystem', 'url': f'http://example.org/fhir/CodeSystem/supplement-{len(of)}',
            'version': '1', 'status': 'active', 'content': 'supplement', 'supplements': of,
            'extension': [{'url': GLOBAL_SUPPLEMENT, 'valueBoolean': True}],
            'concept': [{'code': 'code2', 'designation': [{'language': 'fr', 'value': 'Code deux'}]}]}


def carried(*resources):
    return [{'name': 'tx-resource', 'resource': resource} for resource in resources]


@override_settings(FHIR_TX_TIME_LIMIT_MS=600000)  # no test depends on how loaded the machine is
class CarriedBesideStoredTest(HierarchyCorpusMixin, OCLTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.two = collection(cls.hl7, 'two', canonical_url=STORED_VS)
        cls.two_v1 = collection(cls.hl7, 'two', 'v1', released=True, canonical_url=STORED_VS)
        expansion = ExpansionFactory(mnemonic='autoexpand-v1', collection_version=cls.two_v1)
        expansion.concepts.add(cls.v2_rows['code2'], cls.v2_rows['code2a'], cls.v2_rows['retired'])
        cls.two_v1.expansion_uri = expansion.uri
        cls.two_v1.save()
        cls.gender = source(cls.hl7, 'gender', canonical_url=GENDER)
        cls.gender_v9 = source(cls.hl7, 'gender', '9.9', released=True, canonical_url=GENDER)
        release(cls.gender_v9, [head_concept(cls.gender, 'stored-only')], {})

    def call(self, resource, operation, parameters):
        return self.client_for().post(f'/fhir/{resource}/{operation}',
                                      {'resourceType': 'Parameters', 'parameter': parameters}, format='json')

    def same_with_and_without(self, resource, operation, parameters, *resources):
        """The answer without the carried resources, which must be the answer with them."""
        without = self.call(resource, operation, parameters)
        with_them = self.call(resource, operation, parameters + carried(*resources))
        self.assertEqual((with_them.status_code, with_them.data), (without.status_code, without.data))
        return without

    def assert_refused(self, response):
        self.assertEqual(response.status_code // 100, 4, response.data)
        self.assertEqual(response.data['issue'][0]['code'], 'not-supported', response.data)

    def test_subsumes_and_lookup_read_the_stored_hierarchy_beside_a_global_supplement_of_another_code_system(self):
        subsumes = [{'name': 'system', 'valueUri': SIMPLE}, {'name': 'codeA', 'valueCode': 'code2'},
                    {'name': 'codeB', 'valueCode': 'code2a'}]
        answer = self.same_with_and_without('CodeSystem', '$subsumes', subsumes, supplement(OTHER))
        self.assertEqual(answer.data['parameter'], [{'name': 'outcome', 'valueCode': 'subsumes'}])
        lookup = [{'name': 'system', 'valueUri': SIMPLE}, {'name': 'code', 'valueCode': 'code2a'},
                  {'name': 'property', 'valueCode': 'parent'}]
        answer = self.same_with_and_without('CodeSystem', '$lookup', lookup, supplement(OTHER))
        self.assertIn('code2', str(answer.data['parameter']))
        # a supplement of another release of the code system isn't used either: the newest, v2, is looked up
        self.same_with_and_without('CodeSystem', '$lookup', lookup, supplement(f'{SIMPLE}|v1'))

    def test_a_global_supplement_of_the_stored_code_system_is_refused(self):
        self.assert_refused(self.call('CodeSystem', '$subsumes', [
            {'name': 'system', 'valueUri': SIMPLE}, {'name': 'codeA', 'valueCode': 'code2'},
            {'name': 'codeB', 'valueCode': 'code2a'}, *carried(supplement(SIMPLE))]))
        self.assert_refused(self.call('CodeSystem', '$lookup', [
            {'name': 'system', 'valueUri': SIMPLE}, {'name': 'code', 'valueCode': 'code2a'},
            *carried(supplement(f'{SIMPLE}|v2'))]))

    def test_a_stored_value_set_beside_global_supplements(self):
        expand = [{'name': 'url', 'valueUri': STORED_VS}]
        self.same_with_and_without('ValueSet', '$expand', expand, supplement(OTHER))
        self.assert_refused(self.call('ValueSet', '$expand', expand + carried(supplement(SIMPLE))))
        validate = [{'name': 'url', 'valueUri': STORED_VS}, {'name': 'system', 'valueUri': SIMPLE},
                    {'name': 'code', 'valueCode': 'code2'}]
        self.same_with_and_without('ValueSet', '$validate-code', validate, supplement(OTHER))
        self.assert_refused(self.call('ValueSet', '$validate-code', validate + carried(supplement(SIMPLE))))

    def test_a_stored_value_set_as_a_carried_map_s_scope(self):
        concept_map = {
            'resourceType': 'ConceptMap', 'url': MAP, 'version': '1', 'status': 'active', 'sourceUri': STORED_VS,
            'group': [{'source': SIMPLE, 'target': OTHER, 'element': [
                {'code': code, 'target': [{'code': 'code2', 'equivalence': 'equivalent'}]}
                for code in ('code1', 'code2')]}]}

        def translated(code):
            response = self.call('ConceptMap', '$translate', [
                {'name': 'url', 'valueUri': MAP}, {'name': 'system', 'valueUri': SIMPLE},
                {'name': 'code', 'valueCode': code}, *carried(concept_map)])
            self.assertEqual(response.status_code, 200, response.data)
            return next(item['valueBoolean'] for item in response.data['parameter'] if item['name'] == 'result')

        self.assertTrue(translated('code2'))  # in the stored value set's expansion
        self.assertFalse(translated('code1'))  # not in it: the map isn't about it

    def test_translate_without_a_map_named_beside_a_map_about_other_code_systems(self):
        unrelated = {'resourceType': 'ConceptMap', 'url': 'http://example.org/fhir/ConceptMap/elsewhere',
                     'status': 'active', 'group': [{'source': 'http://example.org/a', 'target': 'http://example.org/b',
                                                    'element': [{'code': 'x', 'target': [
                                                        {'code': 'y', 'equivalence': 'equivalent'}]}]}]}
        self.same_with_and_without('ConceptMap', '$translate', [
            {'name': 'system', 'valueUri': SIMPLE}, {'name': 'code', 'valueCode': 'code2'}], unrelated)

    def test_several_codings_naming_their_code_system_by_its_ocl_path_keep_the_stored_path_s_answer(self):
        path = '/orgs/HL7/CodeSystem/simple/'
        response = self.call('CodeSystem', '$validate-code', [
            {'name': 'url', 'valueUri': path}, {'name': 'codeableConcept', 'valueCodeableConcept': {'coding': [
                {'system': path, 'code': 'code2'}, {'system': path, 'code': 'code1'}]}}])
        self.assert_refused(response)

    def test_a_stored_copy_of_a_fhir_built_in_code_system_is_the_one_read(self):
        value_set = {'resourceType': 'ValueSet', 'url': CARRIED_VS, 'version': '1', 'status': 'active',
                     'compose': {'include': [{'system': GENDER, 'version': '9.9'}]}}
        response = self.call('ValueSet', '$expand', [{'name': 'url', 'valueUri': CARRIED_VS}, *carried(value_set)])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([item['code'] for item in response.data['expansion']['contains']], ['stored-only'])

    def context(self, deadline=None):
        return TxContext(RequestResources(), TxParameters(FhirParameters()), StoredContent(FhirResolver({}, None)),
                         600000, 1000, 10000, deadline=deadline)

    def test_the_request_s_deadline_bounds_its_stored_providers(self):
        deadline = time.monotonic() + 5
        provider = self.context(deadline).code_system(SIMPLE, 'v1').provider
        self.assertLessEqual(provider.deadline, deadline)

    def test_the_stored_code_systems_are_listed_once_a_request(self):
        context = self.context()
        with patch.object(capabilities, 'code_systems', wraps=capabilities.code_systems) as listed:
            self.assertEqual(context.code_system(SIMPLE).version, 'v2')
            self.assertEqual(context.code_system(SIMPLE, 'v1').version, 'v1')
            self.assertIsNotNone(context.code_system(OTHER).provider)
        self.assertEqual(listed.call_count, 1)
