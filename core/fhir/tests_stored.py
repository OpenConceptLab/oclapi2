"""
The stored code-system provider (core.fhir.stored): an OCL source version as the request-scoped engine reads a code
system (core.fhir.engine.api.CodeSystemProvider), and the engine requests that use it: a tx-resource ValueSet over a
stored code system, and CodeSystem $validate-code of a codeableConcept with several codings.
OpenConceptLab/ocl_online#452.
"""
from unittest.mock import patch

from django.test import override_settings
from django.utils import timezone

from core.common.tests import OCLTestCase
from core.concepts.models import Concept
from core.concepts.tests.factories import ConceptFactory, ConceptNameFactory
from core.fhir.engine import api
from core.fhir.engine.context import StoredContent
from core.fhir.resolve import FhirResolver
from core.fhir.stored import StoredCodeSystemProvider, StoredValueSet, release_of, stored_code_system_provider
from core.fhir.tests_ops_hierarchy import HierarchyCorpusMixin, PROPERTIES, SIMPLE
from core.fhir.tests_search import source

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


STORED_VS = 'http://example.org/fhir/ValueSet/stored-two'
IMPORTING = 'http://example.org/fhir/ValueSet/importing'
