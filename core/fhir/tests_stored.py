"""
The stored code-system provider (core.fhir.stored): an OCL source version as the request-scoped engine reads a code
system (core.fhir.engine.api.CodeSystemProvider), and the engine requests that use it: a tx-resource ValueSet over a
stored code system, and CodeSystem $validate-code of a codeableConcept with several codings.
OpenConceptLab/ocl_online#452.
"""
from unittest.mock import patch

from django.test import override_settings

from core.common.tests import OCLTestCase
from core.concepts.models import Concept
from core.concepts.tests.factories import (
    ConceptFactory, ConceptNameFactory, release_with_a_link_to_an_older_row)
from core.fhir.engine import api
from core.fhir.engine.context import StoredContent, StoredRepository, TxContext
from core.fhir.engine.params import TxParameters
from core.fhir.engine.resources import RequestResources
from core.fhir.parameters import FhirParameters
from core.fhir.engine.outcome import Issue
from core.fhir.resolve import FhirResolver
from core.fhir.stored import (
    IncludeNotSupported, StoredCodeSystemProvider, StoredValueSet, include_concepts, release_of,
    stored_code_system_provider)
from core.fhir.tests_ops_hierarchy import HierarchyCorpusMixin, OTHER, PROPERTIES, SIMPLE, release
from core.collections.models import Expansion
from core.collections.tests.factories import ExpansionFactory
from core.fhir.tests_search import collection, source

VS = 'http://example.org/fhir/ValueSet/simple-two'


def codes(provider, concepts):
    return [provider.code(concept) for concept in concepts]


@override_settings(FHIR_TX_TIME_LIMIT_MS=600000)  # one provider serves a whole test here; a request's is its own
class StoredProviderTest(HierarchyCorpusMixin, OCLTestCase):
    def provider(self, version=None, url=SIMPLE):
        return StoredCodeSystemProvider(version or self.v1, FhirResolver({}, None), url)

    def test_it_is_installed(self):
        self.assertIs(StoredContent.code_system_provider, stored_code_system_provider)
        self.assertIs(StoredContent.value_set_provider, StoredValueSet)
        stored = StoredContent(FhirResolver({}, None))
        self.assertEqual(stored.code_system(SIMPLE, 'v1').version(), 'v1')
        self.assertEqual(stored.versions_of(SIMPLE), ['v2', 'v1'])
        self.assertEqual(stored.versions_of('http://example.org/none'), [])

    def test_the_code_system(self):
        provider = self.provider()
        self.assertEqual((provider.system(), provider.version(), provider.name(), provider.content_mode(),
                          provider.default_language(), provider.is_case_sensitive(), provider.version_needed()),
                         (SIMPLE, 'v1', 'simple', 'complete', 'en', True, False))
        self.assertEqual(provider.status(), {'status': 'active', 'standards_status': '', 'experimental': False})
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

    def test_no_hierarchy_and_no_filters_of_its_own(self):
        """What an include selects is OCL's references' (include_concepts); the provider only reads concepts."""
        provider = self.provider()
        code2 = provider.locate('code2')
        self.assertEqual((list(provider.roots()), list(provider.children(code2)), list(provider.parents(code2)),
                          provider.has_parents()), ([], [], [], False))
        self.assertTrue(provider.subsumes(code2, provider.locate('code2')))
        self.assertFalse(provider.subsumes(code2, provider.locate('code2a')))
        with self.assertRaises(api.FilterNotSupported):
            provider.filter('concept', 'is-a', 'code2')
        with patch('core.fhir.stored.CHUNK', 3):  # read lazily, a chunk at a time, every code once
            self.assertEqual(sorted(codes(provider, provider.iterate_all())), sorted(self.v1_rows))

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
        self.assertEqual(stored.versions_of(SIMPLE), ['v2', 'v1', 'v9'])
        self.assertEqual(stored.versions_of(f'{SIMPLE}?client=demo'),  # as the resolver serves it
                         stored.versions_of(SIMPLE))
        # the repository's canonical, not its release's historical one
        self.assertEqual(stored.versions_of('http://example.org/now'), ['v1'])

        provider = self.provider()
        self.v1.properties = PROPERTIES + [{'code': 'lifecycle', 'type': 'code',
                                            'uri': 'http://hl7.org/fhir/concept-properties#status'}]
        Concept.objects.filter(id=self.v1_rows['code1'].id).update(extras={'lifecycle': 'deprecated'})
        code1 = provider.locate('code1')
        self.assertEqual((provider.get_status(code1), provider.is_deprecated(code1)), ('deprecated', True))
        self.assertEqual((provider.get_status(provider.locate('code3')), provider.is_deprecated(provider.locate(
            'code3'))), (None, False))

        duplicate = ConceptFactory(parent=self.simple, mnemonic='code2a', version='v1.dup2', is_latest_version=False,
                                   versioned_object=self.v1_rows['code2a'].versioned_object, sources=[self.v1])
        duplicate.sources.remove(self.simple)
        self.assertEqual(sorted(codes(provider, provider.iterate_all())), sorted(self.v1_rows))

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



@override_settings(FHIR_TX_TIME_LIMIT_MS=600000)  # one provider serves a whole test here; a request's is its own
class StoredIncludeTest(HierarchyCorpusMixin, OCLTestCase):
    """
    An include of a stored code system, as OCL's own collection references evaluate it (unsaved): the code system,
    enumerated codes, the hierarchy by cascade, OCL's property filters; and what references can't express refused.
    """

    def selected(self, include, version=None):
        version = version or self.v1
        provider = StoredCodeSystemProvider(version, FhirResolver({}, None), SIMPLE)
        return provider, include_concepts(version, include, provider, FhirResolver({}, None))

    def codes_of(self, *filters, concept=None, version=None):
        include = {'system': SIMPLE, **({'filter': list(filters)} if filters else {}),
                   **({'concept': [{'code': code} for code in concept]} if concept else {})}
        provider, concepts = self.selected(include, version)
        return sorted(provider.code(item) for item in concepts)

    def test_a_whole_code_system(self):
        self.assertEqual(self.codes_of(), sorted(self.v1_rows))
        provider, concepts = self.selected({'system': SIMPLE})
        self.assertIn(provider.locate('code2aI'), concepts)
        self.assertNotIn(StoredCodeSystemProvider(self.other_v1, None, OTHER).locate('code2'), concepts)
        self.assertTrue(concepts.closed)

    def test_enumerated_codes(self):
        self.assertEqual(self.codes_of(concept=['code1', 'code3', 'nope']), ['code1', 'code3'])
        self.assertEqual(self.codes_of({'property': 'code', 'op': 'in', 'value': 'code1, code3'}), ['code1', 'code3'])
        self.assertEqual(self.codes_of({'property': 'concept', 'op': '=', 'value': 'code2'}), ['code2'])

    def test_the_hierarchy_by_cascade(self):
        self.assertEqual(self.codes_of({'property': 'concept', 'op': 'is-a', 'value': 'code2a'}),
                         ['code2a', 'code2aI', 'multi'])
        self.assertEqual(self.codes_of({'property': 'concept', 'op': 'descendent-of', 'value': 'code2a'}),
                         ['code2aI', 'multi'])
        self.assertEqual(self.codes_of({'property': 'concept', 'op': 'child-of', 'value': 'code2'}),
                         ['code2a', 'code2b', 'retired'])
        self.assertEqual(self.codes_of({'property': 'concept', 'op': 'is-a', 'value': 'code2'}),
                         ['code2', 'code2a', 'code2aI', 'code2b', 'code2r', 'multi', 'retired'])
        self.assertIn('code3', self.codes_of({'property': 'concept', 'op': 'is-a', 'value': 'code2'}, version=self.v2))
        self.assertEqual(self.codes_of({'property': 'concept', 'op': 'is-a', 'value': 'nope'}), [])

    def test_filters_and_codes_all_apply(self):
        self.assertEqual(self.codes_of({'property': 'concept', 'op': 'is-a', 'value': 'code2'},
                                       {'property': 'code', 'op': 'in', 'value': 'code2a,code1'}), ['code2a'])
        self.assertEqual(self.codes_of({'property': 'concept', 'op': 'is-a', 'value': 'code2a'},
                                       concept=['multi', 'code1']), ['multi'])

    def test_what_references_cannot_express_is_refused(self):
        allowed = {'property': 'concept', 'op': 'is-a', 'value': 'code2'}
        for prop, op, value in (('concept', 'is-not-a', 'code2'), ('concept', 'regex', 'code2.*'),
                                ('concept', 'generalizes', 'code2a'), ('concept', 'descendent-leaf', 'code2'),
                                ('code', 'not-in', 'code1'), ('units', 'exists', 'true'), ('units', 'regex', 'm.'),
                                ('nope', '=', 'x'), ('status', '=', 'retired')):
            with self.subTest(f'{prop} {op}'):
                with self.assertRaises(IncludeNotSupported) as raised:
                    self.selected({'system': SIMPLE, 'filter': [allowed, {'property': prop, 'op': op, 'value': value}]})
                self.assertEqual(raised.exception.index, 1)

    def test_an_anonymous_caller_sees_public_content(self):
        """A reference with no creator sees what's public, as OCL's view rule has it; an anonymous user is no one."""
        from django.contrib.auth.models import AnonymousUser  # pylint: disable=import-outside-toplevel
        provider = StoredCodeSystemProvider(self.v1, FhirResolver({}, AnonymousUser()), SIMPLE)
        concepts = include_concepts(self.v1, {'system': SIMPLE, 'concept': [{'code': 'code1'}]}, provider,
                                    FhirResolver({}, AnonymousUser()))
        self.assertEqual([provider.code(item) for item in concepts], ['code1'])

    def test_a_code_stored_percent_encoded(self):
        """A FHIR code OCL stores with a reserved character percent-encoded is found as the provider finds it."""
        encoded = ConceptFactory(parent=self.simple, mnemonic='abc%2Bxyz', version='v1.enc', is_latest_version=False,
                                 sources=[self.v1])
        encoded.versioned_object = encoded
        encoded.save()
        self.assertEqual(self.codes_of(concept=['abc+xyz']), ['abc+xyz'])
        self.assertEqual(self.codes_of({'property': 'code', 'op': 'in', 'value': 'abc+xyz,code1'}),
                         ['abc+xyz', 'code1'])

    def test_a_release_whose_label_has_build_metadata(self):
        """The release FHIR's resolution picked is the one read, whatever its label."""
        build = source(self.hl7, 'simple', '2.0+build', released=True, canonical_url=SIMPLE)
        heads = [Concept.objects.get(id=self.v1_rows[code].versioned_object_id) for code in ('code1', 'code2')]
        release(build, heads, {})
        self.assertEqual(self.codes_of(version=build), ['code1', 'code2'])
        self.assertEqual(self.codes_of({'property': 'concept', 'op': 'is-a', 'value': 'code1'}, version=build),
                         ['code1'])

    def test_a_property_filter_searches_only_a_bounded_selection(self):
        """OCL's reference filters search what the include's other clauses select, never more than the scan bound
        (the build limit over BUILD_LIMIT_FACTOR) in one request."""
        provider = StoredCodeSystemProvider(self.v1, FhirResolver({}, None), SIMPLE)
        inactive = {'property': 'inactive', 'op': '=', 'value': 'true'}
        with self.assertRaises(Issue) as raised:
            include_concepts(self.v1, {'system': SIMPLE, 'filter': [inactive]}, provider, FhirResolver({}, None),
                             limit=50)
        self.assertEqual((raised.exception.tx_issue_type, raised.exception.message_id), ('too-costly', None))
        self.assertIn('inactive', raised.exception.message)

    def test_a_property_filter_keeps_to_the_request_s_time(self):
        """OCL's filter step runs batch by batch, the request's deadline checked before each."""
        provider = StoredCodeSystemProvider(self.v1, FhirResolver({}, None), SIMPLE)
        provider.deadline = 0
        with self.assertRaises(Issue) as raised:
            include_concepts(self.v1, {'system': SIMPLE, 'filter': [
                {'property': 'inactive', 'op': '=', 'value': 'true'}]}, provider, FhirResolver({}, None))
        self.assertEqual(raised.exception.tx_issue_type, 'too-costly')

    def test_a_hierarchy_too_large_to_walk_is_too_costly(self):
        """A cascade cut at its limit is never taken as the whole subtree."""
        provider = StoredCodeSystemProvider(self.v1, FhirResolver({}, None), SIMPLE)
        is_a_root = {'system': SIMPLE, 'filter': [{'property': 'concept', 'op': 'is-a', 'value': 'root'}]}
        with self.assertRaises(Issue) as raised:
            include_concepts(self.v1, is_a_root, provider, FhirResolver({}, None), limit=3)
        self.assertEqual((raised.exception.tx_issue_type, raised.exception.status), ('too-costly', 422))
        self.assertEqual(len(list(include_concepts(self.v1, is_a_root, provider, FhirResolver({}, None), limit=100))),
                         9)

    def test_a_release_linking_to_an_older_row(self):
        """LOINC 2.81's shape: a child's row links to an older row of its parent. The hierarchy filters follow OCL's
        cascade, which matches a link by concept, so the child is under its parent in the release."""
        canonical = 'http://example.org/fhir/CodeSystem/older-row'
        _, release_v2, _ = release_with_a_link_to_an_older_row(canonical_url=canonical)
        provider = StoredCodeSystemProvider(release_v2, FhirResolver({}, None), canonical)
        for op, value, expected in (('is-a', 'top', ['child', 'parent', 'top']),
                                    ('is-a', 'parent', ['child', 'parent']), ('child-of', 'parent', ['child']),
                                    ('descendent-of', 'top', ['child', 'parent'])):
            with self.subTest(f'{op} {value}'):
                concepts = include_concepts(release_v2, {'filter': [{'property': 'concept', 'op': op, 'value': value}]},
                                            provider, FhirResolver({}, None))
                self.assertEqual(sorted(provider.code(item) for item in concepts), expected)

    def test_each_code_once(self):
        duplicate = ConceptFactory(parent=self.simple, mnemonic='code2a', version='v1.dup3', is_latest_version=False,
                                   versioned_object=self.v1_rows['code2a'].versioned_object, sources=[self.v1])
        duplicate.sources.remove(self.simple)
        self.assertEqual(self.codes_of(), sorted(self.v1_rows))

    def test_in_a_carried_value_set(self):
        """valuesets.ValueSetCompose over a stored include: membership and walking from OCL's references."""
        from core.fhir.engine.valuesets import ValueSetCompose  # pylint: disable=import-outside-toplevel
        value_set = {'resourceType': 'ValueSet', 'url': VS, 'version': '1', 'status': 'active', 'compose': {
            'include': [{'system': SIMPLE, 'version': 'v1', 'filter': [
                {'property': 'concept', 'op': 'is-a', 'value': 'code2a'}]}],
            'exclude': [{'system': SIMPLE, 'version': 'v1', 'concept': [{'code': 'multi'}]}]}}
        parameters = FhirParameters([('tx-resource', value_set)])
        context = TxContext(RequestResources.from_parameters(parameters, 100, 10000), TxParameters(parameters),
                            StoredContent(FhirResolver({}, None)), 600000, 1000, 10000)
        compose = ValueSetCompose(context, context.resources.find('ValueSet', VS))
        self.assertEqual(sorted(member.code for member in compose.walk()), ['code2a', 'code2aI'])
        self.assertTrue(compose.matches(SIMPLE, 'code2aI').result)
        self.assertFalse(compose.matches(SIMPLE, 'multi').result)
        self.assertFalse(compose.matches(SIMPLE, 'code1').result)
        member, = compose.matches(SIMPLE, 'code2a').members
        self.assertEqual((member.version, member.provider.display(member.concept)), ('v1', 'Display code2a'))
        value_set['compose']['include'][0]['filter'] = [{'property': 'concept', 'op': 'regex', 'value': 'code.*'}]
        parameters = FhirParameters([('tx-resource', value_set)])
        context = TxContext(RequestResources.from_parameters(parameters, 100, 10000), TxParameters(parameters),
                            StoredContent(FhirResolver({}, None)), 600000, 1000, 10000)
        with self.assertRaises(Issue) as raised:
            ValueSetCompose(context, context.resources.find('ValueSet', VS))
        self.assertEqual((raised.exception.code, raised.exception.tx_issue_type, raised.exception.expression),
                         ('not-supported', 'not-supported', ['ValueSet.compose.include[0].filter[0]']))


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

    @staticmethod
    def context():
        return TxContext(RequestResources(), TxParameters(FhirParameters()), StoredContent(FhirResolver({}, None)),
                         600000, 1000, 10000)

    def test_the_stored_value_set(self):
        stored = StoredValueSet(StoredRepository(self.two_v1, STORED_VS), self.context())
        self.assertEqual((stored.url(), stored.version(), stored.status()),
                         (STORED_VS, 'v1', {'status': 'active', 'standards_status': None, 'experimental': False}))
        self.assertEqual(stored.systems_for_code('code2'), [SIMPLE])
        self.assertEqual(stored.systems_for_code('code1'), [])
        (provider, concept, _), = stored.members(SIMPLE, 'code2a')
        self.assertEqual((provider.code(concept), provider.version(), provider.display(concept)),
                         ('code2a', 'v2', 'Display code2a'))
        self.assertEqual(stored.members(SIMPLE, 'code1'), [])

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

    def test_a_member_s_version_is_the_release_it_is_reported_in(self):
        """As the stored expansion reports it: a member only HEAD holds has none."""
        stored = StoredValueSet(StoredRepository(self.two_v1, STORED_VS), self.context())
        (_, _, version), = stored.members(SIMPLE, 'code2a')
        self.assertEqual(version, 'v2')
        head_only = ConceptFactory(parent=self.simple, mnemonic='headonly')
        Expansion.objects.get(uri=self.two_v1.expansion_uri).concepts.add(head_only)
        (_, concept, version), = stored.members(SIMPLE, 'headonly')
        self.assertEqual((concept.mnemonic, version), ('headonly', None))

    def test_a_code_s_system_is_its_release_s_canonical(self):
        """Inferring a coding's system reads the release each member is reported in, as the stored expansion does."""
        then = source(self.hl7, 'renamed', canonical_url='http://example.org/fhir/CodeSystem/now')
        then_v1 = source(self.hl7, 'renamed', 'v1', released=True,
                         canonical_url='http://example.org/fhir/CodeSystem/then')
        row = release(then_v1, [ConceptFactory(parent=then, mnemonic='moved')], {})['moved']
        Expansion.objects.get(uri=self.two_v1.expansion_uri).concepts.add(row)
        stored = StoredValueSet(StoredRepository(self.two_v1, STORED_VS), self.context())
        self.assertEqual(stored.systems_for_code('moved'), ['http://example.org/fhir/CodeSystem/then'])

    def test_a_code_s_system_is_inferred_from_an_expansion_that_cannot_be_served(self):
        """An expansion that names an unresolved reference can't be expanded, but its members are still members."""
        Expansion.objects.filter(uri=self.two_v1.expansion_uri).update(
            unresolved_repo_versions=[{'url': 'http://example.org/fhir/CodeSystem/gone', 'version': '1'}])
        stored = StoredValueSet(StoredRepository(self.two_v1, STORED_VS), self.context())
        self.assertEqual(stored.systems_for_code('code2a'), [SIMPLE])
        self.assertEqual(len(stored.members(SIMPLE, 'code2a')), 1)

    def test_a_stored_expansion_past_the_limit_is_too_costly(self):
        context = self.context()
        stored = StoredValueSet(StoredRepository(self.two_v1, STORED_VS), context)
        expansion = stored.expansion(context.params, 3)['expansion']
        self.assertEqual(len(expansion['contains']), 3)
        with self.assertRaises(Issue) as raised:
            stored.expansion(context.params, 2)
        self.assertEqual((raised.exception.tx_issue_type, raised.exception.status), ('too-costly', 422))
