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
from core.fhir.engine.context import (
    CodeSystemResolution, StoredContent, StoredRepository, TxContext, limits, marked_global)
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


class ValueSetAndConceptMapTest(unittest.TestCase):
    def test_a_carried_value_set(self):
        value_set = {'resourceType': 'ValueSet', 'url': 'http://example.org/vs', 'version': '1.0.0', 'status': 'active'}
        ctx = context(*carried(value_set, dict(value_set, version='2.0.0')))
        self.assertEqual(ctx.value_set('http://example.org/vs').version, '2.0.0')
        self.assertEqual(ctx.value_set('http://example.org/vs', '1.x').version, '1.0.0')
        self.assertEqual(ctx.value_set('http://example.org/vs|1.0.0').version, '1.0.0')
        self.assertIsNone(ctx.value_set('http://example.org/vs', '3.0.0'))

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


class Members:  # pylint: disable=too-few-public-methods
    """A stored value set's reader, as far as supplements are checked against it: the code systems it has codes of."""

    def __init__(self, *systems):
        self.systems, self.asked = systems, []

    def holds_system(self, url, _version=None):
        self.asked.append(url)
        return url in self.systems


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

    def test_a_global_supplement_of_a_code_system_a_stored_value_set_holds(self):
        ctx = context(*carried(self.supplement(is_global=True)))
        with self.assertRaises(Issue) as raised:
            ctx.refuse_stored_supplements(Members(SIMPLE))
        self.assertEqual((raised.exception.code, raised.exception.status), ('not-supported', 422))
        self.assertIn(f'{self.SUPPLEMENT}|0.1.1', raised.exception.message)
        ctx.refuse_stored_supplements(Members(VERSION))
        ctx.refuse_stored_supplements(None)

    def test_only_the_code_systems_named_are_looked_for(self):
        ctx, members = context(*carried(self.supplement(is_global=True))), Members(SIMPLE)
        ctx.refuse_stored_supplements(members, named=[f'{VERSION}|1.0.0', None])
        self.assertEqual(members.asked, [])
        with self.assertRaises(Issue):
            ctx.refuse_stored_supplements(members, named=[f'{SIMPLE}|9.9.9'])  # any release counts

    def test_one_that_is_not_global_is_not_used(self):
        members = Members(SIMPLE)
        context(*carried(self.supplement())).refuse_stored_supplements(members)
        self.assertEqual(members.asked, [])

    def test_only_a_well_formed_extension_marks_a_resource_global(self):
        self.assertTrue(marked_global(self.supplement(is_global=True)))
        for extension in ('text', ['text'], [{'url': 'http://example.org/other', 'valueBoolean': True}], None):
            with self.subTest(extension=extension):
                self.assertFalse(marked_global({'extension': extension}))


class CodeSystemSourceTest(unittest.TestCase):
    """Where a code system canonical resolves: what the request carries, then OCL's stored content, then FHIR's own."""
    GENDER = 'http://hl7.org/fhir/administrative-gender'

    def setUp(self):
        hook = patch.object(StoredContent, 'code_system_versions', stored_versions)
        hook.start()
        self.addCleanup(hook.stop)

    def test_carried_content_first(self):
        ctx = context(*TWO_VERSIONS, table={('CodeSystem', VERSION): ['9.0.0']})
        self.assertEqual(ctx.code_system_source(VERSION)[0], 'carried')
        self.assertEqual(ctx.code_system_versions(VERSION), ['1.0.0', '1.2.0'])

    def test_stored_content_read_once_a_request(self):
        ctx = context(table={('CodeSystem', STORED): ['v2', 'v1'], ('CodeSystem', self.GENDER): ['5.0.0']})
        self.assertEqual(ctx.code_system_source(STORED), ('stored', ['v2', 'v1']))
        self.assertEqual(ctx.code_system_versions(STORED), ['v2', 'v1'])
        self.assertEqual(len(ctx.stored.resolver.calls), 1)
        self.assertEqual(ctx.code_system_source(self.GENDER), ('stored', ['5.0.0']))  # over FHIR's own

    def test_fhir_s_own_where_ocl_stores_no_copy(self):
        ctx = context()
        self.assertEqual(ctx.code_system_source(self.GENDER)[0], 'builtin')
        self.assertEqual(ctx.code_system_versions(self.GENDER), ['4.0.1'])
        self.assertEqual(ctx.code_system_source('http://example.org/none'), (None, []))
        self.assertEqual(ctx.code_system_versions('http://example.org/none'), [])

    def test_the_algorithm_its_versions_declare(self):
        silent, declaring = ({key: value for key, value in ig_fixtures.version_code_system(version).items()
                              if key != 'versionAlgorithmCoding'} for version in ('1.0.0', '1.2.0'))
        declaring['versionAlgorithmString'] = 'alpha'
        ctx = context(*carried(silent, declaring))  # the first says nothing, so the second's is read
        self.assertEqual(ctx.version_algorithm(VERSION), 'alpha')
        self.assertIsNone(ctx.version_algorithm(STORED))


class VersionRulesUsedTest(unittest.TestCase):
    def test_the_rules_that_chose_a_version_are_noted_once(self):
        ctx = context(('system-version', f'{VERSION}|1.0.0'), ('force-system-version', f'{SIMPLE}|0.1.0'))
        for url, how in ((VERSION, 'default'), (VERSION, 'default'), (SIMPLE, 'forced'), (SIMPLE, 'newest')):
            ctx.note_rules(url, how)
        self.assertEqual(ctx.rules_used, [('system-version', f'{VERSION}|1.0.0'),
                                          ('force-system-version', f'{SIMPLE}|0.1.0')])

    def test_check_system_version_disagrees_only_with_another_version(self):
        ctx = context(('check-system-version', f'{VERSION}|1.0.x'))
        self.assertIsNone(ctx.disagreement(VERSION, '1.0.0', rules=True))
        self.assertEqual(ctx.disagreement(VERSION, '1.2.0', rules=True), ('1.0.x', '1.2.0'))
        self.assertIsNone(ctx.disagreement(VERSION, '1.2.0', rules=False))
        self.assertIsNone(ctx.disagreement(SIMPLE, '1.2.0', rules=True))


class CodeSystemResolutionTest(unittest.TestCase):
    """Why a code system can't be used, as the IG words it."""

    def issue(self, stated=None, **found):
        issue = CodeSystemResolution(VERSION, stated, **found).issue('Coding.system')
        self.assertEqual((issue.severity, issue.status), ('error', 422))
        return issue.message_id, issue.code, issue.message

    def test_one_that_can_be_used_has_no_issue(self):
        found = CodeSystemResolution(VERSION, provider=Provider(Row('CodeSystem', VERSION, '1.0.0')), version='1.0.0')
        self.assertTrue(found.found)
        self.assertFalse(found.unknown_system)
        self.assertIsNone(found.issue())

    def test_an_unknown_code_system(self):
        self.assertTrue(CodeSystemResolution(VERSION, reason='unknown-system').unknown_system)
        self.assertEqual(self.issue(reason='unknown-system')[:2], ('UNKNOWN_CODESYSTEM', 'not-found'))
        message_id, code, message = self.issue(stated='3.0.0', reason='unknown-system')
        self.assertEqual((message_id, code), ('UNKNOWN_CODESYSTEM_VERSION_NONE', 'not-found'))
        self.assertIn('3.0.0', message)

    def test_an_unknown_version_names_the_one_asked_for_and_those_known(self):
        message_id, code, message = self.issue(
            stated='3.0.0', spec='3.1.0', reason='unknown-version', known_versions=['1.0.0', '1.2.0'])
        self.assertEqual((message_id, code), ('UNKNOWN_CODESYSTEM_VERSION', 'not-found'))
        for text in ('3.1.0', '1.0.0', '1.2.0'):  # the version the rules used, not the one stated
            self.assertIn(text, message)
        self.assertNotIn('3.0.0', message)

    def test_a_supplement_is_no_code_system(self):
        message_id, code, message = self.issue(reason='supplement', version='1.0.0')
        self.assertEqual((message_id, code), ('CODESYSTEM_CS_NO_SUPPLEMENT', 'invalid'))
        self.assertIn(f'{VERSION}|1.0.0', message)

    def test_content_that_is_not_present(self):
        message_id, code, message = self.issue(
            reason='not-present', version='1.0.0', resource=TxResource({'resourceType': 'CodeSystem', 'url': VERSION,
                                                                        'content': 'not-present'}))
        self.assertEqual((message_id, code), (None, 'business-rule'))  # OCL's own message: the IG has none for it
        self.assertIn('not-present', message)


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
