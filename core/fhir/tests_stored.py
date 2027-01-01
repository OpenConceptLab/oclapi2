"""
The stored code-system provider (core.fhir.stored): an OCL source version as the request-scoped engine reads a code
system (core.fhir.engine.api.CodeSystemProvider), and the engine requests that use it: a tx-resource ValueSet over a
stored code system, and CodeSystem $validate-code of a codeableConcept with several codings.
OpenConceptLab/ocl_online#452.
"""
import time
from unittest.mock import Mock, patch

from django.test import override_settings
from django.utils import timezone

from core.common.tests import OCLTestCase
from core.concepts.models import Concept
from core.concepts.tests.factories import ConceptFactory, ConceptNameFactory
from core.fhir.engine import api
from core.fhir.engine.context import StoredContent, StoredRepository, TxContext
from core.fhir.engine.outcome import Issue
from core.fhir.engine.params import TxParameters
from core.fhir.engine.resources import RequestResources
from core.fhir.parameters import FhirParameters
from core.fhir.ops.expand import Expander
from core.fhir.resolve import FhirResolver
from core.fhir.stored import StoredCodeSystemProvider, StoredValueSet, release_of, stored_code_system_provider
from core.fhir.tests_ops_hierarchy import HierarchyCorpusMixin, OTHER, PRIVATE, PROPERTIES, SIMPLE, release
from core.collections.models import Collection, CollectionReference, Expansion
from core.collections.constants import VERSION_CHECK_FAILED_TYPE
from core.common.constants import ACCESS_TYPE_NONE
from core.collections.tests.factories import ExpansionFactory
from core.fhir.tests_search import collection, source
from core.sources.tests.factories import OrganizationSourceFactory

VS = 'http://example.org/fhir/ValueSet/simple-two'
CARRIED = 'http://example.org/fhir/CodeSystem/carried'


def codes(provider, concepts):
    return [provider.code(concept) for concept in concepts]


def used_code_systems(response):
    """The code system versions an $expand says it used (its used-codesystem parameters): where a member's release is
    named when its entry names no version."""
    return [item['valueUri'] for item in response.data['expansion'].get('parameter', [])
            if item['name'] == 'used-codesystem']


@override_settings(FHIR_TX_TIME_LIMIT_MS=600000)  # one provider serves a whole test here; a request's is its own
class StoredProviderTest(HierarchyCorpusMixin, OCLTestCase):
    def provider(self, version=None, url=SIMPLE):
        return StoredCodeSystemProvider(version or self.v1, FhirResolver({}, None), url)

    def test_it_is_installed(self):
        self.assertIs(StoredContent.code_system_provider, stored_code_system_provider)
        self.assertIs(StoredContent.value_set_provider, StoredValueSet)
        stored = StoredContent(FhirResolver({}, None))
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

    def test_a_concept_s_designations_are_in_the_order_written(self):
        """Whichever of its names was saved last: its row moves in its table."""
        names = self.provider().locate('code2').names
        for text, locale in (('Deuxième code', 'fr'), ('Zweiter Code', 'de')):
            names.create(name=text, locale=locale, locale_preferred=True)

        def listed():
            provider = self.provider()
            return [designation.value for designation in provider.designations(provider.locate('code2'))]
        written = ['Display code2', 'Deuxième code', 'Zweiter Code', 'Display code2', 'Deuxième code', 'Zweiter Code']
        self.assertEqual(listed(), written)
        names.filter(name='Deuxième code').update(created_at=timezone.now())
        self.assertEqual(listed(), written)

    def test_no_hierarchy_of_its_own(self):
        """What an include selects is OCL's references' (core.fhir.workspace); the provider only reads concepts."""
        provider = self.provider()
        code2 = provider.locate('code2')
        self.assertEqual((list(provider.roots()), list(provider.children(code2)), list(provider.parents(code2)),
                          provider.has_parents()), ([], [], [], False))
        self.assertTrue(provider.subsumes(code2, provider.locate('code2')))
        self.assertFalse(provider.subsumes(code2, provider.locate('code2a')))
        with patch('core.fhir.stored.CHUNK', 3):  # read lazily, a chunk at a time, every code once
            self.assertEqual(sorted(codes(provider, provider.iterate_all())), sorted(self.v1_rows))

    def test_a_walk_past_the_request_s_deadline_is_too_costly(self):
        provider = StoredCodeSystemProvider(self.v1, FhirResolver({}, None), SIMPLE, deadline=time.monotonic() - 1)
        with self.assertRaises(Issue) as raised:
            list(provider.iterate_all())
        self.assertEqual((raised.exception.tx_issue_type, raised.exception.status), ('too-costly', 422))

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

    def test_a_member_of_a_release_without_a_canonical_of_its_own_is_named_by_its_repository_s(self):
        """As stored $expand names it (core.fhir.ops.concepts.code_system)"""
        self.v1.__class__.objects.filter(id=self.v1.id).update(canonical_url=None)
        value_set = {'resourceType': 'ValueSet', 'url': VS, 'version': '1', 'status': 'active',
                     'compose': {'include': [{'system': SIMPLE, 'version': 'v1', 'concept': [{'code': 'code1'}]}]}}
        response = self.client_for().post('/fhir/ValueSet/$expand', {'resourceType': 'Parameters', 'parameter': [
            {'name': 'url', 'valueUri': VS}, {'name': 'tx-resource', 'resource': value_set}]}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([(item['system'], item['code']) for item in response.data['expansion']['contains']],
                         [(SIMPLE, 'code1')])

    def test_an_include_and_an_exclude_of_a_stored_code_system(self):
        """OCL's own references select both, and a regex on its codes applies (core.collections.filters)"""
        value_set = {'resourceType': 'ValueSet', 'url': VS, 'version': '1', 'status': 'active', 'compose': {
            'include': [{'system': SIMPLE, 'version': 'v1', 'filter': [
                {'property': 'concept', 'op': 'is-a', 'value': 'code2a'}]}],
            'exclude': [{'system': SIMPLE, 'version': 'v1', 'concept': [{'code': 'multi'}]}]}}

        def expanded():
            response = self.client_for().post('/fhir/ValueSet/$expand', {'resourceType': 'Parameters', 'parameter': [
                {'name': 'url', 'valueUri': VS}, {'name': 'tx-resource', 'resource': value_set}]}, format='json')
            self.assertEqual(response.status_code, 200, response.data)
            return sorted(item['code'] for item in response.data['expansion']['contains'])
        self.assertEqual(expanded(), ['code2a', 'code2aI'])
        value_set['compose']['include'][0]['filter'] = [{'property': 'concept', 'op': 'regex', 'value': 'code2.*'}]
        self.assertEqual(expanded(), sorted(code for code in self.v1_rows if code.startswith('code2')))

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
        with patch.object(Expander, 'shown_versions', property(Mock(side_effect=AssertionError))):  # no look reads
            self.assertEqual(stored.systems_for_code('code2'), [SIMPLE])  # every member's code system
            self.assertTrue(stored.holds_system(SIMPLE))
            self.assertFalse(stored.holds_system(OTHER))
        (provider, concept, _), = stored.members(SIMPLE, 'code2a')
        self.assertEqual((provider.code(concept), provider.version(), provider.display(concept)),
                         ('code2a', 'v2', 'Display code2a'))
        self.assertEqual(stored.members(SIMPLE, 'code1'), [])

    def test_whether_it_holds_a_code_system(self):
        """By the canonical of the repository, or of a release the caller is shown; none without a stored expansion"""
        stored = StoredValueSet(StoredRepository(self.two_v1, STORED_VS), self.context())
        self.assertTrue(stored.holds_system(SIMPLE))
        self.assertFalse(stored.holds_system(OTHER))
        self.v2.canonical_url = 'http://example.org/then'  # the release's own, once its repository's has changed
        self.v2.save()
        self.assertTrue(stored.holds_system(SIMPLE))
        self.assertTrue(stored.holds_system('http://example.org/then'))
        bare = StoredValueSet(StoredRepository(self.bare_v1, None), self.context())
        self.assertEqual((bare.holds_system(SIMPLE), bare.systems_for_code('code2')), (False, []))
        self.assertEqual(bare.url(), 'http://example.org/fhir/ValueSet/bare')

    def test_a_page_of_a_stored_import_names_the_releases_of_all_its_members(self):
        """Whether entries name their version, and the releases used-codesystem names, come from all the members, not
        only those a page reads"""
        references = [{'expression': SIMPLE, 'system': SIMPLE, 'version': version, 'code': code}
                      for version, code in (('v1', 'code1'), ('v1', 'code2a'), ('v2', 'code3'))]
        url = self.stored_importing(
            'two-releases', references, members=[self.v1_rows['code1'], self.v1_rows['code2a'], self.v2_rows['code3']],
            evaluated=[self.v1, self.v2], explicit=[self.v1, self.v2])
        response = self.client_for().post('/fhir/ValueSet/$expand', {'resourceType': 'Parameters', 'parameter': [
            {'name': 'url', 'valueUri': IMPORTING}, {'name': 'tx-resource', 'resource': self.importing(url)},
            {'name': 'count', 'valueInteger': 1}]}, format='json', HTTP_X_TOO_COSTLY_THRESHOLD='1')
        self.assertEqual(response.status_code, 200, response.data)
        contains = response.data['expansion']['contains']
        self.assertEqual(len(contains), 1)
        self.assertIsNotNone(contains[0].get('version'), contains)
        self.assertEqual(used_code_systems(response), [f'{SIMPLE}|v1', f'{SIMPLE}|v2'])  # once each, in version order

    def test_a_stored_code_system_included_by_its_ocl_path_is_named_in_used_codesystem(self):
        """With no canonical URL, its members are reported under its OCL path, which no include's provider lists"""
        head = source(self.hl7, 'no-url')
        version = source(self.hl7, 'no-url', 'v1', released=True)
        release(version, [ConceptFactory(parent=head, mnemonic='n1')], {})
        path = '/orgs/HL7/CodeSystem/no-url/'
        response = self.post('$expand', [{'name': 'url', 'valueUri': IMPORTING}, {'name': 'tx-resource', 'resource': {
            **self.importing(), 'compose': {'include': [{'system': path}]}}}])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([(item['code'], item.get('version')) for item in response.data['expansion']['contains']],
                         [('n1', None)])
        self.assertEqual(used_code_systems(response), [f'{path}|v1'])

    def test_its_stored_expansion_in_an_engine_expansion(self):
        response = self.post('$expand', [{'name': 'url', 'valueUri': IMPORTING},
                                         {'name': 'tx-resource', 'resource': self.importing()}])
        self.assertEqual(response.status_code, 200, response.data)
        contains = response.data['expansion']['contains']
        self.assertEqual(sorted((item['code'], item.get('inactive', False)) for item in contains),
                         [('code2', False), ('code2a', False), ('retired', True)])
        self.assertEqual({(item['system'], item.get('version')) for item in contains}, {(SIMPLE, None)})
        self.assertEqual(used_code_systems(response), [f'{SIMPLE}|v2'])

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

    def test_an_imported_stored_value_set_stored_expand_cannot_serve_fails_the_expansion(self):
        """As stored $expand answers for it: one with no default expansion is a 422"""
        response = self.post('$expand', [{'name': 'url', 'valueUri': IMPORTING}, {
            'name': 'tx-resource', 'resource': self.importing('http://example.org/fhir/ValueSet/bare')}])
        self.assertEqual(response.status_code, 422, response.data)
        self.assertIn('has no stored expansion', str(response.data))

    def test_a_deleted_member_of_an_imported_stored_expansion_is_no_member(self):
        Concept.objects.filter(id=self.v2_rows['code2a'].id).update(is_active=False)
        response = self.post('$expand', [{'name': 'url', 'valueUri': IMPORTING},
                                         {'name': 'tx-resource', 'resource': self.importing()}])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(sorted(item['code'] for item in response.data['expansion']['contains']),
                         ['code2', 'retired'])
        self.assertEqual(response.data['expansion']['total'], 2)

    def test_an_imported_expansion_built_before_versions_were_kept_apart(self):
        """
        It used two versions of one source, so the import is evaluated again (ValueSetImports) and keeps
        them apart (MemberVersions): code1 is a member in each. Stored $expand of the value set
        itself serves its stored expansion, which lists code1 once, in its pinned release, until it's rebuilt with
        versions kept apart. FHIR reports what OCL evaluates.
        """
        legacy_url = 'http://example.org/fhir/ValueSet/legacy'
        collection(self.hl7, 'legacy', canonical_url=legacy_url)
        legacy = collection(self.hl7, 'legacy', 'v1', released=True, canonical_url=legacy_url)
        for version in ('v1', 'v2'):
            CollectionReference(collection=legacy, expression=f'{SIMPLE}|{version}', system=SIMPLE, version=version,
                                code='code1').save()
        shared = self.v1_rows['code1']
        self.v2.concepts.add(shared)
        expansion = ExpansionFactory(mnemonic='autoexpand-legacy', collection_version=legacy)
        expansion.concepts.add(shared)
        expansion.explicit_source_versions.add(self.v1)
        expansion.evaluated_source_versions.add(self.v2)
        legacy.expansion_uri = expansion.uri
        legacy.save()
        carried = self.post('$expand', [{'name': 'url', 'valueUri': IMPORTING},
                                        {'name': 'tx-resource', 'resource': self.importing(legacy_url)}])
        self.assertEqual(carried.status_code, 200, carried.data)
        self.assertEqual(sorted((item['code'], item['version']) for item in carried.data['expansion']['contains']),
                         [('code1', 'v1'), ('code1', 'v2')])
        stored = self.client_for().get('/fhir/ValueSet/$expand', {'url': legacy_url})
        self.assertEqual(stored.status_code, 200, stored.data)
        self.assertEqual([(item['code'], item['version']) for item in stored.data['expansion']['contains']],
                         [('code1', 'v1')])

    def test_an_imported_value_set_that_leads_back_to_itself_is_invalid(self):
        """Two stored value sets that import each other (each recorded reading the other, so OCL evaluates them
        again): OCL's evaluation finds the loop (ValueSetImports), and FHIR answers vs-invalid"""
        urls = {name: f'http://example.org/fhir/ValueSet/{name}' for name in ('first', 'second')}
        versions = {}
        for name, url in urls.items():
            collection(self.hl7, name, canonical_url=url)
            versions[name] = collection(self.hl7, name, 'v1', released=True, canonical_url=url)
        for name, other in (('first', 'second'), ('second', 'first')):
            CollectionReference(collection=versions[name], expression=urls[other], valueset=[urls[other]]).save()
            expansion = ExpansionFactory(mnemonic=f'autoexpand-{name}', collection_version=versions[name])
            expansion.concepts.add(self.v2_rows['code2'])
            expansion.evaluated_collection_versions.add(versions[other])
            versions[name].expansion_uri = expansion.uri
            versions[name].save()
        for operation, more in (('$expand', []), ('$validate-code', [
                {'name': 'system', 'valueUri': SIMPLE}, {'name': 'code', 'valueCode': 'code2'}])):
            with self.subTest(operation):
                response = self.post(operation, [{'name': 'url', 'valueUri': IMPORTING}, {
                    'name': 'tx-resource', 'resource': self.importing(urls['first'])}, *more])
                self.assertEqual(response.status_code // 100, 4, response.data)
                self.assertIn('vs-invalid', str(response.data))

    def stored_importing(  # pylint: disable=too-many-arguments
            self, name, references, unresolved=(), members=(), evaluated=(), explicit=()):
        """A stored value set (v1, released) of these references, made by a user outside the organization a request's
        workspace loads into, with a default expansion of `members` that recorded `unresolved` and was evaluated in
        `evaluated` source versions, and in `explicit` ones its references name; its canonical"""
        url = f'http://example.org/fhir/ValueSet/{name}'
        collection(self.hl7, name, canonical_url=url)
        version = collection(self.hl7, name, 'v1', released=True, canonical_url=url)
        for reference in references:
            CollectionReference(collection=version, created_by=self.moh_member, **reference).save()
        expansion = ExpansionFactory(mnemonic=f'autoexpand-{name}', collection_version=version,
                                     unresolved_repo_versions=list(unresolved))
        expansion.concepts.add(*members)
        expansion.evaluated_source_versions.add(*evaluated)
        expansion.explicit_source_versions.add(*explicit)
        version.expansion_uri = expansion.uri
        version.save()
        return url

    def expand_importing(self, url, *more):
        return self.post('$expand', [{'name': 'url', 'valueUri': IMPORTING},
                                     {'name': 'tx-resource', 'resource': self.importing(url)}, *more])

    def test_an_imported_value_set_evaluated_again_over_what_the_request_carries_is_refused(self):
        """Its stored expansion couldn't resolve a code system or value set the request carries, so OCL would evaluate
        it again over the request's content, which a stored value set's references never read: not supported. Without
        the request carrying it, stored $expand's 422 applies"""
        inner = 'http://example.org/fhir/ValueSet/inner'
        carried = {
            'code system': ({'expression': CARRIED, 'system': CARRIED}, 'reference.system', CARRIED, {
                'resourceType': 'CodeSystem', 'url': CARRIED, 'version': '1', 'status': 'active',
                'content': 'complete', 'concept': [{'code': 'c1'}, {'code': 'c2'}]}),
            'value set': ({'expression': inner, 'valueset': [inner]}, 'reference.valueset', inner, {
                'resourceType': 'ValueSet', 'url': inner, 'version': '1', 'status': 'active', 'compose': {
                    'include': [{'system': SIMPLE, 'version': 'v1', 'concept': [{'code': 'code1'}]}]}}),
        }
        for kind, (reference, entry_type, target, resource) in carried.items():
            with self.subTest(kind):
                url = self.stored_importing(f"uses-{kind.replace(' ', '-')}", [reference],
                                            unresolved=[{'url': target, 'type': entry_type}])
                response = self.expand_importing(url, {'name': 'tx-resource', 'resource': resource})
                self.assertEqual(response.status_code, 422, response.data)
                self.assertIn('not-supported', str(response.data))
                self.assertIn(target, str(response.data))
                without = self.expand_importing(url)
                self.assertEqual(without.status_code, 422, without.data)
                self.assertIn('not-found', str(without.data))

    def test_an_imported_value_set_evaluated_again_over_stored_content(self):
        """force-system-version moves the release it used: OCL evaluates it again, at that release"""
        url = self.stored_importing('uses-simple', [{'expression': SIMPLE, 'system': SIMPLE, 'code': 'code1'}],
                                    members=[self.v1_rows['code1']], evaluated=[self.v1])
        response = self.expand_importing(url, {'name': 'force-system-version', 'valueCanonical': f'{SIMPLE}|v2'})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([(item['code'], item.get('version')) for item in response.data['expansion']['contains']],
                         [('code1', None)])
        self.assertEqual(used_code_systems(response), [f'{SIMPLE}|v2'])

    def test_a_version_parameter_for_carried_content_beside_a_stored_import(self):
        """system-version names the code system the request carries, which the carried value set includes; the stored
        one it imports, evaluated again at the release force-system-version gives, meets that parameter too: it keeps
        to stored content, so this isn't supported"""
        url = self.stored_importing('uses-simple', [{'expression': SIMPLE, 'system': SIMPLE, 'code': 'code1'}],
                                    members=[self.v1_rows['code1']], evaluated=[self.v1])
        carried = {'resourceType': 'CodeSystem', 'url': CARRIED, 'version': '1', 'status': 'active',
                   'content': 'complete', 'concept': [{'code': 'c1'}]}
        importing = {**self.importing(url), 'compose': {'include': [{'system': CARRIED}, {'valueSet': [url]}]}}
        parameters = [{'name': 'url', 'valueUri': IMPORTING}, {'name': 'tx-resource', 'resource': importing},
                      {'name': 'tx-resource', 'resource': carried},
                      {'name': 'force-system-version', 'valueCanonical': f'{SIMPLE}|v2'}]
        response = self.post('$expand', [*parameters, {'name': 'system-version', 'valueCanonical': f'{CARRIED}|1'}])
        self.assertEqual(response.status_code, 422, response.data)
        self.assertIn('not-supported', str(response.data))
        response = self.post('$expand', parameters)  # without it
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(sorted((item['code'], item.get('version')) for item in response.data['expansion']['contains']),
                         [('c1', None), ('code1', None)])
        self.assertEqual(used_code_systems(response), [f'{CARRIED}|1', f'{SIMPLE}|v2'])

    def test_an_imported_value_set_evaluated_again_under_a_version_that_does_not_exist(self):
        """force-system-version names a version of its code system OCL doesn't hold: its evaluation again couldn't
        resolve it, and that's stored $expand's 422, as for the value set itself"""
        url = self.stored_importing('uses-simple', [{'expression': SIMPLE, 'system': SIMPLE, 'code': 'code1'}],
                                    members=[self.v1_rows['code1']], evaluated=[self.v1])
        response = self.expand_importing(url, {'name': 'force-system-version', 'valueCanonical': f'{SIMPLE}|v9'})
        self.assertEqual(response.status_code, 422, response.data)
        self.assertIn('not-found', str(response.data))

    def test_an_imported_value_set_evaluated_again_under_a_version_the_caller_is_not_shown(self):
        """force-system-version names a private release of its public code system: the same 422 as for a version that
        doesn't exist, so the answer doesn't tell that there is one"""
        url = self.stored_importing('uses-simple', [{'expression': SIMPLE, 'system': SIMPLE, 'code': 'code1'}],
                                    members=[self.v1_rows['code1']], evaluated=[self.v1])
        forced = {'name': 'force-system-version', 'valueCanonical': f'{SIMPLE}|v9'}
        missing = self.expand_importing(url, forced)
        head = self.v1.head
        source(head.organization, head.mnemonic, 'v9', released=True, canonical_url=SIMPLE,
               public_access=ACCESS_TYPE_NONE)
        hidden = self.expand_importing(url, forced)
        self.assertEqual((hidden.status_code, hidden.data), (missing.status_code, missing.data))
        self.assertEqual(hidden.status_code, 422, hidden.data)

    def test_an_imported_value_set_whose_own_parameters_name_a_version_the_caller_is_not_shown(self):
        """Its stored expansion's system-version, not the request's, names a private release: evaluated again, what it
        selects there leaves no trace, as in stored $expand"""
        head = self.v1.head
        hidden = source(head.organization, head.mnemonic, 'v9', released=True, canonical_url=SIMPLE,
                        public_access=ACCESS_TYPE_NONE)
        row = ConceptFactory(parent=hidden, mnemonic='hidden1', public_access=ACCESS_TYPE_NONE)
        hidden.concepts.set([row])
        url = self.stored_importing(
            'pins-private', [{'expression': SIMPLE, 'system': SIMPLE, 'code': 'hidden1'},
                             {'expression': f'{SIMPLE}|v1', 'system': SIMPLE, 'version': 'v1', 'code': 'code1'}],
            members=[self.v1_rows['code1'], row], evaluated=[hidden], explicit=[self.v1])
        expansion = Expansion.objects.get(mnemonic='autoexpand-pins-private')
        expansion.parameters = {**expansion.parameters, 'system-version': f'{SIMPLE}|v9'}
        expansion.save()
        stored = self.post('$expand', [{'name': 'url', 'valueUri': url}])
        self.assertEqual(stored.status_code, 200, stored.data)
        collection(self.hl7, 'read-too')
        expansion.evaluated_collection_versions.add(collection(self.hl7, 'read-too', 'v1', released=True))
        for parameters in ((), [{'name': 'default-valueset-version', 'valueCanonical': f'{SIMPLE}|v9'}]):
            with self.subTest(parameters):  # one that only reads the same, for value sets, isn't it
                response = self.expand_importing(url, *parameters)
                self.assertEqual(response.status_code, 200, response.data)
                self.assertEqual([item['code'] for item in response.data['expansion']['contains']], ['code1'])
        self.assertEqual([item['code'] for item in stored.data['expansion']['contains']], ['code1'])
        self.assertNotIn('v9', str([stored.data, self.expand_importing(url).data]))

    def test_an_imported_value_set_evaluated_again_under_a_missing_version_of_a_repository_that_shares_its_url(self):
        """Its reference's version is one only another repository of the same canonical URL holds, whose path
        force-system-version names, at a version that doesn't exist: stored $expand's 422 still"""
        copy = source(self.moh, 'copy', canonical_url=SIMPLE)
        copied = source(self.moh, 'copy', 'v7', released=True, canonical_url=SIMPLE)
        row = ConceptFactory(parent=copied, mnemonic='copied1')
        copied.concepts.set([row])
        url = self.stored_importing(
            'uses-copy', [{'expression': f'{SIMPLE}|v7', 'system': SIMPLE, 'version': 'v7', 'code': 'copied1'}],
            members=[row], explicit=[copied])
        response = self.expand_importing(url, {'name': 'force-system-version', 'valueCanonical': f'{copy.uri}|v9'})
        self.assertEqual(response.status_code, 422, response.data)
        self.assertIn('not-found', str(response.data))
        response = self.expand_importing(url, {'name': 'check-system-version', 'valueCanonical': f'{copy.uri}|v8'})
        self.assertIn("asks for 'v8'", str(response.data))  # the request's own check
        # forced from the first repository to the copy, a reference is still checked as the first one's
        url = self.stored_importing('uses-v1', [
            {'expression': f'{SIMPLE}|v1', 'system': SIMPLE, 'version': 'v1', 'code': 'code1'}],
            members=[self.v1_rows['code1']], explicit=[self.v1])
        response = self.expand_importing(
            url, {'name': 'force-system-version', 'valueCanonical': f'{copy.uri}|v7'},
            {'name': 'force-system-version', 'valueCanonical': f'{SIMPLE}|v7'},
            {'name': 'check-system-version', 'valueCanonical': f'{copy.uri}|v8'},
            {'name': 'check-system-version', 'valueCanonical': f'{self.v1.head.uri}|v2'})
        self.assertIn("asks for 'v2'", str(response.data))

    def private_release(self, version):
        """A private release of the public code system, with its v1 code1"""
        head = self.v1.head
        release_ = source(head.organization, head.mnemonic, version, released=True, canonical_url=SIMPLE,
                          public_access=ACCESS_TYPE_NONE)
        release_.concepts.set([self.v1_rows['code1']])
        return release_

    def test_an_imported_value_set_whose_own_version_check_fails(self):
        """Its stored expansion's check-system-version, not the request's, names a version: a version error that doesn't
        say which, as it may be one the caller isn't shown"""
        answers = []
        for name, check in (('private', 'v9'), ('missing', 'v8')):
            evaluated = self.private_release('v9') if name == 'private' else self.v2
            url = self.stored_importing(f'checks-{name}', [{'expression': SIMPLE, 'system': SIMPLE, 'code': 'code1'}],
                                        members=[self.v1_rows['code1']], evaluated=[evaluated])
            expansion = Expansion.objects.get(mnemonic=f'autoexpand-checks-{name}')
            expansion.parameters = {**expansion.parameters, 'check-system-version': f'{SIMPLE}|{check}'}
            expansion.save()
            forced = {'name': 'force-system-version', 'valueCanonical': f'{SIMPLE}|v1'}
            response = self.expand_importing(url, forced)
            self.assertEqual(response.status_code, 422, response.data)
            self.assertIn('OCL_VS_EXP_VERSION_CHECK', str(response.data))
            self.assertNotIn(check, str(response.data))
            validated = self.post('$validate-code', [
                {'name': 'url', 'valueUri': IMPORTING}, {'name': 'tx-resource', 'resource': self.importing(url)},
                {'name': 'system', 'valueUri': SIMPLE}, {'name': 'code', 'valueCode': 'code1'}, forced])
            self.assertNotIn(check, str(validated.data))
            answers.append((response.data, validated.status_code))
            own = self.expand_importing(url, forced, {
                'name': 'check-system-version', 'valueCanonical': f'{SIMPLE}|v2'})
            self.assertIn("asks for 'v2'", str(own.data))  # the request's own is named
        self.assertEqual(answers[0], answers[1])

    def test_an_imported_value_set_built_with_lock_evaluated_again_under_a_version_that_does_not_exist(self):
        """system-version names a version OCL doesn't hold, or one the caller isn't shown: the 422, not the version its
        lock would fall back to"""
        url = self.stored_importing('locked', [{'expression': SIMPLE, 'system': SIMPLE, 'code': 'code1'}],
                                    members=[self.v1_rows['code1']], evaluated=[self.v1])
        expansion = Expansion.objects.get(mnemonic='autoexpand-locked')
        answers = []
        for name in ('missing', 'private'):
            if name == 'private':
                self.private_release('v9')
            for own in ('v1', 'v9'):  # its lock: one that exists, or the one asked for, deleted since
                expansion.built_with = 'lock'
                expansion.parameters = {**expansion.parameters, 'system-version': f'{SIMPLE}|{own}'}
                expansion.save()
                response = self.expand_importing(url, {'name': 'system-version', 'valueCanonical': f'{SIMPLE}|v9'})
                self.assertEqual(response.status_code, 422, response.data)
                self.assertIn("version 'v9' could not be found", str(response.data))
                answers.append(response.data)
        self.assertTrue(all(answer == answers[0] for answer in answers))

    def test_an_imported_value_set_built_with_lock_whose_locked_version_is_gone(self):
        """Evaluated again for another reason, its own lock still falls back to its default"""
        url = self.stored_importing('locked', [{'expression': SIMPLE, 'system': SIMPLE, 'code': 'code1'}],
                                    members=[self.v1_rows['code1']], evaluated=[self.v1])
        expansion = Expansion.objects.get(mnemonic='autoexpand-locked')
        expansion.built_with = 'lock'
        expansion.parameters = {**expansion.parameters, 'system-version': f'{SIMPLE}|v9'}
        expansion.save()
        collection(self.hl7, 'read-too')
        expansion.evaluated_collection_versions.add(collection(self.hl7, 'read-too', 'v1', released=True))
        response = self.expand_importing(url)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([item['code'] for item in response.data['expansion']['contains']], ['code1'])

    def test_an_imported_value_set_evaluated_again_names_the_version_asked_for(self):
        """Its reference names v1; what couldn't be found is the version force-system-version gives"""
        url = self.stored_importing(
            'pins-simple', [{'expression': f'{SIMPLE}|v1', 'system': SIMPLE, 'version': 'v1', 'code': 'code1'}],
            members=[self.v1_rows['code1']], explicit=[self.v1])
        for version in ('v9', '1.0.0+build'):
            response = self.expand_importing(
                url, {'name': 'force-system-version', 'valueCanonical': f'{SIMPLE}|{version}'})
            self.assertEqual(response.status_code, 422, response.data)
            self.assertIn(f"version '{version}' could not be found", str(response.data))

    def test_an_imported_value_set_evaluated_again_fails_a_version_check(self):
        """Its reference names v1, which check-system-version doesn't: the version error a carried include gets"""
        url = self.stored_importing(
            'pins-simple', [{'expression': f'{SIMPLE}|v1', 'system': SIMPLE, 'version': 'v1', 'code': 'code1'}],
            members=[self.v1_rows['code1']], explicit=[self.v1])
        for canonical_on_release in (True, False):  # the release's own canonical, or only its HEAD's
            if not canonical_on_release:
                self.v1.__class__.objects.filter(id=self.v1.id).update(canonical_url=None)
            with self.subTest(canonical_on_release=canonical_on_release):
                response = self.expand_importing(
                    url, {'name': 'check-system-version', 'valueCanonical': f'{SIMPLE}|v2'})
                self.assertEqual(response.status_code // 100, 4, response.data)
                self.assertIn('version-error', str(response.data))
                self.assertIn('VALUESET_VERSION_CHECK', str(response.data))

    def test_a_member_of_a_code_system_the_caller_is_not_shown_leaves_no_trace(self):  # pylint: disable=too-many-locals
        """A public collection imports one whose members include a private source's: at MOH's base, its member is
        shown them through the import, in $expand, $validate-code and a $translate scope; anyone else isn't. Read as
        stored, or evaluated again at request time (its stored expansion recorded reading the other)"""
        urls = {name: f'http://example.org/fhir/ValueSet/moh-{name}' for name in ('inner', 'outer')}
        versions = {}
        for name, url in urls.items():
            collection(self.moh, f'moh-{name}', canonical_url=url)
            versions[name] = collection(self.moh, f'moh-{name}', 'v1', released=True, canonical_url=url)
        CollectionReference(collection=versions['outer'], expression=urls['inner'], valueset=[urls['inner']]).save()
        members = [self.v1_rows['code1'], self.private_v1.concepts.get(mnemonic='p1')]
        for name, version in versions.items():
            expansion = ExpansionFactory(mnemonic=f'autoexpand-moh-{name}', collection_version=version)
            expansion.concepts.add(*members)
            version.expansion_uri = expansion.uri
            version.save()
        importing = self.importing(urls['outer'])
        concept_map = {'resourceType': 'ConceptMap', 'url': 'http://example.org/fhir/ConceptMap/scoped', 'version': '1',
                       'status': 'active', 'sourceScopeUri': IMPORTING, 'group': [{
                           'source': PRIVATE, 'target': SIMPLE,
                           'element': [{'code': 'p1', 'target': [{'code': 'code2', 'relationship': 'equivalent'}]}]}]}

        def call(user, resource, operation, parameters):
            return self.client_for(user).post(f'/orgs/MOH/{resource}/{operation}', {
                'resourceType': 'Parameters', 'parameter': parameters}, format='json')

        callers = ((None, False), (self.moh_member, True))
        cases = [(again, user, shown) for again in (False, True) for user, shown in callers]
        for again, user, shown in cases:
            if again:
                Expansion.objects.get(uri=versions['outer'].expansion_uri).evaluated_collection_versions.add(
                    versions['inner'])
            with self.subTest(evaluated_again=again, member=shown):
                expanded = call(user, 'ValueSet', '$expand', [
                    {'name': 'url', 'valueUri': IMPORTING}, {'name': 'tx-resource', 'resource': importing}])
                self.assertEqual(expanded.status_code, 200, expanded.data)
                self.assertEqual(sorted(item['code'] for item in expanded.data['expansion']['contains']),
                                 ['code1', 'p1'] if shown else ['code1'])
                self.assertEqual(PRIVATE in str(expanded.data), shown)
                validated = call(user, 'ValueSet', '$validate-code', [
                    {'name': 'url', 'valueUri': IMPORTING}, {'name': 'tx-resource', 'resource': importing},
                    {'name': 'system', 'valueUri': PRIVATE}, {'name': 'code', 'valueCode': 'p1'}])
                self.assertEqual(validated.status_code, 200, validated.data)
                self.assertEqual(next(item['valueBoolean'] for item in validated.data['parameter']
                                      if item['name'] == 'result'), shown)
                translated = call(user, 'ConceptMap', '$translate', [
                    {'name': 'url', 'valueUri': concept_map['url']}, {'name': 'system', 'valueUri': PRIVATE},
                    {'name': 'code', 'valueCode': 'p1'}, {'name': 'tx-resource', 'resource': concept_map},
                    {'name': 'tx-resource', 'resource': importing}])
                self.assertEqual(translated.status_code, 200, translated.data)
                self.assertEqual('code2' in str([item for item in translated.data['parameter']
                                                 if item['name'] == 'match']), shown)

    def test_an_import_evaluated_again_whose_lock_the_caller_is_not_shown_leaves_no_trace(self):
        """It read another value set, so OCL evaluates it again, and locked its reference to OTHER to a release the
        caller isn't shown: that reference finds nothing, answered as not found and leaving no trace, as stored
        $expand shows only what the caller is shown; what they are shown stays"""
        hidden = OrganizationSourceFactory(
            mnemonic=self.other.mnemonic, organization=self.other.organization, version='v0', released=True,
            canonical_url=OTHER, public_access=ACCESS_TYPE_NONE)
        gone = ConceptFactory(parent=self.other, mnemonic='gone').get_latest_version()
        gone.sources.add(hidden)
        url = self.stored_importing('locks-hidden', [
            {'expression': f'{SIMPLE}|v1', 'system': SIMPLE, 'version': 'v1', 'code': 'code1'},
            {'expression': OTHER, 'system': OTHER, 'code': 'gone'}],
            members=[self.v1_rows['code1'], gone], explicit=[self.v1], evaluated=[hidden])
        for again in (False, True):  # read as stored, then evaluated again (it read another value set)
            if again:
                Expansion.objects.get(uri=Collection.objects.get(canonical_url=url, version='v1').expansion_uri) \
                    .evaluated_collection_versions.add(self.two_v1)
            with self.subTest(evaluated_again=again):
                response = self.expand_importing(url)
                self.assertEqual(response.status_code, 200, response.data)
                self.assertEqual([item['code'] for item in response.data['expansion']['contains']], ['code1'])
                self.assertNotIn('gone', str(response.data))
                self.assertNotIn('v0', str(response.data))  # the hidden release, recorded as a lock, never written

    def test_an_import_out_of_reach_keeps_what_was_recorded_through_it(self):
        """A public value set imports a private one, through which its stored expansion recorded a failed version
        check: stored $expand of it answers 422, what the check said hidden from a caller not shown the private one,
        and so does a carried value set importing it, evaluated again with the private one out of its reach"""
        private_url = 'http://example.org/fhir/ValueSet/private-inner'
        collection(self.hl7, 'private-inner', canonical_url=private_url, public_access=ACCESS_TYPE_NONE)
        private = collection(self.hl7, 'private-inner', 'v1', released=True, canonical_url=private_url,
                             public_access=ACCESS_TYPE_NONE)
        url = self.stored_importing('through-private', [
            {'expression': f'{SIMPLE}|v1', 'system': SIMPLE, 'version': 'v1', 'code': 'code1'},
            {'expression': private_url, 'valueset': [private_url]}], unresolved=[{
                'url': SIMPLE, 'namespace': None, 'system': SIMPLE, 'version': 'v1', 'check': 'v2',
                'type': VERSION_CHECK_FAILED_TYPE, 'version_id': self.v1.id, 'via': private_url,
                'via_path': [[private_url, None]], 'via_versions': [private.id]}], members=[self.v1_rows['code1']],
            explicit=[self.v1])
        Expansion.objects.get(uri=Collection.objects.get(canonical_url=url, version='v1').expansion_uri) \
            .evaluated_collection_versions.add(private)  # it read another value set: OCL evaluates it again
        direct = self.client_for().get('/fhir/ValueSet/$expand', {'url': url})
        self.assertEqual(direct.status_code, 422, direct.data)
        carried = self.expand_importing(url)
        self.assertEqual(carried.status_code, 422, carried.data)
        self.assertEqual(carried.data['issue'], direct.data['issue'])
        self.assertNotIn('v2', str(carried.data))

    def test_a_diagnostic_names_nothing_the_base_does_not_show_its_caller(self):
        """At the global base a member of MOH, who may view MOH's private value set and code system elsewhere in OCL,
        isn't shown them: a failed check recorded through that value set of a public release is answered naming neither
        the check's reference nor its release, and one of that private code system's release leaves no trace, by stored
        $expand and by a carried value set importing the public one"""
        private_url = 'http://example.org/fhir/ValueSet/moh-private'
        collection(self.moh, 'moh-private', canonical_url=private_url, public_access=ACCESS_TYPE_NONE)
        private = collection(self.moh, 'moh-private', 'v1', released=True, canonical_url=private_url,
                             public_access=ACCESS_TYPE_NONE)
        for system, version in ((PRIVATE, self.private_v1), (SIMPLE, self.v1)):
            with self.subTest(system=system):
                url = self.stored_importing(f"through-moh-{system.rsplit('/', 1)[-1]}", [
                    {'expression': f'{SIMPLE}|v1', 'system': SIMPLE, 'version': 'v1', 'code': 'code1'},
                    {'expression': private_url, 'valueset': [private_url]}], unresolved=[{
                        'url': f'{system}|v1', 'namespace': None, 'system': system, 'version': 'v1', 'check': 'v2',
                        'type': VERSION_CHECK_FAILED_TYPE, 'version_id': version.id, 'via': private_url,
                        'via_path': [[private_url, None]], 'via_versions': [private.id]}],
                    members=[self.v1_rows['code1']], explicit=[self.v1])
                Expansion.objects.get(uri=Collection.objects.get(canonical_url=url, version='v1').expansion_uri) \
                    .evaluated_collection_versions.add(private)
                direct = self.client_for(self.moh_member).get('/fhir/ValueSet/$expand', {'url': url})
                carried = self.client_for(self.moh_member).post('/fhir/ValueSet/$expand', {
                    'resourceType': 'Parameters', 'parameter': [
                        {'name': 'url', 'valueUri': IMPORTING},
                        {'name': 'tx-resource', 'resource': self.importing(url)}]}, format='json')
                if system == PRIVATE:
                    for response in (direct, carried):
                        self.assertEqual(response.status_code, 200, response.data)
                        self.assertNotIn(system, str(response.data))
                    continue
                for response in (direct, carried):
                    self.assertEqual(response.status_code, 422, response.data)
                    issues = str(response.data['issue'])
                    self.assertNotIn(system, issues)
                    self.assertNotIn("'v1'", issues)
                self.assertEqual(carried.data['issue'], direct.data['issue'])

    def failed_check(self, name, system, version):
        """Stored $expand of a public value set whose stored expansion recorded a failed check of `version` of the code
        system `system` names, and a carried value set importing it: (direct, carried)"""
        url = self.stored_importing(name, [{'expression': f'{SIMPLE}|v1', 'system': SIMPLE, 'version': 'v1',
                                            'code': 'code1'}], unresolved=[{
            'url': f'{system}|v1', 'namespace': None, 'system': system, 'version': 'v1', 'check': 'v2',
            'type': VERSION_CHECK_FAILED_TYPE, 'version_id': version.id}], members=[self.v1_rows['code1']],
            explicit=[self.v1])
        return self.client_for().get('/fhir/ValueSet/$expand', {'url': url}), self.expand_importing(url)

    def test_a_failed_check_is_shown_by_the_version_it_used_not_its_url_and_label(self):
        """It used MOH's private code system v1. A public code system with the same canonical URL and a release v1
        doesn't make the global base show it: the check leaves no trace"""
        for canonical in (None, PRIVATE):  # the copy's release with no canonical of its own, or with the same one
            with self.subTest(release_canonical=canonical):
                name = f'private-copy-{bool(canonical)}'
                copy = source(self.hl7, name, canonical_url=PRIVATE)
                release(source(self.hl7, name, 'v1', released=True, canonical_url=canonical),
                        [ConceptFactory(parent=copy, mnemonic='c1')], {})
                for response in self.failed_check(f'checks-{name}', PRIVATE, self.private_v1):
                    self.assertEqual(response.status_code, 200, response.data)
                    self.assertNotIn(PRIVATE, str(response.data))

    def test_a_failed_check_of_a_version_the_caller_is_not_shown_leaves_no_trace(self):
        """The value set keeps MOH's private code system v1's members, which a check of it failed: at the global base,
        for a member of MOH too, the answer is the one without the check, by stored $expand and by a carried value set
        importing it"""
        url = self.stored_importing('checks-hidden', [
            {'expression': f'{SIMPLE}|v1', 'system': SIMPLE, 'version': 'v1', 'code': 'code1'},
            {'expression': PRIVATE, 'system': PRIVATE}], unresolved=[{
                'url': PRIVATE, 'namespace': None, 'system': PRIVATE, 'version': 'v1', 'check': 'v2',
                'type': VERSION_CHECK_FAILED_TYPE, 'version_id': self.private_v1.id}],
            members=[self.v1_rows['code1'], *self.private_v1.concepts.all()], explicit=[self.v1],
            evaluated=[self.private_v1])

        def answers():
            return [(response.status_code, response.data.get('expansion', {}).get('contains'),
                     response.data.get('expansion', {}).get('total')) for response in (
                self.client_for(self.moh_member).get('/fhir/ValueSet/$expand', {'url': url}),
                self.client_for(self.moh_member).post('/fhir/ValueSet/$expand', {
                    'resourceType': 'Parameters', 'parameter': [
                        {'name': 'url', 'valueUri': IMPORTING},
                        {'name': 'tx-resource', 'resource': self.importing(url)}]},
                    format='json'))]

        checked = answers()
        self.assertEqual([(status, [item['code'] for item in contains]) for status, contains, _ in checked],
                         [(200, ['code1'])] * 2)
        Expansion.objects.filter(uri=Collection.objects.get(canonical_url=url, version='v1').expansion_uri).update(
            unresolved_repo_versions=[])
        self.assertEqual(checked, answers())

    def test_a_failed_check_names_the_release_it_used_after_its_head_moves(self):
        """A public code system's HEAD has since moved to another canonical URL, while its release v1 keeps the one
        the check used: the base still shows that release, so the 422 names it as it was used"""
        then = 'http://example.org/fhir/CodeSystem/then'
        source(self.hl7, 'moved', canonical_url='http://example.org/fhir/CodeSystem/now')
        moved_v1 = source(self.hl7, 'moved', 'v1', released=True, canonical_url=then)
        direct, carried = self.failed_check('checks-moved', then, moved_v1)
        for response in (direct, carried):
            self.assertEqual(response.status_code, 422, response.data)
        self.assertIn(f'{then}|v1', str(direct.data['issue']))
        self.assertIn(then, str(carried.data['issue']))

    def test_a_row_only_a_release_the_caller_is_not_shown_holds_leaves_no_trace_through_an_import(self):
        """A stored value set's member row that only a release of a public code system the caller isn't shown holds
        (with content of its own) is no member by stored $expand, nor through a carried value set importing it, whether
        or not its expansion recorded that release"""
        hidden = source(self.hl7, 'simple', 'v9', released=True, canonical_url=SIMPLE, public_access=ACCESS_TYPE_NONE)
        row = ConceptFactory(parent=self.simple, mnemonic='code1', version='r9',
                             versioned_object=self.v1_rows['code1'].versioned_object)
        row.sources.set([hidden])
        row.names.update(name='Release-only display')
        for recorded in ([], [hidden]):
            with self.subTest(recorded=bool(recorded)):
                url = self.stored_importing(f'release-only-{bool(recorded)}', [
                    {'expression': SIMPLE, 'system': SIMPLE, 'code': 'code1'}], members=[row], evaluated=recorded)
                for response in (self.client_for().get('/fhir/ValueSet/$expand', {'url': url}),
                                 self.expand_importing(url)):
                    self.assertEqual(response.status_code, 200, response.data)
                    self.assertEqual(response.data['expansion'].get('contains', []), [])
                    self.assertNotIn('Release-only', str(response.data))

    def test_an_imported_row_only_a_hidden_release_holds_takes_no_part_with_versions_match(self):
        """A carried value set with versionsMatch lists code1 from public v1 and imports a stored value set whose
        expansion holds another row of code1 that only a newer release the caller isn't shown holds, recorded nowhere:
        that row takes no part, so code1 stays, from v1"""
        hidden = source(self.hl7, 'simple', 'v9', released=True, canonical_url=SIMPLE, public_access=ACCESS_TYPE_NONE)
        row = ConceptFactory(parent=self.simple, mnemonic='code1', version='r9',
                             versioned_object=self.v1_rows['code1'].versioned_object)
        row.sources.set([hidden])
        url = self.stored_importing('hidden-newer', [{'expression': SIMPLE, 'system': SIMPLE, 'code': 'code1'}],
                                    members=[row])
        value_set = {**self.importing(url), 'extension': [{
            'url': 'http://hl7.org/fhir/StructureDefinition/valueset-expansion-parameter',
            'extension': [{'url': 'name', 'valueCode': 'versionsMatch'}, {'url': 'value', 'valueBoolean': True}]}],
            'compose': {'include': [{'system': SIMPLE, 'version': 'v1', 'concept': [{'code': 'code1'}]},
                                    {'valueSet': [url]}]}}
        response = self.post('$expand', [{'name': 'url', 'valueUri': IMPORTING},
                                         {'name': 'tx-resource', 'resource': value_set}])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([item['code'] for item in response.data['expansion']['contains']], ['code1'])
        self.assertEqual(used_code_systems(response), [f'{SIMPLE}|v1'])

    def test_codes_or_filters_with_no_code_system_are_refused(self):
        """FHIR R4's vsd-2: an include or exclude that imports a value set and lists codes or filters, but names no
        code system, is refused before anything is evaluated, by $expand and $validate-code alike, so what the
        imported value set holds (members the caller isn't shown among them) decides nothing"""
        hidden = ConceptFactory(parent=self.private, mnemonic='code2')
        Expansion.objects.get(uri=self.two_v1.expansion_uri).concepts.add(hidden)
        parts = {'filter': {'filter': [{'property': 'concept', 'op': 'is-a', 'value': 'code2'}]},
                 'concept': {'concept': [{'code': 'code2'}]}}
        for kind, listed in parts.items():
            for role in ('include', 'exclude'):
                compose = {'include': [{'valueSet': [STORED_VS], **listed}] if role == 'include' else [
                    {'valueSet': [STORED_VS]}], **({'exclude': [{'valueSet': [STORED_VS], **listed}]} if
                                                   role == 'exclude' else {})}
                value_set = {**self.importing(), 'compose': compose}
                with self.subTest(kind=kind, role=role):
                    for operation, more in (('$expand', []), ('$validate-code', [
                            {'name': 'system', 'valueUri': SIMPLE}, {'name': 'code', 'valueCode': 'code2'}])):
                        response = self.post(operation, [{'name': 'url', 'valueUri': IMPORTING},
                                                         {'name': 'tx-resource', 'resource': value_set}, *more])
                        self.assertIn(response.status_code, (400, 422), response.data)
                        self.assertIn('vs-invalid', str(response.data))
                        self.assertIn(f'ValueSet.compose.{role}[0]', str(response.data))
                        self.assertNotIn(PRIVATE, str(response.data))

    def test_an_imported_member_is_reported_in_a_live_release_never_a_draft(self):
        """A draft version holding the same row doesn't label it, as stored $expand doesn't"""
        draft = OrganizationSourceFactory(
            mnemonic=self.simple.mnemonic, organization=self.simple.organization, version='v3', released=False,
            canonical_url=SIMPLE, public_access=self.simple.public_access)
        draft.concepts.add(self.v2_rows['code2'])
        response = self.post('$expand', [{'name': 'url', 'valueUri': IMPORTING},
                                         {'name': 'tx-resource', 'resource': self.importing()}])
        self.assertEqual(response.status_code, 200, response.data)
        code2 = next(item for item in response.data['expansion']['contains'] if item['code'] == 'code2')
        self.assertEqual((code2['system'], code2.get('version')), (SIMPLE, None))  # one version: none named
        self.assertEqual(used_code_systems(response), [f'{SIMPLE}|v2'])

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
