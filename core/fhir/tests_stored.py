"""
The stored code-system provider (core.fhir.stored): an OCL source version as the request-scoped engine reads a code
system (core.fhir.engine.api.CodeSystemProvider), and the engine requests that use it: a tx-resource ValueSet over a
stored code system, and CodeSystem $validate-code of a codeableConcept with several codings.
OpenConceptLab/ocl_online#452.
"""
import time
from unittest.mock import patch

from django.test import override_settings
from django.utils import timezone

from core.common.tests import OCLTestCase
from core.concepts.models import Concept
from core.concepts.tests.factories import ConceptFactory
from core.fhir.engine import api
from core.fhir.engine.context import StoredContent, StoredRepository, TxContext
from core.fhir.engine.outcome import Issue
from core.fhir.engine.params import TxParameters
from core.fhir.engine.resources import RequestResources
from core.fhir.parameters import FhirParameters
from core.fhir.resolve import FhirResolver
from core.fhir.stored import StoredCodeSystemProvider, StoredValueSet, release_of, stored_code_system_provider
from core.fhir.tests_ops_hierarchy import HierarchyCorpusMixin, OTHER, PROPERTIES, SIMPLE, release
from core.collections.models import Expansion
from core.collections.tests.factories import ExpansionFactory
from core.fhir.tests_search import collection, source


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

    def test_a_member_s_release(self):
        """The source version member() reports a member in, else its repository's HEAD."""
        row = self.v2_rows['code2']
        self.assertEqual(release_of(row, 'v2').id, self.v2.id)
        self.assertEqual(release_of(row, None).id, self.simple.id)
        self.assertEqual(release_of(row, 'nope').id, self.simple.id)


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
