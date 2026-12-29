"""
Tests for ConceptMap $translate with the ConceptMaps a request carries (core.fhir.engine.translate), from the HL7
Terminology Ecosystem IG's translate and translate2 cases (hl7.fhir.uv.tx-ecosystem 1.11.0), over small fixtures
written from its CC0 test resources.
"""
import copy
from unittest.mock import patch

from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from core.common.tests import OCLTestCase
from core.concept_maps.constants import MAP_TYPE_EXTENSION
from core.fhir import outcomes
from core.fhir.engine import messages, translate
from core.fhir.engine.ig_fixtures import (
    concept_map_full, concept_map_novs, concept_map_othermap, concept_map_othermap2, translate_source,
    translate_source_vs, translate_target, translate_target_vs, engine_context)
from core.fhir.engine.outcome import Issue
from core.fhir.parameters import FhirParameters

SOURCE = 'http://hl7.org/fhir/test/CodeSystem/source'
TARGET = 'http://hl7.org/fhir/test/CodeSystem/target'
FULL = 'http://hl7.org/fhir/test/ConceptMap/full|0.1.0'
OTHERMAP = 'http://hl7.org/fhir/test/ConceptMap/othermap|0.1.0'
OTHERMAP2 = 'http://hl7.org/fhir/test/ConceptMap/othermap2|0.1.0'
SUITE = [translate_source(), translate_target(), concept_map_full(), concept_map_novs(), translate_source_vs(),
         translate_target_vs()]
SUITE2 = [translate_source(), translate_target(), concept_map_full(), concept_map_othermap(), concept_map_othermap2(),
          concept_map_novs(), translate_source_vs(), translate_target_vs()]


def run(inputs, resources=None):
    parameters = FhirParameters(
        [('tx-resource', copy.deepcopy(resource)) for resource in (SUITE if resources is None else resources)] +
        list(inputs))
    return translate.translate(parameters, engine_context(parameters))


def named(answer, name):
    return [item for item in answer if item['name'] == name]


def parts(match):
    return {part['name']: next(value for key, value in part.items() if key != 'name') for part in match['part']}


def result(answer):
    return named(answer, 'result')[0]['valueBoolean']


class ForwardTest(OCLTestCase):
    def assert_one_match(self, answer, code, relationship):
        matches = named(answer, 'match')
        self.assertEqual(len(matches), 1)
        found = parts(matches[0])
        self.assertEqual(found['concept'], {'system': TARGET, 'code': code})
        self.assertEqual(found['relationship'], relationship)
        self.assertEqual(found['originMap'], FULL)
        return found

    def test_source_code_and_system_translate_by_the_map_whose_scope_holds_them(self):
        answer = run([('sourceSystem', SOURCE), ('sourceCode', 'code-1'), ('targetSystem', TARGET)])
        found = self.assert_one_match(answer, 'code1', 'equivalent')
        self.assertEqual(found['sourceConcept'], {'system': SOURCE, 'code': 'code-1'})
        self.assertTrue(result(answer))
        self.assertEqual(named(answer, 'message'), [])

    def test_r4_input_names(self):
        for inputs in ([('system', SOURCE), ('code', 'code-1'), ('targetsystem', TARGET)],
                       [('coding', {'system': SOURCE, 'code': 'code-1'}), ('targetsystem', TARGET)],
                       [('codeableConcept', {'coding': [{'system': SOURCE, 'code': 'code-1'}]}),
                        ('targetsystem', TARGET)],
                       [('sourceCoding', {'system': SOURCE, 'code': 'code-1'}), ('targetSystem', TARGET)]):
            with self.subTest(inputs=inputs):
                self.assert_one_match(run(inputs), 'code1', 'equivalent')

    def test_element_and_target_comments(self):
        found = self.assert_one_match(
            run([('system', SOURCE), ('code', 'code-2'), ('targetsystem', TARGET)]), 'code2',
            'source-is-broader-than-target')
        self.assertEqual(found['sourceComment'], 'source comments')
        found = self.assert_one_match(
            run([('system', SOURCE), ('code', 'code-3'), ('targetsystem', TARGET)]), 'code3',
            'source-is-narrower-than-target')
        self.assertEqual(found['targetComment'], 'target comments')

    def test_not_related_to_is_no_translation_and_an_unknown_target_code_is_an_error(self):
        answer = run([('system', SOURCE), ('code', 'code-2b'), ('targetsystem', TARGET)])
        self.assert_one_match(answer, 'code2b', 'not-related-to')
        self.assertFalse(result(answer))
        errors = named(answer, 'error')
        self.assertEqual(len(errors), 1)
        self.assertIn('code2b', errors[0]['valueString'])
        self.assertIn(TARGET, errors[0]['valueString'])

    def test_no_map_is_a_match_without_a_concept(self):
        answer = run([('system', SOURCE), ('code', 'code-4'), ('targetsystem', TARGET)])
        found = parts(named(answer, 'match')[0])
        self.assertTrue(found['noMap'])
        self.assertNotIn('concept', found)
        self.assertNotIn('relationship', found)
        self.assertEqual(found['sourceComment'], 'This is not mapped')
        self.assertFalse(result(answer))

    def test_a_code_outside_every_scope_has_no_map_even_when_the_map_is_named(self):
        for extra in ([], [('url', 'http://hl7.org/fhir/test/ConceptMap/full')]):
            with self.subTest(extra=extra):
                answer = run([('system', SOURCE), ('code', 'code-6'), ('targetsystem', TARGET), *extra],
                             SUITE2)
                self.assertFalse(result(answer))
                self.assertEqual(named(answer, 'match'), [])
                self.assertIn('code-6', named(answer, 'message')[0]['valueString'])


class UnmappedTest(OCLTestCase):
    def test_fixed_gives_the_unmapped_code_with_its_display(self):
        answer = run([('system', SOURCE), ('code', 'code-5'), ('url', 'http://hl7.org/fhir/test/ConceptMap/full'),
                      ('targetsystem', TARGET)], SUITE2)
        matches = named(answer, 'match')
        self.assertEqual(len(matches), 1)
        found = parts(matches[0])
        self.assertEqual(found['concept'], {'system': TARGET, 'code': 'code4', 'display': 'code Number 4'})
        self.assertEqual(found['relationship'], 'related-to')
        self.assertTrue(result(answer))

    def test_other_map_delegates_and_the_match_stays_the_entering_maps(self):
        answer = run([('system', SOURCE), ('code', 'code-5'),
                      ('url', 'http://hl7.org/fhir/test/ConceptMap/othermap'), ('targetsystem', TARGET)], SUITE2)
        matches = named(answer, 'match')
        self.assertEqual(len(matches), 1)
        found = parts(matches[0])
        self.assertEqual(found['concept'], {'system': TARGET, 'code': 'code7', 'display': 'code Number 7'})
        self.assertEqual(found['originMap'], OTHERMAP)
        self.assertEqual(named(answer, 'used-conceptmap'), [{'name': 'used-conceptmap', 'valueUri': OTHERMAP2}])
        self.assertIn('code7', named(answer, 'error')[0]['valueString'])
        self.assertTrue(result(answer))

    def test_every_map_in_scope_answers_and_a_target_is_matched_once(self):
        answer = run([('system', SOURCE), ('code', 'code-5'), ('targetsystem', TARGET)], SUITE2)
        found = [parts(match) for match in named(answer, 'match')]
        self.assertEqual([(item['concept']['code'], item['originMap']) for item in found],
                         [('code4', FULL), ('code7', OTHERMAP)])
        self.assertEqual(len(named(answer, 'error')), 1)


class ReverseTest(OCLTestCase):
    def assert_reversed(self, answer):
        found = parts(named(answer, 'match')[0])
        self.assertEqual(found['concept'], {'system': TARGET, 'code': 'code1'})
        self.assertEqual(found['sourceConcept'], {'system': SOURCE, 'code': 'code-1'})
        self.assertEqual(found['relationship'], 'equivalent')
        self.assertTrue(result(answer))

    def test_r4_reverse(self):
        self.assert_reversed(run([('system', TARGET), ('code', 'code1'), ('reverse', True),
                                  ('targetsystem', SOURCE)], SUITE2))

    def test_target_code(self):
        self.assert_reversed(run([('targetsystem', TARGET), ('targetcode', 'code1'), ('system', SOURCE)], SUITE2))

    def test_reversing_a_source_code_finds_nothing_and_says_which_systems(self):
        answer = run([('system', SOURCE), ('code', 'code-1'), ('reverse', True), ('targetsystem', TARGET)], SUITE2)
        self.assertFalse(result(answer))
        message = named(answer, 'message')[0]['valueString']
        self.assertIn(SOURCE, message)
        self.assertIn(TARGET, message)


class MapFormsTest(OCLTestCase):
    def test_an_r4_concept_map_reads_as_its_r5_form(self):
        r4 = copy.deepcopy(concept_map_full())
        r4['sourceUri'], r4['targetUri'] = r4.pop('sourceScopeUri'), r4.pop('targetScopeUri')
        for element in r4['group'][0]['element']:
            for target in element.get('target', []):
                target['equivalence'] = translate.EQUIVALENCES[target.pop('relationship')]
            if element.pop('noMap', False):
                element['target'] = [{'equivalence': 'unmatched'}]
        resources = [translate_source(), translate_target(), r4, translate_source_vs(), translate_target_vs()]
        found = parts(named(run([('system', SOURCE), ('code', 'code-2'), ('targetsystem', TARGET)], resources),
                            'match')[0])
        self.assertEqual(found['relationship'], 'source-is-broader-than-target')
        found = parts(named(run([('system', SOURCE), ('code', 'code-4'), ('targetsystem', TARGET)], resources),
                            'match')[0])
        self.assertTrue(found['noMap'])

    def test_a_carried_map_type_rides_on_its_match_both_ways(self):
        """
        A target carrying OCL's map-type extension (as OCL's ConceptMap reads write it) gives its match that map type,
        forward and in reverse, beside the relationship and in R4 (OpenConceptLab/ocl_issues#2960).
        """
        carried = copy.deepcopy(concept_map_full())
        target = next(target for element in carried['group'][0]['element'] if element['code'] == 'code-1'
                      for target in element.get('target', []))
        target['extension'] = [{'url': MAP_TYPE_EXTENSION, 'valueString': 'MAPS TO'}]
        resources = [translate_source(), translate_target(), carried, translate_source_vs(), translate_target_vs()]
        for inputs in ([('system', SOURCE), ('code', 'code-1'), ('targetsystem', TARGET)],
                       [('system', TARGET), ('code', target['code']), ('reverse', True), ('targetsystem', SOURCE)]):
            [match] = named(run(inputs, resources), 'match')
            self.assertEqual(match['extension'], [{'url': MAP_TYPE_EXTENSION, 'valueString': 'MAPS TO'}], inputs)
            self.assertEqual(translate.as_r4([match])[0]['extension'], match['extension'], inputs)
        [match] = named(run([('system', SOURCE), ('code', 'code-1'), ('targetsystem', TARGET)]), 'match')
        self.assertNotIn('extension', match)  # a target without it: none
        # the same target again with another map type: one match, with both
        element = next(element for element in carried['group'][0]['element'] if element['code'] == 'code-1')
        element['target'].append({**target, 'extension': [{'url': MAP_TYPE_EXTENSION, 'valueString': 'Q-AND-A'}]})
        for inputs in ([('system', SOURCE), ('code', 'code-1'), ('targetsystem', TARGET)],
                       [('system', TARGET), ('code', target['code']), ('reverse', True), ('targetsystem', SOURCE)]):
            [match] = named(run(inputs, resources), 'match')
            self.assertEqual([extension['valueString'] for extension in match['extension']], ['MAPS TO', 'Q-AND-A'],
                             inputs)
        # another map with the same target: its map type isn't this match's, which names only the first map
        other = copy.deepcopy(carried)
        other['url'] = 'http://hl7.org/fhir/test/ConceptMap/other'
        for item in next(element for element in other['group'][0]['element'] if element['code'] == 'code-1')['target']:
            item['extension'] = [{'url': MAP_TYPE_EXTENSION, 'valueString': 'REPLACED BY'}]
        [match] = named(run([('system', SOURCE), ('code', 'code-1'), ('targetsystem', TARGET)], resources + [other]),
                        'match')
        self.assertEqual(parts(match)['originMap'], FULL)
        self.assertEqual([extension['valueString'] for extension in match['extension']], ['MAPS TO', 'Q-AND-A'])
        target['extension'] = True  # not a list: no map type, and no error
        [match] = named(run([('system', SOURCE), ('code', 'code-1'), ('targetsystem', TARGET)], resources), 'match')
        self.assertEqual([extension['valueString'] for extension in match['extension']], ['Q-AND-A'])
        # read as a ConceptMap write reads it: only a valueString, of one extension
        for extension in ([{'url': MAP_TYPE_EXTENSION, 'valueCode': 'MAPS TO'}],
                          [{'url': MAP_TYPE_EXTENSION, 'valueString': 'MAPS TO'}] * 2):
            with self.subTest(extension):
                target['extension'] = extension
                [match] = named(run([('system', SOURCE), ('code', 'code-1'), ('targetsystem', TARGET)], resources),
                                'match')
                self.assertEqual([extension['valueString'] for extension in match['extension']], ['Q-AND-A'])

    def test_a_map_naming_a_value_set_in_place_of_a_code_is_refused(self):
        with_value_set = copy.deepcopy(concept_map_full())
        with_value_set['group'][0]['element'][0]['target'] = [
            {'valueSet': 'http://hl7.org/fhir/test/ValueSet/target', 'relationship': 'equivalent'}]
        with self.assertRaises(Issue) as raised:
            run([('system', SOURCE), ('code', 'code-1'), ('targetsystem', TARGET)],
                [translate_source(), translate_target(), with_value_set, translate_source_vs(), translate_target_vs()])
        self.assertEqual(raised.exception.code, 'not-supported')
        self.assertIn('ConceptMap.group[0].element[0].target[0]', raised.exception.expression)

    def test_a_url_naming_no_map_is_not_found(self):
        with self.assertRaises(Issue) as raised:
            run([('system', SOURCE), ('code', 'code-1'), ('url', 'http://example.org/ConceptMap/none')])
        self.assertEqual(raised.exception.status, 404)

    def test_no_concept_is_a_bad_request(self):
        with self.assertRaises(Issue) as raised:
            run([('targetsystem', TARGET)])
        self.assertEqual(raised.exception.status, 400)


class AsR4Test(OCLTestCase):
    def test_relationship_is_equivalence_and_origin_map_is_also_source(self):
        written = translate.as_r4(run([('system', SOURCE), ('code', 'code-2'), ('targetsystem', TARGET)]))
        found = parts(named(written, 'match')[0])
        self.assertNotIn('relationship', found)
        self.assertEqual(found['equivalence'], 'narrower')
        self.assertEqual(found['source'], FULL)
        self.assertEqual(found['originMap'], FULL)


class NarrowingTest(OCLTestCase):
    def test_in_reverse_the_target_scope_holds_the_code_and_the_source_scope_the_answer(self):
        inputs = [('system', TARGET), ('code', 'code1'), ('reverse', True), ('targetsystem', SOURCE)]
        found = run(inputs + [('target', 'http://hl7.org/fhir/test/ValueSet/target'),
                              ('source', 'http://hl7.org/fhir/test/ValueSet/source')], SUITE2)
        self.assertTrue(result(found))
        narrowed = copy.deepcopy(translate_source_vs())
        narrowed['compose']['include'][0]['concept'] = [{'code': 'code-2'}]
        narrowed['url'] = 'http://hl7.org/fhir/test/ValueSet/source-narrow'
        left_out = run(inputs + [('source', 'http://hl7.org/fhir/test/ValueSet/source-narrow')], SUITE2 + [narrowed])
        self.assertFalse(result(left_out))

    def test_a_group_of_another_version_of_the_source_does_not_apply(self):
        two = concept_map_full()
        two['group'][0]['source'] = f'{SOURCE}|0.1.0'
        other = copy.deepcopy(two['group'][0])
        other['source'] = f'{SOURCE}|0.2.0'
        other['element'] = [{'code': 'code-1', 'target': [{'code': 'code3', 'relationship': 'equivalent'}]}]
        two['group'].append(other)
        resources = [translate_source(), translate_target(), two, translate_source_vs(), translate_target_vs()]
        answer = run([('coding', {'system': SOURCE, 'code': 'code-1', 'version': '0.1.0'}),
                      ('targetsystem', TARGET)], resources)
        self.assertEqual([parts(match)['concept']['code'] for match in named(answer, 'match')], ['code1'])

    def test_a_target_under_conditions_is_refused(self):
        conditional = concept_map_full()
        conditional['group'][0]['element'][0]['target'][0]['dependsOn'] = [
            {'attribute': 'specimen', 'valueCode': 'blood'}]
        with self.assertRaises(Issue) as raised:
            run([('system', SOURCE), ('code', 'code-1'), ('targetsystem', TARGET)],
                [translate_source(), translate_target(), conditional, translate_source_vs(), translate_target_vs()])
        self.assertEqual(raised.exception.code, 'not-supported')

    def test_a_scope_that_is_not_text_is_a_bad_request(self):
        with self.assertRaises(outcomes.InvalidError):
            run([('system', SOURCE), ('code', 'code-1'), ('source', {'system': SOURCE, 'code': 'code-1'})])

    def test_a_delegated_map_answers_only_within_its_own_scope(self):
        narrow_vs = copy.deepcopy(translate_source_vs())
        narrow_vs['url'] = 'http://hl7.org/fhir/test/ValueSet/source-narrow'
        narrow_vs['compose']['include'][0]['concept'] = [{'code': 'code-1'}]
        othermap2 = concept_map_othermap2()
        othermap2['sourceScopeUri'] = narrow_vs['url']
        answer = run([('system', SOURCE), ('code', 'code-5'), ('url', 'http://hl7.org/fhir/test/ConceptMap/othermap'),
                      ('targetsystem', TARGET)],
                     [translate_source(), translate_target(), concept_map_othermap(), othermap2, translate_source_vs(),
                      translate_target_vs(), narrow_vs])
        self.assertEqual(named(answer, 'match'), [])
        self.assertFalse(result(answer))

    def test_targets_in_two_releases_stay_apart_and_say_which(self):
        two = concept_map_full()
        two['group'][0]['target'] = f'{TARGET}|0.1.0'
        other = copy.deepcopy(two['group'][0])
        other['target'] = f'{TARGET}|0.2.0'
        two['group'].append(other)
        resources = [translate_source(), translate_target(), two, translate_source_vs(), translate_target_vs()]
        answer = run([('system', SOURCE), ('code', 'code-1'), ('targetsystem', TARGET)], resources)
        self.assertEqual(sorted(parts(match)['concept'].get('version') for match in named(answer, 'match')),
                         ['0.1.0', '0.2.0'])

    def test_a_codeable_concept_without_a_list_of_codings_is_a_bad_request(self):
        with self.assertRaises(outcomes.InvalidError):
            run([('codeableConcept', {'coding': 1}), ('targetsystem', TARGET)])

    def test_a_scope_value_set_that_needs_a_supplement_is_refused(self):
        scope = translate_source_vs()
        scope['extension'] = [{'url': 'http://hl7.org/fhir/StructureDefinition/valueset-supplement',
                               'valueCanonical': 'http://example.org/CodeSystem/none-such'}]
        with self.assertRaises(Issue) as raised:
            run([('system', SOURCE), ('code', 'code-1'), ('targetsystem', TARGET)],
                [translate_source(), translate_target(), concept_map_full(), scope, translate_target_vs()])
        self.assertEqual(raised.exception.message_id, 'VALUESET_SUPPLEMENT_MISSING')

    def test_a_case_insensitive_source_matches_the_map_whatever_the_case(self):
        source = translate_source()
        source['caseSensitive'] = False
        answer = run([('system', SOURCE), ('code', 'CODE-1'), ('targetsystem', TARGET)],
                     [source, translate_target(), concept_map_full(), translate_target_vs()])
        self.assertEqual([parts(match)['concept']['code'] for match in named(answer, 'match')], ['code1'])

    def test_source_releases_stay_apart_and_say_which(self):
        two = concept_map_full()
        two['group'][0]['source'] = f'{SOURCE}|0.1.0'
        other = copy.deepcopy(two['group'][0])
        other['source'] = f'{SOURCE}|0.2.0'
        two['group'].append(other)
        answer = run([('system', SOURCE), ('code', 'code-1'), ('targetsystem', TARGET)],
                     [translate_source(), translate_target(), two, translate_target_vs()])
        self.assertEqual(sorted(parts(match)['sourceConcept'].get('version') for match in named(answer, 'match')),
                         ['0.1.0', '0.2.0'])

    def test_a_scope_the_map_contains(self):
        contained = concept_map_full()
        subset = copy.deepcopy(translate_source_vs())
        subset.update({'id': 'subset', 'url': 'http://example.org/ValueSet/subset'})
        subset['compose']['include'][0]['concept'] = [{'code': 'code-2'}]
        contained['contained'] = [subset]
        contained['sourceScopeUri'] = '#subset'
        answer = run([('system', SOURCE), ('code', 'code-1'), ('targetsystem', TARGET)],
                     [translate_source(), translate_target(), contained, translate_target_vs()])
        self.assertFalse(result(answer))

    def test_a_supplement_an_imported_scope_needs_is_refused(self):
        inner = translate_source_vs()
        inner['url'] = 'http://example.org/ValueSet/inner'
        inner['extension'] = [{'url': 'http://hl7.org/fhir/StructureDefinition/valueset-supplement',
                               'valueCanonical': 'http://example.org/CodeSystem/none-such'}]
        outer = {'resourceType': 'ValueSet', 'url': 'http://hl7.org/fhir/test/ValueSet/source', 'status': 'active',
                 'compose': {'include': [{'valueSet': ['http://example.org/ValueSet/inner']}]}}
        with self.assertRaises(Issue) as raised:
            run([('system', SOURCE), ('code', 'code-1'), ('targetsystem', TARGET)],
                [translate_source(), translate_target(), concept_map_full(), inner, outer, translate_target_vs()])
        self.assertEqual(raised.exception.message_id, 'VALUESET_SUPPLEMENT_MISSING')

    def test_a_coding_with_a_part_that_is_not_text_is_a_bad_request(self):
        with self.assertRaises(outcomes.InvalidError):
            run([('codeableConcept', {'coding': [{'system': {'x': 1}, 'code': 'code-1'}]}),
                 ('targetsystem', TARGET)])

    def test_a_scope_given_without_its_definition_does_not_rule_a_code_out(self):
        contained = concept_map_full()
        contained['contained'] = [{'resourceType': 'ValueSet', 'id': 'scope', 'status': 'active', 'expansion': {
            'timestamp': '2026-11-29T00:00:00Z', 'contains': [{'system': SOURCE, 'code': 'code-1'}]}}]
        contained['sourceScopeUri'] = '#scope'
        answer = run([('system', SOURCE), ('code', 'code-2'), ('targetsystem', TARGET)],
                     [translate_source(), translate_target(), contained, translate_target_vs()])
        self.assertTrue(result(answer))  # code-2 isn't in the expansion, but the expansion doesn't settle it

    def test_case_is_compared_as_the_groups_release_compares_it(self):
        sensitive, insensitive = translate_source(), translate_source()
        insensitive.update({'version': '0.2.0', 'caseSensitive': False})
        pinned = concept_map_full()
        pinned['group'][0]['source'] = f'{SOURCE}|0.1.0'
        answer = run([('system', SOURCE), ('code', 'CODE-1'), ('targetsystem', TARGET)],
                     [sensitive, insensitive, translate_target(), pinned, translate_target_vs()])
        self.assertEqual([parts(match)['concept']['code'] for match in named(answer, 'match')], ['code4'])

    def test_a_fallback_and_an_explicit_match_of_one_release_are_one_match(self):
        explicit = concept_map_full()
        explicit['group'][0]['source'] = f'{SOURCE}|0.1.0'
        fallback = copy.deepcopy(explicit)
        fallback.update({'url': 'http://example.org/ConceptMap/fallback', 'id': 'fallback'})
        fallback['group'][0]['element'] = []
        fallback['group'][0]['unmapped'] = {'mode': 'fixed', 'code': 'code1', 'relationship': 'equivalent'}
        answer = run([('system', SOURCE), ('code', 'code-1'), ('targetsystem', TARGET)],
                     [translate_source(), translate_target(), explicit, fallback, translate_target_vs()])
        self.assertEqual([parts(match)['concept']['code'] for match in named(answer, 'match')], ['code1'])

    def test_case_is_compared_as_a_release_without_its_concepts_says(self):
        stub = {'resourceType': 'CodeSystem', 'url': SOURCE, 'version': '0.1.0', 'status': 'active',
                'content': 'not-present', 'caseSensitive': False}
        pinned = concept_map_full()
        pinned['group'][0]['source'] = f'{SOURCE}|0.1.0'
        answer = run([('system', SOURCE), ('code', 'CODE-1'), ('targetsystem', TARGET)],
                     [stub, translate_target(), pinned, translate_target_vs()])
        self.assertEqual([parts(match)['concept']['code'] for match in named(answer, 'match')], ['code1'])

    def test_a_group_version_that_is_not_text_is_a_bad_request(self):
        broken = concept_map_full()
        broken['group'][0]['sourceVersion'] = ['0.1.0']
        with self.assertRaises(outcomes.InvalidError):
            run([('system', SOURCE), ('code', 'code-1'), ('targetsystem', TARGET)],
                [translate_source(), translate_target(), broken, translate_source_vs(), translate_target_vs()])

    def test_a_global_supplement_of_another_target_release_is_not_in_play(self):
        supplement = {'resourceType': 'CodeSystem', 'url': 'http://example.org/CodeSystem/target-de', 'version': '1',
                      'status': 'active', 'content': 'supplement', 'supplements': f'{TARGET}|0.2.0',
                      'extension': [{'url': 'http://hl7.org/fhir/StructureDefinition/codesystem-supplement-global',
                                     'valueBoolean': True}]}
        answer = run([('system', SOURCE), ('code', 'code-1'), ('targetsystem', TARGET)], SUITE + [supplement])
        self.assertTrue(result(answer))


class SizeTest(OCLTestCase):
    """What many matches cost: a cap on those listed, and what they have in common worked out once"""
    @staticmethod
    def wide(count, **fields):
        """A map of code-1 to `count` codes of the target code system, which defines none of them"""
        wide = concept_map_full()
        wide['group'][0]['element'] = [{'code': 'code-1', 'target': [
            {'code': f'wide-{index}', 'relationship': 'equivalent', **fields} for index in range(count)]}]
        return [translate_source(), translate_target(), wide, translate_source_vs(), translate_target_vs()]

    INPUTS = [('system', SOURCE), ('code', 'code-1'), ('targetsystem', TARGET)]

    def test_more_matches_than_the_limit_are_cut_and_the_answer_says_so(self):
        with override_settings(FHIR_TRANSLATE_MATCH_LIMIT=3):
            answer = run(self.INPUTS, self.wide(4))
            self.assertEqual([parts(match)['concept']['code'] for match in named(answer, 'match')],
                             ['wide-0', 'wide-1', 'wide-2'])
            self.assertEqual(named(answer, 'message')[0]['valueString'], 'Only the first 3 matches are listed.')
            self.assertTrue(result(answer))
            self.assertEqual(len(named(answer, 'error')), 3)  # the codes left out aren't checked
            within = run(self.INPUTS, self.wide(3))
        self.assertEqual((len(named(within, 'match')), named(within, 'message')), (3, []))

    def test_a_supplement_of_a_match_past_the_limit_s_system_is_refused_too(self):
        supplement = {'resourceType': 'CodeSystem', 'url': 'http://example.org/CodeSystem/target-de', 'version': '1',
                      'status': 'active', 'content': 'supplement', 'supplements': TARGET,
                      'extension': [{'url': 'http://hl7.org/fhir/StructureDefinition/codesystem-supplement-global',
                                     'valueBoolean': True}]}
        carried = self.wide(1)
        other = copy.deepcopy(carried[2]['group'][0])
        other['target'] = 'http://example.org/CodeSystem/elsewhere'
        other['element'][0]['target'][0]['relationship'] = 'not-related-to'
        carried[2]['group'].insert(0, other)
        for limit in (1, 5):
            with self.subTest(limit), override_settings(FHIR_TRANSLATE_MATCH_LIMIT=limit), \
                    self.assertRaises(Issue) as raised:
                run(self.INPUTS[:2], [*carried, supplement])
            self.assertEqual(raised.exception.code, 'not-supported')

    def test_no_map_answers_count_too(self):
        nowhere = self.wide(1)
        nowhere[2]['group'][0]['element'] = [{'code': 'code-1', 'noMap': True, 'target': [
            {'code': 'code1', 'relationship': 'equivalent'}]}]
        with override_settings(FHIR_TRANSLATE_MATCH_LIMIT=1):
            answer = run(self.INPUTS, nowhere)
        self.assertEqual((len(named(answer, 'match')), len(named(answer, 'message'))), (1, 1))

    def test_a_match_past_the_limit_still_counts_towards_the_result(self):
        mixed = self.wide(3)
        targets = mixed[2]['group'][0]['element'][0]['target']
        targets[0]['relationship'] = targets[1]['relationship'] = 'not-related-to'
        with override_settings(FHIR_TRANSLATE_MATCH_LIMIT=1):
            answer = run(self.INPUTS, mixed)
            self.assertEqual((result(answer), len(named(answer, 'match')), len(named(answer, 'message'))), (True, 1, 1))
            targets.pop()
            self.assertFalse(result(run(self.INPUTS, mixed)))

    def test_a_scope_and_a_target_code_system_are_resolved_once(self):
        def defined(count):
            """A map of code-1 to `count` codes the target code system defines"""
            carried = self.wide(count)
            for number, target in enumerate(carried[2]['group'][0]['element'][0]['target'], start=1):
                target['code'] = f'code{number}'
            return carried
        scoped = [*self.INPUTS, ('targetScope', translate_target_vs()['url'])]
        with patch.object(translate, 'membership_of', wraps=translate.membership_of) as memberships, \
                patch.object(translate, 'code_system_resolution', wraps=translate.code_system_resolution) as resolved:
            self.assertEqual(len(named(run(scoped, defined(1)), 'match')), 1)
            once = memberships.call_count, resolved.call_count
            memberships.reset_mock()
            resolved.reset_mock()
            self.assertEqual(len(named(run(scoped, defined(5)), 'match')), 5)
        self.assertEqual((memberships.call_count, resolved.call_count), once)
        self.assertEqual([call.args[2] for call in resolved.call_args_list].count(TARGET), 1)


    def test_the_listed_target_codes_are_looked_up_together(self):
        """One read of the target code system's rows, however many matches: and each code it doesn't define is said, in
        the matches' order"""
        def carried(count):
            resources = self.wide(count)
            for index, target in enumerate(resources[2]['group'][0]['element'][0]['target']):
                target['code'] = f'code{index}' if index % 2 else f'wide-{index}'
            return resources

        def asked(count):
            with CaptureQueriesContext(connection) as context:
                answer = run(self.INPUTS, carried(count))
            self.assertEqual([error['valueString'] for error in named(answer, 'error')], [
                messages.text('translate_target_code_invalid', code=f'wide-{index}', system=TARGET)
                for index in range(0, count, 2)])
            return len(context.captured_queries)
        self.assertEqual(asked(2), asked(6))

    def test_a_target_code_system_named_with_its_version_and_without_is_read_once(self):
        resources = self.wide(1)
        versioned = copy.deepcopy(resources[2]['group'][0])
        versioned['target'] = f"{TARGET}|{resources[1]['version']}"
        versioned['element'][0]['target'][0]['code'] = 'other'
        resources[2]['group'].append(versioned)
        with patch.object(translate, 'defined_codes', wraps=translate.defined_codes) as looked_up:
            answer = run(self.INPUTS, resources)
        self.assertEqual([parts(match)['concept']['code'] for match in named(answer, 'match')], ['wide-0', 'other'])
        self.assertEqual(len(named(answer, 'error')), 2)
        self.assertEqual(looked_up.call_count, 1)

    def test_a_target_code_in_another_case_is_defined_where_case_doesnt_matter(self):
        for case_sensitive, errors in ((True, 1), (False, 0)):
            resources = self.wide(1)
            resources[1]['caseSensitive'] = case_sensitive
            resources[2]['group'][0]['element'][0]['target'][0]['code'] = 'CODE1'
            with self.subTest(case_sensitive=case_sensitive):
                self.assertEqual(len(named(run(self.INPUTS, resources), 'error')), errors)


class UnmatchedTest(OCLTestCase):
    def test_an_r4_unmatched_target_is_no_map_whether_or_not_it_has_a_code(self):
        for code in ({}, {'code': 'code1'}):
            r4 = concept_map_full()
            r4['group'][0]['element'] = [{'code': 'code-1', 'target': [
                {**code, 'equivalence': 'unmatched', 'comment': 'nothing fits'}]}]
            with self.subTest(code):
                answer = run([('system', SOURCE), ('code', 'code-1'), ('targetsystem', TARGET)],
                             [translate_source(), translate_target(), r4, translate_source_vs(),
                              translate_target_vs()])
                (match,) = named(answer, 'match')
                found = parts(match)
                self.assertEqual((found['noMap'], found['sourceComment']), (True, 'nothing fits'))
                self.assertNotIn('concept', found)
                self.assertFalse(result(answer))

    def test_the_element_s_comment_is_kept_beside_it(self):
        r4 = concept_map_full()
        r4['group'][0]['element'] = [{'code': 'code-1', 'extension': [
            {'url': translate.ELEMENT_COMMENT, 'valueString': 'about the source'}],
                                      'target': [{'equivalence': 'unmatched', 'comment': 'nothing fits'}]}]
        answer = run([('system', SOURCE), ('code', 'code-1'), ('targetsystem', TARGET)],
                     [translate_source(), translate_target(), r4, translate_source_vs(), translate_target_vs()])
        found = parts(named(answer, 'match')[0])
        self.assertEqual((found['sourceComment'], found['targetComment']), ('about the source', 'nothing fits'))

    def test_one_that_depends_on_a_condition_is_refused_as_any_conditional_target_is(self):
        for code in ({}, {'code': 'code1'}):
            r4 = concept_map_full()
            r4['group'][0]['element'] = [{'code': 'code-1', 'target': [
                {**code, 'equivalence': 'unmatched', 'dependsOn': [{'property': 'http://x', 'value': 'y'}]}]}]
            with self.subTest(code), self.assertRaises(Issue) as raised:
                run([('system', SOURCE), ('code', 'code-1'), ('targetsystem', TARGET)],
                    [translate_source(), translate_target(), r4, translate_source_vs(), translate_target_vs()])
            self.assertEqual(raised.exception.code, 'not-supported')

    def test_each_source_release_s_is_a_match_of_its_own(self):
        r4 = concept_map_full()
        group = {**r4['group'][0], 'element': [{'code': 'code-1', 'target': [{'equivalence': 'unmatched'}]}]}
        r4['group'] = [{**group, 'source': SOURCE, 'sourceVersion': version} for version in ('0.1.0', '0.2.0')]
        answer = run([('system', SOURCE), ('code', 'code-1'), ('targetsystem', TARGET)],
                     [translate_source(), translate_target(), r4, translate_source_vs(), translate_target_vs()])
        self.assertEqual([parts(match)['sourceConcept']['version'] for match in named(answer, 'match')],
                         ['0.1.0', '0.2.0'])

    def test_an_unmapped_relationship_that_is_no_code_is_a_bad_request(self):
        r4 = concept_map_full()
        r4['group'][0].update(element=[], unmapped={'mode': 'fixed', 'code': 'code1', 'extension': [
            {'url': translate.UNMAPPED_RELATIONSHIP, 'valueCoding': {'code': 'not-related-to'}}]})
        with self.assertRaises(outcomes.InvalidError):
            run([('system', SOURCE), ('code', 'code-1'), ('targetsystem', TARGET)],
                [translate_source(), translate_target(), r4, translate_source_vs(), translate_target_vs()])
