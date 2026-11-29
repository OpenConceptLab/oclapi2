"""
The stored code-system provider (core.fhir.stored): an OCL source version as the request-scoped engine reads a code
system (core.fhir.engine.api.CodeSystemProvider), and the engine requests that use it: a tx-resource ValueSet over a
stored code system, and CodeSystem $validate-code of a codeableConcept with several codings.
OpenConceptLab/ocl_online#452.
"""
from unittest.mock import patch

from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from core.common.tests import OCLTestCase
from core.concepts.models import Concept
from core.concepts.tests.factories import ConceptFactory, ConceptNameFactory
from core.fhir.engine import api
from core.fhir.engine.api import FilterError
from core.fhir.engine.context import StoredContent
from core.fhir.engine.outcome import Issue
from core.fhir.resolve import FhirResolver
from core.fhir.stored import (
    StoredCodeSystemProvider, StoredValueSetChecker, release_of, stored_code_system_provider,
    stored_value_set_expansion)
from core.fhir.tests_ops_hierarchy import HierarchyCorpusMixin, OTHER, PROPERTIES, SIMPLE
from core.collections.tests.factories import ExpansionFactory
from core.fhir.tests_search import collection, source
from core.sources.models import Source

VS = 'http://example.org/fhir/ValueSet/simple-two'


def codes(provider, concepts):
    return [provider.code(concept) for concept in concepts]


@override_settings(FHIR_TX_TIME_LIMIT_MS=600000)  # one provider serves a whole test here; a request's is its own
class StoredProviderTest(HierarchyCorpusMixin, OCLTestCase):
    def provider(self, version=None, url=SIMPLE):
        return StoredCodeSystemProvider(version or self.v1, FhirResolver({}, None), url)

    def test_it_is_installed(self):
        self.assertIs(StoredContent.code_system_provider, stored_code_system_provider)
        self.assertIs(StoredContent.value_set_checker, StoredValueSetChecker)
        self.assertIs(StoredContent.value_set_expansion, stored_value_set_expansion)
        stored = StoredContent(FhirResolver({}, None))
        self.assertEqual(stored.code_system(SIMPLE, 'v1').version(), 'v1')
        self.assertEqual(stored.code_system_versions(SIMPLE), ['v2', 'v1'])
        self.assertEqual(stored.code_system_versions('http://example.org/none'), [])

    def test_the_code_system(self):
        provider = self.provider()
        self.assertEqual((provider.system(), provider.version(), provider.name(), provider.content_mode(),
                          provider.default_language(), provider.is_case_sensitive(), provider.version_needed()),
                         (SIMPLE, 'v1', 'simple', 'complete', 'en', True, False))
        self.assertEqual(provider.status(), {'status': 'active', 'standards_status': '', 'experimental': False})
        self.assertTrue(provider.has_parents())
        self.assertFalse(self.provider(self.other_v1, OTHER).has_parents())
        self.assertEqual(provider.total_count(), 10)
        self.assertEqual([item['code'] for item in provider.property_definitions()],
                         ['units', 'is_set', 'conceptclass', 'datatype', 'inactive', 'status'])
        # a source without a canonical is the url it was named by
        bare = source(self.hl7, 'bare', canonical_url=None)
        bare_v1 = source(self.hl7, 'bare', 'v1', released=True, canonical_url=None)
        self.assertEqual(self.provider(bare_v1, '/orgs/HL7/CodeSystem/bare/').system(), '/orgs/HL7/CodeSystem/bare/')
        self.assertTrue(bare.is_head)

    def test_its_concepts(self):
        provider = self.provider()
        code2 = provider.locate('code2')
        self.assertEqual((provider.code(code2), provider.display(code2), provider.definition(code2)),
                         ('code2', 'Display code2', 'My second code, with children'))
        self.assertIsNone(provider.locate('CODE2'))
        self.assertIsNone(provider.locate(''))
        # its display's own preferred name isn't repeated as a preferred-for-language designation
        self.assertEqual(provider.designations(code2), [
            api.Designation(True, 'active', 'en', None, 'Display code2', []),
            api.Designation(False, 'active', 'en', {'code': 'Fully-Specified'}, 'Display code2', [])])
        self.assertEqual(provider.properties(code2)[:2], [{'code': 'units', 'valueString': 'mg'},
                                                          {'code': 'is_set', 'valueBoolean': True}])
        retired = provider.locate('retired')
        self.assertEqual((provider.is_inactive(retired), provider.get_status(retired), provider.get_status(code2)),
                         (True, 'retired', None))
        self.v1.case_sensitive = False
        self.assertEqual(provider.code(provider.locate('CODE2')), 'code2')

    def test_the_hierarchy(self):
        provider = self.provider()
        code2 = provider.locate('code2')
        self.assertEqual(codes(provider, provider.roots()), ['root', 'code3'])
        self.assertEqual(sorted(codes(provider, provider.children(code2))), ['code2a', 'code2b', 'retired'])
        self.assertEqual(sorted(codes(provider, provider.parents(provider.locate('multi')))), ['code2a', 'code2b'])
        self.assertTrue(provider.subsumes(code2, provider.locate('code2r')))
        self.assertTrue(provider.subsumes(code2, code2))
        self.assertFalse(provider.subsumes(provider.locate('code2a'), provider.locate('code2b')))
        with patch('core.fhir.stored.CHUNK', 3):  # read lazily, a chunk at a time, every concept once
            self.assertEqual(sorted(codes(provider, provider.iterate_all())), sorted(self.v1_rows))
        with override_settings(FHIR_SUBSUMES_HIERARCHY_LIMIT=1):  # a walk cut short is too costly, never a guess
            with self.assertRaises(Issue) as raised:
                provider.subsumes(provider.locate('root'), provider.locate('code2aI'))
        self.assertEqual((raised.exception.tx_issue_type, raised.exception.status), ('too-costly', 422))

    def test_a_filter_on_inactive_under_the_versions_own_code(self):
        Source.objects.filter(id=self.v1.id).update(properties=[
            {'code': 'retirement', 'uri': 'http://hl7.org/fhir/concept-properties#inactive', 'type': 'boolean'}])
        self.v1.refresh_from_db()
        provider = self.provider()
        for value, expected in (('true', ['retired']), ('false', sorted(set(self.v1_rows) - {'retired'}))):
            with self.subTest(value):
                selected = provider.filter('retirement', '=', value)
                self.assertEqual(sorted(code for code in self.v1_rows if provider.locate(code) in selected), expected)

    def test_filters_for_membership(self):
        provider = self.provider()
        concept = provider.locate

        def members(prop, op, value):
            selected = provider.filter(prop, op, value)
            return sorted(code for code in self.v1_rows if concept(code) in selected)

        self.assertEqual(members('concept', 'is-a', 'code2a'), ['code2a', 'code2aI', 'multi'])
        self.assertEqual(members('concept', 'descendent-of', 'code2a'), ['code2aI', 'multi'])
        self.assertEqual(members('concept', 'child-of', 'code2'), ['code2a', 'code2b', 'retired'])
        self.assertEqual(members('concept', 'is-not-a', 'code2'), ['code1', 'code3', 'root'])
        self.assertEqual(members('concept', 'is-a', 'nope'), [])
        self.assertEqual(len(members('concept', 'is-not-a', 'nope')), len(self.v1_rows))
        self.assertEqual(members('code', 'in', 'code1,code3,nope'), ['code1', 'code3'])
        self.assertEqual(len(members('code', 'not-in', 'code1')), len(self.v1_rows) - 1)
        self.assertEqual(members('concept', 'regex', 'code2a.*'), ['code2a', 'code2aI'])
        self.assertEqual(members('inactive', '=', 'true'), ['retired'])
        self.assertEqual(members('status', 'in', 'retired,deprecated'), ['retired'])
        self.assertEqual(members('units', '=', 'mg'), ['code2'])
        self.assertEqual(members('is_set', 'exists', 'true'), ['code2'])
        self.assertEqual(members('units', 'regex', 'm.'), ['code2'])
        for prop, op in (('units', 'is-a'), ('nope', '='), ('concept', 'descendent-leaf'), ('notSelectable', '=')):
            with self.assertRaises(api.FilterNotSupported, msg=(prop, op)):
                provider.filter(prop, op, 'x')
        with self.assertRaises(api.FilterNotSupported):
            provider.filter('concept', 'is-a', '')
        with self.assertRaises(FilterError):
            provider.filter('concept', 'regex', '(a')
        self.v1.properties = [{'code': 'parent', 'type': 'code'}]  # its hierarchy, not a property to filter on
        with self.assertRaises(api.FilterNotSupported):
            provider.filter('parent', '=', 'code2')

    def test_walks_are_lazy_sequences_the_engine_can_count_index_and_reverse(self):
        """The engine's $expand takes len() of roots, reverses children and indexes parents."""
        provider = self.provider()
        roots, children = provider.roots(), provider.children(provider.locate('code2'))
        self.assertEqual((len(roots), bool(roots)), (2, True))
        self.assertEqual(codes(provider, reversed(children)), list(reversed(codes(provider, children))))
        self.assertEqual(provider.code(children[0]), codes(provider, children)[0])
        self.assertEqual(provider.code(children[-1]), codes(provider, children)[-1])
        self.assertEqual(codes(provider, children[1:]), codes(provider, children)[1:])
        self.assertFalse(provider.parents(provider.locate('root')))
        with self.assertRaises(IndexError):
            provider.parents(provider.locate('root'))[0]  # pylint: disable=expression-not-assigned

    def test_an_is_a_walk_reads_the_subtree_as_it_goes(self):
        """The first member comes before the rest of the subtree is read."""
        provider = self.provider()
        with patch.object(StoredCodeSystemProvider, 'children', side_effect=AssertionError('read')):
            self.assertEqual(provider.code(next(iter(provider.filter('concept', 'is-a', 'code2')))), 'code2')
        with patch('core.fhir.stored.time.monotonic', return_value=provider.deadline + 1):
            with self.assertRaises(Issue):
                list(provider.filter('units', '=', 'mg'))

    def test_a_code_list_with_spaces_after_its_commas(self):
        """A space after a comma in a code list isn't part of the next code."""
        provider = self.provider()
        self.assertIn(provider.locate('code3'), provider.filter('code', 'in', 'code1, code3'))
        self.assertNotIn(provider.locate('code3'), provider.filter('code', 'not-in', 'code1, code3'))

    def test_roots_and_count_follow_the_hierarchy_s_rows(self):
        """A link to a deleted parent leaves the child a root; two rows of a code are one code."""
        provider = self.provider()
        Concept.objects.filter(id=self.v1_rows['code1'].id).update(is_active=False)  # a parent deleted from v1
        self.v1_rows['code3'].parent_concepts.add(self.v1_rows['code1'])
        self.assertEqual(codes(provider, provider.roots()), ['root', 'code3'])
        duplicate = ConceptFactory(parent=self.simple, mnemonic='code2a', version='v1.dup', is_latest_version=False,
                                   versioned_object=self.v1_rows['code2a'].versioned_object, sources=[self.v1])
        duplicate.sources.remove(self.simple)
        self.assertEqual(provider.total_count(), 9)  # ten codes, one deleted; code2a's two rows are one code

    def test_a_supplement_or_an_ocl_path_is_left_to_the_stored_path(self):
        """The factory declines them."""
        resolver = FhirResolver({}, None)
        self.assertIsInstance(stored_code_system_provider(self.v1, resolver, SIMPLE), StoredCodeSystemProvider)
        self.assertIsNone(stored_code_system_provider(self.v1, resolver, '/orgs/HL7/CodeSystem/simple/'))
        self.v1.content_type = 'supplement'
        self.assertIsNone(stored_code_system_provider(self.v1, resolver, SIMPLE))

    def test_codes_named_by_another_canonical_of_theirs_versions_served_and_a_stored_status(self):
        """The url it was named by, when that's a canonical of its; versions another repository with the canonical
        serves; a status the source's own status property stores; a property regex RE2 can't run; each code once."""
        renamed = source(self.hl7, 'renamed', canonical_url='http://example.org/now')
        renamed_v1 = source(self.hl7, 'renamed', 'v1', released=True, canonical_url='http://example.org/then')
        self.assertEqual(StoredCodeSystemProvider(renamed_v1, None, 'http://example.org/now').system(),
                         'http://example.org/now')
        self.assertEqual(StoredCodeSystemProvider(renamed_v1, None, '/orgs/HL7/CodeSystem/renamed/').system(),
                         'http://example.org/then')
        self.assertTrue(renamed.is_head)
        copy = source(self.moh, 'copy', canonical_url=SIMPLE)
        source(self.moh, 'copy', 'v9', released=True, canonical_url=SIMPLE)
        self.assertTrue(copy.is_head)
        stored = StoredContent(FhirResolver({}, None))
        self.assertEqual(stored.code_system_versions(SIMPLE), ['v2', 'v1', 'v9'])
        self.assertEqual(stored.code_system_versions(f'{SIMPLE}?client=demo'),  # as the resolver serves it
                         stored.code_system_versions(SIMPLE))
        # the repository's canonical, not its release's historical one
        self.assertEqual(stored.code_system_versions('http://example.org/now'), ['v1'])

        provider = self.provider()
        self.v1.properties = PROPERTIES + [{'code': 'lifecycle', 'type': 'code',
                                            'uri': 'http://hl7.org/fhir/concept-properties#status'}]
        Concept.objects.filter(id=self.v1_rows['code1'].id).update(extras={'lifecycle': 'deprecated'})
        code1 = provider.locate('code1')
        self.assertEqual((provider.get_status(code1), provider.is_deprecated(code1)), ('deprecated', True))
        self.assertEqual((provider.get_status(provider.locate('code3')), provider.is_deprecated(provider.locate(
            'code3'))), (None, False))
        self.assertIn(code1, provider.filter('status', '=', 'deprecated'))
        with self.assertRaises(FilterError):
            provider.filter('units', 'regex', '(?=m)mg')

        duplicate = ConceptFactory(parent=self.simple, mnemonic='code2a', version='v1.dup2', is_latest_version=False,
                                   versioned_object=self.v1_rows['code2a'].versioned_object, sources=[self.v1])
        duplicate.sources.remove(self.simple)
        self.assertEqual(codes(provider, provider.filter('code', '=', 'code2a')), ['code2a'])
        self.assertEqual(sorted(codes(provider, provider.iterate_all())), sorted(self.v1_rows))
        self.assertEqual(len(provider.children(provider.locate('code2'))), 3)

    def test_one_row_per_code_whichever_way_a_sequence_is_read(self):
        """A release holding two rows of a code that disagree, read forward or reversed: the lowest id."""
        newer = ConceptFactory(parent=self.simple, mnemonic='code2b', version='v1.newer', is_latest_version=False,
                               retired=True, versioned_object=self.v1_rows['code2b'].versioned_object,
                               sources=[self.v1])
        newer.sources.remove(self.simple)
        newer.parent_concepts.add(self.v1_rows['code2'])
        provider = self.provider()
        children = provider.children(provider.locate('code2'))
        forward = {provider.code(item): item.id for item in children}
        backward = {provider.code(item): item.id for item in reversed(children)}
        self.assertEqual(forward, backward)
        self.assertEqual(forward['code2b'], self.v1_rows['code2b'].id)
        self.assertEqual(len(children), 3)

    def test_a_code_list_is_one_query(self):
        """A long code list is at most two queries; and in a code system that isn't case-sensitive, a percent-encoded
        code in another case."""
        encoded = ConceptFactory(parent=self.simple, mnemonic='abc%2Bxyz', version='v1.enc', is_latest_version=False,
                                 versioned_object=self.v1_rows['code1'].versioned_object, sources=[self.v1])
        encoded.versioned_object = encoded
        encoded.save()
        self.v1.case_sensitive = False
        provider = self.provider()
        self.assertIn(provider.locate('ABC+XYZ'), provider.filter('code', 'in', 'ABC+XYZ, code3'))
        Concept.objects.filter(id=encoded.id).update(mnemonic='abc%2bxyz')  # escapes in lower case
        self.assertEqual(len(provider.listed(['ABC+XYZ'])), 1)
        self.v1.case_sensitive = None
        codes_listed = ','.join([*self.v1_rows, *(f'missing{index}' for index in range(200))])
        with CaptureQueriesContext(connection) as context:
            selected = provider.filter('code', 'in', codes_listed)
        self.assertLessEqual(len(context.captured_queries), 2)
        self.assertIn(provider.locate('code3'), selected)

    def test_a_preferred_name_ranks_first_for_its_language(self):
        """An untyped synonym in French doesn't outrank the preferred French name."""
        row = self.v1_rows['code1']
        ConceptNameFactory(concept=row, name='Synonyme 1', locale='fr', type=None)
        ConceptNameFactory(concept=row, name='Affichage 1', locale='fr', locale_preferred=True, type='Fully-Specified')
        value_set = {'resourceType': 'ValueSet', 'url': VS, 'version': '1', 'status': 'active',
                     'compose': {'include': [{'system': SIMPLE, 'version': 'v1', 'concept': [{'code': 'code1'}]}]}}
        response = self.client_for().post('/fhir/ValueSet/$expand', {'resourceType': 'Parameters', 'parameter': [
            {'name': 'url', 'valueUri': VS}, {'name': 'tx-resource', 'resource': value_set},
            {'name': 'displayLanguage', 'valueCode': 'fr'}]}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['expansion']['contains'][0]['display'], 'Affichage 1')

    def test_a_member_s_release(self):
        """The source version member() reports a member in, else its repository's HEAD."""
        row = self.v2_rows['code2']
        self.assertEqual(release_of(row, 'v2').id, self.v2.id)
        self.assertEqual(release_of(row, None).id, self.simple.id)
        self.assertEqual(release_of(row, 'nope').id, self.simple.id)

    def test_a_filter_walks_only_what_it_selects(self):
        provider = self.provider()
        self.assertEqual(sorted(codes(provider, provider.filter('concept', 'is-a', 'code2a'))),
                         ['code2a', 'code2aI', 'multi'])
        self.assertEqual(sorted(codes(provider, provider.filter('code', 'in', 'code1,code3'))), ['code1', 'code3'])
        self.assertEqual(codes(provider, provider.filter('inactive', '=', 'true')), ['retired'])
        self.assertTrue(provider.filter('concept', 'is-a', 'code2').closed)


@override_settings(FHIR_TX_TIME_LIMIT_MS=600000)  # no test depends on how loaded the machine is
class EngineOverStoredTest(HierarchyCorpusMixin, OCLTestCase):
    """Engine requests that read a stored code system through the provider."""

    def validate(self, parameters, resource='ValueSet', base='/fhir'):
        return self.client_for().post(f'{base}/{resource}/$validate-code',
                                      {'resourceType': 'Parameters', 'parameter': parameters}, format='json')

    def answer(self, response):
        self.assertEqual(response.status_code, 200, response.data)
        values = {}
        for parameter in response.data['parameter']:
            if parameter['name'] == 'issues':
                values['issues'] = sorted(
                    f"{item['severity']}|{item['details']['coding'][0]['code']}|{','.join(item.get('expression', []))}"
                    for item in parameter['resource']['issue'])
            else:
                values[parameter['name']] = next(value for key, value in parameter.items() if key != 'name')
        return values

    def test_a_tx_resource_value_set_over_a_stored_code_system(self):
        value_set = {'resourceType': 'ValueSet', 'url': VS, 'version': '1', 'status': 'active', 'compose': {
            'include': [{'system': SIMPLE, 'version': 'v1', 'filter': [
                {'property': 'concept', 'op': 'is-a', 'value': 'code2a'}]}]}}
        request = [{'name': 'url', 'valueUri': VS}, {'name': 'tx-resource', 'resource': value_set}]
        inside = self.answer(self.validate(request + [
            {'name': 'system', 'valueUri': SIMPLE}, {'name': 'code', 'valueCode': 'multi'}]))
        self.assertEqual((inside['result'], inside['code'], inside['system'], inside['version'], inside['display']),
                         (True, 'multi', SIMPLE, 'v1', 'Display multi'))
        outside = self.answer(self.validate(request + [
            {'name': 'system', 'valueUri': SIMPLE}, {'name': 'code', 'valueCode': 'code1'}]))
        self.assertFalse(outside['result'])

    def test_an_engine_expansion_of_a_stored_code_system(self):
        """Whole, paged, and filtered, as the engine walks a provider."""
        def expand(include, *more):
            value_set = {'resourceType': 'ValueSet', 'url': VS, 'version': '1', 'status': 'active',
                         'compose': {'include': [{'system': SIMPLE, 'version': 'v1', **include}]}}
            response = self.client_for().post('/fhir/ValueSet/$expand', {'resourceType': 'Parameters', 'parameter': [
                {'name': 'url', 'valueUri': VS}, {'name': 'tx-resource', 'resource': value_set}, *more]},
                format='json')
            self.assertEqual(response.status_code, 200, response.data)
            return response.data['expansion']

        def flat(contains):
            for item in contains:
                yield item['code']
                yield from flat(item.get('contains', []))

        whole = expand({})
        self.assertEqual(sorted(flat(whole['contains'])), sorted(self.v1_rows))
        self.assertEqual(whole['total'], 10)
        paged = expand({}, {'name': 'count', 'valueInteger': 3}, {'name': 'offset', 'valueInteger': 1})
        self.assertEqual(len(list(flat(paged['contains']))), 3)
        filtered = expand({'filter': [{'property': 'concept', 'op': 'is-a', 'value': 'code2a'}]})
        self.assertEqual(sorted(flat(filtered['contains'])), ['code2a', 'code2aI', 'multi'])

    def test_a_codeable_concept_of_several_codings_on_a_stored_code_system(self):
        def validate(*codings, url=SIMPLE):
            return self.answer(self.validate(
                [{'name': 'url', 'valueUri': url},
                 {'name': 'codeableConcept', 'valueCodeableConcept': {'coding': list(codings)}}], 'CodeSystem'))

        good = validate({'system': SIMPLE, 'code': 'code2'}, {'system': SIMPLE, 'code': 'code1'})
        self.assertEqual((good['result'], good['code'], good['system'], good['version']), (True, 'code2', SIMPLE, 'v2'))
        self.assertIn('codeableConcept', good)
        bad = validate({'system': SIMPLE, 'code': 'nope'}, {'system': SIMPLE, 'code': 'code1'})
        self.assertFalse(bad['result'])
        self.assertIn('error|invalid-code|CodeableConcept.coding[0].code', bad['issues'])
        self.assertEqual(bad['code'], 'code1')
        retired = validate({'system': SIMPLE, 'code': 'code1'}, {'system': SIMPLE, 'code': 'retired'})
        self.assertTrue(retired['result'])

    def test_a_code_system_named_by_its_ocl_path_with_a_tx_resource_answers_as_the_stored_path(self):
        """The provider declines it, and the engine hands it back to the stored path."""
        path = '/orgs/HL7/CodeSystem/simple/'
        unrelated = {'resourceType': 'CodeSystem', 'url': 'http://example.org/unrelated', 'status': 'active',
                     'content': 'complete', 'concept': [{'code': 'x'}]}
        parameters = [{'name': 'url', 'valueUri': path},
                      {'name': 'coding', 'valueCoding': {'system': path, 'code': 'code2'}}]
        without = self.validate(parameters, 'CodeSystem')
        with_tx = self.validate(parameters + [{'name': 'tx-resource', 'resource': unrelated}], 'CodeSystem')
        self.assertTrue(self.answer(without)['result'])
        self.assertEqual(self.answer(with_tx), self.answer(without))

    def test_one_coding_and_the_instance_level_keep_the_stored_path(self):
        single = self.validate([{'name': 'url', 'valueUri': SIMPLE}, {
            'name': 'codeableConcept', 'valueCodeableConcept': {'coding': [{'system': SIMPLE, 'code': 'code2'}]}}],
            'CodeSystem')
        self.assertNotIn('codeableConcept', self.answer(single))
        several = {'name': 'codeableConcept', 'valueCodeableConcept': {'coding': [
            {'system': SIMPLE, 'code': 'code2'}, {'system': SIMPLE, 'code': 'code1'}]}}
        response = self.client_for().post(f'/fhir/CodeSystem/{self.v1.id}/$validate-code',
                                          {'resourceType': 'Parameters', 'parameter': [several]}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data['issue'][0]['code'], 'not-supported')

    def test_what_the_caller_is_not_shown_is_unknown_to_the_engine(self):
        answer = self.answer(self.validate([
            {'name': 'url', 'valueUri': 'http://example.org/fhir/CodeSystem/private'},
            {'name': 'codeableConcept', 'valueCodeableConcept': {'coding': [
                {'system': 'http://example.org/fhir/CodeSystem/private', 'code': 'p1'},
                {'system': 'http://example.org/fhir/CodeSystem/private', 'code': 'p2'}]}}], 'CodeSystem'))
        self.assertFalse(answer['result'])
        self.assertTrue(any('|not-found|' in issue for issue in answer['issues']), answer['issues'])
        self.assertNotIn('display', answer)


STORED_VS = 'http://example.org/fhir/ValueSet/stored-two'
IMPORTING = 'http://example.org/fhir/ValueSet/importing'


@override_settings(FHIR_TX_TIME_LIMIT_MS=600000)  # no test depends on how loaded the machine is
class StoredValueSetTest(HierarchyCorpusMixin, OCLTestCase):
    """A value set OCL stores (a collection version), as an engine value set imports it: membership one code at a time
    from its stored expansion, and its stored expansion read into the engine's, bounded."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.two = collection(cls.hl7, 'two', canonical_url=STORED_VS)
        cls.two_v1 = collection(cls.hl7, 'two', 'v1', released=True, canonical_url=STORED_VS)
        expansion = ExpansionFactory(mnemonic='autoexpand-v1', collection_version=cls.two_v1)
        expansion.concepts.add(cls.v2_rows['code2'], cls.v2_rows['code2a'], cls.v2_rows['retired'])
        cls.two_v1.expansion_uri = expansion.uri
        cls.two_v1.save()
        cls.bare = collection(cls.hl7, 'bare', canonical_url='http://example.org/fhir/ValueSet/bare')
        cls.bare_v1 = collection(cls.hl7, 'bare', 'v1', released=True,
                                 canonical_url='http://example.org/fhir/ValueSet/bare')

    @staticmethod
    def importing(url=STORED_VS):
        return {'resourceType': 'ValueSet', 'url': IMPORTING, 'version': '1', 'status': 'active',
                'compose': {'include': [{'valueSet': [url]}]}}

    def post(self, operation, parameters):  # pylint: disable=arguments-differ
        return self.client_for().post(f'/fhir/ValueSet/{operation}',
                                      {'resourceType': 'Parameters', 'parameter': parameters}, format='json')

    def validate(self, code, url=STORED_VS):
        response = self.post('$validate-code', [
            {'name': 'url', 'valueUri': IMPORTING}, {'name': 'system', 'valueUri': SIMPLE},
            {'name': 'code', 'valueCode': code}, {'name': 'tx-resource', 'resource': self.importing(url)}])
        self.assertEqual(response.status_code, 200, response.data)
        return {item['name']: next(value for key, value in item.items() if key != 'name')
                for item in response.data['parameter'] if item['name'] != 'issues'}

    def test_membership_of_an_imported_stored_value_set(self):
        member = self.validate('code2a')
        self.assertEqual((member['result'], member['code'], member['system'], member['display']),
                         (True, 'code2a', SIMPLE, 'Display code2a'))
        self.assertEqual(member['version'], 'v2')
        self.assertFalse(self.validate('code1')['result'])
        retired = self.validate('retired')
        self.assertEqual((retired['result'], retired.get('inactive')), (True, True))
        # a collection with no stored expansion has no members, as the stored path answers
        self.assertFalse(self.validate('code2a', 'http://example.org/fhir/ValueSet/bare')['result'])

    def test_a_codeable_concept_of_several_codings_against_a_stored_value_set(self):
        """The engine's rules, with the stored value set's checker as the top-level one."""
        def validate(*codings):
            response = self.post('$validate-code', [
                {'name': 'url', 'valueUri': STORED_VS},
                {'name': 'codeableConcept', 'valueCodeableConcept': {'coding': list(codings)}}])
            self.assertEqual(response.status_code, 200, response.data)
            values = {item['name']: next(value for key, value in item.items() if key != 'name')
                      for item in response.data['parameter']}
            values['issues'] = sorted(
                f"{item['severity']}|{item['details']['coding'][0]['code']}|{','.join(item.get('expression', []))}"
                for item in (values.get('issues') or {}).get('issue', []))
            return values

        first_out = validate({'system': SIMPLE, 'code': 'code1'}, {'system': SIMPLE, 'code': 'code2a'})
        self.assertEqual((first_out['result'], first_out['code'], first_out['version']), (True, 'code2a', 'v2'))
        self.assertIn('information|this-code-not-in-vs|CodeableConcept.coding[0].code', first_out['issues'])
        self.assertIn('codeableConcept', first_out)
        none_in = validate({'system': SIMPLE, 'code': 'code1'}, {'system': SIMPLE, 'code': 'code3'})
        self.assertFalse(none_in['result'])
        self.assertIn('error|not-in-vs|', none_in['issues'])
        # one coding keeps the stored path, as OpenConceptLab/ocl_online#451 answers it
        single = self.post('$validate-code', [{'name': 'url', 'valueUri': STORED_VS}, {
            'name': 'codeableConcept', 'valueCodeableConcept': {'coding': [{'system': SIMPLE, 'code': 'code2a'}]}}])
        self.assertNotIn('codeableConcept', [item['name'] for item in single.data['parameter']])

    def test_the_checker(self):
        from core.fhir.engine.context import StoredRepository  # pylint: disable=import-outside-toplevel
        from core.fhir.engine.operations import context_for  # pylint: disable=import-outside-toplevel
        from core.fhir.parameters import FhirParameters  # pylint: disable=import-outside-toplevel
        context = context_for(FhirParameters(), FhirResolver({}, None))
        checker = StoredValueSetChecker(StoredRepository(self.two_v1, STORED_VS), context, context.params)
        self.assertEqual(checker.vs, {'resourceType': 'ValueSet', 'url': STORED_VS, 'version': 'v1',
                                      'status': 'active'})
        self.assertEqual(checker.systems_for_code('code2', None), [SIMPLE])
        self.assertEqual(checker.systems_for_code('code1', None), [])

    def test_its_stored_expansion_in_an_engine_expansion(self):
        response = self.post('$expand', [{'name': 'url', 'valueUri': IMPORTING},
                                         {'name': 'tx-resource', 'resource': self.importing()}])
        self.assertEqual(response.status_code, 200, response.data)
        contains = response.data['expansion']['contains']
        self.assertEqual(sorted((item['code'], item.get('inactive', False)) for item in contains),
                         [('code2', False), ('code2a', False), ('retired', True)])
        self.assertEqual({(item['system'], item.get('version')) for item in contains}, {(SIMPLE, 'v2')})

    def test_a_member_is_validated_with_its_release_s_declarations(self):
        """A status alias the release declares and HEAD doesn't reaches validation."""
        self.v2.properties = [{'code': 'lifecycle', 'type': 'code',
                               'uri': 'http://hl7.org/fhir/concept-properties#status'}]
        self.v2.save()
        self.simple.properties = []
        self.simple.save()
        Concept.objects.filter(id=self.v2_rows['code2a'].id).update(extras={'lifecycle': 'deprecated'})
        member = self.validate('code2a')
        self.assertEqual((member['result'], member.get('status')), (True, 'deprecated'))

    def test_an_imported_stored_expansion_with_active_only(self):
        """The request's activeOnly applies to the stored members, as stored $expand applies it. The engine
        expands an import without the request's text filter, which applies to the expansion as a whole."""
        def codes_of(*more):
            response = self.post('$expand', [{'name': 'url', 'valueUri': IMPORTING},
                                             {'name': 'tx-resource', 'resource': self.importing()}, *more])
            self.assertEqual(response.status_code, 200, response.data)
            return sorted(item['code'] for item in response.data['expansion'].get('contains', []))

        self.assertEqual(codes_of({'name': 'activeOnly', 'valueBoolean': True}), ['code2', 'code2a'])

    def test_an_imported_stored_expansion_with_a_display_language_and_designations(self):
        """The display and designations come out as stored $expand reads them."""
        ConceptNameFactory(concept=self.v2_rows['code2a'], name='Affichage 2a', locale='fr', locale_preferred=True)
        response = self.post('$expand', [
            {'name': 'url', 'valueUri': IMPORTING}, {'name': 'tx-resource', 'resource': self.importing()},
            {'name': 'displayLanguage', 'valueCode': 'fr'}, {'name': 'includeDesignations', 'valueBoolean': True}])
        self.assertEqual(response.status_code, 200, response.data)
        code2a = next(item for item in response.data['expansion']['contains'] if item['code'] == 'code2a')
        self.assertEqual(code2a['display'], 'Affichage 2a')
        self.assertIn('Affichage 2a', [item['value'] for item in code2a.get('designation', [])])

    def test_a_stored_expansion_past_the_limit_is_too_costly(self):
        from core.fhir.engine.context import StoredRepository  # pylint: disable=import-outside-toplevel
        from core.fhir.engine.operations import context_for  # pylint: disable=import-outside-toplevel
        from core.fhir.parameters import FhirParameters  # pylint: disable=import-outside-toplevel
        context = context_for(FhirParameters(), FhirResolver({}, None))
        stored = StoredRepository(self.two_v1, STORED_VS)
        expansion = stored_value_set_expansion(stored, context, context.params, 3)['expansion']
        self.assertEqual(len(expansion['contains']), 3)
        with self.assertRaises(Issue) as raised:
            stored_value_set_expansion(stored, context, context.params, 2)
        self.assertEqual((raised.exception.tx_issue_type, raised.exception.status), ('too-costly', 422))
