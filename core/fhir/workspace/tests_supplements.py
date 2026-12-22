"""
Tests for code system supplements a request carries, loaded in its workspace as supplement sources
(OpenConceptLab/ocl_issues#3092): found by the code system they supplement, never as a code system; loaded only when
global (for a code system evaluated) or named or declared; applied by the core (core.sources.supplements) and recorded
on the expansion. The resources are shaped as the HL7 Terminology Ecosystem IG's supplement test cases are.
"""
from core.collections.tests.tests_evaluation import row_counts
from core.common.constants import ACCESS_TYPE_NONE
from core.common.tests import OCLTestCase
from core.concepts.constants import ANY_LANGUAGE
from core.concepts.models import Concept
from core.fhir.resolve import FhirResolver
from core.fhir.workspace.tests import WorkspaceTestMixin, code_system, value_set, carried, set_toggle
from core.fhir.workspace.workspace import Workspace, WorkspaceUnsupported
from core.sources.constants import CONTENT_TYPE_SUPPLEMENT
from core.sources.models import Source
from core.sources.supplements import SupplementNotFound, NAMED, DECLARED, DEFAULT
from core.sources.tests.factories import OrganizationSourceFactory
from core.url_registry.constants import URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE

TEST = 'http://hl7.org/fhir/test'
BASE = f'{TEST}/CodeSystem/glp-base'
DE = f'{TEST}/CodeSystem/glp-base-de'
NL = f'{TEST}/CodeSystem/glp-base-nl'
ALL = f'{TEST}/ValueSet/glp-base-all'
SUPPLEMENT_TYPE = 'http://hl7.org/fhir/StructureDefinition/codesystem-supplement-type'
SUPPLEMENT_GLOBAL = 'http://hl7.org/fhir/StructureDefinition/codesystem-supplement-global'
VALUESET_SUPPLEMENT = 'http://hl7.org/fhir/StructureDefinition/valueset-supplement'


def supplement(url, supplements, concepts, version='1.0.0', is_global=False, **fields):
    extension = [{'url': SUPPLEMENT_TYPE, 'valueCode': 'lang-pack'}]
    if is_global:
        extension.append({'url': SUPPLEMENT_GLOBAL, 'valueBoolean': True})
    return {'resourceType': 'CodeSystem', 'url': url, 'version': version, 'status': 'active', 'content': 'supplement',
            'supplements': supplements, 'extension': extension, 'concept': concepts, **fields}


def designated(code, language, value):
    return {'code': code, 'designation': [{'language': language, 'value': value}]}


BASE_CS = code_system(BASE, [{'code': 'c1', 'display': 'Code One'}, {'code': 'c2', 'display': 'Code Two'}],
                      version='1.0.0', language='en')
BASE_ALL = value_set(ALL, {'system': BASE}, version='1.0.0')
DE_PACK = supplement(DE, f'{BASE}|1.0.0', [designated('c1', 'de', 'Code Eins'), designated('c2', 'de', 'Code Zwei')],
                     is_global=True)
NL_PACK = supplement(NL, f'{BASE}|1.0.0', [designated('c1', 'nl', 'Code Een'), designated('c2', 'nl', 'Code Twee')])


class CarriedSupplementsTest(WorkspaceTestMixin, OCLTestCase):
    def setUp(self):
        super().setUp()
        set_toggle(URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE, False)

    def workspace(self, *resources, parameters=None, seconds=30, resolver=None, supplements=()):  # pylint: disable=arguments-differ,too-many-arguments
        return Workspace(carried(*resources), resolver or FhirResolver({}, None), parameters=parameters,
                         seconds=seconds, supplements=supplements)

    def used(self, *resources, supplements=(), url=ALL):
        """(url, version, how) of each supplement the expansion of the carried value set `url` applied, once the
        evaluation has said none named or declared is missing (SupplementNotFound), as what answers a request asks"""
        with self.workspace(*resources, supplements=supplements).open() as workspace:
            expansion = workspace.expand(self.target(workspace, url))
            workspace.evaluation.require_applied(expansion.supplement_bases(), expansion.collection_version)
            return [(entry['url'], entry['version'], entry['how']) for entry in expansion.supplements_used]

    @staticmethod
    def loaded_supplements(workspace):
        return set(Source.objects.filter(
            organization=workspace.loader.owner, content_type=CONTENT_TYPE_SUPPLEMENT).exclude(
                version='HEAD').values_list('canonical_url', 'version'))

    def test_a_carried_global_supplement_applies_by_default_to_the_code_system_it_supplements(self):
        self.assertEqual(self.used(BASE_CS, DE_PACK, NL_PACK, BASE_ALL), [(DE, '1.0.0', DEFAULT)])

    def test_only_the_supplements_that_may_apply_are_loaded(self):
        with self.workspace(BASE_CS, DE_PACK, NL_PACK, BASE_ALL).open() as workspace:
            workspace.expand(self.target(workspace, ALL))
            self.assertEqual(self.loaded_supplements(workspace), {(DE, '1.0.0')})

    def test_a_carried_supplement_is_never_a_code_system(self):
        value_set_of_supplement = value_set(f'{TEST}/ValueSet/of-de', {'system': DE})
        with self.workspace(BASE_CS, DE_PACK, value_set_of_supplement).open() as workspace:
            expansion = workspace.expand(self.target(workspace, f'{TEST}/ValueSet/of-de'))
            self.assertEqual(workspace.members(expansion), [])
            self.assertFalse(workspace.has_own(Source, DE))

    def test_a_named_supplement_applies(self):
        self.assertEqual(self.used(BASE_CS, DE_PACK, NL_PACK, BASE_ALL, supplements=[NL]),
                         [(NL, '1.0.0', NAMED), (DE, '1.0.0', DEFAULT)])

    def test_a_named_supplement_that_isnt_there_is_not_found(self):
        with self.assertRaises(SupplementNotFound) as raised:
            self.used(BASE_CS, BASE_ALL, supplements=[f'{TEST}/CodeSystem/supplement-X'])
        self.assertEqual(raised.exception.url, f'{TEST}/CodeSystem/supplement-X')

    def test_a_global_supplement_pinned_to_another_version_doesnt_apply_and_named_is_not_found(self):
        fr = supplement(f'{TEST}/CodeSystem/glp-base-fr-090', f'{BASE}|0.9.0',
                        [designated('c1', 'fr', 'Code Un')], is_global=True)
        self.assertEqual(self.used(BASE_CS, fr, BASE_ALL), [])
        with self.assertRaises(SupplementNotFound):
            self.used(BASE_CS, fr, BASE_ALL, supplements=[f'{TEST}/CodeSystem/glp-base-fr-090'])

    def test_the_version_named_wins_over_the_one_a_value_set_declares_without_a_version(self):
        versions = f'{TEST}/CodeSystem/supplement-versions'
        server = supplement(versions, BASE, [designated('c1', 'nl', 'versie een')])
        request = supplement(versions, BASE, [designated('c1', 'nl', 'versie twee')], version='0.9.0-request')
        declaring = value_set(f'{TEST}/ValueSet/declaring', {'system': BASE, 'concept': [{'code': 'c1'}]},
                              extension=[{'url': VALUESET_SUPPLEMENT, 'valueCanonical': versions}])
        self.assertEqual(self.used(BASE_CS, server, declaring, request, url=f'{TEST}/ValueSet/declaring'),
                         [(versions, '1.0.0', DECLARED)])
        self.assertEqual(self.used(BASE_CS, server, declaring, request, url=f'{TEST}/ValueSet/declaring',
                                   supplements=[f'{versions}|0.9.0-request']), [(versions, '0.9.0-request', NAMED)])

    def test_a_carried_value_set_declares_the_supplements_its_extension_names(self):
        declaring = value_set(f'{TEST}/ValueSet/declaring', {'system': BASE},
                              extension=[{'url': VALUESET_SUPPLEMENT, 'valueCanonical': f'{NL}|1.0.0'}])
        with self.workspace(BASE_CS, NL_PACK, declaring).open() as workspace:
            target = self.target(workspace, f'{TEST}/ValueSet/declaring')
            expansion = workspace.expand(target)
            self.assertEqual(workspace.version_loaded(target).declared_supplements, [f'{NL}|1.0.0'])
            self.assertEqual([(entry['url'], entry['how']) for entry in expansion.supplements_used], [(NL, DECLARED)])

    def test_a_value_set_declares_supplements_for_the_code_systems_it_reaches_through_imports(self):
        inner = value_set(f'{TEST}/ValueSet/inner', {'system': BASE})
        outer = value_set(f'{TEST}/ValueSet/outer', {'valueSet': [f'{TEST}/ValueSet/inner']},
                          extension=[{'url': VALUESET_SUPPLEMENT, 'valueCanonical': NL}])
        self.assertEqual(self.used(BASE_CS, NL_PACK, inner, outer, url=f'{TEST}/ValueSet/outer'),
                         [(NL, '1.0.0', DECLARED)])

    def test_a_carried_supplement_comes_before_a_stored_one_at_the_same_url(self):
        stored = OrganizationSourceFactory(canonical_url=NL, content_type=CONTENT_TYPE_SUPPLEMENT, supplements=BASE)
        OrganizationSourceFactory(mnemonic=stored.mnemonic, organization=stored.organization, version='1.0.0',
                                  released=True, canonical_url=NL, content_type=CONTENT_TYPE_SUPPLEMENT,
                                  supplements=BASE)
        with self.workspace(BASE_CS, NL_PACK, BASE_ALL, supplements=[NL]).open() as workspace:
            expansion = workspace.expand(self.target(workspace, ALL))
            self.assertEqual([entry['id'] for entry in expansion.supplements_used],
                             [Source.objects.get(organization=workspace.loader.owner, canonical_url=NL,
                                                 version='1.0.0').id])

    def test_a_named_stored_supplement_applies_and_one_the_caller_cant_see_is_not_found(self):
        for public, found in (('View', True), (ACCESS_TYPE_NONE, False)):
            url = f'{TEST}/CodeSystem/stored-{public}'
            head = OrganizationSourceFactory(
                canonical_url=url, content_type=CONTENT_TYPE_SUPPLEMENT, supplements=BASE, public_access=public)
            OrganizationSourceFactory(mnemonic=head.mnemonic, organization=head.organization, version='1.0.0',
                                      released=True, canonical_url=url, content_type=CONTENT_TYPE_SUPPLEMENT,
                                      supplements=BASE, public_access=public)
            if found:
                self.assertEqual(self.used(BASE_CS, BASE_ALL, supplements=[url]), [(url, '1.0.0', NAMED)])
            else:
                with self.assertRaises(SupplementNotFound):
                    self.used(BASE_CS, BASE_ALL, supplements=[url])

    def test_names_merge_in_the_workspace(self):
        with self.workspace(BASE_CS, DE_PACK, BASE_ALL).open() as workspace:
            expansion = workspace.expand(self.target(workspace, ALL))
            base = expansion.evaluated_source_versions.first() or expansion.explicit_source_versions.first()
            concept = Concept.objects.get(sources=base, mnemonic='c1')
            merged = workspace.evaluation.merged(base, [concept], expansion.collection_version)[concept.id]
            self.assertEqual([(item.item.name, item.item.locale, getattr(item.use, 'url', None))
                              for item in merged.names], [('Code One', 'en', None), ('Code Eins', 'de', DE)])

    def test_a_carried_code_system_s_codes_match_its_supplement_s_only_as_written(self):
        base = code_system(BASE, ['A&B', 'A%26B'], version='1.0.0')
        pack = supplement(DE, BASE, [designated('A&B', 'de', 'Und')], is_global=True)
        with self.workspace(base, pack, BASE_ALL).open() as workspace:
            expansion = workspace.expand(self.target(workspace, ALL))
            version = expansion.supplement_bases()[0]
            rows = list(Concept.objects.filter(sources=version).order_by('mnemonic'))
            merged = workspace.evaluation.merged(version, rows, expansion.collection_version)
            self.assertEqual({row.mnemonic: [item.item.name for item in merged[row.id].names if item.use]
                              for row in rows}, {'A&B': ['Und'], 'A%26B': []})

    def test_nothing_of_a_supplement_survives_the_request(self):
        before = row_counts()
        self.used(BASE_CS, DE_PACK, NL_PACK, BASE_ALL, supplements=[NL])
        self.assertEqual(row_counts(), before)


class SupplementLoadingTest(WorkspaceTestMixin, OCLTestCase):
    """A carried supplement as OCL stores a supplement source"""

    def setUp(self):
        super().setUp()
        set_toggle(URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE, False)

    def load(self, resource):
        workspace = Workspace(carried(BASE_CS, resource), FhirResolver({}, None), seconds=30,
                              supplements=[resource['url']])
        return workspace

    def test_a_type_longer_than_ocl_stores_is_refused(self):
        odd = supplement('http://example.org/CodeSystem/odd', 'http://example.org/CodeSystem/base', [])
        odd['extension'][0]['valueCode'] = 'x' * 51
        with self.assertRaises(WorkspaceUnsupported), self.workspace(odd).open() as workspace:
            workspace.supplement(odd['url'])

    def test_a_supplement_loads_as_a_supplement_source_with_its_concepts(self):
        resource = supplement(f'{TEST}/CodeSystem/supplement', BASE, [
            {'code': 'c1', 'designation': [{'language': 'nl', 'value': 'ectenoot'}],
             'extension': [{'url': 'http://hl7.org/fhir/StructureDefinition/itemWeight', 'valueDecimal': 1.2}]},
            {'code': 'c2', 'property': [{'code': 'prop1', 'valueString': 'value1'}]},
        ], language='en', property=[{'code': 'prop1', 'uri': 'http://example.org/prop1', 'type': 'string'}])
        with self.load(resource).open() as workspace:
            version = workspace.evaluation.resolve_supplement(resource['url'])
            self.assertEqual((version.content_type, version.supplements, version.supplement_type,
                              version.supplement_global), (CONTENT_TYPE_SUPPLEMENT, BASE, 'lang-pack', None))
            self.assertIs(workspace.carried_resource(version).data, resource)
            rows = {row.mnemonic: row for row in Concept.objects.filter(sources=version)}
            self.assertEqual(set(rows), {'c1', 'c2'})
            self.assertEqual([(name.name, name.locale) for name in rows['c1'].names.all()], [('ectenoot', 'nl')])
            self.assertEqual(rows['c2'].names.count(), 0)  # a concept with no name
            self.assertEqual(rows['c2'].extras, {'prop1': 'value1'})  # its own, nothing worked out
            self.assertEqual(rows['c1'].extras, {})
            self.assertEqual({(row.concept_class, row.datatype, row.retired) for row in rows.values()},
                             {('', '', False)})

    def test_a_name_with_no_language_takes_the_supplements_language_else_none(self):
        concepts = [{'code': 'c1', 'display': 'Kid', 'designation': [
            {'value': 'Youngster'}, {'language': 'fr', 'value': 'Enfant'}]}]
        for language, expected in ((None, ANY_LANGUAGE), ('en', 'en')):
            fields = {'language': language} if language else {}
            resource = supplement(f'{TEST}/CodeSystem/nolang', BASE, concepts, **fields)
            with self.load(resource).open() as workspace:
                version = workspace.evaluation.resolve_supplement(resource['url'])
                names = Concept.objects.get(sources=version, mnemonic='c1').names.order_by('id')
                self.assertEqual([(name.name, name.locale) for name in names],
                                 [('Kid', expected), ('Youngster', expected), ('Enfant', 'fr')])
