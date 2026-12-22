"""
Tests for ValueSet $expand of value sets a request carries (core.fhir.engine.expand), from the HL7 Terminology
Ecosystem IG's expansion cases (hl7.fhir.uv.tx-ecosystem 1.11.0: simple-cases, parameters, search, overload,
deprecated, fragment, big), over small fixtures written from its CC0 test resources.
"""
import copy
import re
from unittest.mock import patch

from django.test import override_settings

from core.common.tests import OCLTestCase
from core.fhir.engine import expand, operations, supplemented, validate
from core.fhir.engine.ig_fixtures import (
    deprecated_cs, deprecating_vs, draft_cs, fragment_cs, fragment_vs, overload_1, overload_2, overload_all,
    overload_all_merged, search_all, search_cs, search_filter, simple_active, simple_all, simple_enumerated,
    simple_full, simple_isa, withdrawn_vs, engine_context, NothingStored)
from core.fhir.engine.outcome import Issue
from core.fhir.parameters import FhirParameters
from core.fhir.workspace.membership import ValueSetMembership
from core.fhir.workspace.workspace import Workspace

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


class WholeCodeSystemTest(OCLTestCase):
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


class HierarchyTest(OCLTestCase):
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


class ContentTest(OCLTestCase):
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


class DefinitionErrorsTest(OCLTestCase):
    """A filter OCL's evaluation can't apply to a carried code system fails the expansion, as the definition error it
    is, at the filter"""

    @staticmethod
    def refusal(*filters):
        inline = {'resourceType': 'ValueSet', 'url': 'http://example.org/fhir/ValueSet/filtered', 'status': 'active',
                  'compose': {'include': [{'system': SIMPLE_URL, 'filter': list(filters)}]}}
        try:
            run([('valueSet', inline)], [simple_full()])
        except Issue as issue:
            return issue
        raise AssertionError('not refused')

    def test_an_op_ocl_cannot_apply_is_not_supported(self):
        issue = self.refusal({'property': 'concept', 'op': 'is-a', 'value': 'code2'},
                             {'property': 'concept', 'op': 'exists', 'value': 'true'})
        self.assertEqual((issue.tx_issue_type, issue.expression),
                         ('vs-invalid', ['ValueSet.compose.include[0].filter[1]']))
        self.assertEqual(issue.message, f"The filter 'concept exists true' on the code system '{SIMPLE_URL}' is not "
                                        "supported")

    def test_a_regex_that_cannot_be_run_says_why(self):
        issue = self.refusal({'property': 'code', 'op': 'regex', 'value': 'code(['})
        self.assertEqual((issue.tx_issue_type, issue.expression),
                         ('vs-invalid', ['ValueSet.compose.include[0].filter[0]']))
        self.assertIn("The filter 'code regex code([' on the code system", issue.message)
        self.assertIn('cannot be applied: missing ]', issue.message)

    def test_the_filter_refused_is_the_one_ocl_cannot_apply(self):
        issue = self.refusal({'property': 'code', 'op': 'regex', 'value': 'code.*'},
                             {'property': 'code', 'op': 'regex', 'value': 'code(['})
        self.assertEqual(issue.expression, ['ValueSet.compose.include[0].filter[1]'])
        self.assertIn('code([', issue.message)

    def test_a_filter_with_no_value_is_refused_before_anything_is_evaluated(self):
        with patch.object(Workspace, 'build', side_effect=AssertionError('evaluated')):
            issue = self.refusal({'property': 'concept', 'op': 'is-a'})
        self.assertEqual(issue.message_id, 'UNABLE_TO_HANDLE_SYSTEM_FILTER_WITH_NO_VALUE')


class OneComposeCheckTest(OCLTestCase):
    """A carried value set's definition is checked by OCL's own compose check (core.value_sets.compose), the one a
    ValueSet write refuses with, and reported with the IG's issues"""
    MODIFIER = [{'url': 'http://example.org/fhir/StructureDefinition/unknown', 'valueBoolean': True}]

    @staticmethod
    def refusal(compose):
        inline = {'resourceType': 'ValueSet', 'url': 'http://example.org/fhir/ValueSet/checked', 'status': 'active',
                  'compose': compose}
        with patch.object(Workspace, 'build', side_effect=AssertionError('evaluated')):
            try:
                run([('valueSet', inline)], [simple_full()])
            except Issue as issue:
                return issue
        raise AssertionError('not refused')

    def test_a_modifier_extension_anywhere_in_the_compose_is_refused_where_it_is(self):
        include = {'system': SIMPLE_URL, 'concept': [{'code': 'code1'}]}
        for compose, where in (
                ({'modifierExtension': self.MODIFIER, 'include': [include]}, 'ValueSet.compose'),
                ({'include': [{**include, 'modifierExtension': self.MODIFIER}]}, 'ValueSet.compose.include[0]'),
                ({'include': [{**include, 'concept': [{'code': 'code1', 'modifierExtension': self.MODIFIER}]}]},
                 'ValueSet.compose.include[0].concept[0]'),
                ({'include': [{**include, 'concept': [{'code': 'code1', 'designation': [
                    {'value': 'One', 'modifierExtension': self.MODIFIER}]}]}]},
                 'ValueSet.compose.include[0].concept[0].designation[0]'),
                ({'include': [{'system': SIMPLE_URL, 'filter': [
                    {'property': 'concept', 'op': 'is-a', 'value': 'code1', 'modifierExtension': self.MODIFIER}]}]},
                 'ValueSet.compose.include[0].filter[0]')):
            with self.subTest(where=where):
                issue = self.refusal(compose)
                self.assertEqual((issue.message_id, issue.tx_issue_type, issue.expression),
                                 ('VALUESET_MODIFIER_EXTENSION_UNKNOWN', 'vs-invalid', [where]))
                self.assertIn(self.MODIFIER[0]['url'], issue.message)

    def test_codes_and_filters_in_one_include_are_refused_as_a_write_refuses_them(self):
        issue = self.refusal({'include': [{'system': SIMPLE_URL, 'concept': [{'code': 'code1'}], 'filter': [
            {'property': 'concept', 'op': 'is-a', 'value': 'code1'}]}]})
        self.assertEqual((issue.tx_issue_type, issue.expression), ('vs-invalid', ['ValueSet.compose.include[0]']))
        self.assertEqual(issue.message, "The value set's definition can't be used as written: "
                                        "ValueSet.compose.include[0]: it lists codes or has filters, not both.")

    def test_no_code_system_is_reported_before_a_modifier_extension_and_a_modifier_before_a_missing_value(self):
        issue = self.refusal({'include': [{'valueSet': ['http://example.org/fhir/ValueSet/other'], 'filter': [
            {'property': 'concept', 'op': 'is-a', 'modifierExtension': self.MODIFIER}]}]})
        self.assertEqual(issue.expression, ['ValueSet.compose.include[0]'])
        self.assertIn('names no code system', issue.message)
        issue = self.refusal({'include': [{'system': SIMPLE_URL, 'filter': [
            {'property': 'concept', 'op': 'is-a'}, {'property': 'concept', 'op': 'is-a', 'value': 'code1',
                                                    'modifierExtension': self.MODIFIER}]}]})
        self.assertEqual((issue.message_id, issue.expression),
                         ('VALUESET_MODIFIER_EXTENSION_UNKNOWN', ['ValueSet.compose.include[0].filter[1]']))
        issue = self.refusal({'include': [{'system': SIMPLE_URL, 'concept': [{'code': ' '}], 'filter': [
            {'property': 'concept', 'op': 'is-a', 'value': 'code1', 'modifierExtension': self.MODIFIER}]}]})
        self.assertEqual((issue.message_id, issue.expression),  # not the listed code with no code it also has
                         ('VALUESET_MODIFIER_EXTENSION_UNKNOWN', ['ValueSet.compose.include[0].filter[0]']))
        issue = self.refusal({'include': [{'system': SIMPLE_URL, 'concept': [{'code': ' '}], 'filter': [
            {'property': 'concept', 'op': 'is-a'}]}]})  # a listed code with no code too
        self.assertEqual((issue.message_id, issue.expression),
                         ('UNABLE_TO_HANDLE_SYSTEM_FILTER_WITH_NO_VALUE', ['ValueSet.compose.include[0].filter[0]']))
        issue = self.refusal({'include': [{'valueSet': ['http://example.org/fhir/ValueSet/other'], 'concept': [
            {'code': ' '}]}]})  # a listed code with no code too
        self.assertEqual(issue.expression, ['ValueSet.compose.include[0]'])
        self.assertIn('names no code system', issue.message)


class SizeTest(OCLTestCase):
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

    def test_an_expansion_past_the_build_limit_reads_no_members(self):
        """OCL's expansion is counted before its members are read"""
        with patch('core.fhir.engine.operations.BUILD_LIMIT_FACTOR', 0), \
                patch.object(Workspace, 'member_entries', side_effect=AssertionError('read')):
            with self.assertRaises(Issue) as raised:
                run([('url', 'http://hl7.org/fhir/test/ValueSet/simple-all'), ('count', 1), ('activeOnly', True)])
        self.assertEqual(raised.exception.message_id, 'VALUESET_TOO_COSTLY')

    def test_the_total_alone_of_an_expansion_past_the_build_limit_is_too_costly(self):
        with patch('core.fhir.engine.operations.BUILD_LIMIT_FACTOR', 0):
            with self.assertRaises(Issue) as raised:
                run([('url', 'http://hl7.org/fhir/test/ValueSet/simple-all'), ('count', 0)])
        self.assertEqual(raised.exception.message_id, 'VALUESET_TOO_COSTLY')

    def test_a_page_of_an_expansion_past_the_build_limit_is_served(self):
        """Asked for a page of the members as they are, of a value set of one include, only the members up to the
        page are read: no total"""
        with patch('core.fhir.engine.operations.BUILD_LIMIT_FACTOR', 0), \
                patch.object(Workspace, 'member_entries', autospec=True, side_effect=Workspace.member_entries) as read:
            answer = run([('url', 'http://hl7.org/fhir/test/ValueSet/simple-all'), ('count', 2), ('offset', 1),
                          ('excludeNested', True)])
        self.assertEqual(codes(answer['expansion']['contains']), ['code2', 'code2a'])
        self.assertNotIn('total', answer['expansion'])
        self.assertEqual(read.call_args.kwargs, {'first': 4})

    def test_a_page_of_an_include_listing_codes_past_the_build_limit_is_too_costly(self):
        """Its walk is in the order it lists codes, not its code system's: no window"""
        inline = {'resourceType': 'ValueSet', 'url': 'http://example.org/fhir/ValueSet/listed', 'status': 'active',
                  'compose': {'include': [{'system': SIMPLE_URL, 'concept': [{'code': 'code3'}, {'code': 'code1'}]}]}}
        with patch('core.fhir.engine.operations.BUILD_LIMIT_FACTOR', 0):
            with self.assertRaises(Issue) as raised:
                run([('valueSet', inline), ('count', 1)], [simple_full()])
        self.assertEqual(raised.exception.message_id, 'VALUESET_TOO_COSTLY')

    def test_a_page_of_a_value_set_of_several_includes_past_the_build_limit_is_too_costly(self):
        inline = {'resourceType': 'ValueSet', 'url': 'http://example.org/fhir/ValueSet/two-includes',
                  'status': 'active', 'compose': {'include': [
                      {'system': SIMPLE_URL, 'concept': [{'code': 'code3'}]}, {'system': SIMPLE_URL}]}}
        with patch('core.fhir.engine.operations.BUILD_LIMIT_FACTOR', 0):
            with self.assertRaises(Issue) as raised:
                run([('valueSet', inline), ('count', 1)], [simple_full()])
        self.assertEqual(raised.exception.message_id, 'VALUESET_TOO_COSTLY')


class R4FilterTest(OCLTestCase):
    def test_an_r5_filter_op_carried_in_an_r4_request(self):
        """R4 has no child-of: the request carries it as cross-version extensions on _op, which OCL's references
        don't take as part of the filter"""
        def op(version):
            extension = 'extension-ValueSet.compose.include.filter.op'
            return {'url': f'http://hl7.org/fhir/{version}/StructureDefinition/{extension}', 'valueCode': 'child-of'}
        inline = {'resourceType': 'ValueSet', 'url': 'http://example.org/fhir/ValueSet/child-of', 'status': 'active',
                  'compose': {'include': [{'system': SIMPLE_URL, 'filter': [
                      {'property': 'concept', '_op': {'extension': [op('5.0'), op('6.0')]}, 'value': 'code2'}]}]}}
        answer = run([('valueSet', inline)], [simple_full()])
        self.assertEqual(codes(answer['expansion']['contains']), ['code2a', 'code2b'])


class InlineTest(OCLTestCase):
    def test_the_inline_value_set_is_the_one_expanded_whatever_else_has_its_canonical(self):
        def value_set(code):
            return {'resourceType': 'ValueSet', 'url': 'http://example.org/fhir/ValueSet/edited', 'version': '1',
                    'status': 'active', 'compose': {'include': [{'system': SIMPLE_URL, 'concept': [{'code': code}]}]}}
        for carried_first in (True, False):
            with self.subTest(carried_first=carried_first):
                parameters = FhirParameters(
                    ([('tx-resource', value_set('code1'))] if carried_first else []) +
                    [('tx-resource', simple_full()), ('valueSet', value_set('code2'))] +
                    ([] if carried_first else [('tx-resource', value_set('code1'))]))
                answer = expand.expand(parameters, engine_context(parameters, validating=False))
                self.assertEqual(codes(answer['expansion']['contains']), ['code2'])


    def test_an_include_naming_no_system_beside_a_code_system_with_no_url(self):
        nameless = {'resourceType': 'CodeSystem', 'status': 'active', 'content': 'complete',
                    'concept': [{'code': 'x'}]}
        inline = {'resourceType': 'ValueSet', 'url': 'http://example.org/fhir/ValueSet/imports-only',
                  'status': 'active',
                  'compose': {'include': [{'valueSet': ['http://hl7.org/fhir/test/ValueSet/simple-all']}]}}
        answer = run([('valueSet', inline)], [nameless, *SIMPLE_SUITE])
        self.assertEqual(sorted(codes(answer['expansion']['contains'])),
                         ['code1', 'code2', 'code2a', 'code2aI', 'code2aII', 'code2b', 'code3'])


class CaseTest(OCLTestCase):
    def test_a_listed_code_is_matched_as_unicode_folds_case(self):
        street = {'resourceType': 'CodeSystem', 'url': 'http://example.org/fhir/CodeSystem/street', 'version': '1',
                  'status': 'active', 'content': 'complete', 'caseSensitive': False,
                  'concept': [{'code': 'Straße', 'display': 'Street'}]}
        inline = {'resourceType': 'ValueSet', 'url': 'http://example.org/fhir/ValueSet/streets', 'status': 'active',
                  'compose': {'include': [{'system': street['url'], 'concept': [{'code': 'STRASSE'}]}]}}
        self.assertEqual(codes(run([('valueSet', inline)], [street])['expansion']['contains']), ['Straße'])

    def test_the_release_an_include_names_is_read_as_given(self):
        """A version with a + in it is the release of that version, not one spelled with a space"""
        street = {'resourceType': 'CodeSystem', 'url': 'http://example.org/fhir/CodeSystem/street',
                  'version': '1.0.0+build.1', 'status': 'active', 'content': 'complete', 'caseSensitive': False,
                  'concept': [{'code': 'Straße', 'display': 'Street'}]}
        inline = {'resourceType': 'ValueSet', 'url': 'http://example.org/fhir/ValueSet/streets', 'status': 'active',
                  'compose': {'include': [{'system': street['url'], 'version': '1.0.0+build.1',
                                           'concept': [{'code': 'STRASSE'}]}]}}
        self.assertEqual(codes(run([('valueSet', inline)], [street])['expansion']['contains']), ['Straße'])


class ReleaseCaseTest(OCLTestCase):
    def test_a_listed_code_is_spelled_by_the_release_the_include_names(self):
        """Version 1 isn't case-sensitive and has abc; version 2 is and has ABC: an include of ABC from version 2 is
        matched as version 2 spells it"""
        def release(version, code, case_sensitive):
            return {'resourceType': 'CodeSystem', 'url': 'http://example.org/fhir/CodeSystem/cased', 'version': version,
                    'status': 'active', 'content': 'complete', 'caseSensitive': case_sensitive,
                    'concept': [{'code': code}]}
        inline = {'resourceType': 'ValueSet', 'url': 'http://example.org/fhir/ValueSet/cased', 'status': 'active',
                  'compose': {'include': [{'system': 'http://example.org/fhir/CodeSystem/cased', 'version': '2',
                                           'concept': [{'code': 'ABC'}]}]}}
        answer = run([('valueSet', inline)], [release('1', 'abc', False), release('2', 'ABC', True)])
        self.assertEqual(codes(answer['expansion']['contains']), ['ABC'])


class AttributionTest(OCLTestCase):
    """A member is written with the value set's own entry of the include that selected it"""

    def test_an_include_whose_import_leaves_the_code_out_did_not_select_it(self):
        only2 = {'resourceType': 'ValueSet', 'url': 'http://example.org/fhir/ValueSet/only2', 'status': 'active',
                 'compose': {'include': [{'system': SIMPLE_URL, 'concept': [{'code': 'code2'}]}]}}
        inline = {'resourceType': 'ValueSet', 'url': 'http://example.org/fhir/ValueSet/two-lists', 'status': 'active',
                  'compose': {'include': [
                      {'system': SIMPLE_URL, 'concept': [{'code': 'code1', 'display': 'First'}],
                       'valueSet': [only2['url']]},
                      {'system': SIMPLE_URL, 'concept': [{'code': 'code1', 'display': 'Second'}]}]}}
        answer = run([('valueSet', inline)], [simple_full(), only2])
        self.assertEqual([(entry['code'], entry.get('display')) for entry in answer['expansion']['contains']],
                         [('code1', 'Second')])

    @staticmethod
    def listing(name, code, display=None):
        return {'resourceType': 'ValueSet', 'url': f'http://example.org/fhir/ValueSet/{name}', 'status': 'active',
                'compose': {'include': [{'system': SIMPLE_URL, 'concept': [
                    {'code': code, **({'display': display} if display else {})}]}]}}

    def test_through_imports_the_root_include_that_selected_it_decides(self):
        """The first include intersects an import listing code1 with one that leaves it out: it selects nothing, and
        the second include's import lends code1 its display"""
        first, none, second = (self.listing('first', 'code1', 'First'), self.listing('none', 'code2'),
                               self.listing('second', 'code1', 'Second'))
        inline = {'resourceType': 'ValueSet', 'url': 'http://example.org/fhir/ValueSet/imports', 'status': 'active',
                  'compose': {'include': [{'valueSet': [first['url'], none['url']]}, {'valueSet': [second['url']]}]}}
        answer = run([('valueSet', inline)], [simple_full(), first, none, second])
        self.assertEqual([(entry['code'], entry.get('display')) for entry in answer['expansion']['contains']],
                         [('code1', 'Second')])

    def test_members_more_than_one_include_could_have_selected_are_settled_once_an_include(self):
        """Two includes of the whole code system: every member could be from either, and one evaluation of the first
        settles them all"""
        inline = {'resourceType': 'ValueSet', 'url': 'http://example.org/fhir/ValueSet/twice', 'status': 'active',
                  'compose': {'include': [{'system': SIMPLE_URL}, {'system': SIMPLE_URL}]}}
        with patch.object(Workspace, 'evaluate', autospec=True, side_effect=Workspace.evaluate) as evaluate:
            answer = run([('valueSet', inline), ('excludeNested', True)], [simple_full()])
        self.assertEqual(len(codes(answer['expansion']['contains'])), 7)
        self.assertEqual(evaluate.call_count, 1)

    def test_a_page_comes_from_the_includes_that_selected_its_members(self):
        """The first include lists code1 but its import leaves it out; the second selects code2, the third code1: the
        first page of one is code2"""
        elsewhere = self.listing('elsewhere', 'code3')
        inline = {'resourceType': 'ValueSet', 'url': 'http://example.org/fhir/ValueSet/paged', 'status': 'active',
                  'compose': {'include': [
                      {'system': SIMPLE_URL, 'concept': [{'code': 'code1'}], 'valueSet': [elsewhere['url']]},
                      {'system': SIMPLE_URL, 'concept': [{'code': 'code2'}]},
                      {'system': SIMPLE_URL, 'concept': [{'code': 'code1'}]}]}}
        answer = run([('valueSet', inline), ('count', 1), ('offset', 0)], [simple_full(), elsewhere])
        self.assertEqual(codes(answer['expansion']['contains']), ['code2'])

    def test_the_text_filter_reads_the_display_of_the_include_that_selected_it(self):
        none = self.listing('none', 'code2')
        inline = {'resourceType': 'ValueSet', 'url': 'http://example.org/fhir/ValueSet/filtered', 'status': 'active',
                  'compose': {'include': [
                      {'system': SIMPLE_URL, 'concept': [{'code': 'code1', 'display': 'First'}],
                       'valueSet': [none['url']]},
                      {'system': SIMPLE_URL, 'concept': [{'code': 'code1', 'display': 'Second'}]}]}}
        answer = run([('valueSet', inline), ('filter', 'Second')], [simple_full(), none])
        self.assertEqual([(entry['code'], entry.get('display')) for entry in answer['expansion']['contains']],
                         [('code1', 'Second')])

    def test_an_include_of_another_version_lends_a_member_nothing(self):
        """code1 is in both versions: the import's 2.0.0 listing doesn't present the 1.0.0 member"""
        url = 'http://hl7.org/fhir/test/CodeSystem/overload'
        two = {'resourceType': 'ValueSet', 'url': 'http://example.org/fhir/ValueSet/two', 'status': 'active',
               'compose': {'include': [{'system': url, 'version': '2.0.0', 'concept': [
                   {'code': 'code1', 'display': 'Two'}]}]}}
        inline = {'resourceType': 'ValueSet', 'url': 'http://example.org/fhir/ValueSet/versions', 'status': 'active',
                  'compose': {'include': [
                      {'valueSet': [two['url']]},
                      {'system': url, 'version': '1.0.0', 'concept': [{'code': 'code1', 'display': 'One-a'}]},
                      {'system': url, 'version': '1.0.0', 'concept': [{'code': 'code1', 'display': 'One-b'}]}]}}
        answer = run([('valueSet', inline)], [overload_1(), overload_2(), two])
        self.assertEqual(sorted((entry['version'], entry.get('display')) for entry in
                                answer['expansion']['contains']), [('1.0.0', 'One-a'), ('2.0.0', 'Two')])


class TextFilterTest(OCLTestCase):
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


class VersionsTest(OCLTestCase):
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


class StatusTest(OCLTestCase):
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


class InputsTest(OCLTestCase):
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


class NarrowingTest(OCLTestCase):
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

    def test_a_global_supplement_of_an_excluded_release_does_not_change_the_codes(self):
        supplement = {'resourceType': 'CodeSystem', 'url': 'http://example.org/CodeSystem/overload-de',
                      'version': '1', 'status': 'active', 'content': 'supplement',
                      'supplements': 'http://hl7.org/fhir/test/CodeSystem/overload|1.0.0',
                      'extension': [{'url': 'http://hl7.org/fhir/StructureDefinition/codesystem-supplement-global',
                                     'valueBoolean': True}]}
        inline = {'resourceType': 'ValueSet', 'status': 'active', 'compose': {
            'include': [{'system': 'http://hl7.org/fhir/test/CodeSystem/overload', 'version': '2.0.0'}],
            'exclude': [{'system': 'http://hl7.org/fhir/test/CodeSystem/overload', 'version': '1.0.0'}]}}
        without = run([('valueSet', inline)], [overload_1(), overload_2()])
        answer = run([('valueSet', inline)], [overload_1(), overload_2(), supplement])
        self.assertEqual(answer['expansion']['contains'], without['expansion']['contains'])


class RefusedAndRepeatedTest(OCLTestCase):
    """What fails an expansion before it's answered, and what the answer repeats of the value set's own"""
    INNER = 'http://example.org/ValueSet/inner'

    @staticmethod
    def inline(*includes, **more):
        return ('valueSet', {'resourceType': 'ValueSet', 'status': 'active', 'compose': {'include': list(includes)},
                             **more})

    def refused(self, inputs, resources):
        with self.assertRaises(Issue) as raised:
            run(inputs, resources)
        return raised.exception

    def test_an_import_nobody_has(self):
        include = {'valueSet': [self.INNER]}
        issue = self.refused([self.inline(include)], [])
        self.assertEqual((issue.message_id, issue.code), ('Unable_to_resolve_value_Set_', 'not-found'))
        pinned = self.refused([self.inline(include), ('default-valueset-version', f'{self.INNER}|2')], [
            {'resourceType': 'ValueSet', 'url': self.INNER, 'version': '1', 'status': 'active'}])
        self.assertEqual((pinned.message_id, pinned.code), ('VS_EXP_IMPORT_UNK_PINNED', 'not-found'))
        self.assertIn('2', pinned.message)

    def test_every_error_of_the_definition_comes_with_the_first(self):
        first, second = 'http://example.org/ValueSet/first', 'http://example.org/ValueSet/second'
        issue = self.refused([self.inline({'valueSet': [first]}, {'valueSet': [second]})], [])
        self.assertEqual([next(url for url in (first, second) if url in found.message)
                          for found in (issue, *issue.extra)], [first, second])

    def test_a_version_the_check_disagrees_with(self):
        overload = overload_1()['url']
        issue = self.refused([self.inline({'system': overload, 'version': '1.0.0'}),
                              ('check-system-version', f'{overload}|2.0.0')], [overload_1(), overload_2()])
        self.assertEqual((issue.message_id, issue.tx_issue_type), ('VALUESET_VERSION_CHECK', 'version-error'))

    def test_a_code_system_nobody_has_or_whose_content_is_not_present(self):
        issue = self.refused([self.inline({'system': 'http://example.org/none'})], [])
        self.assertEqual(issue.message_id, 'UNKNOWN_CODESYSTEM')
        absent = dict(simple_full(), content='not-present')
        issue = self.refused([self.inline({'system': SIMPLE_URL})], [absent])
        self.assertEqual((issue.code, issue.tx_issue_type), ('business-rule', 'invalid-data'))

    def test_a_modifier_extension_or_a_filter_on_no_code_system(self):
        issue = self.refused([self.inline({'system': SIMPLE_URL, 'modifierExtension': [
            {'url': 'http://example.org/unknown', 'valueBoolean': True}]})], [simple_full()])
        self.assertEqual((issue.message_id, issue.tx_issue_type), ('VALUESET_MODIFIER_EXTENSION_UNKNOWN', 'vs-invalid'))
        issue = self.refused([self.inline({'filter': [{'property': 'concept', 'op': 'is-a', 'value': 'code1'}]})], [])
        self.assertEqual(issue.tx_issue_type, 'vs-invalid')

    def test_two_value_sets_that_import_each_other(self):
        def importing(url, imported):
            return {'resourceType': 'ValueSet', 'url': url, 'status': 'active',
                    'compose': {'include': [{'valueSet': [imported]}]}}
        other = f'{self.INNER}-too'
        issue = self.refused([('url', self.INNER)], [importing(self.INNER, other), importing(other, self.INNER)])
        self.assertEqual(issue.tx_issue_type, 'vs-invalid')

    def test_a_listed_code_s_order_label_and_weight_are_properties(self):
        def extension(name, kind, value):
            return {'url': f'{expand.SD}/{name}', kind: value}
        include = {'system': SIMPLE_URL, 'concept': [
            {'code': 'code1', 'extension': [extension('valueset-conceptOrder', 'valueInteger', 3),
                                            extension('valueset-label', 'valueString', 'a)'),
                                            extension('itemWeight', 'valueDecimal', 1.5)]}, {'code': 'code3'}]}
        answer = run([self.inline(include)], [simple_full()])
        entries = by_code(answer)
        self.assertEqual(entries['code1']['property'], [
            {'code': 'order', 'valueDecimal': 3}, {'code': 'label', 'valueString': 'a)'},
            {'code': 'weight', 'valueDecimal': 1.5}])
        self.assertNotIn('property', entries['code3'])
        self.assertEqual([item['code'] for item in answer['expansion']['property']], ['order', 'label', 'weight'])

    def test_the_value_set_s_own_language_and_expansion_parameters_are_repeated(self):
        def own(name, value):
            return {'url': 'http://hl7.org/fhir/tools/StructureDefinition/valueset-expansion-parameter', 'extension': [
                {'url': 'name', 'valueCode': name}, {'url': 'value', **value}]}
        given = self.inline({'system': SIMPLE_URL}, language='en', extension=[
            own('includeDesignations', {'valueBoolean': True}), own('excludeNested', {'valueBoolean': False})])
        given[1]['compose']['extension'] = given[1].pop('extension')
        answer = run([given], [simple_full()])
        self.assertEqual(parameter(answer, 'displayLanguage'), [{'name': 'displayLanguage', 'valueCode': 'en'}])
        self.assertEqual(parameter(answer, 'includeDesignations'),
                         [{'name': 'includeDesignations', 'valueBoolean': True}])
        self.assertEqual(parameter(answer, 'excludeNested'), [])
        self.assertIn('designation', by_code(answer)['code1'])


# these prove counts, not speed: a generous time limit keeps a busy machine from making them too-costly, while a value
# set built once for each of a billion routes still never finishes
@override_settings(FHIR_TX_TIME_LIMIT_MS=120000)
class SharedImportsTest(OCLTestCase):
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
        pack = {'resourceType': 'CodeSystem', 'url': 'http://example.org/fhir/CodeSystem/simple-de', 'version': '1',
                'status': 'active', 'content': 'supplement', 'supplements': SIMPLE_URL, 'extension': [
                    {'url': 'http://hl7.org/fhir/StructureDefinition/codesystem-supplement-global',
                     'valueBoolean': True}],
                'concept': [{'code': 'code1', 'designation': [{'language': 'de', 'value': 'Eins'}]}]}
        checked = []
        original = supplemented.check_import

        def counted(workspace, definition, *args):
            checked.append(definition.url)
            return original(workspace, definition, *args)

        with patch.object(supplemented, 'check_import', counted):  # each value set's supplements, checked
            answer = run([('url', top)], [*resources, pack])
        self.assertEqual(sorted(codes(answer['expansion']['contains'])),
                         ['code1', 'code2', 'code2a', 'code2aI', 'code2aII', 'code2b', 'code3'])
        self.assertEqual(len(checked), 26)  # the top one, and the 25 it imports
        self.assertEqual(len(checked), len(set(checked)))  # each value set once
        self.assertEqual(len(parameter(answer, 'used-valueset')), 25)  # 0, and a and b on each of 12 levels

    def test_inferring_a_code_s_system_reads_each_value_set_once(self):
        resources, top = self.resources()
        inferred = []
        original = ValueSetMembership.systems_for_code

        def counted(membership, code):
            if ('systems_for_code', code) not in membership.memo:  # worked out, not read from the memo
                inferred.append(membership.canonical)
            return original(membership, code)

        parameters = FhirParameters([('tx-resource', resource) for resource in resources] + [
            ('url', top), ('code', 'code1'), ('inferSystem', True)])
        with patch.object(ValueSetMembership, 'systems_for_code', counted), \
                patch('core.fhir.engine.operations.workspace_on', return_value=True):  # carried content on
            answer = operations.run(validate.validate_value_set, parameters, NothingStored())
        self.assertIn({'name': 'result', 'valueBoolean': True}, answer['parameters'])
        self.assertTrue(inferred)
        self.assertEqual(len(inferred), len(set(inferred)))  # each value set once

    def test_a_billion_routes_build_each_value_set_once(self):
        """OCL's build reads each imported value set once (core.fhir.workspace), however many routes lead to it"""
        resources, top = self.resources(levels=30)  # a billion routes to the bottom value set
        built = []
        original = Workspace.build

        def counted(workspace, version, *args, **kwargs):
            built.append(version.id)
            return original(workspace, version, *args, **kwargs)

        with patch.object(Workspace, 'build', counted):
            answer = run([('url', top)], resources)
        self.assertEqual(sorted(codes(answer['expansion']['contains'])),
                         ['code1', 'code2', 'code2a', 'code2aI', 'code2aII', 'code2b', 'code3'])
        self.assertEqual(len(parameter(answer, 'used-valueset')), 61)
        self.assertEqual(len(set(built)), 62)  # the top one, and 61 it imports
