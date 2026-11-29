"""
Tests for ValueSet $expand of value sets a request carries (core.fhir.engine.expand), from the HL7 Terminology
Ecosystem IG's expansion cases (hl7.fhir.uv.tx-ecosystem 1.11.0: simple-cases, parameters, search, overload,
deprecated, fragment, big), over small fixtures written from its CC0 test resources.
"""
import copy
import itertools
import re
import unittest
from unittest.mock import patch

from core.fhir.engine import expand, operations, validate
from core.fhir.engine.context import TxContext
from core.fhir.engine.valuesets import ValueSetCompose
from core.fhir.engine.ig_fixtures import (
    deprecated_cs, deprecating_vs, draft_cs, fragment_cs, fragment_vs, overload_1, overload_2, overload_all,
    overload_all_merged, search_all, search_cs, search_filter, simple_active, simple_all, simple_enumerated,
    simple_full, simple_isa, withdrawn_vs, engine_context, NothingStored)
from core.fhir.engine.outcome import Issue
from core.fhir.parameters import FhirParameters

SIMPLE_URL = 'http://hl7.org/fhir/test/CodeSystem/simple'
SIMPLE_SUITE = [simple_full(), simple_all(), simple_active(), simple_enumerated(), simple_isa()]
STATUS = {'code': 'status', 'uri': 'http://hl7.org/fhir/concept-properties#status'}


def run(inputs, resources=None, headers=None):
    parameters = FhirParameters(
        [('tx-resource', copy.deepcopy(resource)) for resource in (SIMPLE_SUITE if resources is None else resources)] +
        list(inputs), headers)
    return expand.expand(parameters, engine_context(parameters, validating=False))


def codes(contains):
    return [entry['code'] for entry in contains or []]


def tree(contains):
    """The nesting of an expansion.contains, as (code, [children...])."""
    return [(entry['code'], tree(entry.get('contains'))) for entry in contains or []]


def by_code(answer):
    return {entry['code']: entry for entry in answer['expansion']['contains']}


def parameter(answer, name):
    return [item for item in answer['expansion']['parameter'] if item['name'] == name]


class WholeCodeSystemTest(unittest.TestCase):
    def setUp(self):
        self.answer = run([('url', 'http://hl7.org/fhir/test/ValueSet/simple-all'), ('excludeNested', True)])
        self.expansion = self.answer['expansion']

    def test_every_code_flat_with_the_total(self):
        self.assertEqual(codes(self.expansion['contains']),
                         ['code1', 'code2', 'code2a', 'code2aI', 'code2aII', 'code2b', 'code3'])
        self.assertEqual(self.expansion['total'], 7)
        self.assertNotIn('offset', self.expansion)

    def test_an_inactive_abstract_code_says_so_and_why(self):
        code2 = self.expansion['contains'][1]
        self.assertEqual(code2, {'system': SIMPLE_URL, 'code': 'code2', 'display': 'Display 2', 'abstract': True,
                                 'inactive': True, 'property': [{'code': 'status', 'valueCode': 'retired'}]})
        self.assertEqual(self.expansion['property'], [STATUS])

    def test_identifier_timestamp_and_parameters(self):
        self.assertRegex(self.expansion['identifier'], r'^urn:uuid:[0-9a-f-]{36}$')
        self.assertRegex(self.expansion['timestamp'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$')
        self.assertEqual(parameter(self.answer, 'excludeNested'), [{'name': 'excludeNested', 'valueBoolean': True}])
        self.assertEqual(parameter(self.answer, 'used-codesystem'),
                         [{'name': 'used-codesystem', 'valueUri': f'{SIMPLE_URL}|0.1.0'}])

    def test_the_value_sets_metadata_without_its_definition(self):
        self.assertEqual({key: value for key, value in self.answer.items() if key != 'expansion'}, {
            'resourceType': 'ValueSet', 'id': 'simple-all', 'url': 'http://hl7.org/fhir/test/ValueSet/simple-all',
            'version': '5.0.0', 'name': 'SimpleValueSetAll', 'title': 'Simple ValueSet All', 'status': 'active',
            'experimental': False, 'date': '2023-04-01', 'publisher': 'FHIR Project'})


class HierarchyTest(unittest.TestCase):
    def test_a_whole_code_system_nests_as_it_does(self):
        answer = run([('url', 'http://hl7.org/fhir/test/ValueSet/simple-all'), ('excludeNested', False)])
        self.assertEqual(tree(answer['expansion']['contains']), [
            ('code1', []), ('code2', [('code2a', [('code2aI', []), ('code2aII', [])]), ('code2b', [])]),
            ('code3', [])])
        self.assertEqual(answer['expansion']['total'], 7)

    def test_an_enumeration_is_flat(self):
        answer = run([('url', 'http://hl7.org/fhir/test/ValueSet/simple-enumerated'), ('excludeNested', False)])
        self.assertEqual(tree(answer['expansion']['contains']),
                         [('code1', []), ('code2', []), ('code3', []), ('code2a', []), ('code2b', [])])

    def test_is_a_nests_under_the_code_named(self):
        answer = run([('url', 'http://hl7.org/fhir/test/ValueSet/simple-filter-isa')])
        self.assertEqual(tree(answer['expansion']['contains']), [
            ('code2', [('code2a', [('code2aI', []), ('code2aII', [])]), ('code2b', [])])])

    def test_a_code_left_out_lifts_its_children_to_its_place(self):
        answer = run([('url', 'http://hl7.org/fhir/test/ValueSet/simple-all'), ('activeOnly', True)])
        self.assertEqual(tree(answer['expansion']['contains']), [
            ('code1', []), ('code2a', [('code2aI', []), ('code2aII', [])]), ('code2b', []), ('code3', [])])
        self.assertNotIn('property', answer['expansion'])
        self.assertEqual(parameter(answer, 'activeOnly'), [{'name': 'activeOnly', 'valueBoolean': True}])

    def test_a_page_is_flat(self):
        answer = run([('url', 'http://hl7.org/fhir/test/ValueSet/simple-all'), ('count', 3), ('offset', 1)])
        self.assertEqual(tree(answer['expansion']['contains']), [('code2', []), ('code2a', []), ('code2aI', [])])
        self.assertEqual(answer['expansion']['offset'], 1)
        self.assertEqual(answer['expansion']['total'], 7)


class ContentTest(unittest.TestCase):
    def test_designations_leave_out_the_display(self):
        answer = run([('url', 'http://hl7.org/fhir/test/ValueSet/simple-enumerated'), ('excludeNested', True),
                      ('includeDesignations', True)])
        entries = by_code(answer)
        self.assertEqual(entries['code1']['designation'], [{
            'use': {'system': 'http://hl7.org/fhir/test/CodeSystem/designations', 'code': 'olde-english'},
            'value': 'mine own first code'}])
        self.assertNotIn('designation', entries['code3'])

    def test_properties_asked_for_are_returned_and_declared_and_unknown_ones_ignored(self):
        answer = run([('url', 'http://hl7.org/fhir/test/ValueSet/simple-all'), ('excludeNested', True),
                      ('property', 'prop'), ('property', 'x-unknown-property')])
        expansion = answer['expansion']
        self.assertEqual(sorted(expansion['property'], key=lambda item: item['code']), [
            {'code': 'prop', 'uri': 'http://hl7.org/fhir/test/CodeSystem/properties#prop'}, STATUS])
        self.assertEqual(expansion['contains'][1]['property'], [
            {'code': 'status', 'valueCode': 'retired'}, {'code': 'prop', 'valueCode': 'new'}])
        self.assertEqual(expansion['contains'][0]['property'], [{'code': 'prop', 'valueCode': 'old'}])

    def test_definition_is_a_property(self):
        answer = run([('url', 'http://hl7.org/fhir/test/ValueSet/simple-enumerated'), ('excludeNested', True),
                      ('property', 'definition')])
        self.assertIn({'code': 'definition', 'uri': 'http://hl7.org/fhir/concept-properties#definition'},
                      answer['expansion']['property'])
        self.assertEqual(by_code(answer)['code3']['property'],
                         [{'code': 'definition', 'valueString': 'Serum Cholesterol'}])

    def test_count_zero_is_the_total_alone(self):
        answer = run([('url', 'http://hl7.org/fhir/test/ValueSet/simple-all'), ('count', 0)])
        self.assertEqual(answer['expansion']['total'], 7)
        self.assertNotIn('contains', answer['expansion'])
        self.assertEqual(parameter(answer, 'count'), [{'name': 'count', 'valueInteger': 0}])

    def test_the_value_sets_own_concept_extensions_are_repeated(self):
        answer = run([('url', 'http://hl7.org/fhir/test/ValueSet/deprecating')], [draft_cs(), deprecating_vs()])
        entries = {entry['code']: entry for entry in answer['expansion']['contains']}
        self.assertEqual(entries['code2']['extension'], [
            {'url': 'http://hl7.org/fhir/StructureDefinition/valueset-deprecated', 'valueCode': 'true'}])
        self.assertNotIn('extension', entries['code1'])


class SizeTest(unittest.TestCase):
    def test_more_codes_than_the_limit_is_too_costly_unless_paged(self):
        headers = {'X-TOO-COSTLY-THRESHOLD': '5'}
        with self.assertRaises(Issue) as raised:
            run([('url', 'http://hl7.org/fhir/test/ValueSet/simple-all')], headers=headers)
        self.assertEqual(raised.exception.tx_issue_type, 'too-costly')
        self.assertEqual(raised.exception.message_id, 'VALUESET_TOO_COSTLY')
        answer = run([('url', 'http://hl7.org/fhir/test/ValueSet/simple-all'), ('count', 5), ('offset', 0)],
                     headers=headers)
        self.assertEqual(len(answer['expansion']['contains']), 5)
        self.assertEqual(answer['expansion']['offset'], 0)


class TextFilterTest(unittest.TestCase):
    SUITE = [search_cs(), search_all(), search_filter()]

    def test_a_whole_code_system_searched_is_flat(self):
        answer = run([('url', 'http://hl7.org/fhir/test/ValueSet/search-all'), ('filter', 'data')], self.SUITE)
        self.assertEqual(tree(answer['expansion']['contains']), [
            ('data-exchange', []), ('data-exchange1', []), ('data-exchange2', []), ('data-exchange3', [])])
        self.assertEqual(parameter(answer, 'filter'), [{'name': 'filter', 'valueString': 'data'}])

    def test_a_hierarchy_filter_searched_still_nests(self):
        answer = run([('url', 'http://hl7.org/fhir/test/ValueSet/search-filter'), ('filter', 'data')], self.SUITE)
        self.assertEqual(tree(answer['expansion']['contains']), [
            ('data-exchange', [('data-exchange1', []), ('data-exchange2', []), ('data-exchange3', [])])])

    def test_no_match_is_empty(self):
        answer = run([('url', 'http://hl7.org/fhir/test/ValueSet/search-all'), ('filter', 'nothing-like-it')],
                     self.SUITE)
        self.assertEqual(answer['expansion']['total'], 0)

    def test_the_language_searched_is_the_one_asked_for_else_the_code_systems(self):
        found = run([('url', 'http://hl7.org/fhir/test/ValueSet/search-all'), ('filter', 'zusammenfassung'),
                     ('displayLanguage', 'de')], self.SUITE)
        self.assertEqual(codes(found['expansion']['contains']), ['summary'])
        self.assertEqual(found['expansion']['contains'][0]['display'], 'Zusammenfassung')
        not_found = run([('url', 'http://hl7.org/fhir/test/ValueSet/search-all'), ('filter', 'zusammenfassung')],
                        self.SUITE)
        self.assertEqual(not_found['expansion']['total'], 0)


class VersionsTest(unittest.TestCase):
    SUITE = [overload_1(), overload_2(), overload_all(), overload_all_merged()]

    def test_two_versions_of_a_system_each_say_which(self):
        answer = run([('url', 'http://hl7.org/fhir/test/ValueSet/overload-all')], self.SUITE)
        found = sorted((entry['code'], entry['version']) for entry in answer['expansion']['contains'])
        self.assertEqual(found, [('code1', '1.0.0'), ('code1', '2.0.0'), ('code2', '1.0.0'), ('code2', '2.0.0'),
                                 ('code3', '1.0.0'), ('code4', '2.0.0')])

    def test_versions_match_keeps_each_code_once_from_the_newest(self):
        answer = run([('url', 'http://hl7.org/fhir/test/ValueSet/overload-all-merged')], self.SUITE)
        found = sorted((entry['code'], entry['version']) for entry in answer['expansion']['contains'])
        self.assertEqual(found, [('code1', '2.0.0'), ('code2', '2.0.0'), ('code3', '1.0.0'), ('code4', '2.0.0')])
        self.assertEqual(parameter(answer, 'versionsMatch'), [{'name': 'versionsMatch', 'valueBoolean': True}])

    def test_one_version_of_a_system_says_none(self):
        answer = run([('url', 'http://hl7.org/fhir/test/ValueSet/simple-all')])
        self.assertTrue(all('version' not in entry for entry in answer['expansion']['contains']))


class StatusTest(unittest.TestCase):
    def test_a_draft_code_system_is_a_warning(self):
        answer = run([('url', 'http://hl7.org/fhir/test/ValueSet/deprecating')], [draft_cs(), deprecating_vs()])
        self.assertEqual(parameter(answer, 'warning-draft'), [
            {'name': 'warning-draft', 'valueUri': 'http://hl7.org/fhir/test/CodeSystem/draft|0.1.0'}])

    def test_a_withdrawn_value_set_and_a_deprecated_code_system_are_warnings(self):
        answer = run([('url', 'http://hl7.org/fhir/test/ValueSet/withdrawn')], [deprecated_cs(), withdrawn_vs()])
        self.assertEqual(parameter(answer, 'warning-deprecated'), [
            {'name': 'warning-deprecated', 'valueUri': 'http://hl7.org/fhir/test/CodeSystem/deprecated|0.1.0'}])
        self.assertEqual(parameter(answer, 'warning-withdrawn'), [
            {'name': 'warning-withdrawn', 'valueUri': 'http://hl7.org/fhir/test/ValueSet/withdrawn|5.0.0'}])

    def test_a_draft_value_set_is_not(self):
        draft = {**copy.deepcopy(simple_all()), 'status': 'draft'}
        answer = run([('url', 'http://hl7.org/fhir/test/ValueSet/simple-all')], [simple_full(), draft])
        self.assertFalse([item for item in answer['expansion']['parameter'] if item['name'].startswith('warning')])

    def test_a_fragment_is_unclosed_and_says_why(self):
        answer = run([('url', 'http://hl7.org/fhir/test/ValueSet/fragment')], [fragment_cs(), fragment_vs()])
        expansion = answer['expansion']
        self.assertEqual(parameter(answer, 'used-fragment'), [
            {'name': 'used-fragment', 'valueUri': 'http://hl7.org/fhir/test/CodeSystem/fragment|0.1.0'}])
        extensions = {ext['url']: ext for ext in expansion['extension']}
        self.assertTrue(extensions[expand.UNCLOSED]['valueBoolean'])
        self.assertTrue(re.search('http://hl7.org/fhir/test/CodeSystem/fragment',
                                  extensions[expand.UNCLOSED_REASON]['valueString']))


class InputsTest(unittest.TestCase):
    def test_an_inline_value_set(self):
        inline = {'resourceType': 'ValueSet', 'status': 'active', 'compose': {
            'include': [{'system': SIMPLE_URL, 'concept': [{'code': 'code1'}, {'code': 'code3'}]}]}}
        answer = run([('valueSet', inline)], [simple_full()])
        self.assertEqual(codes(answer['expansion']['contains']), ['code1', 'code3'])
        self.assertNotIn('url', answer)

    def test_no_value_set_is_a_bad_request(self):
        with self.assertRaises(Issue) as raised:
            run([('excludeNested', True)])
        self.assertEqual(raised.exception.status, 400)

    def test_a_value_set_nobody_has_is_not_found(self):
        with self.assertRaises(Issue) as raised:
            run([('url', 'http://example.org/ValueSet/none')], [simple_full()])
        self.assertEqual(raised.exception.status, 404)


class NarrowingTest(unittest.TestCase):
    def test_exclude_not_for_ui_leaves_abstract_codes_out(self):
        answer = run([('url', 'http://hl7.org/fhir/test/ValueSet/simple-all'), ('excludeNotForUI', True),
                      ('excludeNested', True)])
        self.assertNotIn('code2', codes(answer['expansion']['contains']))
        self.assertEqual(answer['expansion']['total'], 6)
        self.assertEqual(parameter(answer, 'excludeNotForUI'), [{'name': 'excludeNotForUI', 'valueBoolean': True}])

    def test_include_definition_repeats_the_compose(self):
        answer = run([('url', 'http://hl7.org/fhir/test/ValueSet/simple-all'), ('includeDefinition', True)])
        self.assertEqual(answer['compose'], simple_all()['compose'])
        self.assertNotIn('compose', run([('url', 'http://hl7.org/fhir/test/ValueSet/simple-all')]))

    def test_a_fragment_is_unclosed_even_when_nothing_of_it_is_kept(self):
        answer = run([('url', 'http://hl7.org/fhir/test/ValueSet/fragment'), ('filter', 'nothing-like-it')],
                     [fragment_cs(), fragment_vs()])
        self.assertEqual(answer['expansion']['total'], 0)
        self.assertIn(expand.UNCLOSED, [ext['url'] for ext in answer['expansion']['extension']])

    def test_an_exclude_of_a_version_nobody_has_fails(self):
        value_set = simple_all()
        value_set['compose']['exclude'] = [{'system': SIMPLE_URL, 'version': '9.9.9'}]
        with self.assertRaises(Issue) as raised:
            run([('url', 'http://hl7.org/fhir/test/ValueSet/simple-all')], [simple_full(), value_set])
        self.assertEqual(raised.exception.tx_issue_type, 'not-found')

    def test_a_supplement_an_imported_value_set_needs_is_refused(self):
        imported = simple_all()
        imported['extension'] = [{'url': 'http://hl7.org/fhir/StructureDefinition/valueset-supplement',
                                  'valueCanonical': 'http://example.org/CodeSystem/none-such'}]
        inline = {'resourceType': 'ValueSet', 'status': 'active',
                  'compose': {'include': [{'valueSet': ['http://hl7.org/fhir/test/ValueSet/simple-all']}]}}
        with self.assertRaises(Issue) as raised:
            run([('valueSet', inline)], [simple_full(), imported])
        self.assertEqual(raised.exception.message_id, 'VALUESET_SUPPLEMENT_MISSING')

    def test_a_page_past_the_limit_has_no_total(self):
        answer = run([('url', 'http://hl7.org/fhir/test/ValueSet/simple-all'), ('count', 2)],
                     headers={'X-TOO-COSTLY-THRESHOLD': '3'})
        self.assertEqual(len(answer['expansion']['contains']), 2)
        self.assertNotIn('total', answer['expansion'])

    def test_pages_of_one_expansion_neither_repeat_nor_skip(self):
        suite = [overload_1(), overload_2(), overload_all()]
        headers = {'X-TOO-COSTLY-THRESHOLD': '2'}
        seen = []
        for offset in range(6):
            answer = run([('url', 'http://hl7.org/fhir/test/ValueSet/overload-all'), ('count', 1),
                          ('offset', offset)], suite, headers)
            seen += [(entry['code'], entry['version']) for entry in answer['expansion'].get('contains', [])]
        self.assertEqual(len(seen), 6)
        self.assertEqual(len(set(seen)), 6)

    def test_count_zero_past_the_limit_is_too_costly(self):
        with self.assertRaises(Issue) as raised:
            run([('url', 'http://hl7.org/fhir/test/ValueSet/simple-all'), ('count', 0)],
                headers={'X-TOO-COSTLY-THRESHOLD': '3'})
        self.assertEqual(raised.exception.tx_issue_type, 'too-costly')

    def test_a_fragment_excluded_leaves_the_expansion_unclosed(self):
        value_set = simple_all()
        excluded = fragment_cs()
        value_set['compose']['exclude'] = [{'system': excluded['url']}]
        answer = run([('url', 'http://hl7.org/fhir/test/ValueSet/simple-all')], [simple_full(), excluded, value_set])
        self.assertIn(expand.UNCLOSED, [ext['url'] for ext in answer['expansion'].get('extension', [])])

    def test_an_expansion_without_a_definition_is_refused(self):
        given = {'resourceType': 'ValueSet', 'status': 'active', 'expansion': {
            'timestamp': '2026-11-29T00:00:00Z', 'contains': [{'system': SIMPLE_URL, 'code': 'code1'}]}}
        with self.assertRaises(Issue) as raised:
            run([('valueSet', given), ('count', 0)], [simple_full()])
        self.assertEqual(raised.exception.code, 'not-supported')

    def test_a_version_an_imported_value_set_excludes_by_is_used(self):
        inner = {'resourceType': 'ValueSet', 'url': 'http://example.org/ValueSet/inner', 'status': 'active',
                 'compose': {'include': [{'system': 'http://hl7.org/fhir/test/CodeSystem/overload',
                                          'version': '2.0.0'}],
                             'exclude': [{'system': 'http://hl7.org/fhir/test/CodeSystem/overload',
                                          'version': '1.0.0'}]}}
        outer = {'resourceType': 'ValueSet', 'status': 'active',
                 'compose': {'include': [{'valueSet': ['http://example.org/ValueSet/inner']}]}}
        answer = run([('valueSet', outer)], [overload_1(), overload_2(), inner])
        self.assertEqual([item['valueUri'] for item in parameter(answer, 'used-codesystem')], [
            'http://hl7.org/fhir/test/CodeSystem/overload|1.0.0', 'http://hl7.org/fhir/test/CodeSystem/overload|2.0.0'])

    def test_a_hierarchy_too_deep_to_write_is_flat(self):
        chain = {'resourceType': 'CodeSystem', 'url': 'http://example.org/CodeSystem/chain', 'status': 'active',
                 'content': 'complete',
                 'property': [{'code': 'parent', 'uri': 'http://hl7.org/fhir/concept-properties#parent',
                               'type': 'code'}],
                 'concept': [{'code': 'c0'}] + [{'code': f'c{index}', 'property': [
                     {'code': 'parent', 'valueCode': f'c{index - 1}'}]} for index in range(1, 80)]}
        inline = {'resourceType': 'ValueSet', 'status': 'active',
                  'compose': {'include': [{'system': 'http://example.org/CodeSystem/chain'}]}}
        answer = run([('valueSet', inline)], [chain])
        self.assertEqual(len(answer['expansion']['contains']), 80)

    def test_a_global_supplement_of_an_excluded_release_is_refused(self):
        supplement = {'resourceType': 'CodeSystem', 'url': 'http://example.org/CodeSystem/overload-de',
                      'version': '1', 'status': 'active', 'content': 'supplement',
                      'supplements': 'http://hl7.org/fhir/test/CodeSystem/overload|1.0.0',
                      'extension': [{'url': 'http://hl7.org/fhir/StructureDefinition/codesystem-supplement-global',
                                     'valueBoolean': True}]}
        inline = {'resourceType': 'ValueSet', 'status': 'active', 'compose': {
            'include': [{'system': 'http://hl7.org/fhir/test/CodeSystem/overload', 'version': '2.0.0'}],
            'exclude': [{'system': 'http://hl7.org/fhir/test/CodeSystem/overload', 'version': '1.0.0'}]}}
        with self.assertRaises(Issue) as raised:
            run([('valueSet', inline)], [overload_1(), overload_2(), supplement])
        self.assertEqual(raised.exception.code, 'not-supported')


class SharedImportsTest(unittest.TestCase):
    """A value set imported along many routes is read once: twelve levels of two value sets that each import both of
    the level below make 4,096 routes to the bottom one."""

    @staticmethod
    def resources(levels=12):
        base = 'http://example.org/fhir/ValueSet/shared'

        def value_set(name, *imports):
            return {'resourceType': 'ValueSet', 'url': f'{base}-{name}', 'status': 'active', 'compose': {
                'include': [{'valueSet': [f'{base}-{item}']} for item in imports] or [{'system': SIMPLE_URL}]}}

        found = [simple_full(), value_set('0')]
        below = ['0', '0']
        for level in range(1, levels + 1):
            found += [value_set(f'{level}a', *below), value_set(f'{level}b', *below)]
            below = [f'{level}a', f'{level}b']
        return found + [value_set('top', *below)], f'{base}-top'

    def test_each_value_set_is_checked_and_listed_once(self):
        resources, top = self.resources()
        checked = []
        original = TxContext.refuse_supplements

        def counted(context, value_set=None, systems=()):
            checked.append(getattr(value_set, 'url', None))
            return original(context, value_set, systems)

        with patch.object(TxContext, 'refuse_supplements', counted):
            answer = run([('url', top)], resources)
        self.assertEqual(sorted(codes(answer['expansion']['contains'])),
                         ['code1', 'code2', 'code2a', 'code2aI', 'code2aII', 'code2b', 'code3'])
        self.assertEqual(len(checked), len(set(checked)))  # each value set once
        self.assertEqual(len(parameter(answer, 'used-valueset')), 25)  # 0, and a and b on each of 12 levels

    def test_inferring_a_code_s_system_reads_each_value_set_once(self):
        resources, top = self.resources()
        inferred = []
        original = ValueSetCompose.inferred_systems

        def counted(compose, code):
            inferred.append(compose.url)
            return original(compose, code)

        parameters = FhirParameters([('tx-resource', resource) for resource in resources] + [
            ('url', top), ('code', 'code1'), ('inferSystem', True)])
        with patch.object(ValueSetCompose, 'inferred_systems', counted):
            answer = operations.run(validate.validate_value_set, parameters, NothingStored())
        self.assertIn({'name': 'result', 'valueBoolean': True}, answer['parameters'])
        self.assertEqual(len(inferred), len(set(inferred)))  # each value set once

    def test_walking_every_route_keeps_to_the_request_s_time(self):
        resources, top = self.resources(levels=30)  # a billion routes to the bottom value set
        with patch('core.fhir.engine.context.time.monotonic', side_effect=itertools.count(0, 0.001)):
            with self.assertRaises(Issue) as raised:
                run([('url', top)], resources)
        self.assertEqual(raised.exception.code, 'too-costly')
