"""
Requests that carry terminology resources (tx-resource) and are about content OCL stores: they get the stored path's
answer, as they would without the carried resources, unless a carried resource is about that content; a carried
global supplement that would be used is refused, never ignored. OpenConceptLab/ocl_online#452.
"""
import time
from unittest.mock import patch

from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from core.collections.evaluation import STATEMENT_TIMEOUT_MARGIN
from core.collections.tests.factories import ExpansionFactory
from core.common.tests import OCLTestCase
from core.concepts.tests.factories import ConceptNameFactory
from core.fhir import capabilities
from core.fhir.engine import (
    lookup as engine_lookup, operations as engine_operations, translate as engine_translate)
from core.fhir.engine.context import GLOBAL_SUPPLEMENT, StoredContent, StoredRepository, TxContext
from core.fhir.engine.params import TxParameters
from core.fhir.engine.resources import RequestResources
from core.fhir.engine.translate import Request
from core.fhir.ops import subsumes as ops_subsumes
from core.fhir.parameters import FhirParameters
from core.fhir.resolve import FhirResolver
from core.fhir.stored import StoredValueSet
from core.sources.models import Source
from core.fhir.tests_ops_hierarchy import HierarchyCorpusMixin, OTHER, PRIVATE, SIMPLE, head_concept, release
from core.fhir.tests_search import collection, source
from core.fhir.engine.definition import code_system_resolution
from core.fhir.workspace.requests import request_workspace

STORED_VS = 'http://example.org/fhir/ValueSet/stored-two'
CARRIED_VS = 'http://example.org/fhir/ValueSet/carried'
MAP = 'http://example.org/fhir/ConceptMap/simple-to-other'
GENDER = 'http://hl7.org/fhir/administrative-gender'
STORED_SUPPLEMENT = 'http://example.org/fhir/CodeSystem/simple-de'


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
        ConceptNameFactory(concept=cls.v2_rows['code2a'], name='Heart attack', locale='en', locale_preferred=False,
                           type='Synonym')
        source(cls.hl7, 'simple-de', canonical_url=STORED_SUPPLEMENT, content_type='supplement')
        source(cls.hl7, 'simple-de', '1', released=True, canonical_url=STORED_SUPPLEMENT, content_type='supplement')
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
        self.assertIn("'not-supported'", str(response.data))
        self.assertIn("supplements aren't supported yet", str(response.data))

    def stored_requests(self):
        """(resource, operation, parameters) about stored content, at the type and the instance level, each of which
        the stored path answers."""
        lookup = [{'name': 'system', 'valueUri': SIMPLE}, {'name': 'code', 'valueCode': 'code2a'},
                  {'name': 'property', 'valueCode': 'parent'}]
        subsumes = [{'name': 'system', 'valueUri': SIMPLE}, {'name': 'codeA', 'valueCode': 'code2'},
                    {'name': 'codeB', 'valueCode': 'code2a'}]
        in_code_system = [{'name': 'url', 'valueUri': SIMPLE}, {'name': 'code', 'valueCode': 'code2'}]
        in_value_set = [{'name': 'url', 'valueUri': STORED_VS}, {'name': 'system', 'valueUri': SIMPLE},
                        {'name': 'code', 'valueCode': 'code2'}]
        code_system, value_set = f'CodeSystem/{self.v2.id}', f'ValueSet/{self.two_v1.id}'
        return [
            ('CodeSystem', '$lookup', lookup), ('CodeSystem', '$subsumes', subsumes),
            ('CodeSystem', '$validate-code', in_code_system), ('ValueSet', '$validate-code', in_value_set),
            ('ValueSet', '$expand', [{'name': 'url', 'valueUri': STORED_VS}]),
            ('ConceptMap', '$translate', [{'name': 'system', 'valueUri': SIMPLE},
                                          {'name': 'code', 'valueCode': 'code2'}]),
            (code_system, '$lookup', lookup[1:]), (code_system, '$subsumes', subsumes[1:]),
            (code_system, '$validate-code', in_code_system[1:]), (value_set, '$validate-code', in_value_set[1:]),
            (value_set, '$expand', []),
        ]

    def test_every_stored_route_refuses_a_global_supplement_of_any_code_system(self):
        for resource, operation, parameters in self.stored_requests():
            with self.subTest(f'{resource}/{operation}'):
                self.assertEqual(self.call(resource, operation, parameters).status_code, 200)
                self.assert_refused(self.call(resource, operation, parameters + carried(supplement(OTHER))))
                self.assert_refused(self.call(resource, operation, parameters + carried(supplement(SIMPLE))))

    def test_every_stored_route_refuses_a_supplement_named_by_use_supplement(self):
        named = [{'name': 'useSupplement', 'valueCanonical': 'http://example.org/fhir/CodeSystem/a-supplement'}]
        for resource, operation, parameters in self.stored_requests():
            with self.subTest(f'{resource}/{operation}'):
                self.assert_refused(self.call(resource, operation, parameters + named))

    def test_a_supplement_neither_global_nor_named_changes_nothing(self):
        unused = {**supplement(SIMPLE), 'extension': []}
        for resource, operation, parameters in self.stored_requests():
            with self.subTest(f'{resource}/{operation}'):
                self.same_with_and_without(resource, operation, parameters, unused)

    def test_a_batch_on_stored_content_refuses_a_global_supplement(self):
        for resource, validation in (
                ('CodeSystem', [{'name': 'url', 'valueUri': SIMPLE}, {'name': 'code', 'valueCode': 'code2'}]),
                ('ValueSet', [{'name': 'url', 'valueUri': STORED_VS}, {'name': 'system', 'valueUri': SIMPLE},
                              {'name': 'code', 'valueCode': 'code2'}])):
            with self.subTest(resource):
                entry = {'name': 'validation', 'resource': {'resourceType': 'Parameters', 'parameter': validation}}
                answered = self.call(resource, '$batch-validate-code', [entry])
                self.assertEqual(answered.status_code, 200, answered.data)
                self.assertNotIn('not-supported', str(answered.data))
                refused = self.call(resource, '$batch-validate-code', [entry, *carried(supplement(OTHER))])
                self.assertIn("supplements aren't supported yet", str(refused.data))

    def test_stored_hierarchies_are_the_stored_path_s_in_the_engine_too(self):
        """A stored code system the engine resolves for $lookup or $subsumes is handed back."""
        context = self.context()
        lookup = FhirParameters([('system', SIMPLE), ('code', 'code2a')])
        self.assertIsInstance(engine_lookup.lookup(lookup, context), StoredRepository)
        with request_workspace(context, lookup, context.stored.resolver) as workspace:
            self.assertIsNone(ops_subsumes.carried_code_system(context, workspace, SIMPLE, None))

    def test_a_carried_value_set_importing_a_stored_one_refuses_a_global_supplement_its_expansion_uses(self):
        importing = {'resourceType': 'ValueSet', 'url': CARRIED_VS, 'version': '1', 'status': 'active',
                     'compose': {'include': [{'valueSet': [STORED_VS]}]}}
        expand = [{'name': 'url', 'valueUri': CARRIED_VS}]
        answered = self.call('ValueSet', '$expand', expand + carried(importing, supplement(OTHER)))
        self.assertEqual(answered.status_code, 200, answered.data)
        self.assertEqual(sorted(item['code'] for item in answered.data['expansion']['contains']),
                         ['code2', 'code2a', 'retired'])
        refused = self.call('ValueSet', '$expand', expand + carried(importing, supplement(SIMPLE)))
        self.assertEqual(refused.status_code // 100, 4, refused.data)
        self.assertIn("supplements yet", str(refused.data))
        # pinned: refused only for the release the stored expansion's members are in (v2)
        refused = self.call('ValueSet', '$expand', expand + carried(importing, supplement(f'{SIMPLE}|v2')))
        self.assertIn("supplements yet", str(refused.data))
        answered = self.call('ValueSet', '$expand', expand + carried(importing, supplement(f'{SIMPLE}|v1')))
        self.assertEqual(answered.status_code, 200, answered.data)
        nameless = {key: value for key, value in supplement(SIMPLE).items() if key != 'url'}  # global, with no url
        refused = self.call('ValueSet', '$expand', expand + carried(importing, nameless))
        self.assertIn("supplements yet", str(refused.data))
        nameless['extension'] = [{'url': GLOBAL_SUPPLEMENT, 'valueBoolean': False}, *nameless['extension']]
        refused = self.call('ValueSet', '$expand', expand + carried(importing, nameless))  # any that says global
        self.assertIn("supplements yet", str(refused.data))
        validate = [{'name': 'url', 'valueUri': CARRIED_VS},
                    {'name': 'coding', 'valueCoding': {'system': SIMPLE, 'code': 'code2'}}]
        answered = self.call('ValueSet', '$validate-code', validate + carried(importing, supplement(OTHER)))
        self.assertIn({'name': 'result', 'valueBoolean': True}, answered.data['parameter'])
        refused = self.call('ValueSet', '$validate-code', validate + carried(importing, supplement(SIMPLE)))
        self.assertEqual(refused.status_code // 100, 4, refused.data)
        self.assertIn("supplements yet", str(refused.data))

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

    def test_the_target_codes_a_carried_map_gives_in_a_stored_code_system_are_looked_up_together(self):
        def translate(codes):
            concept_map = {'resourceType': 'ConceptMap', 'url': 'http://example.org/fhir/ConceptMap/to-stored',
                           'status': 'active', 'group': [{
                               'source': 'http://example.org/a', 'target': SIMPLE, 'element': [{'code': 'x', 'target': [
                                   {'code': code, 'equivalence': 'equivalent'} for code in codes]}]}]}
            with CaptureQueriesContext(connection) as context:
                response = self.call('ConceptMap', '$translate', [
                    {'name': 'system', 'valueUri': 'http://example.org/a'}, {'name': 'code', 'valueCode': 'x'},
                    *carried(concept_map)])
            self.assertEqual(response.status_code, 200, response.data)
            given = response.data['parameter']
            self.assertEqual(len([item for item in given if item['name'] == 'match']), len(codes))
            return len(context.captured_queries), [item['valueString'] for item in given if item['name'] == 'error']

        few, errors = translate(['code2', 'nope'])
        many, more_errors = translate(['nope', 'code2', 'code2a', 'code1', 'code3', 'retired', 'neither'])
        self.assertEqual([len(errors), len(more_errors)], [1, 2])
        self.assertIn('nope', more_errors[0])
        self.assertIn('neither', more_errors[1])
        self.assertEqual(many, few)

    def test_several_codings_naming_their_code_system_by_its_ocl_path_keep_the_stored_path_s_answer(self):
        path = '/orgs/HL7/CodeSystem/simple/'
        response = self.call('CodeSystem', '$validate-code', [
            {'name': 'url', 'valueUri': path}, {'name': 'codeableConcept', 'valueCodeableConcept': {'coding': [
                {'system': path, 'code': 'code2'}, {'system': path, 'code': 'code1'}]}}])
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(response.data['issue'][0]['code'], 'not-supported')

    def test_a_stored_copy_of_a_fhir_built_in_code_system_is_the_one_read(self):
        value_set = {'resourceType': 'ValueSet', 'url': CARRIED_VS, 'version': '1', 'status': 'active',
                     'compose': {'include': [{'system': GENDER, 'version': '9.9'}]}}
        response = self.call('ValueSet', '$expand', [{'name': 'url', 'valueUri': CARRIED_VS}, *carried(value_set)])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([item['code'] for item in response.data['expansion']['contains']], ['stored-only'])

    def test_a_stored_member_names_its_version_only_where_the_expansion_mixes_versions(self):
        """As for a carried code system's members: expansion.contains.version only when the expansion holds more than
        one version of the member's code system, whether it's included by system or through a stored value set."""
        def contains(*includes):
            value_set = {'resourceType': 'ValueSet', 'url': CARRIED_VS, 'version': '1', 'status': 'active',
                         'compose': {'include': list(includes)}}
            response = self.call('ValueSet', '$expand', [
                {'name': 'url', 'valueUri': CARRIED_VS}, {'name': 'excludeNested', 'valueBoolean': True},
                *carried(value_set)])
            self.assertEqual(response.status_code, 200, response.data)
            return {(item['code'], item.get('version')) for item in response.data['expansion']['contains']}

        self.assertEqual(contains({'system': GENDER}), {('stored-only', None)})
        self.assertEqual(contains({'valueSet': [STORED_VS]}), {('code2', None), ('code2a', None), ('retired', None)})
        mixed = contains({'system': SIMPLE, 'version': 'v1', 'concept': [{'code': 'code1'}]},
                         {'system': SIMPLE, 'version': 'v2', 'concept': [{'code': 'code3'}]})
        self.assertEqual(mixed, {('code1', 'v1'), ('code3', 'v2')})

    def context(self, deadline=None):
        return TxContext(RequestResources(), TxParameters(FhirParameters()), StoredContent(FhirResolver({}, None)),
                         600000, 1000, 10000, deadline=deadline)

    def resolution(self, context, *named):
        """The code systems named, as the request's workspace resolves them"""
        with request_workspace(context, FhirParameters(), context.stored.resolver) as workspace:
            return [code_system_resolution(context, workspace, *item) for item in named]

    def test_the_request_s_deadline_bounds_its_stored_providers(self):
        deadline = time.monotonic() + 5
        found, = self.resolution(self.context(deadline), (SIMPLE, 'v1'))
        self.assertLessEqual(found.provider.deadline, deadline)

    def test_the_stored_code_systems_are_listed_once_a_request(self):
        with patch.object(capabilities, 'code_systems', wraps=capabilities.code_systems) as listed:
            newest, named, other = self.resolution(self.context(), (SIMPLE,), (SIMPLE, 'v1'), (OTHER,))
        self.assertEqual((newest.version, named.version), ('v2', 'v1'))
        self.assertIsNotNone(other.provider)
        self.assertEqual(listed.call_count, 1)

    def test_a_batch_lists_the_stored_code_systems_once(self):
        entry = {'name': 'validation', 'resource': {'resourceType': 'Parameters', 'parameter': [
            {'name': 'url', 'valueUri': SIMPLE}, {'name': 'codeableConcept', 'valueCodeableConcept': {'coding': [
                {'system': SIMPLE, 'code': 'code2'}, {'system': SIMPLE, 'code': 'code1'}]}}]}}
        with patch.object(capabilities, 'code_systems', wraps=capabilities.code_systems) as listed:
            response = self.call('CodeSystem', '$batch-validate-code', [entry, entry, entry])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(listed.call_count, 1)

    def test_reverse_translate_reads_stored_mappings_from_the_code_system_asked_for(self):
        """With no map named and none carried about it, OCL's own mappings answer when the code system asked for is
        stored, though the code's own isn't."""
        context = self.context()
        with request_workspace(context, FhirParameters(), context.stored.resolver):
            request = Request([], True, SIMPLE, None, None)
            self.assertTrue(engine_translate.stored_mappings_answer(context, request, []))
            unknown = Request([], True, 'http://example.org/fhir/CodeSystem/unknown', None, None)
            self.assertFalse(engine_translate.stored_mappings_answer(context, unknown, []))
            scoped = Request([], True, SIMPLE, CARRIED_VS, None)  # a scope OCL doesn't store: only the engine reads it
            self.assertFalse(engine_translate.stored_mappings_answer(context, scoped, []))
            stored_scope = Request([], True, SIMPLE, STORED_VS, None)  # one OCL stores, which its own $translate reads
            self.assertTrue(engine_translate.stored_mappings_answer(context, stored_scope, []))

    def test_the_engine_s_queries_keep_to_the_request_s_deadline(self):
        parameters = FhirParameters([('url', CARRIED_VS), ('tx-resource', {
            'resourceType': 'ValueSet', 'url': CARRIED_VS, 'status': 'active',
            'compose': {'include': [{'system': SIMPLE}]}})])
        with patch.object(engine_operations, 'within_search_timeout',
                          side_effect=lambda build, too_costly, **kwargs: build()) as timed:
            engine_operations.run_expand(parameters, FhirResolver({}, None))
        self.assertIsNotNone(timed.call_args.kwargs['deadline'])
        self.assertEqual(timed.call_args.kwargs['margin'], STATEMENT_TIMEOUT_MARGIN)  # set again as time runs out

    def test_a_stored_value_set_says_whether_it_holds_a_code_system_in_one_query(self):
        provider = StoredValueSet(StoredRepository(self.two_v1, STORED_VS), self.context())
        with self.assertNumQueries(3):  # its stored expansion, its size, then whether a member is of the code system
            self.assertTrue(provider.holds_system(SIMPLE))
        self.assertFalse(provider.holds_system(OTHER))
        self.v2_rows['code2'].sources.add(self.private_v1)  # a private release holding a member: not the caller's
        self.assertFalse(provider.holds_system(PRIVATE))
        renamed = 'http://example.org/fhir/CodeSystem/simple-renamed'
        Source.objects.filter(id=self.v2.id).update(canonical_url=renamed)  # the release its members are reported in
        self.assertTrue(provider.holds_system(renamed))

    def test_a_pin_names_a_release_with_no_canonical_of_its_own_by_its_repository_s(self):
        """A release written before its HEAD had a canonical (core.sources.supplements.canonical_of)"""
        provider = StoredValueSet(StoredRepository(self.two_v1, STORED_VS), self.context())
        for canonical, held in ((SIMPLE, True), (None, True), ('', True), (OTHER, False)):
            Source.objects.filter(id=self.v2.id).update(canonical_url=canonical)
            with self.subTest(canonical):
                self.assertEqual(provider.holds_system(SIMPLE, 'v2'), held)
                self.assertFalse(provider.holds_system(SIMPLE, 'v1'))

    def test_a_deleted_release_is_no_release_a_member_is_in(self):
        provider = StoredValueSet(StoredRepository(self.two_v1, STORED_VS), self.context())
        for canonical in (SIMPLE, None):
            Source.objects.filter(id=self.v2.id).update(canonical_url=canonical, is_active=True)
            with self.subTest(canonical):
                self.assertTrue(provider.holds_system(SIMPLE, 'v2'))
                Source.objects.filter(id=self.v2.id).update(is_active=False)
                self.assertFalse(provider.holds_system(SIMPLE, 'v2'))

    def test_a_code_with_no_system_is_undecided_by_a_stored_scope(self):
        concept_map = {'resourceType': 'ConceptMap', 'url': MAP, 'version': '1', 'status': 'active',
                       'sourceUri': STORED_VS, 'group': [{'source': SIMPLE, 'target': OTHER, 'element': [
                           {'code': 'code2', 'target': [{'code': 'code2', 'equivalence': 'equivalent'}]}]}]}
        response = self.call('ConceptMap', '$translate', [
            {'name': 'url', 'valueUri': MAP}, {'name': 'code', 'valueCode': 'code2'}, *carried(concept_map)])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIn({'name': 'result', 'valueBoolean': False}, response.data['parameter'])

    def test_a_nul_character_is_a_bad_request_on_stored_content_too(self):
        for name, value in (('code', 'code2\x00'), ('system', f'{SIMPLE}\x00'), ('systemVersion', 'v2\x00')):
            given = {'system': SIMPLE, 'code': 'code2', name: value}
            with self.subTest(name):
                response = self.call('ValueSet', '$validate-code', [
                    {'name': 'url', 'valueUri': STORED_VS},
                    *({'name': key, 'valueString': item} for key, item in given.items())])
                self.assertEqual((response.status_code, response.data['issue'][0]['expression']), (400, [name]))

    def test_a_text_filter_on_a_stored_import_matches_any_name(self):
        importing = {'resourceType': 'ValueSet', 'url': CARRIED_VS, 'version': '1', 'status': 'active',
                     'compose': {'include': [{'valueSet': [STORED_VS]}]}}
        for designations in (False, True):
            with self.subTest(includeDesignations=designations):
                response = self.call('ValueSet', '$expand', [
                    {'name': 'url', 'valueUri': CARRIED_VS}, {'name': 'filter', 'valueString': 'heart'},
                    {'name': 'includeDesignations', 'valueBoolean': designations}, *carried(importing)])
                self.assertEqual(response.status_code, 200, response.data)
                self.assertEqual([item['code'] for item in response.data['expansion']['contains']], ['code2a'])
                self.assertEqual('designation' in response.data['expansion']['contains'][0], designations)
        response = self.call('ValueSet', '$expand', [
            {'name': 'url', 'valueUri': CARRIED_VS}, {'name': 'filter', 'valueString': 'heart'},
            {'name': 'designation', 'valueString': 'urn:ietf:bcp:47|fr'}, *carried(importing)])
        self.assertNotIn('designation', response.data['expansion']['contains'][0])

    def test_translate_without_a_map_named_beside_a_map_whose_scope_leaves_the_code_out(self):
        scope = {'resourceType': 'ValueSet', 'url': CARRIED_VS, 'version': '1', 'status': 'active',
                 'compose': {'include': [{'system': SIMPLE, 'concept': [{'code': 'code1'}]}]}}
        concept_map = {'resourceType': 'ConceptMap', 'url': MAP, 'status': 'active', 'sourceUri': CARRIED_VS,
                       'group': [{'source': SIMPLE, 'target': OTHER, 'element': [
                           {'code': 'code2', 'target': [{'code': 'code2', 'equivalence': 'equivalent'}]}]}]}
        self.same_with_and_without('ConceptMap', '$translate', [
            {'name': 'system', 'valueUri': SIMPLE}, {'name': 'code', 'valueCode': 'code2'}], concept_map, scope)

    def test_a_carried_value_set_including_a_stored_supplement_is_an_error(self):
        value_set = {'resourceType': 'ValueSet', 'url': CARRIED_VS, 'version': '1', 'status': 'active',
                     'compose': {'include': [{'system': SIMPLE}, {'system': STORED_SUPPLEMENT}]}}
        response = self.call('ValueSet', '$expand', [{'name': 'url', 'valueUri': CARRIED_VS}, *carried(value_set)])
        self.assertEqual(response.status_code // 100, 4, response.data)
        self.assertIn('CODESYSTEM_CS_NO_SUPPLEMENT', str(response.data))
