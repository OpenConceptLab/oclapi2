"""
Tests for a value set's compose (core.fhir.engine.valuesets.ValueSetCompose), over the HL7 Terminology Ecosystem IG's
test code systems: includes and excludes (a whole code system, enumerated codes, filters, imported value sets,
contained ones by #id), membership one code at a time (true, false, or open when a code system is unknown), walking
the members for $expand, two versions kept apart, and the definitions the IG makes errors (a circular import, a filter
with no value or one not understood, a modifier extension not understood).
"""
import unittest
from unittest.mock import patch

from core.fhir.engine import api, ig_fixtures
from core.fhir.engine.context import StoredContent, StoredRepository, TxContext
from core.fhir.engine.outcome import Issue
from core.fhir.engine.params import TxParameters
from core.fhir.engine.resources import RequestResources, TxResource
from core.fhir.engine.valuesets import ConceptSource, ValueSetCompose, membership_of
from core.fhir.parameters import FhirParameters
from core.fhir.resolve import UnresolvedError

SIMPLE = 'http://hl7.org/fhir/test/CodeSystem/simple'
VERSION = 'http://hl7.org/fhir/test/CodeSystem/version'
VS = 'http://example.org/fhir/ValueSet/'


class NoStored:  # pylint: disable=too-few-public-methods
    def resolve(self, resource_type, url, version=None, expression=None):
        raise UnresolvedError(resource_type, url, version, expression)


def value_set(name, compose, **more):
    return {'resourceType': 'ValueSet', 'url': VS + name, 'version': '5.0.0', 'status': 'active', 'compose': compose,
            **more}


def compose_of(resource, *carried, items=(), build_limit=10000, base=True):
    usual = (ig_fixtures.simple(), ig_fixtures.version_code_system('1.0.0'),
             ig_fixtures.version_code_system('1.2.0')) if base else ()
    parameters = FhirParameters([*(('tx-resource', item) for item in (*usual, *carried)), *items])
    context = TxContext(RequestResources.from_parameters(parameters, 100, 10000), TxParameters(parameters),
                        StoredContent(NoStored()), 10000, 1000, build_limit)
    return ValueSetCompose(context, TxResource(resource))


def versions_match(value):
    return {'url': 'http://hl7.org/fhir/StructureDefinition/valueset-expansion-parameter', 'extension': [
        {'url': 'name', 'valueCode': 'versionsMatch'}, {'url': 'value', 'valueString': value}]}


def walked(compose):
    return [member.code for member in compose.walk()]


def held(compose, code, system=SIMPLE, version=None):
    return compose.matches(system, code, version).result


class IncludeTest(unittest.TestCase):
    def test_a_whole_code_system(self):
        compose = compose_of(value_set('all', {'include': [{'system': SIMPLE}]}))
        self.assertEqual(walked(compose), ['code1', 'code2', 'code2a', 'code2aI', 'code2aII', 'code2b', 'code3'])
        self.assertIs(held(compose, 'code2aI'), True)
        self.assertIs(held(compose, 'nope'), False)
        self.assertIs(held(compose, 'code1', 'http://example.org/other'), False)
        source = compose.includes[0]
        self.assertEqual((source.kind, source.hierarchical, source.path),
                         ('system', True, 'ValueSet.compose.include[0]'))
        self.assertEqual(compose.used_code_systems, [f'{SIMPLE}|0.1.0'])
        self.assertTrue(compose.closed)
        member = next(compose.walk())
        self.assertEqual((member.system, member.version, member.code, member.vs_concept, member.source),
                         (SIMPLE, '0.1.0', 'code1', None, source))
        self.assertEqual(member.provider.code(member.concept), 'code1')

    def test_enumerated_codes_with_the_value_set_s_own_display(self):
        compose = compose_of(value_set('enum', {'include': [{'system': SIMPLE, 'concept': [
            {'code': 'code3', 'display': 'Mine'}, {'code': 'unknown'}, {'code': 'code1'}]}]}))
        self.assertEqual(walked(compose), ['code3', 'code1'])  # an unknown enumerated code is skipped
        self.assertEqual(next(compose.walk()).vs_concept, {'code': 'code3', 'display': 'Mine'})
        found = compose.matches(SIMPLE, 'code3')
        self.assertEqual((found.result, found.members[0].vs_concept['display']), (True, 'Mine'))
        self.assertIs(held(compose, 'code2'), False)
        self.assertEqual(compose.includes[0].kind, 'concept')

    def test_filters_all_apply(self):
        compose = compose_of(value_set('filters', {'include': [{'system': SIMPLE, 'filter': [
            {'property': 'concept', 'op': 'is-a', 'value': 'code2'},
            {'property': 'prop', 'op': '=', 'value': 'old'}]}]}))
        self.assertEqual(walked(compose), ['code2aI', 'code2b'])
        self.assertIs(held(compose, 'code2b'), True)
        self.assertIs(held(compose, 'code2a'), False)
        self.assertEqual((compose.includes[0].kind, compose.includes[0].hierarchical), ('filter', True))

    def test_includes_add_up_each_code_once(self):
        compose = compose_of(value_set('two', {'include': [
            {'system': SIMPLE, 'concept': [{'code': 'code1'}, {'code': 'code3'}]},
            {'system': SIMPLE, 'filter': [{'property': 'concept', 'op': '=', 'value': 'code1'}]}]}))
        self.assertEqual(walked(compose), ['code1', 'code3'])
        self.assertEqual(len(compose.matches(SIMPLE, 'code1').members), 2)

    def test_inactive_codes_left_out_when_the_compose_says_so(self):
        compose = compose_of(value_set('active', {'inactive': False, 'include': [{'system': SIMPLE}]}))
        self.assertNotIn('code2', walked(compose))
        self.assertIs(held(compose, 'code2'), False)


class ExcludeTest(unittest.TestCase):
    def test_excluding_codes_and_a_filter(self):
        compose = compose_of(value_set('ex', {
            'include': [{'system': SIMPLE}],
            'exclude': [{'system': SIMPLE, 'concept': [{'code': 'code1'}]},
                        {'system': SIMPLE, 'filter': [{'property': 'concept', 'op': 'is-a', 'value': 'code2a'}]}]}))
        self.assertEqual(walked(compose), ['code2', 'code2b', 'code3'])
        found = compose.matches(SIMPLE, 'code1')
        self.assertEqual((found.result, found.excluded, found.members), (False, True, []))

    def test_excluding_everything_is_empty(self):
        compose = compose_of(value_set('none', {'include': [{'system': SIMPLE}], 'exclude': [{'system': SIMPLE}]}))
        self.assertEqual(walked(compose), [])

    def test_excluding_by_an_imported_value_set(self):
        some = value_set('some', {'include': [{'system': SIMPLE, 'concept': [{'code': 'code1'}, {'code': 'code3'}]}]})
        compose = compose_of(value_set('rest', {'include': [{'system': SIMPLE}],
                                                'exclude': [{'valueSet': [VS + 'some']}]}), some)
        self.assertEqual(walked(compose), ['code2', 'code2a', 'code2aI', 'code2aII', 'code2b'])


class VersionsTest(unittest.TestCase):
    def test_two_versions_kept_apart(self):
        """The IG's overload: an include of each version; an exclusion scoped to one version leaves the other."""
        both = value_set('both', {'include': [{'system': VERSION, 'version': '1.0.0'},
                                              {'system': VERSION, 'version': '1.2.0'}]})
        compose = compose_of(both)
        self.assertEqual([(member.version, member.code) for member in compose.walk()],
                         [('1.0.0', 'code1'), ('1.0.0', 'code2'), ('1.2.0', 'code1'), ('1.2.0', 'code2')])
        found = compose.matches(VERSION, 'code1')
        self.assertEqual([member.version for member in found.members], ['1.0.0', '1.2.0'])
        self.assertEqual(compose.used_code_systems, [f'{VERSION}|1.0.0', f'{VERSION}|1.2.0'])

    def test_an_exclude_of_a_whole_version_removes_its_codes_whatever_version_included_them(self):
        """overload-exclude: include 2.0.0, exclude 1.0.0 removes the codes 1.0.0 has from the 2.0.0 include."""
        newer = ig_fixtures.version_code_system('1.2.0')
        newer['concept'].append({'code': 'code3', 'display': 'Display 3 (1.2)'})
        compose = compose_of(value_set('ex', {'include': [{'system': VERSION, 'version': '1.2.0'}],
                                              'exclude': [{'system': VERSION, 'version': '1.0.0'}]}),
                             items=[('tx-resource', ig_fixtures.version_code_system('1.0.0')), ('tx-resource', newer)],
                             base=False)
        self.assertEqual(walked(compose), ['code3'])
        self.assertEqual((held(compose, 'code1', VERSION), held(compose, 'code3', VERSION)), (False, True))

    def test_an_exclude_of_codes_in_a_version_keeps_to_it(self):
        """expand-exclude-enum: an exclude of 1.0.0 naming code2 removes code2 from 1.0.0 only."""
        compose = compose_of(value_set('ex-enum', {
            'include': [{'system': VERSION, 'version': '1.0.0'}, {'system': VERSION, 'version': '1.2.0'}],
            'exclude': [{'system': VERSION, 'version': '1.0.0', 'concept': [{'code': 'code2'}]}]}))
        self.assertEqual([(member.version, member.code) for member in compose.walk()],
                         [('1.0.0', 'code1'), ('1.2.0', 'code1'), ('1.2.0', 'code2')])

    def test_versions_match_false_keeps_an_exclude_to_its_version(self):
        """overload-exclude-versioned."""
        compose = compose_of(value_set('scoped', {'extension': [versions_match('false')],
                                                  'include': [{'system': VERSION, 'version': '1.2.0'}],
                                                  'exclude': [{'system': VERSION, 'version': '1.0.0'}]}))
        self.assertEqual(walked(compose), ['code1', 'code2'])
        self.assertIs(held(compose, 'code1', VERSION), True)

    def test_versions_match_true_merges_the_versions(self):
        """overload-all-merged: each code once, in the newest version that has it."""
        compose = compose_of(value_set('merged', {'extension': [versions_match('true')], 'include': [
            {'system': VERSION, 'version': '1.0.0'}, {'system': VERSION, 'version': '1.2.0'}]}))
        self.assertEqual([(member.version, member.code) for member in compose.walk()],
                         [('1.2.0', 'code1'), ('1.2.0', 'code2')])
        self.assertEqual([member.version for member in compose.matches(VERSION, 'code1').members], ['1.2.0'])

    def test_versions_match_true_merges_imported_versions_too(self):
        older = value_set('older', {'include': [{'system': VERSION, 'version': '1.0.0'}]})
        newer = value_set('newer', {'include': [{'system': VERSION, 'version': '1.2.0'}]})
        compose = compose_of(value_set('merged-imports', {'extension': [versions_match('true')], 'include': [
            {'valueSet': [VS + 'older']}, {'valueSet': [VS + 'newer']}]}), older, newer)
        self.assertEqual(sorted((member.code, member.version) for member in compose.walk()),
                         [('code1', '1.2.0'), ('code2', '1.2.0')])
        self.assertEqual([member.version for member in compose.matches(VERSION, 'code1').members], ['1.2.0'])

    def test_versions_match_true_by_the_code_system_s_version_algorithm(self):
        """alpha orders 9 after 10: the newest is 9."""
        def alpha(version):
            resource = ig_fixtures.version_code_system('1.0.0')
            resource.pop('versionAlgorithmCoding')
            return dict(resource, version=version, versionAlgorithmString='alpha')
        compose = compose_of(value_set('alpha', {'extension': [versions_match('true')], 'include': [
            {'system': VERSION, 'version': '10'}, {'system': VERSION, 'version': '9'}]}),
            items=[('tx-resource', alpha('9')), ('tx-resource', alpha('10'))], base=False)
        self.assertEqual({member.version for member in compose.walk()}, {'9'})
        self.assertEqual([member.version for member in compose.matches(VERSION, 'code1').members], ['9'])

    def test_versions_match_one_algorithm_whichever_order(self):
        """The algorithm one release declares applies to the code system: 9 is newer than 10 by alpha."""
        def release(version, algorithm=None):
            resource = ig_fixtures.version_code_system('1.0.0')
            resource.pop('versionAlgorithmCoding')
            return dict(resource, version=version, **({'versionAlgorithmString': algorithm} if algorithm else {}))
        for order in (['9', '10'], ['10', '9']):
            with self.subTest(order):
                compose = compose_of(value_set('alpha1', {'extension': [versions_match('true')], 'include': [
                    {'system': VERSION, 'version': version} for version in order]}),
                    items=[('tx-resource', release('9', 'alpha')), ('tx-resource', release('10'))], base=False)
                self.assertEqual({member.version for member in compose.walk()}, {'9'})

    def test_versions_match_true_streams(self):
        """The first member comes before the rest are read, so a paged expansion stays within the build limit."""
        compose = compose_of(value_set('merged', {'extension': [versions_match('true')], 'include': [
            {'system': VERSION, 'version': '1.0.0'}, {'system': VERSION, 'version': '1.2.0'}]}), build_limit=1)
        first = next(compose.walk())
        self.assertEqual((first.version, first.code), ('1.2.0', 'code1'))

    def test_a_coding_s_version_counts_where_an_include_can_be_at_it(self):
        """overload validate-bad-v1code4: code3 is only in 1.2.0, so a 1.0.0 coding isn't a member, though the
        1.2.0 include holds the code; with no include that can be at its version, the others' members count."""
        newer = ig_fixtures.version_code_system('1.2.0')
        newer['concept'].append({'code': 'code3', 'display': 'Display 3 (1.2)'})
        parameters = [('tx-resource', ig_fixtures.version_code_system('1.0.0')), ('tx-resource', newer)]
        both = value_set('both', {'include': [{'system': VERSION, 'version': '1.0.0'},
                                              {'system': VERSION, 'version': '1.2.0'}]})
        compose = compose_of(both, items=parameters, base=False)
        self.assertIs(held(compose, 'code3', VERSION, '1.0.0'), False)
        self.assertEqual([member.version for member in compose.matches(VERSION, 'code3').members], ['1.2.0'])
        self.assertEqual([member.version for member in compose.matches(VERSION, 'code1', '1.0.0').members],
                         ['1.0.0'])
        pinned = compose_of(value_set('pinned', {'include': [{'system': VERSION, 'version': '1.2.0'}]}),
                            items=parameters, base=False)
        self.assertEqual([member.version for member in pinned.matches(VERSION, 'code1', '1.0.0').members],
                         ['1.2.0'])
        open_version = compose_of(value_set('n', {'include': [{'system': VERSION}]}), items=parameters, base=False)
        self.assertEqual([member.version for member in open_version.matches(VERSION, 'code1', '1.0.0').members],
                         ['1.0.0'])

    def test_a_wildcard_include_at_the_coding_s_version(self):
        """version-w: an include of 1.x.x holds a 1.0.0 coding at 1.0.0, not at the newest it names."""
        compose = compose_of(value_set('w', {'include': [{'system': VERSION, 'version': '1.x.x'}]}))
        member, = compose.matches(VERSION, 'code1', '1.0.0').members
        self.assertEqual((member.version, member.provider.version(), member.provider.display(member.concept)),
                         ('1.0.0', '1.0.0', 'Display 1 (1.0)'))
        self.assertEqual([item.version for item in compose.matches(VERSION, 'code1').members], ['1.2.0'])
        self.assertEqual([item.version for item in compose.matches(VERSION, 'code1', '2.4.0').members], ['1.2.0'])

    def test_the_version_rules_apply_to_an_include(self):
        compose = compose_of(value_set('n', {'include': [{'system': VERSION}]}),
                             items=[('system-version', f'{VERSION}|1.0.0')])
        self.assertEqual({member.version for member in compose.walk()}, {'1.0.0'})
        self.assertEqual(compose.includes[0].resolution.how, 'default')
        self.assertEqual(compose.version_rules_used, [('system-version', f'{VERSION}|1.0.0')])

    def test_an_unknown_version_leaves_membership_open(self):
        compose = compose_of(value_set('bad', {'include': [{'system': VERSION, 'version': '1'}]}))
        found = compose.matches(VERSION, 'code1')
        self.assertIsNone(found.result)
        self.assertEqual([item.reason for item in found.unknown], ['unknown-version'])
        self.assertEqual(walked(compose), [])
        self.assertEqual([item.reason for item in compose.unknown], ['unknown-version'])

    def test_a_fragment_leaves_membership_open_unless_an_enumeration_settles_it(self):
        fragment = dict(ig_fixtures.simple(), content='fragment', url='http://example.org/fragment')
        whole = compose_of(value_set('f', {'include': [{'system': 'http://example.org/fragment'}]}), fragment)
        self.assertIsNone(held(whole, 'codeX', 'http://example.org/fragment'))
        listed = compose_of(value_set('fe', {'include': [{'system': 'http://example.org/fragment', 'concept': [
            {'code': 'code1'}, {'code': 'codeY'}]}]}), fragment)
        self.assertIs(held(listed, 'codeX', 'http://example.org/fragment'), False)
        self.assertIsNone(held(listed, 'codeY', 'http://example.org/fragment'))  # listed, and the fragment can't say

    def test_an_exclusion_that_cannot_be_resolved_leaves_membership_open(self):
        compose = compose_of(value_set('ex-unknown', {'include': [{'system': SIMPLE}],
                                                      'exclude': [{'system': SIMPLE, 'version': '9.9.9'}]}))
        found = compose.matches(SIMPLE, 'code1')
        self.assertIsNone(found.result)
        self.assertEqual([item.reason for item in found.unknown], ['unknown-version'])
        self.assertEqual([item.reason for item in compose.unknown], ['unknown-version'])
        self.assertIs(held(compose, 'code1', VERSION), False)  # another code system: the exclusion can't touch it

    def test_a_fragment_and_an_import_intersect(self):
        """An import that doesn't hold a code settles what the fragment leaves open."""
        fragment = dict(ig_fixtures.simple(), content='fragment', url='http://example.org/fragment')
        listing = value_set('listing', {'include': [{'system': 'http://example.org/fragment', 'concept': [
            {'code': 'code1'}]}]})
        compose = compose_of(value_set('both', {'include': [{'system': 'http://example.org/fragment',
                                                             'valueSet': [VS + 'listing']}]}), fragment, listing)
        self.assertIs(held(compose, 'codeB', 'http://example.org/fragment'), False)
        self.assertIs(held(compose, 'code1', 'http://example.org/fragment'), True)
        self.assertTrue(compose.closed)  # the import's enumeration bounds what the fragment can add

    def test_many_open_imports_report_each_unknown_once(self):
        unknown = value_set('unknown', {'include': [{'system': 'http://example.org/unknown'}]})
        compose = compose_of(value_set('many', {'include': [{'valueSet': [VS + 'unknown'] * 200}]}), unknown)
        members, kept_open, still_open = compose.includes[0].holds('http://example.org/unknown', 'x')
        self.assertEqual((members, len(kept_open), still_open), ([], 1, True))
        compose.context.deadline = 0  # the deadline is checked between imports, cached ones too
        with self.assertRaises(Issue):
            compose.includes[0].holds('http://example.org/unknown', 'x')

    def test_closure_of_a_long_chain_of_imports_is_worked_out_once_each(self):
        carried, below = [value_set('c0', {'include': [{'system': SIMPLE, 'concept': [{'code': 'code1'}]}]})], 'c0'
        for level in range(1, 12):
            carried.append(value_set(f'c{level}', {'include': [{'valueSet': [VS + below]}]}))
            below = f'c{level}'
        compose = compose_of(value_set('chain', {'include': [{'valueSet': [VS + below]}]}), *carried)
        reads, original = [], ConceptSource.closed

        def counted(source):
            reads.append(source)
            return original.fget(source)
        with patch.object(ConceptSource, 'closed', property(counted)):
            self.assertTrue(compose.closed)
        self.assertLessEqual(len(reads), 13)  # each include once, not twice per level

    def test_closure_of_a_value_set_two_branches_import_is_worked_out_once(self):
        shared = value_set('shared', {'include': [{'system': SIMPLE, 'concept': [{'code': 'code1'}]}]})
        left = value_set('left', {'include': [{'valueSet': [VS + 'shared']}]})
        right = value_set('right', {'include': [{'valueSet': [VS + 'shared']}]})
        compose = compose_of(value_set('top', {'include': [{'valueSet': [VS + 'left']},
                                                           {'valueSet': [VS + 'right']}]}), shared, left, right)
        bottom = compose.imported[0].imported[0].includes[0]
        reads, original = [], ConceptSource.closed

        def counted(source):
            reads.append(source)
            return original.fget(source)
        with patch.object(ConceptSource, 'closed', property(counted)):
            self.assertTrue(compose.closed)
        self.assertEqual(sum(1 for source in reads if source is bottom), 1)

    def test_closure_stops_at_the_first_open_import(self):
        fragment = dict(ig_fixtures.simple(), content='fragment', url='http://example.org/fragment')
        whole = value_set('whole', {'include': [{'system': 'http://example.org/fragment'}]})
        other = value_set('other', {'include': [{'system': SIMPLE}]})
        compose = compose_of(value_set('both', {'include': [{'system': 'http://example.org/fragment', 'concept': [
            {'code': 'code1'}], 'valueSet': [VS + 'whole', VS + 'other']}]}), fragment, whole, other)
        compose.context.composes[VS + 'other|5.0.0'].context = None  # reading it would fail
        self.assertFalse(compose.closed)

    def test_an_intersection_with_a_missing_import_settled_by_the_other(self):
        """An exclude of (missing ∩ a value set of code2 only) can't remove code1, whichever import comes first."""
        only2 = value_set('only2', {'include': [{'system': SIMPLE, 'concept': [{'code': 'code2'}]}]})
        for imports in ([VS + 'missing', VS + 'only2'], [VS + 'only2', VS + 'missing']):
            with self.subTest(imports):
                compose = compose_of(value_set('ex-both', {'include': [{'system': SIMPLE}],
                                                           'exclude': [{'valueSet': imports}]}), only2)
                self.assertIs(held(compose, 'code1'), True)
                self.assertIsNone(held(compose, 'code2'))

    def test_an_exclusion_of_a_missing_import_leaves_membership_open(self):
        compose = compose_of(value_set('ex-missing', {'include': [{'system': SIMPLE}],
                                                      'exclude': [{'valueSet': [VS + 'missing']}]}))
        self.assertIsNone(held(compose, 'code1'))

    def test_an_unresolved_clause_that_lists_other_codes_does_not_touch_a_code(self):
        # an exclude naming codes in a version keeps to that version, resolved or not
        compose = compose_of(value_set('ex-listed', {'include': [{'system': SIMPLE}], 'exclude': [
            {'system': SIMPLE, 'version': '9.9.9', 'concept': [{'code': 'code3'}]}]}))
        self.assertIs(held(compose, 'code1'), True)
        self.assertIs(held(compose, 'code3'), True)
        # an include that can't be resolved still settles the codes it doesn't list
        listed = compose_of(value_set('in-listed', {'include': [
            {'system': SIMPLE, 'version': '9.9.9', 'concept': [{'code': 'code3'}]}]}))
        self.assertIs(held(listed, 'code1'), False)
        self.assertIsNone(held(listed, 'code3'))

    def test_a_fragment_s_expansion_is_unclosed_unless_enumerated(self):
        fragment = dict(ig_fixtures.simple(), content='fragment', url='http://example.org/fragment')
        whole = compose_of(value_set('fw', {'include': [{'system': 'http://example.org/fragment'}]}), fragment)
        self.assertFalse(whole.closed)
        filtered = compose_of(value_set('ff', {'include': [{'system': 'http://example.org/fragment', 'filter': [
            {'property': 'concept', 'op': 'is-a', 'value': 'code2'}]}]}), fragment)
        self.assertFalse(filtered.closed)
        listed = compose_of(value_set('fl', {'include': [{'system': 'http://example.org/fragment', 'concept': [
            {'code': 'code1'}]}]}), fragment)
        self.assertTrue(listed.closed)

    def test_an_unknown_code_system(self):
        compose = compose_of(value_set('unknown', {'include': [{'system': 'http://example.org/unknown'},
                                                               {'system': SIMPLE}]}))
        self.assertIsNone(held(compose, 'x', 'http://example.org/unknown'))
        self.assertIs(held(compose, 'code1'), True)
        self.assertEqual(compose.used_code_systems, [f'{SIMPLE}|0.1.0'])


class ImportTest(unittest.TestCase):
    def test_an_imported_value_set(self):
        some = value_set('some', {'include': [{'system': SIMPLE, 'concept': [{'code': 'code1'}, {'code': 'code3'}]}]})
        compose = compose_of(value_set('outer', {'include': [{'valueSet': [VS + 'some']}]}), some)
        self.assertEqual(walked(compose), ['code1', 'code3'])
        self.assertIs(held(compose, 'code3'), True)
        self.assertIs(held(compose, 'code2'), False)
        self.assertEqual(compose.includes[0].kind, 'import')
        self.assertEqual(compose.used_value_sets, [VS + 'some|5.0.0'])
        self.assertEqual([info.url for info in compose.value_sets], [VS + 'outer', VS + 'some'])

    def test_an_imported_member_keeps_its_own_include(self):
        """So validate can check a coding's version against the version the imported value set pins."""
        inner = value_set('inner', {'include': [{'system': VERSION, 'version': '1.0.0'}]})
        compose = compose_of(value_set('outer', {'include': [{'valueSet': [VS + 'inner']}]}), inner)
        member, = compose.matches(VERSION, 'code1', '1.2.0').members
        self.assertEqual((member.version, member.source.kind, member.source.resolution.version),
                         ('1.0.0', 'system', '1.0.0'))
        walked_member = next(compose.walk())
        self.assertEqual((walked_member.source.kind, walked_member.source.version), ('system', '1.0.0'))

    def test_inactive_codes_left_out_of_an_import(self):
        child = value_set('child', {'include': [{'system': SIMPLE}]})
        compose = compose_of(value_set('parent', {'inactive': False, 'include': [{'valueSet': [VS + 'child']}]}),
                             child)
        self.assertNotIn('code2', walked(compose))
        self.assertIs(held(compose, 'code2'), False)
        self.assertIs(held(compose, 'code2a'), True)

    def test_an_import_reached_by_two_routes_is_prepared_once(self):
        third = value_set('third', {'include': [{'system': SIMPLE, 'concept': [{'code': 'code1'}]}]})
        left = value_set('left', {'include': [{'valueSet': [VS + 'third']}]})
        right = value_set('right', {'include': [{'valueSet': [VS + 'third']}]})
        compose = compose_of(value_set('top', {'include': [{'valueSet': [VS + 'left']},
                                                           {'valueSet': [VS + 'right']}]}), third, left, right)
        self.assertIs(compose.imported[0].imported[0], compose.imported[1].imported[0])

    def test_membership_through_imports_by_many_routes_is_worked_out_once(self):
        """Layers of value sets that each import the next layer's two: 2^16 routes, one evaluation per value set."""
        layers, carried = 16, [value_set('bottom', {'include': [{'system': SIMPLE, 'concept': [{'code': 'code1'}]}]})]
        below = [VS + 'bottom']
        for layer in range(layers):
            names = [f'l{layer}a', f'l{layer}b']
            carried += [value_set(name, {'include': [{'valueSet': [url]} for url in below]}) for name in names]
            below = [VS + name for name in names]
        compose = compose_of(value_set('top', {'include': [{'valueSet': [url]} for url in below]}), *carried)
        with patch.object(ConceptSource, 'system_holds', autospec=True, side_effect=ConceptSource.system_holds) as spy:
            found = compose.matches(SIMPLE, 'code1')
        self.assertEqual((found.result, len(found.members), spy.call_count), (True, 1, 1))

    def test_preparing_imports_keeps_to_the_deadline(self):
        some = value_set('some', {'include': [{'system': SIMPLE}]})
        compose = compose_of(value_set('top', {'include': [{'system': SIMPLE}]}), some)
        compose.context.deadline = 0
        with self.assertRaises(Issue) as raised:
            ValueSetCompose(compose.context,
                            TxResource(value_set('outer', {'include': [{'valueSet': [VS + 'some']}]})))
        self.assertEqual(raised.exception.tx_issue_type, 'too-costly')

    def test_a_system_and_a_value_set_intersect(self):
        some = value_set('some', {'include': [{'system': SIMPLE, 'concept': [{'code': 'code1'}, {'code': 'code3'}]}]})
        compose = compose_of(value_set('both', {'include': [{'system': SIMPLE, 'filter': [
            {'property': 'prop', 'op': '=', 'value': 'old'}], 'valueSet': [VS + 'some']}]}), some)
        self.assertEqual(walked(compose), ['code1', 'code3'])
        self.assertIs(held(compose, 'code2b'), False)

    def test_a_contained_value_set_by_id(self):
        inner = value_set('inner', {'include': [{'system': SIMPLE, 'concept': [{'code': 'code2'}]}]}, id='vs1')
        compose = compose_of(value_set('outer', {'include': [{'valueSet': ['#vs1']}]}, contained=[inner]))
        self.assertEqual(walked(compose), ['code2'])
        self.assertEqual(compose.used_value_sets, [])  # a contained value set is part of the one containing it

    def test_a_missing_import_deeper_down_is_reported_at_the_top(self):
        middle = value_set('middle', {'include': [{'valueSet': [VS + 'missing']}]})
        compose = compose_of(value_set('outer', {'include': [{'valueSet': [VS + 'middle']}]}), middle)
        self.assertIsNone(held(compose, 'code1'))
        self.assertEqual([issue.message_id for issue in compose.issues], ['Unable_to_resolve_value_Set_'])
        self.assertEqual(compose.missing_imports, [(VS + 'missing', None, False)])

    def test_a_missing_import_is_reported_and_leaves_membership_open(self):
        compose = compose_of(value_set('outer', {'include': [{'valueSet': [VS + 'missing']}]}))
        self.assertIsNone(held(compose, 'code1'))
        issue, = compose.issues
        self.assertEqual((issue.message_id, issue.severity, issue.tx_issue_type, issue.expression),
                         ('Unable_to_resolve_value_Set_', 'error', 'not-found', []))
        self.assertIn(VS + 'missing', issue.message)

    def test_default_valueset_version_picks_an_import(self):
        some = value_set('some', {'include': [{'system': SIMPLE, 'concept': [{'code': 'code1'}]}]})
        newer = value_set('some', {'include': [{'system': SIMPLE, 'concept': [{'code': 'code3'}]}]}, version='6.0.0')
        outer = value_set('outer', {'include': [{'valueSet': [VS + 'some']}]})
        self.assertEqual(walked(compose_of(outer, some, newer)), ['code3'])
        compose = compose_of(outer, some, newer, items=[('default-valueset-version', VS + 'some|5.0.0')])
        self.assertEqual(walked(compose), ['code1'])
        self.assertIn(('default-valueset-version', VS + 'some|5.0.0'), compose.version_rules_used)
        wrong = compose_of(outer, some, items=[('default-valueset-version', VS + 'some|3.0.0')])
        issue, = wrong.issues
        self.assertEqual(issue.message_id, 'Unable_to_resolve_value_Set_')  # $validate-code's, as the IG has it
        self.assertIn(VS + 'some|3.0.0', issue.message)
        self.assertEqual(wrong.missing_imports, [(VS + 'some', '3.0.0', True)])  # for $expand's own message

    def test_a_value_set_imported_by_two_routes_is_not_circular(self):
        third = value_set('third', {'include': [{'system': SIMPLE, 'concept': [{'code': 'code1'}]}]})
        left = value_set('left', {'include': [{'valueSet': [VS + 'third']}]})
        right = value_set('right', {'include': [{'valueSet': [VS + 'third']}]})
        compose = compose_of(value_set('top', {'include': [{'valueSet': [VS + 'left']}, {'valueSet': [VS + 'right']}]}),
                             third, left, right)
        self.assertEqual(walked(compose), ['code1'])

    def test_a_stored_import(self):
        class StoredValueSet(api.ValueSetProvider):
            def members(self, system, code, version=None):
                return [('provider', code, None)] if code == 'stored1' else []

            def url(self):
                return VS + 'stored'

            def version(self):
                return 'v1'

            def systems_for_code(self, code):
                return ['http://example.org/s'] if code == 'stored1' else []

            def expansion(self, params, limit):
                return {'expansion': {'contains': [{'system': 'http://example.org/s', 'code': 'stored1'}]}}

        compose = compose_of(value_set('outer', {'include': [{'valueSet': [VS + 'stored']}]}))
        compose.context.value_set = lambda url, version=None: StoredRepository(None, url)
        compose.context.value_set_provider = lambda stored: StoredValueSet()
        rebuilt = ValueSetCompose(compose.context, compose.resource)
        self.assertIs(held(rebuilt, 'stored1', 'http://example.org/s'), True)
        self.assertIs(held(rebuilt, 'other', 'http://example.org/s'), False)
        self.assertEqual([(member.system, member.code, member.vs_concept['code']) for member in rebuilt.walk()],
                         [('http://example.org/s', 'stored1', 'stored1')])
        self.assertEqual(rebuilt.systems_for_code('stored1'), ['http://example.org/s'])
        self.assertEqual(rebuilt.used_value_sets, [VS + 'stored|v1'])


class MembershipOfTest(unittest.TestCase):
    """What $validate-code checks codes against: a carried value set's compose, or a stored one's stored expansion
    (a CodeableConcept of several codings on a value set OCL stores is answered, not handed back)."""

    class Stored(api.ValueSetProvider):
        def url(self):
            return VS + 'stored'

        def version(self):
            return 'v1'

        class Provider:  # pylint: disable=too-few-public-methods
            def version(self):
                return '0.1.0'

        def members(self, system, code, version=None):
            return [(self.Provider(), code, '0.1.0')] if (system, code) == (SIMPLE, 'code1') else []

        def systems_for_code(self, code):
            return [SIMPLE] if code == 'code1' else []

        def expansion(self, params, limit):
            return {'expansion': {'contains': [{'system': SIMPLE, 'code': 'code1'}]}}

    def test_a_carried_value_set(self):
        context = compose_of(value_set('all', {'include': [{'system': SIMPLE}]})).context
        found = membership_of(context, TxResource(value_set('all', {'include': [{'system': SIMPLE}]})))
        self.assertIsInstance(found, ValueSetCompose)
        self.assertIs(found.matches(SIMPLE, 'code2').result, True)

    def test_a_stored_value_set_through_its_provider(self):
        context = compose_of(value_set('all', {'include': [{'system': SIMPLE}]})).context
        context.value_set_provider = lambda stored: self.Stored()
        found = membership_of(context, StoredRepository(None, VS + 'stored'))
        self.assertIs(found.matches(SIMPLE, 'code1').result, True)
        self.assertEqual(found.matches(SIMPLE, 'code1').members[0].version, '0.1.0')  # the provider's own version
        self.assertIs(found.matches(SIMPLE, 'code2').result, False)
        self.assertEqual(found.systems_for_code('code1'), [SIMPLE])
        self.assertEqual((found.url, found.version, found.includes, found.excludes, list(found.issues),
                          found.unknown, found.missing_imports, found.closed),
                         (VS + 'stored', 'v1', [], [], [], [], [], True))
        self.assertEqual([info.url for info in found.value_sets], [VS + 'stored'])
        self.assertEqual((found.resource, found.imported, found.data), (None, [], {}))  # nothing carried to read

    def test_a_stored_value_set_without_a_provider(self):
        context = compose_of(value_set('all', {'include': [{'system': SIMPLE}]})).context
        context.value_set_provider = lambda stored: None
        self.assertIsNone(membership_of(context, StoredRepository(None, VS + 'stored')))


class ErrorsTest(unittest.TestCase):
    def assert_refused(self, compose, message_id, expression=None, **more):
        with self.assertRaises(Issue) as raised:
            compose_of(compose, **more)
        issue = raised.exception
        self.assertEqual((issue.message_id, issue.severity, issue.tx_issue_type), (message_id, 'error', 'vs-invalid'))
        if expression:
            self.assertEqual(issue.expression, [expression])
        return issue

    def test_a_circular_import(self):
        circle = value_set('circle', {'include': [{'valueSet': [VS + 'circle']}]})
        with self.assertRaises(Issue) as raised:
            compose_of(circle, circle)
        self.assertEqual((raised.exception.message_id, raised.exception.tx_issue_type),
                         ('VALUESET_CIRCULAR_REFERENCE', 'vs-invalid'))
        self.assertIn(VS + 'circle', raised.exception.message)
        inner = value_set('inner', {'include': [{'valueSet': ['#vs1']}]}, id='vs1')
        issue = self.assert_refused(value_set('outer', {'include': [{'valueSet': ['#vs1']}]}, contained=[inner]),
                                    'VALUESET_CIRCULAR_REFERENCE')
        self.assertIn('vs1', issue.message)

    def test_a_filter_without_a_value(self):
        issue = self.assert_refused(value_set('broken', {'include': [{'system': SIMPLE, 'filter': [
            {'property': 'concept', 'op': 'is-a'}]}]}), 'UNABLE_TO_HANDLE_SYSTEM_FILTER_WITH_NO_VALUE',
            'ValueSet.compose.include[0].filter[0]')
        for fragment in (SIMPLE, 'concept', 'is-a'):
            self.assertIn(fragment, issue.message)

    def test_a_modifier_extension_not_understood(self):
        url = 'http://hl7.org/fhir/test/StructureDefinition/unknown-filter-modifier'
        issue = self.assert_refused(value_set('modifier', {'include': [{'system': SIMPLE, 'filter': [
            {'modifierExtension': [{'url': url, 'valueBoolean': True}], 'property': 'concept', 'op': 'is-a',
             'value': 'code2'}]}]}), 'VALUESET_MODIFIER_EXTENSION_UNKNOWN', 'ValueSet.compose.include[0].filter[0]')
        self.assertEqual(issue.code, 'business-rule')

    def test_a_filter_not_understood(self):
        self.assert_refused(value_set('unknown-filter', {'include': [{'system': SIMPLE, 'filter': [
            {'property': 'prop', 'op': 'is-a', 'value': 'old'}]}]}), None, 'ValueSet.compose.include[0].filter[0]')

    def test_a_regex_re2_cannot_run(self):
        self.assert_refused(value_set('regex', {'include': [{'system': SIMPLE, 'filter': [
            {'property': 'code', 'op': 'regex', 'value': '(a)\\1'}]}]}), None, 'ValueSet.compose.include[0].filter[0]')

    def test_too_many_codes_to_build(self):
        with self.assertRaises(Issue) as raised:
            list(compose_of(value_set('all', {'include': [{'system': SIMPLE}]}), build_limit=3).walk())
        self.assertEqual(raised.exception.tx_issue_type, 'too-costly')


class InferTest(unittest.TestCase):
    def test_the_systems_holding_a_code(self):
        other = dict(ig_fixtures.simple(), url='http://example.org/simple2')
        compose = compose_of(value_set('combination', {'include': [{'system': SIMPLE},
                                                                   {'system': 'http://example.org/simple2'}]}), other)
        self.assertEqual(compose.systems_for_code('code1'), [SIMPLE, 'http://example.org/simple2'])
        self.assertEqual(compose.systems_for_code('nope'), [])

    def test_an_unknown_code_system_stops_inference(self):
        some = value_set('some', {'include': [{'system': 'http://example.org/unknown'}]})
        compose = compose_of(value_set('infer', {'include': [{'system': SIMPLE}, {'valueSet': [VS + 'some']}]}), some)
        with self.assertRaises(Issue) as raised:
            compose.systems_for_code('code1')
        self.assertEqual(raised.exception.message_id, 'UNABLE_TO_INFER_CODESYSTEM_UNKNOWN_SYSTEM')
        self.assertIn('http://example.org/unknown', raised.exception.message)


class InfoTest(unittest.TestCase):
    def test_the_value_sets_in_play(self):
        compose = compose_of(value_set('draft', {'include': [{'system': SIMPLE}]}, status='draft', experimental=True))
        info, = compose.value_sets
        self.assertEqual((info.url, info.version, info.status, info.experimental, info.standards_status),
                         (VS + 'draft', '5.0.0', 'draft', True, None))
        self.assertEqual((compose.url, compose.version), (VS + 'draft', '5.0.0'))


if __name__ == '__main__':
    unittest.main()
