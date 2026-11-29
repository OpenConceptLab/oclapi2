"""
Tests for a request's context (core.fhir.engine.context): resolving a canonical against what the request carries,
then FHIR's built-ins, then OCL's stored content; the HL7 Terminology Ecosystem IG's version rules (a stated version,
a wildcard, system-version as a default, force-system-version over it, check-system-version as a check, else the
newest); and handing a stored value set back to the stored path.
"""
import time
import unittest
from unittest.mock import patch

from django.test import override_settings

from core.fhir.engine import ig_fixtures
from core.fhir.engine.codesystem import InMemoryCodeSystem
from core.fhir.engine.context import StoredContent, StoredRepository, TxContext, limits
from core.fhir.engine.outcome import Issue
from core.fhir.engine.params import TxParameters
from core.fhir.engine.resources import RequestResources, TxResource
from core.fhir.parameters import FhirParameters
from core.fhir.resolve import UnresolvedError

VERSION = 'http://hl7.org/fhir/test/CodeSystem/version'
SIMPLE = 'http://hl7.org/fhir/test/CodeSystem/simple'
STORED = 'http://example.org/fhir/CodeSystem/stored'


class Row:  # pylint: disable=too-few-public-methods
    """A stored repository version, as the resolver hands one back."""

    def __init__(self, resource_type, url, version):
        self.resource_type, self.url, self.version = resource_type, url, version


class Resolver:  # pylint: disable=too-few-public-methods
    """A resolver over a table of stored versions: {(type, url): [versions, newest first]}."""

    def __init__(self, table=None):
        self.table, self.calls = table or {}, []

    def resolve(self, resource_type, url, version=None, expression=None):
        self.calls.append((resource_type, url, version))
        versions = self.table.get((resource_type, url))
        if not versions or (version and version not in versions):
            raise UnresolvedError(resource_type, url, version, expression)
        return Row(resource_type, url, version or versions[0])


class Provider:  # pylint: disable=too-few-public-methods
    """What a stored code system provider says of itself, as far as resolution reads it."""

    def __init__(self, row):
        self.row = row

    def version(self):
        return self.row.version


def stored_provider(row, resolver, url, deadline=None):  # pylint: disable=unused-argument
    return None if url.endswith('declined') else Provider(row)


def stored_versions(stored, url):
    try:
        stored.resolver.resolve('CodeSystem', url)
    except UnresolvedError:
        return []
    return stored.resolver.table[('CodeSystem', url)]


def context(*items, table=None, deadline=None):
    parameters = FhirParameters(list(items))
    return TxContext(RequestResources.from_parameters(parameters, 100, 10000), TxParameters(parameters),
                     StoredContent(Resolver(table)), 10000, 1000, 10000, deadline=deadline)


def carried(*resources):
    return [('tx-resource', resource) for resource in resources]


def chosen(found):
    return found.version, found.how


TWO_VERSIONS = carried(ig_fixtures.version_code_system('1.0.0'), ig_fixtures.version_code_system('1.2.0'))


class CodeSystemTest(unittest.TestCase):
    def setUp(self):
        for name, hook in (('code_system_provider', stored_provider), ('code_system_versions', stored_versions)):
            patcher = patch.object(StoredContent, name, hook)
            patcher.start()
            self.addCleanup(patcher.stop)

    def resolved(self, *rules, version=None, rules_apply=True, table=None):
        return context(*TWO_VERSIONS, *rules, table=table).code_system(VERSION, version, rules=rules_apply)

    def test_no_version_is_the_newest(self):
        found = self.resolved()
        self.assertEqual((found.version, found.how, found.stated, found.reason, found.known_versions),
                         ('1.2.0', 'newest', None, None, ['1.0.0', '1.2.0']))
        self.assertIsInstance(found.provider, InMemoryCodeSystem)
        self.assertEqual(found.provider.version(), '1.2.0')
        self.assertIsNone(found.stored)
        self.assertTrue(found.found)

    def test_a_stated_version_and_a_wildcard(self):
        self.assertEqual(chosen(self.resolved(version='1.0.0')), ('1.0.0', 'stated'))
        self.assertEqual(chosen(self.resolved(version='1.x.x')), ('1.2.0', 'wildcard'))

    def test_an_unknown_version(self):
        """version-w-bad: version 1 isn't a wildcard."""
        found = self.resolved(version='1')
        self.assertEqual((found.provider, found.reason, found.stated, found.known_versions),
                         (None, 'unknown-version', '1', ['1.0.0', '1.2.0']))
        self.assertFalse(found.unknown_system)
        issue = found.issue(expression='Coding.system')
        self.assertEqual((issue.message_id, issue.code, issue.tx_issue_type, issue.expression),
                         ('UNKNOWN_CODESYSTEM_VERSION', 'not-found', 'not-found', ['Coding.system']))
        for fragment in (VERSION, '1.0.0', '1.2.0'):
            self.assertIn(fragment, issue.message)

    def test_system_version_is_a_default(self):
        rule = ('system-version', f'{VERSION}|1.0.0')
        self.assertEqual(chosen(self.resolved(rule)), ('1.0.0', 'default'))
        self.assertEqual(chosen(self.resolved(rule, version='1.2.0')), ('1.2.0', 'stated'))

    def test_force_system_version_overrides(self):
        found = self.resolved(('force-system-version', f'{VERSION}|1.0.0'), version='1.2.0')
        self.assertEqual((found.version, found.how, found.stated), ('1.0.0', 'forced', '1.2.0'))
        self.assertEqual(self.resolved(('force-system-version', f'{VERSION}|1.0.x')).version, '1.0.0')

    def test_check_system_version_is_reported_not_raised(self):
        found = self.resolved(('check-system-version', f'{VERSION}|1.0.x'), version='1.2.0')
        self.assertEqual((found.version, found.check), ('1.2.0', ('1.0.x', '1.2.0')))
        self.assertIsNone(self.resolved(('check-system-version', f'{VERSION}|1.0.x'), version='1.0.0').check)

    def test_check_system_version_picks_where_nothing_else_does(self):
        """The IG's vnn-vsnn-check cases: with no version stated or defaulted, the check names the version."""
        found = self.resolved(('check-system-version', f'{VERSION}|1.0.x'))
        self.assertEqual((found.version, found.how, found.check), ('1.0.0', 'check', None))
        found = self.resolved(('check-system-version', f'{VERSION}|1.0.x'), ('system-version', f'{VERSION}|1.2.0'))
        self.assertEqual((found.version, found.how, found.check), ('1.2.0', 'default', ('1.0.x', '1.2.0')))

    def test_the_rules_can_be_left_out(self):
        found = self.resolved(('force-system-version', f'{VERSION}|1.0.0'),
                              ('check-system-version', f'{VERSION}|1.0.x'), rules_apply=False, version='1.2.0')
        self.assertEqual((found.version, found.how, found.check), ('1.2.0', 'stated', None))

    def test_the_versions_a_wildcard_names_order_by_their_own_algorithm(self):
        """Another release declaring a different algorithm doesn't decide among 2.9 and 2.10."""
        def release(version, algorithm):
            resource = ig_fixtures.version_code_system('1.0.0')
            resource.pop('versionAlgorithmCoding')
            return dict(resource, version=version, versionAlgorithmString=algorithm)
        ctx = context(*carried(release('1.0', 'alpha'), release('2.9', 'natural'), release('2.10', 'natural')))
        self.assertEqual(ctx.code_system(VERSION, '2.x').version, '2.10')

    def test_the_rules_used(self):
        ctx = context(*TWO_VERSIONS, ('system-version', f'{VERSION}|1.0.0'), ('system-version', f'{SIMPLE}|0.1.0'))
        ctx.code_system(VERSION)
        self.assertEqual(ctx.rules_used, [('system-version', f'{VERSION}|1.0.0')])

    def test_a_check_is_used_only_when_it_picks(self):
        """vs-expand-v-n-check-request echoes check-system-version; vs-expand-v1-check, where it only agrees with
        the version stated, doesn't."""
        rule = ('check-system-version', f'{VERSION}|1.0.x')
        picked = context(*TWO_VERSIONS, rule)
        picked.code_system(VERSION)
        self.assertEqual(picked.rules_used, [rule])
        agreed = context(*TWO_VERSIONS, rule)
        agreed.code_system(VERSION, '1.0.0')
        self.assertEqual(agreed.rules_used, [])

    def test_an_unknown_code_system(self):
        found = context(*TWO_VERSIONS).code_system('http://example.org/unknown')
        self.assertEqual((found.reason, found.unknown_system, found.provider, found.known_versions),
                         ('unknown-system', True, None, []))
        self.assertEqual(found.issue().message_id, 'UNKNOWN_CODESYSTEM')
        self.assertEqual(context().code_system('http://example.org/unknown', '1.0').issue().message_id,
                         'UNKNOWN_CODESYSTEM_VERSION_NONE')

    def test_a_supplement_is_not_a_code_system(self):
        supplement = dict(ig_fixtures.simple(), content='supplement', supplements=VERSION)
        found = context(*carried(supplement)).code_system(SIMPLE)
        self.assertEqual((found.reason, found.provider), ('supplement', None))
        self.assertEqual(found.issue().message_id, 'CODESYSTEM_CS_NO_SUPPLEMENT')

    def test_content_not_present_or_example_is_not_processed(self):
        for content in ('not-present', 'example'):
            with self.subTest(content):
                found = context(*carried(dict(ig_fixtures.simple(), content=content))).code_system(SIMPLE)
                self.assertEqual((found.reason, found.provider), ('not-present', None))
                self.assertIn(SIMPLE, found.issue().message)

    def test_a_fragment_is_processed(self):
        found = context(*carried(dict(ig_fixtures.simple(), content='fragment'))).code_system(SIMPLE)
        self.assertEqual(found.provider.content_mode(), 'fragment')

    def test_a_code_system_without_a_version(self):
        versionless = ig_fixtures.simple()
        versionless.pop('version')
        found = context(*carried(versionless)).code_system(SIMPLE)
        self.assertEqual((found.reason, found.version), (None, None))
        self.assertIsNotNone(found.provider)
        missing = context(*carried(versionless)).code_system(SIMPLE, '1.0')
        self.assertEqual((missing.reason, missing.issue().message_id),
                         ('unknown-version', 'UNKNOWN_CODESYSTEM_VERSION_NONE'))

    def test_fhir_s_own_code_systems(self):
        found = context().code_system('http://hl7.org/fhir/administrative-gender')
        self.assertEqual((found.version, found.provider.code(found.provider.locate('male'))), ('4.0.1', 'male'))

    def test_then_stored_content(self):
        found = context(table={('CodeSystem', STORED): ['v2', 'v1']}).code_system(STORED)
        self.assertEqual((found.version, found.how, found.known_versions, found.provider.version()),
                         ('v2', 'newest', ['v2', 'v1'], 'v2'))
        self.assertEqual(context(table={('CodeSystem', STORED): ['v2', 'v1']}).code_system(STORED, 'v1').version,
                         'v1')
        self.assertEqual(context(table={('CodeSystem', STORED): ['v2', 'v1']}).code_system(STORED, 'v9').reason,
                         'unknown-version')

    def test_an_exact_stored_version_the_resolver_serves_but_does_not_list(self):
        """HEAD isn't among the versions served (TerminologyCapabilities lists releases), but FHIR's resolution
        serves it when it's named."""
        listed_without_head = patch.object(StoredContent, 'code_system_versions', lambda stored, url: ['v2', 'v1'])
        with listed_without_head:
            found = context(table={('CodeSystem', STORED): ['v2', 'v1', 'HEAD']}).code_system(STORED, 'HEAD')
        self.assertEqual((found.version, found.how, found.reason, found.provider.version()),
                         ('HEAD', 'stated', None, 'HEAD'))

    def test_a_stored_code_system_without_a_provider_goes_back_to_the_stored_path(self):
        url = STORED + '/declined'
        found = context(table={('CodeSystem', url): ['v1']}).code_system(url)
        self.assertIsNone(found.provider)
        self.assertIsInstance(found.stored, StoredRepository)
        self.assertEqual((found.stored.url, found.stored.version_named, found.stored.repository_version.version),
                         (url, 'v1', 'v1'))

    def test_what_is_carried_comes_first(self):
        ctx = context(*TWO_VERSIONS, table={('CodeSystem', VERSION): ['9.0.0']})
        self.assertEqual(ctx.code_system(VERSION).version, '1.2.0')
        self.assertEqual(ctx.stored.resolver.calls, [])

    def test_a_provider_is_made_once_per_request(self):
        ctx = context(*TWO_VERSIONS)
        self.assertIs(ctx.code_system(VERSION).provider, ctx.code_system(VERSION, '1.2.0').provider)


class ValueSetAndConceptMapTest(unittest.TestCase):
    def test_a_carried_value_set(self):
        value_set = {'resourceType': 'ValueSet', 'url': 'http://example.org/vs', 'version': '1.0.0', 'status': 'active'}
        ctx = context(*carried(value_set, dict(value_set, version='2.0.0')))
        self.assertEqual(ctx.value_set('http://example.org/vs').version, '2.0.0')
        self.assertEqual(ctx.value_set('http://example.org/vs', '1.x').version, '1.0.0')
        self.assertEqual(ctx.value_set('http://example.org/vs|1.0.0').version, '1.0.0')
        self.assertIsNone(ctx.value_set('http://example.org/vs', '3.0.0'))
        self.assertEqual(ctx.value_set_versions('http://example.org/vs'), ['1.0.0', '2.0.0'])

    def test_fhir_s_own_value_sets(self):
        self.assertEqual(context().value_set('http://hl7.org/fhir/ValueSet/administrative-gender').version, '4.0.1')

    def test_a_stored_value_set_is_handed_back(self):
        found = context(table={('ValueSet', 'http://example.org/stored-vs'): ['v1']}).value_set(
            'http://example.org/stored-vs')
        self.assertIsInstance(found, StoredRepository)
        self.assertEqual((found.url, found.version_named), ('http://example.org/stored-vs', None))
        self.assertIsNone(context().value_set('http://example.org/none'))

    def test_a_concept_map(self):
        concept_map = {'resourceType': 'ConceptMap', 'url': 'http://example.org/cm', 'status': 'active'}
        self.assertEqual(context(*carried(concept_map)).concept_map('http://example.org/cm').url,
                         'http://example.org/cm')
        found = context(table={('ConceptMap', 'http://example.org/stored-cm'): ['v1']}).concept_map(
            'http://example.org/stored-cm', 'v1')
        self.assertEqual((found.url, found.version_named), ('http://example.org/stored-cm', 'v1'))

    def test_a_stored_value_set_s_provider(self):
        stored = StoredRepository(Row('ValueSet', 'http://example.org/stored-vs', 'v1'), 'http://example.org/stored-vs')
        ctx = context()
        with patch.object(StoredContent, 'value_set_provider', None):  # whether or not core.fhir.stored installed one
            self.assertIsNone(ctx.value_set_provider(stored))
        with patch.object(StoredContent, 'value_set_provider', lambda repository, ctx: ('provider', repository)):
            self.assertEqual(ctx.value_set_provider(stored), ('provider', stored))


class SupplementsTest(unittest.TestCase):
    """Supplements are out of scope: refused wherever they'd be used, never ignored."""
    SUPPLEMENT = 'http://hl7.org/fhir/test/CodeSystem/supplement'

    def supplement(self, is_global=False):
        resource = {'resourceType': 'CodeSystem', 'url': self.SUPPLEMENT, 'version': '0.1.1', 'status': 'active',
                    'content': 'supplement', 'supplements': f'{SIMPLE}|0.1.0',
                    'concept': [{'code': 'code1', 'designation': [{'language': 'nl', 'value': 'Eerste'}]}]}
        if is_global:
            resource['extension'] = [{'url': 'http://hl7.org/fhir/StructureDefinition/codesystem-supplement-global',
                                      'valueBoolean': True}]
        return resource

    def refused(self, ctx, **more):
        with self.assertRaises(Issue) as raised:
            ctx.refuse_supplements(**more)
        return raised.exception

    def test_a_named_supplement_not_carried_is_missing(self):
        """parameters-*-supplement-bad: useSupplement naming one nobody has."""
        issue = self.refused(context(('useSupplement', 'http://hl7.org/fhir/test/CodeSystem/supplement-X')))
        self.assertEqual((issue.message, issue.message_id, issue.code, issue.tx_issue_type, issue.status),
                         ('Required supplement not found: http://hl7.org/fhir/test/CodeSystem/supplement-X',
                          'VALUESET_SUPPLEMENT_MISSING', 'not-found', 'not-found', 422))

    def test_a_value_set_s_supplement_extension(self):
        value_set = TxResource({'resourceType': 'ValueSet', 'url': 'http://example.org/vs', 'extension': [
            {'url': 'http://hl7.org/fhir/StructureDefinition/valueset-supplement',
             'valueCanonical': 'http://hl7.org/fhir/test/CodeSystem/supplementX'}]})
        issue = self.refused(context(), value_set=value_set)
        self.assertIn('http://hl7.org/fhir/test/CodeSystem/supplementX', issue.message)

    def test_a_named_supplement_carried_is_not_supported(self):
        issue = self.refused(context(*carried(self.supplement()), ('useSupplement', self.SUPPLEMENT)))
        self.assertEqual((issue.code, issue.tx_issue_type), ('not-supported', 'not-supported'))
        self.assertIn(self.SUPPLEMENT, issue.message)

    def test_a_carried_global_supplement_for_a_code_system_in_play(self):
        ctx = context(*carried(self.supplement(is_global=True)))
        self.assertEqual(self.refused(ctx, systems=[SIMPLE]).tx_issue_type, 'not-supported')
        ctx.refuse_supplements(systems=[VERSION])

    def test_a_global_supplement_of_another_version_is_not_used(self):
        ctx = context(*carried(self.supplement(is_global=True)))
        ctx.refuse_supplements(systems=[f'{SIMPLE}|9.9.9'])
        self.refused(ctx, systems=[f'{SIMPLE}|0.1.0'])

    def test_a_carried_supplement_nobody_names_is_not_used(self):
        context(*carried(self.supplement())).refuse_supplements(systems=[SIMPLE])


class LimitsTest(unittest.TestCase):
    @override_settings(FHIR_TX_RESOURCE_LIMIT=3, FHIR_TX_CONCEPT_LIMIT=4, FHIR_TX_EXPANSION_LIMIT=5,
                       FHIR_TX_TIME_LIMIT_MS=6)
    def test_the_server_s_fixed_limits(self):
        self.assertEqual(limits(), {'resource_limit': 3, 'concept_limit': 4, 'expansion_limit': 5,
                                    'time_limit_ms': 6})

    def test_past_the_deadline_is_too_costly(self):
        context(deadline=time.monotonic() + 60).check_time()
        with self.assertRaises(Issue) as raised:
            context(deadline=time.monotonic() - 1).check_time()
        self.assertEqual((raised.exception.tx_issue_type, raised.exception.status), ('too-costly', 422))


if __name__ == '__main__':
    unittest.main()
