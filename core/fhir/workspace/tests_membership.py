"""
ValueSet $validate-code's membership as OCL's evaluation answers it in the request's workspace
(core.fhir.workspace.membership): one code at a time, each include evaluated by OCL and narrowed to the code, with what
OCL can't say left open.
"""
import unittest
from unittest import mock

from core.collections.models import Collection, CollectionReference, Expansion
from core.collections.tests.factories import ExpansionFactory
from core.common.tests import OCLTestCase
from core.concepts.tests.factories import ConceptFactory
from core.fhir.constants import FHIR_WORKSPACE_TOGGLE
from core.fhir.engine import operations
from core.fhir.engine.operations import EngineError
from core.fhir.engine.tests_validate import CS_INACTIVE, CS_SIMPLE, INACTIVE, SIMPLE, TEST, coding, kinds, request, \
    run, value_set
from core.fhir.engine.validate import validate_code_system, validate_value_set
from core.fhir.ops.validate_code import validate_code_system as stored_validate_code_system, \
    validate_value_set as stored_validate_value_set
from core.fhir.outcomes import NotSupportedError
from core.fhir.resolve import FhirResolver
from core.fhir.tests_search import collection
from core.fhir.workspace.membership import StoredMembership, held_in
from core.fhir.workspace.readers import Readers
from core.fhir.workspace.tests import carried as carried_resources, release, set_toggle
from core.fhir.workspace.workspace import MemberRow, Workspace
from core.sources.models import Source
from core.sources.tests.factories import OrganizationSourceFactory
from core.url_registry.constants import URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE

STORED = 'http://example.org/fhir/CodeSystem/stored'
UNKNOWN = 'http://example.org/fhir/CodeSystem/unknown'


def validate(resources, *inputs):
    return run(validate_value_set, resources, *inputs)


def validate_with_stored(resources, *inputs):
    """validate(), for a caller who sees what OCL stores publicly."""
    return run(validate_value_set, resources, *inputs, resolver=FhirResolver({}, None))


class StoredContentMixin:
    def setUp(self):
        super().setUp()
        set_toggle(URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE, False)  # as in production


STORED_VS = 'http://example.org/fhir/ValueSet/stored'


def stored_value_set():
    """A released source of c1 to c3 (STORED, version 1.0), and a released collection (STORED_VS, v1) whose stored
    expansion holds c1 and c2"""
    source = release(STORED, ['c1', 'c2', 'c3'])
    collection(source.organization, 'stored', canonical_url=STORED_VS)
    version = collection(source.organization, 'stored', 'v1', released=True, canonical_url=STORED_VS)
    expansion = ExpansionFactory(mnemonic='autoexpand-v1', collection_version=version)
    expansion.concepts.add(*Source.objects.get(canonical_url=STORED, version='1.0').concepts.filter(
        mnemonic__in=['c1', 'c2']))
    version.expansion_uri = expansion.uri
    version.save()


def both_codings(*codes):
    return {'coding': [coding(STORED, code) for code in codes]}


class NarrowedMembershipTest(StoredContentMixin, OCLTestCase):
    def test_one_code_is_checked_without_evaluating_the_rest_of_a_stored_source(self):
        release(STORED, [f'c{index}' for index in range(12)])
        carried = value_set('all-stored', {'system': STORED})
        built = []
        original = Workspace.evaluate

        def evaluate(workspace, *args, **kwargs):
            expansion = original(workspace, *args, **kwargs)
            built.append(sorted(expansion.concepts.values_list('mnemonic', flat=True)))
            return expansion
        with mock.patch.object(Workspace, 'evaluate', evaluate):
            answer = validate_with_stored([carried], ('url', carried['url']), ('coding', coding(STORED, 'c7')))
        self.assertTrue(answer['result'], answer)
        self.assertEqual(answer['version'], '1.0')
        self.assertTrue(built)
        self.assertTrue(all(members in ([], ['c7']) for members in built), built)
        self.assertIn(['c7'], built)

    def test_an_include_states_a_wildcard_the_coding_s_version_matches(self):
        older = {**CS_SIMPLE, 'version': '1.0.0'}
        newer = {**CS_SIMPLE, 'version': '1.2.0', 'concept': [item for item in CS_SIMPLE['concept']
                                                             if item['code'] != 'code1']}
        carried = value_set('wildcard', {'system': SIMPLE, 'version': '1.x.x'})
        answer = validate([older, newer, carried], ('url', carried['url']),
                          ('coding', coding(SIMPLE, 'code1', version='1.0.0')))
        self.assertEqual((answer['result'], answer['version']), (True, '1.0.0'))
        answer = validate([older, newer, carried], ('url', carried['url']), ('coding', coding(SIMPLE, 'code1')))
        self.assertFalse(answer['result'])  # the include is at 1.2.0, which hasn't code1


class OpenMembershipTest(OCLTestCase):
    def test_an_exclusion_that_cannot_be_read_leaves_a_member_open(self):
        whole = value_set('exclude-unread', {'system': SIMPLE}, exclude=[{'system': SIMPLE, 'version': '9.9'}])
        answer = validate([CS_SIMPLE, whole], ('url', whole['url']), ('coding', coding(SIMPLE, 'code1')))
        self.assertFalse(answer['result'])
        self.assertEqual(answer.get('x-caused-by-unknown-system'), f'{SIMPLE}|9.9')

    def test_an_exclusion_of_codes_in_a_version_it_states_keeps_to_that_version(self):
        listed = value_set('exclude-listed', {'system': SIMPLE}, exclude=[
            {'system': SIMPLE, 'version': '9.9', 'concept': [{'code': 'code1'}]}])
        answer = validate([CS_SIMPLE, listed], ('url', listed['url']), ('coding', coding(SIMPLE, 'code1')))
        self.assertTrue(answer['result'], answer)
        other = value_set('exclude-other', {'system': SIMPLE}, exclude=[{'system': UNKNOWN}])
        answer = validate([CS_SIMPLE, other], ('url', other['url']), ('coding', coding(SIMPLE, 'code1')))
        self.assertTrue(answer['result'], answer)  # an exclusion of another code system can't take it away

    def test_a_code_an_exclusion_takes_away_is_out_beside_an_include_that_cannot_be_read(self):
        carried = value_set('excluded', {'system': SIMPLE}, {'system': UNKNOWN},
                            exclude=[{'system': SIMPLE, 'concept': [{'code': 'code1'}]}])
        answer = validate([CS_SIMPLE, carried], ('url', carried['url']), ('coding', coding(SIMPLE, 'code1')))
        self.assertFalse(answer['result'])
        self.assertIn(('error', 'not-in-vs', 'None_of_the_provided_codes_are_in_the_value_set_one', ('Coding.code',)),
                      kinds(answer))
        self.assertNotIn('x-caused-by-unknown-system', answer)

    def test_an_import_that_does_not_hold_the_code_settles_what_a_fragment_leaves_open(self):
        fragment = {**CS_SIMPLE, 'content': 'fragment'}
        narrow = value_set('narrow', {'system': SIMPLE, 'concept': [{'code': 'code1'}]})
        both = value_set('fragment-and-narrow', {'system': SIMPLE, 'valueSet': [narrow['url']]})
        alone = value_set('fragment-alone', {'system': SIMPLE})
        answer = validate([fragment, narrow, both, alone], ('url', alone['url']), ('coding', coding(SIMPLE, 'other')))
        self.assertTrue(answer['result'])  # a fragment can't say it hasn't the code
        self.assertIn(('warning', 'invalid-code', 'UNKNOWN_CODE_IN_FRAGMENT', ('Coding.code',)), kinds(answer))
        answer = validate([fragment, narrow, both, alone], ('url', both['url']), ('coding', coding(SIMPLE, 'other')))
        self.assertFalse(answer['result'])


class DefinitionRefusedTest(StoredContentMixin, OCLTestCase):
    def assert_refused(self, resources, include, tx_type, wording):
        carried = value_set('refused', include)
        with self.assertRaises(EngineError) as raised:
            run(validate_value_set, [*resources, carried], ('url', carried['url']), ('coding', coding(SIMPLE, 'code1')),
                resolver=FhirResolver({}, None))
        issue = raised.exception.issue
        self.assertEqual(issue.tx_issue_type, tx_type)
        self.assertIn(wording, issue.message)
        self.assertEqual(issue.expression, ['ValueSet.compose.include[0].filter[0]'])
        return issue

    def test_a_filter_a_carried_code_system_cannot_apply_is_the_definition_s_error(self):
        self.assert_refused([CS_SIMPLE], {'system': SIMPLE, 'filter': [{'property': 'none-such', 'op': '=',
                                                                       'value': 'x'}]},
                            'vs-invalid', "'none-such = x'")
        refused = self.assert_refused([CS_SIMPLE], {'system': SIMPLE, 'filter': [{'property': 'code', 'op': 'regex',
                                                                                 'value': '('}]},
                                      'vs-invalid', "'code regex ('")
        self.assertIn('missing )', refused.message)

    def test_a_filter_a_stored_code_system_cannot_apply_is_the_definition_s_error_too(self):
        release(STORED, ['c1'])
        self.assert_refused([], {'system': STORED, 'filter': [{'property': 'none-such', 'op': '=', 'value': 'x'}]},
                            'vs-invalid', "'none-such = x'")

class StoredValueSetMembershipTest(StoredContentMixin, OCLTestCase):
    """A value set OCL stores, read through its stored expansion: imported by a carried one, or the target of a
    CodeableConcept of several codings."""

    def setUp(self):
        super().setUp()
        stored_value_set()
        self.url = STORED_VS

    def test_a_carried_value_set_importing_it(self):
        carried = value_set('imports-stored', {'valueSet': [self.url]})
        for code, held in (('c1', True), ('c3', False)):
            with self.subTest(code):
                answer = validate_with_stored([carried], ('url', carried['url']), ('coding', coding(STORED, code)))
                self.assertIs(answer['result'], held, answer)

    def test_several_codings_against_it(self):
        answer = validate_with_stored([CS_SIMPLE], ('url', self.url), ('codeableConcept', {'coding': [
            coding(STORED, 'c3'), coding(STORED, 'c2')]}))
        self.assertTrue(answer['result'], answer)
        self.assertEqual(answer['code'], 'c2')


class WorkspaceOffTest(StoredContentMixin, OCLTestCase):
    """With FHIR_WORKSPACE_TOGGLE off, the engine answers nothing: a request that carries content is refused, and so is a
    CodeableConcept of several codings on stored content; one coding is the stored path's, answered as before."""
    def setUp(self):
        super().setUp()
        set_toggle(FHIR_WORKSPACE_TOGGLE, False)

    def test_validation_with_carried_content_is_not_supported_while_off(self):
        with self.assertRaises(NotSupportedError) as caught:
            stored_validate_value_set(request(
                [CS_SIMPLE, value_set('off', {'system': SIMPLE})], ('url', f'{TEST}/ValueSet/off'),
                ('coding', coding(SIMPLE, 'code1'))), FhirResolver({}, None))
        self.assertEqual(caught.exception.status_code, 422)

    def test_several_codings_on_stored_content_never_reach_the_engine_while_off(self):
        stored_value_set()
        gender = 'http://hl7.org/fhir/administrative-gender'
        for validate_code, url, codings in (
                (stored_validate_value_set, STORED_VS, both_codings('c3', 'c2')),
                (stored_validate_code_system, STORED, both_codings('c3', 'c1')),
                (stored_validate_code_system, gender, {'coding': [
                    {'system': gender, 'code': 'male'}, {'system': gender, 'code': 'female'}]})):
            with self.subTest(url), mock.patch.object(Workspace, 'open', side_effect=AssertionError('opened')), \
                    self.assertRaises(NotSupportedError) as caught:
                validate_code(request([], ('url', url), ('codeableConcept', codings)), FhirResolver({}, None))
            self.assertEqual(caught.exception.status_code, 400)

    def test_one_coding_on_stored_content_is_answered_as_before_while_off(self):
        stored_value_set()
        answer = stored_validate_value_set(request(
            [], ('url', STORED_VS), ('codeableConcept', {'coding': both_codings('c3', 'c2')['coding'][1:]})),
            FhirResolver({}, None))
        self.assertTrue(answer['result'], answer)


class ImportedMembershipTest(StoredContentMixin, OCLTestCase):
    """A value set imported by an include is asked about the one code, as its own membership answers it"""

    def test_an_import_is_asked_about_the_code_not_built_whole(self):
        release(STORED, [f'c{index}' for index in range(12)])
        inner = value_set('inner-stored', {'system': STORED})
        outer = value_set('outer-stored', {'valueSet': [inner['url']]}, exclude=[
            {'system': STORED, 'concept': [{'code': 'c3'}]}])
        with mock.patch.object(Workspace, 'build', wraps=Workspace.build, autospec=True) as built:
            answer = validate_with_stored([inner, outer], ('url', outer['url']), ('coding', coding(STORED, 'c7')))
            self.assertTrue(answer['result'], answer)
            answer = validate_with_stored([inner, outer], ('url', outer['url']), ('coding', coding(STORED, 'c3')))
            self.assertFalse(answer['result'], answer)  # the outer value set's exclusion takes it away
        self.assertEqual(built.call_count, 0)

    def test_an_imported_wildcard_include_holds_a_coding_at_its_own_version(self):
        older = {**CS_SIMPLE, 'version': '1.0.0'}
        newer = {**CS_SIMPLE, 'version': '1.2.0', 'concept': [item for item in CS_SIMPLE['concept']
                                                             if item['code'] != 'code1']}
        inner = value_set('inner-wildcard', {'system': SIMPLE, 'version': '1.x.x'})
        outer = value_set('outer-wildcard', {'valueSet': [inner['url']]}, exclude=[
            {'system': SIMPLE, 'version': '1.0.0', 'concept': [{'code': 'code2'}]}])
        answer = validate([older, newer, inner, outer], ('url', outer['url']),
                          ('coding', coding(SIMPLE, 'code1', version='1.0.0')))
        self.assertEqual((answer['result'], answer['version']), (True, '1.0.0'))

    def test_an_import_of_a_case_insensitive_code_system_matches_any_case(self):
        insensitive = {**CS_SIMPLE, 'caseSensitive': False}
        child = value_set('child-case', {'system': SIMPLE})
        parent = value_set('parent-case', {'valueSet': [child['url']]})
        answer = validate([insensitive, child, parent], ('url', parent['url']), ('coding', coding(SIMPLE, 'CODE1')))
        self.assertTrue(answer['result'], answer)
        self.assertEqual(answer.get('normalized-code'), 'code1')


class MemberReadTest(StoredContentMixin, OCLTestCase):
    """A member is read from the row OCL's evaluation selected, with what the value set says of it there"""

    def test_a_stored_code_found_ignoring_case_is_read_from_its_row(self):
        release(STORED, ['AbC'])
        Source.objects.filter(canonical_url=STORED).update(case_sensitive=False)
        carried = value_set('stored-case', {'system': STORED})
        answer = validate_with_stored([carried], ('url', carried['url']), ('coding', coding(STORED, 'ABC')))
        self.assertTrue(answer['result'], answer)
        self.assertEqual(answer['code'], 'ABC')
        self.assertEqual(answer.get('normalized-code'), 'AbC')

    def test_two_includes_of_a_code_keep_what_each_says_of_it(self):
        listed = {'system': SIMPLE, 'concept': [{'code': 'code1', 'display': 'Code one, as the value set says'}]}
        carried = value_set('two-includes', listed, {'system': SIMPLE})
        answer = validate([CS_SIMPLE, carried], ('url', carried['url']),
                          ('coding', coding(SIMPLE, 'code1', 'Code one, as the value set says')))
        self.assertTrue(answer['result'], answer)
        self.assertNotIn('invalid-display', [kind[1] for kind in kinds(answer)])

    def test_versions_match_keeps_the_newest_version_of_a_code(self):
        older = {**CS_SIMPLE, 'version': '1.0.0'}
        newer = {**CS_SIMPLE, 'version': '2.0.0'}
        carried = value_set('versions-match', {'system': SIMPLE, 'version': '1.0.0'},
                            {'system': SIMPLE, 'version': '2.0.0'}, extension=[{
                                'url': 'http://hl7.org/fhir/StructureDefinition/valueset-expansion-parameter',
                                'extension': [{'url': 'name', 'valueCode': 'versionsMatch'},
                                              {'url': 'value', 'valueBoolean': True}]}])
        answer = validate([older, newer, carried], ('url', carried['url']), ('coding', coding(SIMPLE, 'code1')))
        self.assertEqual((answer['result'], answer['version']), (True, '2.0.0'))

    def test_a_listed_code_is_matched_as_the_release_that_supplied_it_compares_codes(self):
        older = {**CS_SIMPLE, 'version': '1.0.0', 'caseSensitive': False}
        newer = {**CS_SIMPLE, 'version': '1.2.0', 'caseSensitive': True}
        carried = value_set('listed-case', {'system': SIMPLE, 'version': '1.x.x', 'concept': [
            {'code': 'CODE1', 'display': 'Listed display'}]})
        answer = validate([older, newer, carried], ('url', carried['url']),
                          ('coding', coding(SIMPLE, 'code1', 'Listed display', version='1.0.0')))
        self.assertTrue(answer['result'], answer)
        self.assertNotIn('invalid-display', [kind[1] for kind in kinds(answer)])


class AlternateVersionFilterTest(OCLTestCase):
    def test_a_filter_is_checked_at_the_version_a_coding_names(self):
        older = {**CS_SIMPLE, 'version': '1.0.0', 'property': []}
        newer = {**CS_SIMPLE, 'version': '1.2.0', 'property': [{'code': 'flavour', 'type': 'string'}]}
        carried = value_set('alternate-filter', {'system': SIMPLE, 'version': '1.x.x', 'filter': [
            {'property': 'flavour', 'op': '=', 'value': 'x'}]})
        with self.assertRaises(EngineError) as raised:
            validate([older, newer, carried], ('url', carried['url']),
                     ('coding', coding(SIMPLE, 'code1', version='1.0.0')))
        self.assertEqual(raised.exception.issue.tx_issue_type, 'vs-invalid')
        self.assertEqual(raised.exception.issue.expression, ['ValueSet.compose.include[0].filter[0]'])


class SearchFilterTest(OCLTestCase):
    def test_an_exclusion_only_the_search_index_could_apply_is_not_supported(self):
        carried = value_set('exclude-search', {'system': SIMPLE}, exclude=[
            {'system': SIMPLE, 'filter': [{'property': 'q', 'op': '=', 'value': 'Display'}]}])
        with self.assertRaises(NotSupportedError):
            validate([CS_SIMPLE, carried], ('url', carried['url']), ('coding', coding(SIMPLE, 'code1')))


class UnicodeCaseTest(OCLTestCase):
    def test_a_code_system_that_is_not_case_sensitive_folds_case_as_unicode_does(self):
        carried = {**CS_SIMPLE, 'caseSensitive': False, 'concept': [{'code': 'Straße', 'display': 'Street'}]}
        answer = run(validate_code_system, [carried], ('url', SIMPLE), ('code', 'STRASSE'))
        self.assertTrue(answer['result'], answer)
        self.assertEqual(answer.get('normalized-code'), 'Straße')


class ReviewPassTwoTest(StoredContentMixin, OCLTestCase):
    """Membership checks one code without building what the value set imports or lists whole, and keeps each
    candidate's own answer"""

    @staticmethod
    def concept_counts(method):
        counts, original = [], getattr(Workspace, method)

        def counted(workspace, *args, **kwargs):
            expansion = original(workspace, *args, **kwargs)
            counts.append(expansion.concepts.count())
            return expansion
        return counts, mock.patch.object(Workspace, method, counted)

    def test_an_exclusion_s_import_is_built_for_the_code_alone(self):
        release(STORED, [f'c{index}' for index in range(12)])
        inner = value_set('excluded-inner', {'system': STORED})
        outer = value_set('excluding-outer', {'system': STORED, 'concept': [{'code': 'c7'}, {'code': 'c8'}]},
                          exclude=[{'valueSet': [inner['url']]}])
        built, patched = self.concept_counts('build')
        with patched:
            answer = validate_with_stored([inner, outer], ('url', outer['url']), ('coding', coding(STORED, 'c7')))
        self.assertFalse(answer['result'], answer)
        self.assertTrue(built)
        self.assertTrue(all(count <= 1 for count in built), built)

    def test_a_long_listing_writes_only_the_code_asked_about(self):
        release(STORED, [f'c{index}' for index in range(12)])
        carried = value_set('long-listing', {'system': STORED, 'concept': [
            {'code': f'c{index}'} for index in range(12)]})
        evaluated, patched = self.concept_counts('evaluate')
        with patched:
            answer = validate_with_stored([carried], ('url', carried['url']), ('coding', coding(STORED, 'c7')))
        self.assertTrue(answer['result'], answer)
        self.assertTrue(all(count <= 1 for count in evaluated), evaluated)

    def test_an_importing_value_set_leaves_inactive_codes_out_by_its_own_rule(self):
        child = value_set('child-inactive', {'system': INACTIVE})
        parent = value_set('parent-active-only', {'valueSet': [child['url']]})
        parent['compose']['inactive'] = False
        resources = [CS_INACTIVE, child, parent]
        answer = validate(resources, ('url', parent['url']), ('coding', coding(INACTIVE, 'codeInactive')))
        self.assertFalse(answer['result'], answer)
        answer = validate(resources, ('url', parent['url']), ('coding', coding(INACTIVE, 'codeActive')))
        self.assertTrue(answer['result'], answer)

    def test_each_imported_candidate_is_excluded_or_kept_at_its_own_version(self):
        first, second = {**CS_SIMPLE, 'version': '1'}, {**CS_SIMPLE, 'version': '2'}
        child = value_set('child-two-versions', {'system': SIMPLE, 'version': '1'}, {'system': SIMPLE, 'version': '2'})
        parent = value_set('parent-excludes-one', {'valueSet': [child['url']]}, exclude=[
            {'system': SIMPLE, 'version': '1', 'concept': [{'code': 'code1'}]}])
        answer = validate([first, second, child, parent], ('url', parent['url']), ('coding', coding(SIMPLE, 'code1')))
        self.assertEqual((answer['result'], answer['version']), (True, '2'))

    def test_a_value_set_finds_a_code_as_unicode_folds_case(self):
        carried_system = {**CS_SIMPLE, 'caseSensitive': False, 'concept': [{'code': 'Straße', 'display': 'Street'}]}
        carried = value_set('unicode-case', {'system': SIMPLE})
        answer = validate([carried_system, carried], ('url', carried['url']), ('coding', coding(SIMPLE, 'STRASSE')))
        self.assertTrue(answer['result'], answer)

    def test_a_release_listed_under_another_canonical_is_still_the_one_resolved(self):
        release(STORED, ['c1'])
        Source.objects.filter(canonical_url=STORED, version='1.0').update(
            canonical_url='http://example.org/fhir/CodeSystem/renamed')
        carried = value_set('renamed-release', {'system': STORED, 'version': '1.0'})
        answer = validate_with_stored([carried], ('url', carried['url']), ('coding', coding(STORED, 'c1')))
        self.assertTrue(answer['result'], answer)

    def test_a_fragment_exclusion_that_has_not_the_code_leaves_the_answer_open(self):
        complete, fragment = {**CS_SIMPLE, 'version': '1'}, {**CS_SIMPLE, 'version': '2', 'content': 'fragment',
                                                             'concept': [CS_SIMPLE['concept'][1]]}
        carried = value_set('fragment-exclusion', {'system': SIMPLE, 'version': '1'}, exclude=[
            {'system': SIMPLE, 'version': '2'}])
        answer = validate([complete, fragment, carried], ('url', carried['url']), ('coding', coding(SIMPLE, 'code1')))
        self.assertFalse(answer['result'], answer)
        self.assertNotIn('issues', answer)


class ReviewPassThreeTest(StoredContentMixin, OCLTestCase):
    def test_a_member_is_in_the_release_ocl_used(self):
        head = release(STORED, ['c1'], version='1')
        second = OrganizationSourceFactory(
            mnemonic=head.mnemonic, organization=head.organization, version='2', released=True,
            canonical_url=STORED, public_access=head.public_access)
        for concept in Source.objects.get(canonical_url=STORED, version='1').concepts.all():
            concept.sources.add(second)
        carried = value_set('forced-by-path', {'system': STORED, 'version': '2'})
        answer = validate_with_stored([carried], ('url', carried['url']), ('coding', coding(STORED, 'c1')),
                                      ('force-system-version', f'{head.uri}|1'),
                                      ('check-system-version', f'{STORED}|2'))
        self.assertEqual(answer['version'], '1', answer)
        self.assertIn(('error', 'version-error', 'VALUESET_VERSION_CHECK', ('Coding.version',)), kinds(answer))

    def test_an_exclusion_s_open_import_leaves_the_member_open(self):
        complete, fragment = {**CS_SIMPLE, 'version': '1'}, {**CS_SIMPLE, 'version': '2', 'content': 'fragment',
                                                             'concept': [CS_SIMPLE['concept'][1]]}
        child = value_set('fragment-child', {'system': SIMPLE, 'version': '2'})
        parent = value_set('excludes-open-child', {'system': SIMPLE, 'version': '1'}, exclude=[
            {'valueSet': [child['url']]}])
        answer = validate([complete, fragment, child, parent], ('url', parent['url']),
                          ('coding', coding(SIMPLE, 'code1')))
        self.assertFalse(answer['result'], answer)

    def test_an_import_that_omits_the_code_settles_an_exclusion_a_fragment_leaves_open(self):
        complete, fragment = {**CS_SIMPLE, 'version': '1'}, {**CS_SIMPLE, 'version': '2', 'content': 'fragment',
                                                             'concept': [CS_SIMPLE['concept'][1]]}
        narrow = value_set('omits-code1', {'system': SIMPLE, 'version': '1', 'concept': [{'code': 'code2'}]})
        parent = value_set('excludes-settled', {'system': SIMPLE, 'version': '1'}, exclude=[
            {'system': SIMPLE, 'version': '2', 'valueSet': [narrow['url']]}])
        answer = validate([complete, fragment, narrow, parent], ('url', parent['url']),
                          ('coding', coding(SIMPLE, 'code1')))
        self.assertTrue(answer['result'], answer)

    def test_an_imported_member_of_a_release_under_another_canonical_survives_an_unrelated_exclusion(self):
        release(STORED, ['c1'])
        Source.objects.filter(canonical_url=STORED, version='1.0').update(
            canonical_url='http://example.org/fhir/CodeSystem/renamed')
        child = value_set('renamed-child', {'system': STORED, 'version': '1.0'})
        parent = value_set('renamed-parent', {'valueSet': [child['url']]}, exclude=[
            {'system': UNKNOWN, 'concept': [{'code': 'x'}]}])
        answer = validate_with_stored([child, parent], ('url', parent['url']), ('coding', coding(STORED, 'c1')))
        self.assertTrue(answer['result'], answer)

    def test_an_exclusion_s_filter_is_checked_in_the_member_s_release(self):
        older = {**CS_SIMPLE, 'version': '1', 'property': []}
        newer = {**CS_SIMPLE, 'version': '2', 'property': [{'code': 'flavour', 'type': 'string'}]}
        carried = value_set('exclusion-filter-release', {'system': SIMPLE, 'version': '1'}, exclude=[
            {'system': SIMPLE, 'filter': [{'property': 'flavour', 'op': '=', 'value': 'x'}]}])
        with self.assertRaises(EngineError) as raised:
            validate([older, newer, carried], ('url', carried['url']), ('coding', coding(SIMPLE, 'code1')))
        self.assertEqual(raised.exception.issue.tx_issue_type, 'vs-invalid')
        self.assertEqual(raised.exception.issue.expression, ['ValueSet.compose.exclude[0].filter[0]'])


VERSIONS_MATCH_FALSE = [{'url': 'http://hl7.org/fhir/StructureDefinition/valueset-expansion-parameter', 'extension': [
    {'url': 'name', 'valueCode': 'versionsMatch'}, {'url': 'value', 'valueBoolean': False}]}]
OTHER = f'{TEST}/CodeSystem/other'


class ReviewFinalCheckTest(OCLTestCase):
    @staticmethod
    def releases():
        """S|1 without the property `flavour`, S|2 declaring it"""
        return ({**CS_SIMPLE, 'version': '1', 'property': []},
                {**CS_SIMPLE, 'version': '2', 'property': [{'code': 'flavour', 'type': 'string'}]})

    def test_an_exclusion_keeping_to_its_own_release_is_checked_there_only(self):
        carried = value_set('kept-to-release', {'system': SIMPLE, 'version': '1'}, exclude=[
            {'system': SIMPLE, 'filter': [{'property': 'flavour', 'op': '=', 'value': 'x'}]}],
            extension=VERSIONS_MATCH_FALSE)
        answer = validate([*self.releases(), carried], ('url', carried['url']), ('coding', coding(SIMPLE, 'code1')))
        self.assertTrue(answer['result'], answer)

    def test_an_exclusion_of_another_code_system_never_asks_its_imports(self):
        other = {**CS_SIMPLE, 'url': OTHER}
        child = value_set('child-filtered', {'system': SIMPLE, 'filter': [
            {'property': 'flavour', 'op': '=', 'value': 'x'}]})
        parent = value_set('excludes-other-system', {'system': SIMPLE, 'version': '1'}, exclude=[
            {'system': OTHER, 'valueSet': [child['url']]}])
        answer = validate([*self.releases(), other, child, parent], ('url', parent['url']),
                          ('coding', coding(SIMPLE, 'code1')))
        self.assertTrue(answer['result'], answer)

    def test_imports_are_asked_until_one_does_not_hold_the_code(self):
        fragment = {**CS_SIMPLE, 'version': '1', 'content': 'fragment', 'property': [],
                    'concept': [CS_SIMPLE['concept'][1]]}
        newer = {**CS_SIMPLE, 'version': '2', 'property': [{'code': 'flavour', 'type': 'string'}]}
        other = {**CS_SIMPLE, 'url': OTHER}
        elsewhere = value_set('other-codes', {'system': OTHER})
        filtered = value_set('filtered-codes', {'system': SIMPLE, 'filter': [
            {'property': 'flavour', 'op': '=', 'value': 'x'}]})
        carried = value_set('fragment-and-imports', {'system': SIMPLE, 'version': '1',
                                                     'valueSet': [elsewhere['url'], filtered['url']]})
        answer = validate([fragment, newer, other, elsewhere, filtered, carried], ('url', carried['url']),
                          ('coding', coding(SIMPLE, 'code1', version='1')))
        self.assertFalse(answer['result'], answer)

    def test_workspace_holds_a_code_in_a_release_only_when_that_release_has_it(self):
        first = {**CS_SIMPLE, 'version': '1', 'concept': [{'code': 'a', 'display': 'A'}]}
        second = {**CS_SIMPLE, 'version': '2', 'concept': [{'code': 'b', 'display': 'B'}]}
        carried = value_set('two-releases', {'system': SIMPLE, 'version': '1'}, {'system': SIMPLE, 'version': '2'})
        with Workspace(carried_resources(first, second, carried), FhirResolver({}, None), seconds=30).open() as space:
            expansion = space.expand(next(item for item in space.resources.all('ValueSet')))
            self.assertTrue(space.holds(expansion, SIMPLE, 'a', '1'))
            self.assertFalse(space.holds(expansion, SIMPLE, 'a', '2'))
            self.assertTrue(space.holds(expansion, SIMPLE, 'a'))


def stored_releases(codes=('c1', 'c2'), newer=('c1', 'c3'), versions=(None,)):
    """
    STORED released as 1 (`codes`) and 2 (`newer`: a code in both is one concept row in both); and STORED_VS v1, a
    released collection of the whole of STORED (stored_collection). What a carried value set importing it holds tells
    whether the import's stored expansion was read (release 1's codes) or the import evaluated again under the
    request's version parameters.
    """
    head = release(STORED, list(codes), version='1')
    first = Source.objects.get(canonical_url=STORED, version='1')
    second = OrganizationSourceFactory(
        mnemonic=head.mnemonic, organization=head.organization, version='2', released=True, canonical_url=STORED,
        public_access=head.public_access)
    second.concepts.add(*first.concepts.filter(mnemonic__in=newer))
    for code in newer:
        if code not in codes:
            ConceptFactory(parent=head, mnemonic=code).get_latest_version().sources.add(second)
    return stored_collection(head.organization, STORED_VS, 'stored', versions)


def stored_collection(organization, url, mnemonic, versions=(None,), system=STORED, release_version='1'):  # pylint: disable=too-many-arguments
    """A released collection (v1, at `url`) of the whole of `system`, a reference for each of `versions` (None names no
    version), whose stored expansion, built from release `release_version`, holds that release's codes"""
    first = Source.objects.get(canonical_url=system, version=release_version)
    collection(organization, mnemonic, canonical_url=url)
    version = collection(organization, mnemonic, 'v1', released=True, canonical_url=url)
    for stated in versions:
        CollectionReference(collection=version, expression=f'{system}|{stated}' if stated else system, system=system,
                            version=stated).save()
    expansion = ExpansionFactory(mnemonic='autoexpand-v1', collection_version=version)
    expansion.concepts.add(*first.concepts.all())
    expansion.evaluated_source_versions.add(first)
    version.expansion_uri = expansion.uri
    version.save()
    return version


def expand_with_stored(resources, *inputs):
    """The engine's $expand, for a caller who sees what OCL stores publicly: [(system, code)] of its members, and the
    code system versions it used"""
    with mock.patch('core.fhir.engine.operations.workspace_on', return_value=True):
        expansion = operations.run_expand(request(resources, *inputs), FhirResolver({}, None))[
            'engine_value_set']['expansion']
    return sorted((item['system'], item['code']) for item in expansion.get('contains') or []), sorted(
        next(value for key, value in item.items() if key.startswith('value'))
        for item in expansion.get('parameter') or [] if item['name'] == 'used-codesystem')


class StoredImportUnderVersionParametersTest(StoredContentMixin, OCLTestCase):
    """
    A carried value set importing a stored one: $validate-code reads the import as $expand does, OCL's evaluation of it
    under the request's version parameters (ValueSetImports), narrowed to the code asked about. Its stored
    expansion is read only where those parameters can't change what it holds.
    """

    def setUp(self):
        super().setUp()
        stored_releases()
        self.carried = value_set('imports-stored-releases', {'valueSet': [STORED_VS]})

    def answers(self, *parameters):
        """{code: (whether $validate-code holds it, the version of a member)} for c1 to c3, and $expand's members"""
        found = {}
        for code in ('c1', 'c2', 'c3'):
            answer = validate_with_stored([self.carried], ('url', self.carried['url']),
                                          ('coding', coding(STORED, code)), *parameters)
            found[code] = (answer['result'], answer.get('version') if answer['result'] else None)
        return found, expand_with_stored([self.carried], ('url', self.carried['url']), *parameters)

    def test_validate_code_and_expand_agree_under_a_version_parameter_naming_another_release(self):
        for name in ('system-version', 'force-system-version'):
            with self.subTest(name):
                validated, expanded = self.answers((name, f'{STORED}|2'))
                self.assertEqual(expanded, ([(STORED, 'c1'), (STORED, 'c3')], [f'{STORED}|2']))
                self.assertEqual(validated, {'c1': (True, '2'), 'c2': (False, None), 'c3': (True, '2')})

    def test_without_version_parameters_the_stored_expansion_is_read(self):
        for parameters in ((), (('system-version', f'{STORED}|1'),)):
            with self.subTest(parameters):
                validated, expanded = self.answers(*parameters)
                self.assertEqual(expanded, ([(STORED, 'c1'), (STORED, 'c2')], [f'{STORED}|1']))
                self.assertEqual(validated, {'c1': (True, '1'), 'c2': (True, '1'), 'c3': (False, None)})

    def test_a_coding_s_own_version_is_held_only_in_that_release(self):
        """A stored import's member is in the version it's in: the validation reports no other"""
        for version, parameters, held in (('2', (('system-version', f'{STORED}|2'),), (True, '2')),
                                          ('1', (('system-version', f'{STORED}|2'),), (False, None)),
                                          ('1', (), (True, '1'))):
            with self.subTest(version=version, parameters=parameters):
                answer = validate_with_stored([self.carried], ('url', self.carried['url']),
                                              ('coding', coding(STORED, 'c1', version=version)), *parameters)
                self.assertEqual((answer['result'], answer.get('version') if answer['result'] else None), held,
                                 answer)

    def test_an_intersection_with_a_code_system_reads_the_import_as_expand_does(self):
        self.carried = value_set('intersects-stored-releases', {'system': STORED, 'valueSet': [STORED_VS]})
        validated, expanded = self.answers(('system-version', f'{STORED}|2'))
        self.assertEqual(expanded, ([(STORED, 'c1'), (STORED, 'c3')], [f'{STORED}|2']))
        self.assertEqual(validated, {'c1': (True, '2'), 'c2': (False, None), 'c3': (True, '2')})


def stored_listing(organization, url, codes, version=None):
    """A released collection (v1, at `url`) listing `codes` of STORED (in `version`, if one), each by its own reference,
    whose stored expansion holds them, from release 1"""
    first = Source.objects.get(canonical_url=STORED, version='1')
    mnemonic = url.rsplit('/', 1)[1]
    collection(organization, mnemonic, canonical_url=url)
    listing = collection(organization, mnemonic, 'v1', released=True, canonical_url=url)
    for code in codes:
        CollectionReference(collection=listing, expression=f'{first.uri}concepts/{code}/', system=STORED, code=code,
                            version=version).save()
    expansion = ExpansionFactory(mnemonic='autoexpand-v1', collection_version=listing)
    expansion.concepts.add(*first.concepts.filter(mnemonic__in=codes))
    expansion.evaluated_source_versions.add(first)
    listing.expansion_uri = expansion.uri
    listing.save()
    return listing


class StoredImportWithinIncludeTest(StoredContentMixin, OCLTestCase):
    """An include of a code system and a stored value set is their intersection, which OCL evaluates release by
    release; an import's member in several releases is a member in each"""

    def agree(self, carried, *parameters, resources=()):
        """{code: whether $validate-code holds it} for c1 to c3, as $expand's members have them (with `resources`
        carried too)"""
        resources = [*resources, carried]
        expanded, _ = expand_with_stored(resources, ('url', carried['url']), *parameters)
        held = {code: validate_with_stored(resources, ('url', carried['url']), ('coding', coding(STORED, code)),
                                           *parameters)['result'] for code in ('c1', 'c2', 'c3')}
        self.assertEqual(held, {code: (STORED, code) in expanded for code in ('c1', 'c2', 'c3')}, expanded)
        return held

    def test_an_include_pinning_another_release_than_a_version_parameter_intersects_in_its_release(self):
        stored_releases()
        carried = value_set('pinned-intersection', {'system': STORED, 'version': '1', 'valueSet': [STORED_VS]})
        self.assertEqual(self.agree(carried, ('system-version', f'{STORED}|2')), {'c1': True, 'c2': True, 'c3': False})

    def test_an_exclusion_of_one_release_leaves_the_import_s_member_in_another(self):
        stored_releases(versions=('1', None))
        carried = value_set('excludes-release-1', {'valueSet': [STORED_VS]}, exclude=[
            {'system': STORED, 'version': '1', 'concept': [{'code': 'c1'}]}])
        answer = validate_with_stored([carried], ('url', carried['url']), ('coding', coding(STORED, 'c1')),
                                      ('system-version', f'{STORED}|2'))
        self.assertEqual((answer['result'], answer.get('version')), (True, '2'), answer)
        self.assertEqual(self.agree(carried, ('system-version', f'{STORED}|2')), {'c1': True, 'c2': True, 'c3': True})

    def test_value_sets_alone_are_intersected_in_the_first_one_s_releases(self):
        """OCL takes the first one's members, each in its version, that the others hold there"""
        other = 'http://example.org/fhir/ValueSet/stored-unpinned'
        stored_collection(stored_releases(versions=('1',)).organization, other, 'stored-unpinned')
        carried = value_set('two-stored', {'valueSet': [STORED_VS, other]})
        self.assertEqual(self.agree(carried, ('system-version', f'{STORED}|2')), {'c1': True, 'c2': True, 'c3': False})

    def test_a_carried_value_set_after_a_stored_one_is_intersected_in_the_stored_one_s_releases(self):
        """A carried import that doesn't hold the code on its own may hold it in the first one's release"""
        stored_releases(versions=('1',))
        whole = value_set('whole-stored', {'system': STORED})
        carried = value_set('stored-then-carried', {'valueSet': [STORED_VS, whole['url']]})
        self.assertEqual(self.agree(carried, ('system-version', f'{STORED}|2'), resources=[whole]),
                         {'c1': True, 'c2': True, 'c3': False})

    def test_the_first_value_set_not_holding_the_code_settles_it_whatever_a_later_one_leaves_open(self):
        stored_releases()
        other = 'http://example.org/fhir/CodeSystem/other-fragment'
        fragment = {'resourceType': 'CodeSystem', 'url': other, 'version': '1', 'status': 'active',
                    'content': 'fragment', 'concept': [{'code': 'b1', 'display': 'B one'}]}
        whole = value_set('fragment-whole', {'system': other})
        carried = value_set('stored-then-fragment', {'valueSet': [STORED_VS, whole['url']]})
        answer = validate_with_stored([fragment, whole, carried], ('url', carried['url']),
                                      ('coding', coding(other, 'b9')))
        self.assertFalse(answer['result'], answer)
        self.assertNotIn('x-caused-by-unknown-system', answer)
        expanded, _ = expand_with_stored([fragment, whole, carried], ('url', carried['url']))
        self.assertNotIn(other, {system for system, _ in expanded})

    def test_each_entry_the_first_value_set_has_for_the_code_counts(self):
        """Two includes of one release list the code with their own displays: either display is the value set's"""
        stored_releases()
        listing = value_set(
            'two-displays', {'system': STORED, 'version': '1', 'concept': [{'code': 'c1', 'display': 'One'}]},
            {'system': STORED, 'version': '1', 'concept': [{'code': 'c1', 'display': 'Uno'}]})
        carried = value_set('listing-then-stored', {'valueSet': [listing['url'], STORED_VS]})
        for display in ('One', 'Uno'):
            with self.subTest(display):
                answer = validate_with_stored([listing, carried], ('url', carried['url']),
                                              ('coding', coding(STORED, 'c1', display)))
                self.assertTrue(answer['result'], answer)

    def test_a_code_in_another_case_is_held_through_stored_value_sets_of_a_case_insensitive_code_system(self):
        folded = 'http://example.org/fhir/CodeSystem/folded'
        head = release(folded, ['AbC'])
        Source.objects.filter(canonical_url=folded).update(case_sensitive=False)
        urls = [f'http://example.org/fhir/ValueSet/folded-{name}' for name in ('a', 'b')]
        for url in urls:
            stored_collection(head.organization, url, url.rsplit('/', 1)[1], system=folded, release_version='1.0')
        carried = value_set('folded-both', {'valueSet': urls})
        expanded, _ = expand_with_stored([carried], ('url', carried['url']))
        self.assertEqual(expanded, [(folded, 'AbC')])
        answer = validate_with_stored([carried], ('url', carried['url']), ('coding', coding(folded, 'ABC')))
        self.assertTrue(answer['result'], answer)

    def test_an_exclusion_an_import_cannot_read_leaves_the_intersection_open(self):
        stored_releases()
        excluding = value_set('excludes-unread', {'system': STORED, 'version': '1', 'concept': [{'code': 'c1'}]},
                              exclude=[{'system': STORED, 'version': '9'}])
        carried = value_set('unread-then-stored', {'valueSet': [excluding['url'], STORED_VS]})
        answer = validate_with_stored([excluding, carried], ('url', carried['url']), ('coding', coding(STORED, 'c1')))
        self.assertFalse(answer['result'], answer)
        self.assertEqual(answer.get('x-caused-by-unknown-system'), f'{STORED}|9', answer)

    def test_the_first_value_set_not_holding_the_code_is_settled_before_the_others_are_asked(self):
        """A later one is not read at the coding's release, where its filter can't apply, when the intersection holds
        nothing"""
        stored_releases()
        older = {**CS_SIMPLE, 'version': '1', 'property': []}
        newer = {**CS_SIMPLE, 'version': '2', 'property': [{'code': 'flavour', 'type': 'string'}]}
        filtered = value_set('flavoured', {'system': SIMPLE, 'filter': [
            {'property': 'flavour', 'op': '=', 'value': 'x'}]})
        carried = value_set('stored-then-filtered', {'valueSet': [STORED_VS, filtered['url']]})
        answer = validate_with_stored([older, newer, filtered, carried], ('url', carried['url']),
                                      ('coding', coding(SIMPLE, 'code1', version='1')))
        self.assertFalse(answer['result'], answer)
        self.assertNotIn('vs-invalid', str(kinds(answer)))

    def test_an_import_open_only_in_a_release_the_intersection_doesnt_keep_leaves_the_exclusions_to_decide(self):
        """A stored import pinned to S|1; a carried import of S, which alone reads S|2 under system-version, a fragment
        without the code; the value set excluding the code in S|1: no member, as $expand has it"""
        stored_releases(newer=('c1',), versions=('1',))
        Source.objects.filter(canonical_url=STORED, version='2').update(content_type='fragment')
        whole = value_set('whole-s', {'system': STORED})
        parameters = (('system-version', f'{STORED}|2'),)
        for excluded in (False, True):
            with self.subTest(excluded=excluded):
                carried = value_set(f'pinned-then-fragment-{excluded}', {'valueSet': [STORED_VS, whole['url']]},
                                    exclude=[{'system': STORED, 'version': '1', 'concept': [{'code': 'c2'}]}]
                                    if excluded else [])
                held = self.agree(carried, *parameters, resources=[whole])
                self.assertEqual(held['c2'], not excluded)
                answer = validate_with_stored([whole, carried], ('url', carried['url']),
                                              ('coding', coding(STORED, 'c2')), *parameters)
                self.assertEqual(('error', 'not-in-vs', 'None_of_the_provided_codes_are_in_the_value_set_one',
                                  ('Coding.code',)) in kinds(answer), excluded, answer)

    def test_an_unknown_version_a_version_parameter_names_is_reported_as_for_a_carried_include(self):
        stored_releases()
        parameters = (('coding', coding(STORED, 'c1')), ('system-version', f'{STORED}|9'))
        importing = value_set('imports-unknown-version', {'valueSet': [STORED_VS]})
        including = value_set('includes-unknown-version', {'system': STORED})
        said = [(answer['result'], answer.get('x-caused-by-unknown-system'), kinds(answer)) for answer in (
            validate_with_stored([carried], ('url', carried['url']), *parameters)
            for carried in (importing, including))]
        self.assertEqual(said[0][1], f'{STORED}|9', said[0])
        self.assertEqual(said[0], said[1])

    def test_a_filter_another_include_cant_apply_in_the_release_kept_is_no_open_answer(self):
        """The carried one lists c1 in S|1 and filters S on a property only S|2 declares: c1 is a member in S|1"""
        stored_releases(versions=('1',))
        for label, prop in (('1', 'other'), ('2', 'flavour')):
            Source.objects.filter(canonical_url=STORED, version=label).update(
                properties=[{'code': prop, 'type': 'string'}])
        both = value_set('listed-and-filtered', {'system': STORED, 'version': '1', 'concept': [{'code': 'c1'}]},
                         {'system': STORED, 'filter': [{'property': 'flavour', 'op': '=', 'value': 'x'}]})
        carried = value_set('stored-then-listed', {'valueSet': [STORED_VS, both['url']]})
        held = self.agree(carried, ('system-version', f'{STORED}|2'), resources=[both])
        self.assertTrue(held['c1'], held)

    def test_an_unknown_version_a_later_one_names_counts_when_the_first_leaves_it_open(self):
        stored_releases(newer=('c1',))
        Source.objects.filter(canonical_url=STORED, version='2').update(content_type='fragment')
        fragment = value_set('fragment-release', {'system': STORED, 'version': '2'})
        missing = value_set('missing-release', {'system': STORED, 'version': '9'})
        carried = value_set('fragment-missing-stored', {'valueSet': [fragment['url'], missing['url'], STORED_VS]})
        answer = validate_with_stored([fragment, missing, carried], ('url', carried['url']),
                                      ('coding', coding(STORED, 'c2')))
        self.assertFalse(answer['result'], answer)
        self.assertEqual(answer.get('x-caused-by-unknown-system'), f'{STORED}|9', answer)

    def test_an_unknown_version_is_reported_only_for_a_code_the_failing_reference_could_select(self):
        """A stored value set listing c1 only: c1 is open on the unknown version, c2 isn't in it, as for a carried
        include listing c1"""
        version = stored_releases(versions=())
        first = Source.objects.get(canonical_url=STORED, version='1')
        CollectionReference(collection=version, expression=f'{first.uri}concepts/c1/', system=STORED,
                            code='c1').save()
        importing = value_set('imports-listing', {'valueSet': [STORED_VS]})
        including = value_set('includes-listing', {'system': STORED, 'concept': [{'code': 'c1'}]})
        for code in ('c1', 'c2'):
            with self.subTest(code):
                said = [(answer['result'], answer.get('x-caused-by-unknown-system'), kinds(answer)) for answer in (
                    validate_with_stored([carried], ('url', carried['url']), ('coding', coding(STORED, code)),
                                         ('system-version', f'{STORED}|9')) for carried in (importing, including))]
                self.assertEqual(said[0], said[1])
                self.assertEqual(said[0][1], f'{STORED}|9' if code == 'c1' else None, said[0])

    def test_an_unknown_version_through_a_nested_stored_import_is_reported(self):
        inner = stored_releases()
        outer_url = 'http://example.org/fhir/ValueSet/outer'
        collection(inner.organization, 'outer', canonical_url=outer_url)
        outer = collection(inner.organization, 'outer', 'v1', released=True, canonical_url=outer_url)
        CollectionReference(collection=outer, expression=STORED_VS, valueset=[STORED_VS]).save()
        expansion = ExpansionFactory(mnemonic='autoexpand-v1', collection_version=outer)
        expansion.concepts.add(*inner.expansion.concepts.all())
        expansion.evaluated_collection_versions.add(inner)
        outer.expansion_uri = expansion.uri
        outer.save()
        carried = value_set('imports-outer', {'valueSet': [outer_url]})
        answer = validate_with_stored([carried], ('url', carried['url']), ('coding', coding(STORED, 'c1')),
                                      ('system-version', f'{STORED}|9'))
        self.assertFalse(answer['result'], answer)
        self.assertEqual(answer.get('x-caused-by-unknown-system'), f'{STORED}|9', answer)

    def test_a_later_one_not_holding_the_code_settles_what_an_open_first_one_leaves(self):
        """The first one is of a fragment release without c2; a stored one lists c1 alone: c2 isn't a member"""
        stored_releases(newer=('c1',))
        Source.objects.filter(canonical_url=STORED, version='2').update(content_type='fragment')
        fragment = value_set('fragment-release', {'system': STORED, 'version': '2'})
        listing_url = 'http://example.org/fhir/ValueSet/listing-c1'
        stored_listing(Source.objects.get(canonical_url=STORED, version='1').organization, listing_url, ['c1'], '2')
        carried = value_set('fragment-then-listing', {'valueSet': [fragment['url'], listing_url]})
        answer = validate_with_stored([fragment, carried], ('url', carried['url']), ('coding', coding(STORED, 'c2')))
        self.assertFalse(answer['result'], answer)
        expanded, _ = expand_with_stored([fragment, carried], ('url', carried['url']))
        self.assertNotIn((STORED, 'c2'), expanded)

    def test_an_import_pinned_to_another_release_is_not_open_in_the_first_one_s(self):
        """The stored one has c2 in S|1; the carried one is pinned to the fragment S|2, without c2: no member"""
        stored_releases(newer=('c1',), versions=('1',))
        Source.objects.filter(canonical_url=STORED, version='2').update(content_type='fragment')
        pinned = value_set('pinned-fragment', {'system': STORED, 'version': '2'})
        carried = value_set('stored-then-pinned-fragment', {'valueSet': [STORED_VS, pinned['url']]})
        self.assertFalse(self.agree(carried, resources=[pinned])['c2'])

    def test_a_filter_a_later_one_cant_apply_in_the_coding_s_release_doesnt_fail_an_open_first_one(self):
        """The first one is of the fragment S|1, without c2; the second filters S on a property only S|2 declares; a
        stored one lists c1 alone: c2|1 isn't a member, and no filter error is raised"""
        stored_releases(codes=('c1',), newer=('c1', 'c2'))
        for label, prop in (('1', 'other'), ('2', 'flavour')):
            Source.objects.filter(canonical_url=STORED, version=label).update(
                properties=[{'code': prop, 'type': 'string'}])
        Source.objects.filter(canonical_url=STORED, version='1').update(content_type='fragment')
        fragment = value_set('fragment-first', {'system': STORED, 'version': '1'})
        filtered = value_set('filtered-second', {'system': STORED, 'filter': [
            {'property': 'flavour', 'op': '=', 'value': 'x'}]})
        listing_url = 'http://example.org/fhir/ValueSet/listing-only-c1'
        stored_listing(Source.objects.get(canonical_url=STORED, version='1').organization, listing_url, ['c1'])
        carried = value_set('fragment-filtered-listing', {'valueSet': [fragment['url'], filtered['url'], listing_url]})
        answer = validate_with_stored([fragment, filtered, carried], ('url', carried['url']),
                                      ('coding', coding(STORED, 'c2', version='1')))
        self.assertFalse(answer['result'], answer)
        self.assertNotIn('vs-invalid', str(kinds(answer)))

    def test_a_filter_a_later_one_cant_apply_in_its_own_evaluation_still_fails(self):
        """The first one is of the fragment S|2, without c2; the second lists c2 in S|1 and excludes S filtered on a
        property only S|2 declares, which can't be checked in S|1; a stored one lists c2: the filter's error stands"""
        stored_releases(newer=('c1',))
        for label, prop in (('1', 'other'), ('2', 'flavour')):
            Source.objects.filter(canonical_url=STORED, version=label).update(
                properties=[{'code': prop, 'type': 'string'}])
        Source.objects.filter(canonical_url=STORED, version='2').update(content_type='fragment')
        fragment = value_set('fragment-s2', {'system': STORED, 'version': '2'})
        excluding = value_set(
            'c2-excluding-filtered', {'system': STORED, 'version': '1', 'concept': [{'code': 'c2'}]},
            exclude=[{'system': STORED, 'filter': [{'property': 'flavour', 'op': '=', 'value': 'x'}]}])
        listing_url = 'http://example.org/fhir/ValueSet/listing-c2'
        stored_listing(Source.objects.get(canonical_url=STORED, version='1').organization, listing_url, ['c2'])
        carried = value_set('fragment-excluding-listing',
                            {'valueSet': [fragment['url'], excluding['url'], listing_url]})
        with self.assertRaises(EngineError) as raised:
            validate_with_stored([fragment, excluding, carried], ('url', carried['url']),
                                 ('coding', coding(STORED, 'c2')))
        self.assertEqual(raised.exception.issue.tx_issue_type, 'vs-invalid')

    def test_a_later_no_doesnt_settle_a_first_one_open_with_members_of_its_own(self):
        """The first one has c2 in S|1 and excludes the fragment S|2, which may hold it: open; the stored one alone
        reads S|2 under system-version, but OCL holds c2 in S|1 through it: no definite no"""
        stored_releases(newer=('c1',))
        Source.objects.filter(canonical_url=STORED, version='2').update(content_type='fragment')
        first = value_set('c2-excluding-fragment', {'system': STORED, 'version': '1', 'concept': [{'code': 'c2'}]},
                          exclude=[{'system': STORED, 'version': '2'}])
        carried = value_set('open-first-then-stored', {'valueSet': [first['url'], STORED_VS]})
        parameters = (('system-version', f'{STORED}|2'),)
        expanded, _ = expand_with_stored([first, carried], ('url', carried['url']), *parameters)
        self.assertIn((STORED, 'c2'), expanded)
        answer = validate_with_stored([first, carried], ('url', carried['url']), ('coding', coding(STORED, 'c2')),
                                      *parameters)
        self.assertNotIn(('error', 'not-in-vs', 'None_of_the_provided_codes_are_in_the_value_set_one',
                          ('Coding.code',)), kinds(answer), answer)

    def test_an_unknown_version_met_through_an_exclusion_alone_is_not_reported(self):
        """The stored one lists c1 of S|1 and excludes a stored value set of all of S: c2 can't be a member"""
        inner = stored_releases()
        inner_url = STORED_VS
        outer_url = 'http://example.org/fhir/ValueSet/lists-and-excludes'
        outer = stored_listing(inner.organization, outer_url, ['c1'], '1')
        CollectionReference(collection=outer, expression=inner_url, valueset=[inner_url], include=False).save()
        outer.expansion.evaluated_collection_versions.add(inner)  # as its build recorded reading it
        carried = value_set('imports-lists-and-excludes', {'valueSet': [outer_url]})
        answer = validate_with_stored([carried], ('url', carried['url']), ('coding', coding(STORED, 'c2')),
                                      ('system-version', f'{STORED}|9'))
        self.assertFalse(answer['result'], answer)
        self.assertNotIn('x-caused-by-unknown-system', answer)

    def test_every_release_an_intersection_keeps_is_checked(self):
        stored_releases(versions=('1', None))
        listing = value_set('both-releases', {'system': STORED, 'version': '1', 'concept': [{'code': 'c1'}]},
                            {'system': STORED, 'version': '2', 'concept': [{'code': 'c1'}]})
        carried = value_set('listing-then-checked', {'valueSet': [listing['url'], STORED_VS]})
        answer = validate_with_stored([listing, carried], ('url', carried['url']), ('coding', coding(STORED, 'c1')),
                                      ('check-system-version', f'{STORED}|2'))
        self.assertIn(('error', 'version-error', 'VALUESET_VERSION_CHECK', ('Coding.version',)), kinds(answer))

    def test_a_failed_version_check_in_any_release_the_import_selected_is_reported(self):
        stored_releases(versions=('1', None))
        carried = value_set('imports-checked', {'valueSet': [STORED_VS]})
        check = ('check-system-version', f'{STORED}|2')
        answer = validate_with_stored([carried], ('url', carried['url']), ('coding', coding(STORED, 'c1')), check)
        self.assertIn(('error', 'version-error', 'VALUESET_VERSION_CHECK', ('Coding.version',)), kinds(answer))
        self.assertFalse(answer['result'], answer)
        with self.assertRaises(EngineError) as raised:
            expand_with_stored([carried], ('url', carried['url']), check)
        self.assertEqual(raised.exception.issue.message_id, 'VALUESET_VERSION_CHECK')

    def test_a_row_without_a_concept_is_no_member(self):
        """A row the reader finds no concept for (a reserved code's, say) is no member, as $expand lists none"""
        stored_releases()
        carried = value_set('imports-stored-releases', {'valueSet': [STORED_VS]})
        with mock.patch.object(Readers, 'members', return_value=[]):
            answer = validate_with_stored([carried], ('url', carried['url']), ('coding', coding(STORED, 'c3')),
                                          ('system-version', f'{STORED}|2'))
        self.assertFalse(answer['result'], answer)


class HeldEntriesTest(unittest.TestCase):
    def test_an_exact_spelling_is_preferred_in_its_own_release_only(self):
        def row(version, code, source_version_id):
            values = {'system': STORED, 'version': version, 'code': code, 'case_sensitive': False,
                      'source_version_id': source_version_id, 'concept_id': source_version_id, 'carried': False}
            return MemberRow(*(values.get(field) for field in MemberRow._fields))
        rows = [row('1', 'ABC', 1), row('2', 'abc', 2), row('2', 'ABC', 2), row('3', 'aBc', 3), row('3', 'abC', 3)]
        workspace = Workspace.__new__(Workspace)
        with mock.patch.object(Workspace, 'member_entries', return_value=rows), \
                mock.patch.object(Workspace, 'reserved_rows', return_value=[], create=True):
            held = workspace.held_entries(mock.Mock(reserved_codes=[]), STORED, 'ABC')
            self.assertEqual(held, [rows[0], rows[2], rows[3], rows[4]])
            self.assertEqual(workspace.held_row(mock.Mock(reserved_codes=[]), STORED, 'ABC'), rows[0])


class CouldSelectTest(StoredContentMixin, OCLTestCase):
    def test_only_a_concept_reference_could_select_a_code(self):
        listing = stored_listing(release(STORED, ['c1'], version='1').organization, STORED_VS, [])
        membership = StoredMembership.__new__(StoredMembership)
        membership.collection_version = listing
        entry = {'url': STORED, 'version': None}
        CollectionReference(collection=listing, expression=STORED, system=STORED, reference_type='mappings').save()
        self.assertFalse(membership.could_select(entry, 'c1'))
        CollectionReference(collection=listing, expression=STORED, system=STORED).save()
        self.assertTrue(membership.could_select(entry, 'c1'))


class HeldInTest(unittest.TestCase):
    def test_a_wildcard_version_keeps_the_rows_of_releases_it_matches(self):
        rows = [mock.Mock(version='1.2.0'), mock.Mock(version='2.0.0')]
        workspace = mock.Mock(held_entries=mock.Mock(return_value=rows))
        self.assertEqual(held_in(workspace, None, STORED, 'c1', '1.x'), rows[:1])
        self.assertEqual(held_in(workspace, None, STORED, 'c1', '2.0.0'), rows[1:])
        self.assertEqual(held_in(workspace, None, STORED, 'c1', None), rows)
        versionless = [mock.Mock(version=None)]
        workspace.held_entries.return_value = versionless
        self.assertEqual(held_in(workspace, None, STORED, 'c1', '*'), [])


class StoredImportNarrowedTest(StoredContentMixin, OCLTestCase):
    def test_an_import_evaluated_again_is_narrowed_to_the_code_asked_about(self):
        codes = [f'c{index}' for index in range(12)]
        stored_releases(codes, codes)
        carried = value_set('imports-stored-many', {'valueSet': [STORED_VS]})
        built = []
        original = Expansion.build_at_request_time

        def build_at_request_time(version, *args, **kwargs):
            expansion = original(version, *args, **kwargs)
            built.append((version.id, sorted(expansion.concepts.values_list('mnemonic', flat=True))))
            return expansion
        with mock.patch.object(Expansion, 'build_at_request_time', build_at_request_time):
            answer = validate_with_stored([carried], ('url', carried['url']), ('coding', coding(STORED, 'c7')),
                                          ('system-version', f'{STORED}|2'))
        self.assertEqual((answer['result'], answer['version']), (True, '2'), answer)
        stored = Collection.objects.get(canonical_url=STORED_VS, version='v1')
        self.assertEqual([members for version_id, members in built if version_id == stored.id], [['c7']])
