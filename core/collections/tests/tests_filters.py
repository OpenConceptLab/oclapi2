from unittest.mock import patch

from django.db.models import F
from django.test import override_settings, tag

from core.collections.constants import EXPANSION_FHIR_RULES_TOGGLE, RESOURCE_VERSION_REPO_RESOLUTION_TOGGLE
from core.collections.dry_runs import ExpansionDryRun
from core.collections.evaluation import ExpansionEvaluation, EvaluationTooCostly
from core.collections.filters import compile_regex, FilterRegexError, value_texts, display_expression, HIERARCHY_OPS, \
    DatabaseFilter
from core.collections.models import CollectionReference, Collection
from core.collections.parsers import CollectionReferenceExpressionStringParser
from core.collections.tests.factories import OrganizationCollectionFactory, ExpansionFactory
from core.collections.tests.tests import search_options_toggle
from core.common.constants import ACCESS_TYPE_NONE
from core.common.tests import OCLTestCase
from core.common.utils import fhir_spelling
from core.concepts.documents import ConceptDocument
from core.concepts.models import Concept
from core.concepts.tests.factories import ConceptFactory, ConceptNameFactory, ConceptDescriptionFactory, \
    release_with_a_link_to_an_older_row
from core.fhir.ops.concepts import fhir_code
from core.sources.tests.factories import OrganizationSourceFactory
from core.toggles.models import Toggle
from core.users.tests.factories import UserProfileFactory

ALL_CODES = ['A1', 'B2', 'D4', 'E5', 'c3']


def set_fhir_rules(value):
    Toggle.objects.update_or_create(name=EXPANSION_FHIR_RULES_TOGGLE, defaults={'dev': value, 'is_active': True})


def name(text, locale='en', preferred=False, name_type='FULLY_SPECIFIED'):
    return ConceptNameFactory.build(name=text, locale=locale, locale_preferred=preferred, type=name_type)


def source_with_concepts(**source_attrs):
    """
    A source's HEAD: A1 > B2 (retired) > c3, and A1 > D4; E5 apart. Their classes, datatypes, names, descriptions
    and extras differ, so each filter selects some of them.
    """
    source = OrganizationSourceFactory(**source_attrs)
    concepts = {
        'A1': ConceptFactory(
            parent=source, mnemonic='A1', concept_class='Diagnosis', datatype='Coded',
            names=[name('Alpha', preferred=True), name('Alpha FR', 'fr', name_type='SHORT')],
            extras={'CLASS': 'Chronic Care', 'notSelectable': True, 'scale': 2, 'tags': ['x', 'y'],
                    'parent': {'system': 'http://example.org', 'code': 'P'}}),
        'B2': ConceptFactory(
            parent=source, mnemonic='B2', concept_class='Symptom', datatype='Text', retired=True,
            names=[name('Beta')], extras={'CLASS': 'chronic', 'notSelectable': False}),
        'c3': ConceptFactory(
            parent=source, mnemonic='c3', concept_class='diagnosis', datatype='N/A',
            names=[name('Gamma', 'es', preferred=True, name_type='SHORT')], extras=None),
        'D4': ConceptFactory(parent=source, mnemonic='D4', concept_class='Test', datatype='Numeric',
                             names=[name('Delta', name_type='SHORT')], extras={}),
        'E5': ConceptFactory(parent=source, mnemonic='E5', concept_class='Test', datatype='Numeric',
                             names=[name('Epsilon', name_type='SHORT')], extras={}),
    }
    ConceptDescriptionFactory(concept=concepts['D4'], type='Definition')
    concepts['B2'].parent_concepts.add(concepts['A1'])
    concepts['c3'].parent_concepts.add(concepts['B2'])
    concepts['D4'].parent_concepts.add(concepts['A1'])
    return source, concepts


class DatabaseFilterTest(OCLTestCase):
    """Reference filters under FHIR's rules, matched in the database"""

    def setUp(self):
        super().setUp()
        self.source, self.concepts = source_with_concepts()
        self.insensitive, _ = source_with_concepts(case_sensitive=False)

    @staticmethod
    def reference(filters, source, fhir_rules=True, version='HEAD', **kwargs):
        reference = CollectionReference(
            system=source.uri, version=version, created_by=source.created_by,
            filter=[{'property': prop, 'op': op, 'value': value} for prop, op, value in filters], **kwargs)
        reference.set_evaluation(ExpansionEvaluation(fhir_rules=fhir_rules))
        return reference

    def codes(self, *filters, source=None, **kwargs):
        concepts, _ = self.reference(filters, source or self.source, **kwargs).get_concepts()
        return sorted(concepts.values_list('mnemonic', flat=True))

    def test_code(self):
        self.assertEqual(self.codes(('concept', '=', 'A1')), ['A1'])
        self.assertEqual(self.codes(('code', 'in', 'A1, D4')), ['A1', 'D4'])
        self.assertEqual(self.codes(('concept', 'not-in', 'A1,D4')), ['B2', 'E5', 'c3'])
        self.assertEqual(self.codes(('code', 'regex', '[A-Z][0-9]')), ['A1', 'B2', 'D4', 'E5'])
        self.assertEqual(self.codes(('code', 'regex', '[A-Z]')), [])  # the whole code
        self.assertEqual(self.codes(('concept', '=', 'a1')), [])
        self.assertEqual(self.codes(('concept', '=', 'a1'), source=self.insensitive), ['A1'])
        self.assertEqual(self.codes(('concept', 'not-in', 'a1,C3'), source=self.insensitive), ['B2', 'D4', 'E5'])

    def test_a_code_regex_matches_the_code_as_fhir_spells_it(self):
        """OCL stores a code with reserved characters percent-encoded; a pattern is written for the code as FHIR
        spells it, as FHIR's operations answer with it"""
        stored = ('ND53.Y%26XK70', '1%2B1', 'a+b', 'B2')
        source = OrganizationSourceFactory()
        for code in stored:
            ConceptFactory(parent=source, mnemonic=code)
        self.assertEqual(self.codes(('code', 'regex', 'ND53\\.Y&XK70'), source=source), ['ND53.Y%26XK70'])
        self.assertEqual(self.codes(('concept', 'regex', '1\\+1|a\\+b'), source=source), ['1%2B1', 'a+b'])
        self.assertEqual(self.codes(('code', 'regex', '.*%.*'), source=source), [])
        self.assertEqual([fhir_spelling(code) for code in stored], [fhir_code(code) for code in stored])

    def test_every_code_op_compares_the_code_as_fhir_spells_it(self):
        """=, in, not-in and a hierarchy's root read a stored code as regex does: as FHIR spells it, decoded"""
        source = OrganizationSourceFactory()
        encoded = ConceptFactory(parent=source, mnemonic='ND53.Y%26XK70')
        ConceptFactory(parent=source, mnemonic='1%2B1')
        ConceptFactory(parent=source, mnemonic='a+b')
        ConceptFactory(parent=source, mnemonic='50%')  # not percent-encoded: FHIR spells it as it is
        ConceptFactory(parent=source, mnemonic='child').parent_concepts.add(encoded)
        for op, value, expected in (
                ('=', 'ND53.Y&XK70', ['ND53.Y%26XK70']),
                ('in', 'ND53.Y&XK70,1+1,a+b', ['1%2B1', 'ND53.Y%26XK70', 'a+b']),
                ('not-in', 'ND53.Y&XK70,1+1', ['50%', 'a+b', 'child']), ('=', '50%', ['50%']),
                ('=', 'ND53.Y%26XK70', []),
                ('not-in', 'ND53.Y%26XK70', ['1%2B1', '50%', 'ND53.Y%26XK70', 'a+b', 'child']),
                ('is-a', 'ND53.Y&XK70', ['ND53.Y%26XK70', 'child']), ('is-a', 'ND53.Y%26XK70', []),
                ('is-not-a', 'ND53.Y&XK70', ['1%2B1', '50%', 'a+b']),
        ):
            with self.subTest(op=op, value=value):
                self.assertEqual(self.codes(('concept', op, value), source=source), expected)
        insensitive = OrganizationSourceFactory(case_sensitive=False)
        ConceptFactory(parent=insensitive, mnemonic='ND53.Y%26XK70')
        ConceptFactory(parent=insensitive, mnemonic='CAF%C3%89')  # an escape outside ASCII differs by case
        self.assertEqual(self.codes(('code', '=', 'nd53.y&xk70'), source=insensitive), ['ND53.Y%26XK70'])
        self.assertEqual(self.codes(('code', 'is-a', 'nd53.y&xk70'), source=insensitive), ['ND53.Y%26XK70'])
        self.assertEqual(self.codes(('code', 'in', 'café'), source=insensitive), ['CAF%C3%89'])
        self.assertEqual(self.codes(('code', 'is-a', 'Café'), source=insensitive), ['CAF%C3%89'])
        lower = OrganizationSourceFactory()  # an import keeps a code given encoded as it is
        ConceptFactory(parent=lower, mnemonic='1%2b1')
        for op in ('=', 'is-a', 'regex'):
            self.assertEqual(self.codes(('code', op, '1+1' if op != 'regex' else '1\\+1'), source=lower), ['1%2b1'])

    def test_keyword_fields_as_the_index_matches_them(self):
        self.assertEqual(self.codes(('concept_class', '=', 'DIAGNOSIS')), ['A1', 'c3'])  # case ignored
        self.assertEqual(self.codes(('conceptClass', 'in', 'symptom,test')), ['B2', 'D4', 'E5'])
        self.assertEqual(self.codes(('datatype', 'not-in', 'numeric')), ['A1', 'B2', 'c3'])
        self.assertEqual(self.codes(('concept_class', 'regex', '[Dd]iag.*')), ['A1', 'c3'])
        self.assertEqual(self.codes(('concept_class', 'exists', 'true')), ALL_CODES)
        self.assertEqual(self.codes(('retired', '=', 'true')), ['B2'])
        self.assertEqual(self.codes(('retired', '=', 'True')), [])  # exact, as the index has it
        self.assertEqual(self.codes(('retired', 'in', 'false')), ['A1', 'D4', 'E5', 'c3'])
        self.assertEqual(self.codes(('locale', '=', 'fr')), ['A1'])
        self.assertEqual(self.codes(('locale', '=', 'FR')), [])  # exact
        self.assertEqual(self.codes(('locale', 'in', 'fr,es')), ['A1', 'c3'])
        self.assertEqual(self.codes(('locale', 'not-in', 'en')), ['c3'])
        self.assertEqual(self.codes(('locale', 'regex', 'e.')), ['A1', 'B2', 'D4', 'E5', 'c3'])
        self.assertEqual(self.codes(('name_types', '=', 'FULLY_SPECIFIED')), ['A1', 'B2'])
        self.assertEqual(self.codes(('description_types', '=', 'Definition')), ['D4'])
        self.assertEqual(self.codes(('description_types', 'exists', 'false')), ['A1', 'B2', 'E5', 'c3'])

    def test_extras_exactly(self):
        self.assertEqual(self.codes(('extras.CLASS', '=', 'chronic')), ['B2'])  # the index matched both, as words
        self.assertEqual(self.codes(('extras.CLASS', '=', 'Chronic Care')), ['A1'])
        self.assertEqual(self.codes(('extras.notSelectable', '=', 'true')), ['A1'])
        self.assertEqual(self.codes(('extras.notSelectable', 'in', 'false')), ['B2'])
        self.assertEqual(self.codes(('extras.scale', '=', '2')), ['A1'])
        self.assertEqual(self.codes(('extras.tags', '=', 'y')), ['A1'])  # any item of a list
        self.assertEqual(self.codes(('extras.parent', '=', 'P')), ['A1'])  # a Coding by its code
        self.assertEqual(self.codes(('extras.CLASS', 'not-in', 'chronic')), ['A1', 'D4', 'E5', 'c3'])
        self.assertEqual(self.codes(('extras.CLASS', 'exists', 'true')), ['A1', 'B2'])
        self.assertEqual(self.codes(('extras.CLASS', 'exists', 'false')), ['D4', 'E5', 'c3'])
        self.assertEqual(self.codes(('extras.CLASS', 'regex', 'Chron.*')), ['A1'])
        self.assertEqual(self.codes(('extras.tags', 'regex', 'x|z')), ['A1'])

    def test_display(self):
        for concept in Concept.objects.filter(id__in=[concept.id for concept in self.concepts.values()]).annotate(
                display=display_expression()):
            self.assertEqual(concept.display, concept.display_name)
        self.assertEqual(self.codes(('display', '=', 'Alpha')), ['A1'])
        self.assertEqual(self.codes(('display', 'regex', 'G.*')), ['c3'])
        self.assertEqual(self.codes(('display', 'not-in', 'Alpha,Beta')), ['D4', 'E5', 'c3'])
        self.assertEqual(self.codes(('display', 'exists', 'false')), [])

    def test_filters_and_together(self):
        self.assertEqual(self.codes(('concept_class', '=', 'diagnosis'), ('concept', 'is-a', 'B2')), ['c3'])

    def test_hierarchy(self):
        self.assertEqual(self.codes(('concept', 'is-a', 'A1')), ['A1', 'B2', 'D4', 'c3'])  # through a retired one
        self.assertEqual(self.codes(('code', 'descendent-of', 'A1')), ['B2', 'D4', 'c3'])
        self.assertEqual(self.codes(('concept', 'child-of', 'A1')), ['B2', 'D4'])
        self.assertEqual(self.codes(('concept', 'descendent-leaf', 'A1')), ['D4', 'c3'])
        self.assertEqual(self.codes(('concept', 'generalizes', 'c3')), ['A1', 'B2', 'c3'])
        self.assertEqual(self.codes(('concept', 'is-not-a', 'B2')), ['A1', 'D4', 'E5'])
        self.assertEqual(self.codes(('concept', 'is-a', 'ZZ')), [])
        self.assertEqual(self.codes(('concept', 'is-not-a', 'ZZ')), ALL_CODES)
        self.assertEqual(self.codes(('concept', 'is-a', 'b2')), [])
        self.assertEqual(self.codes(('concept', 'is-a', 'b2'), source=self.insensitive), ['B2', 'c3'])

    def test_a_hierarchy_selects_head_s_latest_versions_for_a_reference_transformed_to_them(self):
        reference = self.reference([('concept', 'is-a', 'B2')], self.source, transform='resourceversions')
        self.assertEqual(
            sorted(reference.get_concepts()[0].values_list('id', flat=True)),
            sorted(self.concepts[code].get_latest_version().id for code in ('B2', 'c3')))

    def test_a_hierarchy_past_the_limit_is_too_costly_at_request_time(self):
        def members(limit):
            with override_settings(REFERENCE_HIERARCHY_FILTER_LIMIT=limit), ExpansionEvaluation(
                    fhir_rules=True).at_request_time(seconds=30) as evaluation:
                reference = self.reference([('concept', 'is-a', 'A1')], self.source)
                reference.set_evaluation(evaluation)
                return len(reference.get_concepts()[0])

        self.assertEqual(members(4), 4)
        with self.assertRaisesMessage(EvaluationTooCostly, "'concept is-a A1' selects more than 3 concepts"):
            members(3)
        with override_settings(REFERENCE_HIERARCHY_FILTER_LIMIT=3):  # not at request time: whole
            self.assertEqual(len(self.reference([('concept', 'is-a', 'A1')], self.source).get_concepts()[0]), 4)

    def test_a_rebuild_walks_a_hierarchy_whole_whatever_the_limit(self):
        set_fhir_rules(True)
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        collection.expansion_uri = expansion.uri
        collection.save()
        CollectionReference.objects.create(
            collection=collection, system=self.source.uri, version='HEAD', created_by=collection.created_by,
            expression=f'{self.source.uri}HEAD/concepts/?concept:is-a=A1',
            filter=[{'property': 'concept', 'op': 'is-a', 'value': 'A1'}])
        with override_settings(REFERENCE_HIERARCHY_FILTER_LIMIT=1):
            expansion.seed_children(index=False, force_reevaluate=True)
        self.assertEqual(sorted(expansion.concepts.values_list('mnemonic', flat=True)), ['A1', 'B2', 'D4', 'c3'])

    def test_a_property_the_source_declares(self):
        """Read as Concept.properties reads it: its extras value, unwrapped, else, for a class, the concept's own"""
        source = OrganizationSourceFactory(properties=[{'code': 'units', 'type': 'string'}, {'code': 'CLASS'}])
        with_units = ConceptFactory(parent=source, mnemonic='mg', concept_class='Drug', extras={
            'units': {'value': 'mg', 'display': 'Milligrams'}, 'CLASS': 'Chem'})
        ConceptFactory(parent=source, mnemonic='g', concept_class='Drug', extras={'units': 'g'})
        ConceptFactory(parent=source, mnemonic='none', concept_class='Chem', extras={})

        self.assertEqual(self.codes(('units', '=', 'mg'), source=source), ['mg'])
        self.assertEqual(self.codes(('extras.units', '=', 'mg'), source=source), ['mg'])
        self.assertEqual(self.codes(('units', 'not-in', 'g'), source=source), ['mg', 'none'])
        self.assertEqual(self.codes(('units', 'exists', 'false'), source=source), ['none'])
        self.assertEqual(self.codes(('units', 'regex', 'm.'), source=source), ['mg'])
        self.assertEqual(self.codes(('CLASS', '=', 'Chem'), source=source), ['mg', 'none'])
        self.assertEqual(self.codes(('CLASS', 'not-in', 'Chem'), source=source), ['g'])
        self.assertEqual(self.codes(('CLASS', 'regex', 'D.*'), source=source), ['g'])
        self.assertEqual(self.codes(('CLASS', 'exists', 'true'), source=source), ['g', 'mg', 'none'])
        self.assertEqual(self.codes(('kind', '=', 'x'), source=source), [])  # not declared
        self.assertEqual({prop['code']: prop for prop in with_units.properties}['units']['valueString'], 'mg')

    def test_a_declared_property_named_as_an_ocl_field_is_read_as_declared(self):
        source = OrganizationSourceFactory(properties=[{'code': 'datatype'}])
        ConceptFactory(parent=source, mnemonic='own', datatype='Coded', extras={'datatype': {'value': 'string'}})
        ConceptFactory(parent=source, mnemonic='column', datatype='Coded', extras={})
        self.assertEqual(self.codes(('datatype', '=', 'string'), source=source), ['own'])
        self.assertEqual(self.codes(('datatype', '=', 'coded'), source=source), ['column'])  # as the index has it

    def test_a_property_declared_by_the_version_evaluated(self):
        """A versionless reference resolves to HEAD, which doesn't declare units; an expansion evaluates it in a
        release that does"""
        source = OrganizationSourceFactory()
        concept = ConceptFactory(parent=source, mnemonic='mg', extras={'units': 'mg'})
        release = OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=source.organization, version='v1', properties=[{'code': 'units'}])
        release.concepts.add(concept.get_latest_version())
        reference = self.reference([('units', '=', 'mg')], source)
        self.assertEqual(reference.get_concepts()[0].count(), 0)
        self.assertEqual(reference.unapplied_filters, [{'property': 'units', 'op': '='}])
        self.assertEqual(list(reference.get_concepts(release)[0]), [concept.get_latest_version()])
        reference.filter_versions = [release]
        self.assertEqual(reference.unapplied_filters, [])  # reported as applied: it applies in the release
        self.assertEqual(reference.get_concepts()[0].count(), 0)  # but HEAD, which doesn't declare it, matches none

    def test_a_filter_is_reported_unapplied_in_a_version_evaluated_that_doesn_t_declare_it(self):
        """As the filter reads it: what each version it's evaluated in declares, alone"""
        source = OrganizationSourceFactory()
        concept = ConceptFactory(parent=source, mnemonic='x', extras={'severity': 'high'})
        declares, silent = (OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=source.organization, version=version, properties=properties)
            for version, properties in (('v1', [{'code': 'severity'}]), ('v2', [])))
        for release in (declares, silent):
            release.concepts.add(concept.get_latest_version())
        reference = self.reference([('severity', '=', 'high')], source, version='v1')
        unapplied = [{'property': 'severity', 'op': '='}]
        self.assertEqual(reference.get_concepts(silent)[0].count(), 0)
        for filter_versions, expected in (([silent], unapplied), ([declares], []), ([declares, silent], unapplied)):
            reference.filter_versions = filter_versions
            self.assertEqual(reference.unapplied_filters, expected, filter_versions)
        reference = self.reference([('severity', '=', 'high')], source, version='v1', fhir_rules=False)
        reference.filter_versions = [silent]
        self.assertEqual(reference.unapplied_filters, unapplied)  # not a field OCL's own filters know

    def test_what_a_private_source_declares_is_read_again_under_each_evaluation(self):
        """A reference given another evaluation forgets the properties it read under the last: at request time each
        reads only what its caller can view then"""
        source = OrganizationSourceFactory(properties=[{'code': 'units'}], public_access=ACCESS_TYPE_NONE)
        member = UserProfileFactory()
        source.organization.members.add(member)
        reference = self.reference([('units', '=', 'mg')], source)
        for declared in ({'units'}, set()):
            with ExpansionEvaluation(fhir_rules=True, caller=member).at_request_time(seconds=30) as evaluation:
                reference.set_evaluation(evaluation)
                self.assertEqual(reference.get_declared_filter_properties([source]), declared)
            source.organization.members.remove(member)

    def test_an_invalid_filter_saved_unchecked_selects_nothing(self):
        reference = CollectionReference(
            system=self.source.uri, version='HEAD', created_by=self.source.created_by, filter=['invalid'])
        reference.set_evaluation(ExpansionEvaluation(fhir_rules=True))
        self.assertEqual(reference.get_concepts()[0].count(), 0)

    def test_an_expansion_finds_the_versions_holding_a_concept_version_under_its_own_rules(self):
        """Its rules, not the toggle's, though a pinned mapping comes first, before the concept reference is given
        them"""
        Toggle.objects.update_or_create(
            name=RESOURCE_VERSION_REPO_RESOLUTION_TOGGLE, defaults={'dev': True, 'is_active': True})
        source = OrganizationSourceFactory(case_sensitive=False)
        old = ConceptFactory(parent=source, mnemonic='ABC').get_latest_version()
        release = OrganizationSourceFactory(mnemonic=source.mnemonic, organization=source.organization, version='v1')
        release.concepts.add(old)
        old.sources.remove(source)  # only the older release holds it
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        references = [
            CollectionReference(
                system=source.uri, code='M1', resource_version='1', reference_type='mappings', collection=collection,
                expression=f'{source.uri}mappings/M1/1/', created_by=source.created_by),
            CollectionReference(
                system=source.uri, code='abc', resource_version=old.version, collection=collection,
                expression=f'{source.uri}concepts/abc/{old.version}/', created_by=source.created_by)]
        for reference in references:
            reference.save()
        expansion.add_references(
            references, index=False, evaluation=ExpansionEvaluation(fhir_rules=True), force_reevaluate=True)
        self.assertEqual(list(expansion.concepts.all()), [old])

    def test_q_is_a_search_even_where_it_s_declared(self):
        source = OrganizationSourceFactory(properties=[{'code': 'q'}])
        ConceptFactory(parent=source, mnemonic='one', extras={'q': 'abc'})
        reference = self.reference([('q', 'regex', 'a.*')], source)
        self.assertEqual(reference.get_filter_errors(), [
            "Filter op 'regex' is not supported for property 'q'. Use one of: =, in."])
        self.assertEqual(self.codes(('extras.q', 'regex', 'a.*'), source=source), ['one'])

    def test_a_declared_property_named_as_a_search_parameter_is_a_filter(self):
        source = OrganizationSourceFactory(properties=[{'code': 'page'}])
        ConceptFactory(parent=source, mnemonic='two', extras={'page': '2'})
        ConceptFactory(parent=source, mnemonic='three', extras={'page': '3'})
        self.assertEqual(self.codes(('page', '=', '2'), source=source), ['two'])
        self.assertEqual(self.codes(('page', '=', '2')), ALL_CODES)  # set aside where it isn't declared

    def test_a_private_source_s_declarations_aren_t_read_for_someone_who_can_t_view_it(self):
        source = OrganizationSourceFactory(properties=[{'code': 'units'}], public_access='None')
        reference = CollectionReference(
            system=source.uri, version='HEAD', created_by=UserProfileFactory(),
            filter=[{'property': 'units', 'op': '=', 'value': 'mg'}])
        reference.set_evaluation(ExpansionEvaluation(fhir_rules=True))
        self.assertEqual(reference.get_filter_errors(), ["Filter property 'units' is not supported."])
        reference = self.reference([('units', '=', 'mg')], source)
        self.assertEqual(reference.get_filter_errors(), [])

    def test_a_declared_display_is_read_from_its_extras_value_by_every_op(self):
        source = OrganizationSourceFactory(properties=[{'code': 'display'}])
        ConceptFactory(parent=source, mnemonic='own', names=[name('Alpha', preferred=True)], extras={'display': 'Beta'})
        self.assertEqual(self.codes(('display', '=', 'Beta'), source=source), ['own'])
        self.assertEqual(self.codes(('display', 'regex', 'B.*'), source=source), ['own'])
        self.assertEqual(self.codes(('display', 'regex', 'A.*'), source=source), [])

    def test_the_preflight_resolves_a_reference_in_its_collection(self):
        collection = OrganizationCollectionFactory()
        seen = []

        def get_filter_errors(reference):
            seen.append(reference.collection)
            return []

        with patch.object(CollectionReference, 'get_filter_errors', get_filter_errors):
            Collection.get_reference_filter_errors(
                {'expressions': [f'{self.source.uri}concepts/?concept_class=x']}, collection.created_by,
                collection=collection)
        self.assertEqual(seen, [collection])

    def test_concept_fields_of_its_own_in_the_database(self):
        self.assertEqual(self.codes(('is_latest_version', '=', 'true')), [])  # HEAD rows aren't flagged latest
        self.assertEqual(self.codes(('is_latest_version', 'in', 'false')), ALL_CODES)
        self.assertEqual(self.codes(('id_lowercase', 'in', 'a1,C3')), ['A1', 'c3'])
        username = self.concepts['A1'].updated_by.username
        self.assertEqual(len(self.codes(('updated_by', '=', username))), Concept.objects.filter(
            id__in=[concept.id for concept in self.concepts.values()], updated_by__username=username).count())

    def test_extras_values_are_matched_by_their_text(self):
        source = OrganizationSourceFactory()
        ConceptFactory(parent=source, mnemonic='two', extras={'scale': 2, 'tags': [], 'big': '1e309', 'digit': '12٣'})
        ConceptFactory(parent=source, mnemonic='half', extras={'scale': 2.5, 'tags': ['x']})
        ConceptFactory(parent=source, mnemonic='wrapped', extras={'tags': {'value': []}, 'scale': {'value': None}})
        ConceptFactory(parent=source, mnemonic='both', extras={'tags': [None], 'parent': {'code': 'P', 'value': 'Q'},
                                                                'long': '9' * 4301, 'blank': ''})
        ConceptFactory(parent=source, mnemonic='blank', extras={'blank': {'value': ''}, 'scale': 'x'})
        self.assertEqual(self.codes(('extras.scale', '=', '2'), source=source), ['two'])
        self.assertEqual(self.codes(('extras.scale', '=', '2e0'), source=source), [])
        self.assertEqual(self.codes(('extras.scale', '=', '2.0'), source=source), [])
        self.assertEqual(self.codes(('extras.scale', 'in', '2.5,3'), source=source), ['half'])
        self.assertEqual(self.codes(('extras.big', '=', '1e309'), source=source), ['two'])
        self.assertEqual(self.codes(('extras.digit', '=', '12٣'), source=source), ['two'])
        self.assertEqual(self.codes(('extras.tags', 'exists', 'true'), source=source), ['half'])  # [] is no value
        self.assertEqual(self.codes(('extras.scale', 'exists', 'false'), source=source), ['both', 'wrapped'])
        self.assertEqual(
            self.codes(('extras.tags', 'exists', 'false'), source=source), ['blank', 'both', 'two', 'wrapped'])
        for op, value, expected in (('=', 'Q', ['both']), ('=', 'P', []), ('regex', 'Q', ['both']), ('regex', 'P', [])):
            self.assertEqual(self.codes(('extras.parent', op, value), source=source), expected)  # its value, not code
        self.assertEqual(self.codes(('extras.long', '=', '9' * 4301), source=source), ['both'])
        self.assertEqual(self.codes(('extras.blank', 'exists', 'true'), source=source), [])  # '' is no value
        self.assertEqual(self.codes(('extras.blank', 'exists', 'false'), source=source), [
            'blank', 'both', 'half', 'two', 'wrapped'])

    def test_extras_are_matched_in_the_database_reading_only_what_containment_can_t_settle(self):
        """The ids of a match stay in the database: only a Coding (= and in) or a list or an object (exists) is read,
        to leave out one whose texts don't meet the op"""
        source = OrganizationSourceFactory()
        plain = ConceptFactory(parent=source, mnemonic='plain', extras={'CLASS': 'CHEM'})
        coding = ConceptFactory(parent=source, mnemonic='coding', extras={'CLASS': {'code': 'CHEM'}})
        both = ConceptFactory(parent=source, mnemonic='both', extras={'CLASS': {'code': 'CHEM', 'value': 'HEM'}})
        listed_ = ConceptFactory(parent=source, mnemonic='listed', extras={'CLASS': ['CHEM']})
        read = []
        paged = DatabaseFilter.paged

        def reading(database_filter, queryset, *fields):
            for row in paged(database_filter, queryset, *fields):
                read.append(row[0])
                yield row

        with patch.object(DatabaseFilter, 'paged', reading):
            for op, value, expected, expected_read in (
                    ('=', 'CHEM', ['coding', 'listed', 'plain'], [coding, both]),
                    ('in', 'HEM', ['both'], []),  # its value, found by containment
                    ('not-in', 'CHEM', ['both'], [coding, both]),
                    ('exists', 'true', ['both', 'coding', 'listed', 'plain'], [coding, both, listed_])):
                with self.subTest(op=op, value=value):
                    read.clear()
                    self.assertEqual(self.codes(('extras.CLASS', op, value), source=source), expected)
                    self.assertEqual(sorted(read), sorted(concept.id for concept in expected_read))
                    self.assertNotIn(plain.id, read)

    def test_each_filter_adds_its_own_conditions_to_the_query_and_no_more(self):
        """Filters on extras and the display are conditions on the concepts, not subqueries of what the filters before
        them selected, so the query grows with the number of filters, not twice over for each"""
        def query_size(count):
            filters = [*((f'extras.k{index}', '=', 'v') for index in range(count)),
                       *(('display', '=', f'd{index}') for index in range(count))]
            return len(str(self.reference(filters, self.source).get_concepts()[0].query))
        self.assertLess(query_size(6), 3 * query_size(3))

    def test_an_extras_key_that_looks_like_a_number(self):
        source = OrganizationSourceFactory()
        ConceptFactory(parent=source, mnemonic='present', extras={'123': 'yes', '7': ''})
        ConceptFactory(parent=source, mnemonic='absent', extras={})
        self.assertEqual(self.codes(('extras.123', 'exists', 'true'), source=source), ['present'])
        self.assertEqual(self.codes(('extras.123', 'exists', 'false'), source=source), ['absent'])
        self.assertEqual(self.codes(('extras.7', 'exists', 'true'), source=source), [])  # '' is no value
        self.assertEqual(self.codes(('extras.123', '=', 'yes'), source=source), ['present'])
        listed_ = ConceptFactory(parent=source, mnemonic='listed')
        Concept.objects.filter(id=listed_.id).update(extras=['123', '0'])  # not an object: no value under any key
        self.assertEqual(self.codes(('extras.123', 'exists', 'false'), source=source), ['absent', 'listed'])
        self.assertEqual(self.codes(('extras.123', 'not-in', 'yes'), source=source), ['absent', 'listed'])
        self.assertEqual(self.codes(('extras.0', 'exists', 'true'), source=source), [])  # not the list's first item
        declares = OrganizationSourceFactory(properties=[{'code': 'datatype'}])
        own = ConceptFactory(parent=declares, mnemonic='own', datatype='Text')
        Concept.objects.filter(id=own.id).update(extras=['datatype'])
        self.assertEqual(self.codes(('datatype', 'exists', 'true'), source=declares), ['own'])  # the concept's own
        self.assertEqual(self.codes(('datatype', 'exists', 'false'), source=declares), [])

    def test_descendent_leaf_through_a_cycle_back_to_the_root(self):
        source = OrganizationSourceFactory()
        top, child = ConceptFactory(parent=source, mnemonic='top'), ConceptFactory(parent=source, mnemonic='child')
        leaf = ConceptFactory(parent=source, mnemonic='leaf')
        child.parent_concepts.add(top)
        top.parent_concepts.add(child)
        leaf.parent_concepts.add(child)
        self.assertEqual(self.codes(('concept', 'descendent-leaf', 'top'), source=source), ['leaf'])
        self.assertEqual(self.codes(('concept', 'descendent-of', 'top'), source=source), ['child', 'leaf'])

    def test_a_hierarchy_in_a_release_with_a_link_to_an_older_row(self):
        """LOINC 2.81's shape: child's row links to an older row of parent, one the release doesn't hold"""
        source, release, rows = release_with_a_link_to_an_older_row()

        def ids(*filters):
            reference = self.reference(filters, source, version=release.version)
            return sorted(reference.get_concepts()[0].values_list('id', flat=True))

        self.assertEqual(ids(('concept', 'is-a', 'top')), sorted(row.id for row in rows.values()))
        self.assertEqual(ids(('concept', 'descendent-leaf', 'top')), [rows['child'].id])
        self.assertEqual(ids(('concept', 'generalizes', 'child')), sorted(row.id for row in rows.values()))
        self.assertEqual(ids(('concept', 'child-of', 'parent')), [rows['child'].id])

    def test_a_hierarchy_in_a_collection(self):
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        collection.expansion_uri = expansion.uri
        collection.save()
        expansion.concepts.add(*(self.concepts[code] for code in ('A1', 'B2', 'c3', 'E5')))
        reference = CollectionReference(
            valueset=[collection.uri], created_by=collection.created_by,
            filter=[{'property': 'concept', 'op': 'descendent-of', 'value': 'A1'}])
        reference.set_evaluation(ExpansionEvaluation(fhir_rules=True))

        self.assertEqual(sorted(reference.get_concepts()[0].values_list('mnemonic', flat=True)), ['B2', 'c3'])

    def test_what_can_t_be_applied_is_refused_and_selects_nothing(self):
        for filters, error in (
                ([('concept', 'exists', 'true')], "Filter op 'exists' is not supported for property 'concept'"),
                ([('concept_class', 'is-a', 'x')], "Filter op 'is-a' is not supported for property 'concept_class'"),
                ([('map_source', '=', 'x')], "Filter property 'map_source' is not supported."),
                ([('extras.', '=', 'x')], "Filter property 'extras.' is not supported."),
                ([('display', 'exists', 'yes')], "Filter op 'exists' for property 'display' takes true or false"),
                ([('code', 'regex', '(')], "Filter regex '(' for property 'code' can't be run"),
                ([('code', 'not-in', ' , ')], "Filter op 'not-in' for property 'code' has no value."),
                ([('q', 'not-in', 'x')], "Filter op 'not-in' is not supported for property 'q'"),
        ):
            reference = self.reference(filters, self.source)
            self.assertEqual(len(reference.get_filter_errors()), 1, filters)
            self.assertIn(error, reference.get_filter_errors()[0])
            self.assertEqual(self.codes(*filters), [], filters)
            self.assertEqual(reference.unapplied_filters, [{'property': filters[0][0], 'op': filters[0][1]}])

    def test_search_options_and_pasted_parameters_are_set_aside_with_the_search_options_toggle(self):
        with search_options_toggle(True):  # off: FilterParityTest
            self.assertEqual(
                self.codes(('concept', '=', 'A1'), ('exactMatch', '=', 'on'), ('exclude_wildcard', '=', 'true'),
                           ('page', '=', '2'), ('verbose', '=', 'true')), ['A1'])

    def test_search_options_errors_are_those_without_fhir_rules(self):
        for prop, op, value in (
                ('excludeWildcard', 'regex', 'x'), ('exclude_fuzzy', 'regex', 'x'), ('page', 'regex', 'x'),
                ('excludeWildcard', 'in', ' , '), ('ExactMatch', '=', 'true')):
            for is_on in (False, True):
                with self.subTest(prop=prop, op=op, is_on=is_on), search_options_toggle(is_on):
                    errors = self.reference([(prop, op, value)], self.source, fhir_rules=False).get_filter_errors()
                    reference = self.reference([(prop, op, value)], self.source)
                    self.assertEqual(reference.get_filter_errors(), [' '.join(errors)] if errors else [])
                    if errors:
                        self.assertEqual(reference.get_concepts()[0].count(), 0)

    def test_switched_off_every_new_op_is_refused_as_before(self):
        for op, value in (('not-in', 'x'), ('exists', 'true'), ('regex', 'x.*'), *(
                (hierarchy_op, 'A1') for hierarchy_op in HIERARCHY_OPS)):
            reference = self.reference([('concept_class', op, value)], self.source, fhir_rules=False)
            self.assertEqual(reference.get_filter_errors(), [
                f"Filter op '{op}' is not supported for property 'concept_class'. Use one of: =, in."])
            self.assertEqual(reference.unapplied_filters, [{'property': 'concept_class', 'op': op}])
            self.assertEqual(reference.get_concepts()[0].count(), 0)

    def test_switched_off_nothing_changes(self):
        reference = self.reference(
            [('concept', 'is-a', 'A1'), ('concept_class', 'not-in', 'x'), ('extras.CLASS', 'regex', 'x')],
            self.source, fhir_rules=False)
        self.assertEqual(reference.get_filter_errors(), [
            "Filter property 'concept' is not supported.",
            "Filter op 'is-a' is not supported for property 'concept'. Use one of: =, in.",
            "Filter op 'not-in' is not supported for property 'concept_class'. Use one of: =, in.",
            "Filter op 'regex' is not supported for property 'extras.CLASS'. Use one of: =, in.",
        ])
        self.assertEqual(reference.get_concepts()[0].count(), 0)

    def test_a_release_that_says_nothing_of_case_is_as_its_head(self):
        source = OrganizationSourceFactory(case_sensitive=False)
        concept = ConceptFactory(parent=source, mnemonic='ABC')
        release = OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=source.organization, version='v1', case_sensitive=None)
        release.concepts.add(concept.get_latest_version())
        reference = self.reference([('concept', '=', 'abc')], source, version='v1')
        self.assertEqual(reference.get_concepts()[0].count(), 1)
        type(source).objects.filter(id=source.id).update(case_sensitive=True)
        self.assertEqual(self.reference([('concept', '=', 'abc')], source, version='v1').get_concepts()[0].count(), 0)

    def test_a_code_reference_ignores_case_in_a_source_that_isn_t_case_sensitive(self):
        def codes(source, code, fhir_rules=True):
            reference = CollectionReference(system=source.uri, version='HEAD', code=code, created_by=source.created_by)
            reference.set_evaluation(ExpansionEvaluation(fhir_rules=fhir_rules))
            return list(reference.get_concepts()[0].values_list('mnemonic', flat=True))

        self.assertEqual(codes(self.insensitive, 'b2'), ['B2'])
        self.assertEqual(codes(self.insensitive, 'b2', fhir_rules=False), [])
        self.assertEqual(codes(self.source, 'b2'), [])
        concept_version = self.insensitive.concepts.get(mnemonic='B2', id=F('versioned_object_id')).get_latest_version()
        reference = CollectionReference(
            system=self.insensitive.uri, version='HEAD', code='b2', resource_version=concept_version.version,
            created_by=self.insensitive.created_by)
        reference.set_evaluation(ExpansionEvaluation(fhir_rules=True))
        self.assertEqual(list(reference.get_concepts()[0]), [concept_version])

    def test_the_versions_holding_a_concept_version_are_found_ignoring_case_too(self):
        source = OrganizationSourceFactory(case_sensitive=False)
        concept = ConceptFactory(parent=source, mnemonic='ABC')
        old = concept.get_latest_version()
        release = OrganizationSourceFactory(mnemonic=source.mnemonic, organization=source.organization, version='v1')
        release.concepts.add(old)
        references = [CollectionReference(
            system=source.uri, code=code, resource_version=old.version, created_by=source.created_by)
            for code in ('abc', 'ABC')]
        for reference in references:
            reference.expression = reference.build_expression()
            reference.set_evaluation(ExpansionEvaluation(fhir_rules=True))
            self.assertIn(release, list(reference.get_repo_versions_with_resource_version(source)))
        mapping_reference = CollectionReference(
            system=source.uri, code='M1', resource_version='1', reference_type='mappings',
            expression=f'{source.uri}mappings/M1/1/', created_by=source.created_by)
        mapping_reference.set_evaluation(ExpansionEvaluation(fhir_rules=True))
        holders = CollectionReference.get_repo_versions_holding_resource_versions(
            [mapping_reference, *references], source)  # a mapping first changes nothing for the concepts
        for reference in references:
            self.assertIn(release, holders[reference.resource_version_key])
        for fhir_rules, expected in ((True, True), (False, False)):  # the expansion's own rules, when it says
            holders = CollectionReference.get_repo_versions_holding_resource_versions(
                references, source, fhir_rules=fhir_rules)
            self.assertEqual(release in holders.get(references[0].resource_version_key, []), expected)
        references[0].set_evaluation(ExpansionEvaluation(fhir_rules=False))
        self.assertEqual(list(references[0].get_repo_versions_with_resource_version(source)), [])

    def test_the_batched_lookup_folds_case_as_the_one_per_reference_does(self):
        # the long s upper-cases to S in PostgreSQL, as iexact compares, but Python lower-cases it to itself
        source = OrganizationSourceFactory(case_sensitive=False)
        old = ConceptFactory(parent=source, mnemonic='s').get_latest_version()
        release = OrganizationSourceFactory(mnemonic=source.mnemonic, organization=source.organization, version='v1')
        release.concepts.add(old)
        reference = CollectionReference(
            system=source.uri, code='ſ', resource_version=old.version, created_by=source.created_by)
        reference.expression = reference.build_expression()
        reference.set_evaluation(ExpansionEvaluation(fhir_rules=True))

        one = list(reference.get_repo_versions_with_resource_version(source))
        batched = CollectionReference.get_repo_versions_holding_resource_versions([reference], source)

        self.assertIn(release, one)
        self.assertEqual(batched.get(reference.resource_version_key, []), one)

    def test_an_expansion_s_code_references_ignore_case_in_a_source_that_isn_t_case_sensitive(self):
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        references = [
            CollectionReference(
                system=source.uri, version='HEAD', code=code, collection=collection, created_by=source.created_by)
            for source, code in ((self.insensitive, 'b2'), (self.insensitive, 'E5'), (self.source, 'd4'))]
        for reference in references:
            reference.save()
        expansion.add_references(
            references, index=False, evaluation=ExpansionEvaluation(fhir_rules=True), force_reevaluate=True)
        self.assertEqual(sorted(expansion.concepts.values_list('mnemonic', flat=True)), ['B2', 'E5'])


class FilterExpressionTest(OCLTestCase):
    def test_an_expression_records_an_op_other_than_equal_and_in_under_fhir_rules(self):
        source = OrganizationSourceFactory()

        def expression(op, value, fhir_rules):
            reference = CollectionReference(
                system=source.uri, version='HEAD', filter=[{'property': 'concept_class', 'op': op, 'value': value}])
            reference.set_evaluation(ExpansionEvaluation(fhir_rules=fhir_rules))
            return reference.build_expression()

        self.assertEqual(expression('=', 'A', True), f'{source.uri}HEAD/concepts/?concept_class=A')
        self.assertEqual(expression('not-in', 'A,B', True), f'{source.uri}HEAD/concepts/?concept_class:not-in=A,B')
        self.assertEqual(
            expression('regex', 'A&B=+', True), f'{source.uri}HEAD/concepts/?concept_class:regex=A%26B%3D%2B')
        self.assertEqual(expression('not-in', 'A,B', False), f'{source.uri}HEAD/concepts/?concept_class=A,B')

    def test_the_parser_reads_the_op_back_under_fhir_rules(self):
        def parsed(expression):
            parser = CollectionReferenceExpressionStringParser(expression)
            parser.parse()
            return parser.filter

        expression = '/orgs/MyOrg/sources/MySource/concepts/?concept_class:not-in=A,B&code:regex=A%26B&q=x'
        self.assertEqual(parsed(expression), [
            {'op': '=', 'property': 'concept_class:not-in', 'value': 'A,B'},
            {'op': '=', 'property': 'code:regex', 'value': 'A&B'},
            {'op': '=', 'property': 'q', 'value': 'x'}])
        set_fhir_rules(True)
        self.assertEqual(parsed(expression), [
            {'op': 'not-in', 'property': 'concept_class', 'value': 'A,B'},
            {'op': 'regex', 'property': 'code', 'value': 'A&B'},
            {'op': '=', 'property': 'q', 'value': 'x'}])

    def test_clauses_on_one_property_round_trip_under_fhir_rules(self):
        source = OrganizationSourceFactory()
        set_fhir_rules(True)
        for clauses in (
                [('concept', 'is-a', 'A'), ('concept', 'is-a', 'B')],
                [('concept_class', '=', 'A'), ('concept_class', '=', 'B')],
                [('concept_class', '=', 'A, B'), ('concept_class', 'in', 'C,D')],
                [('concept_class', 'in', 'A,B'), ('datatype', '=', 'x'), ('q', '=', 'y')],
                [('extras.label:regex', '=', 'x')], [('extras.label', 'regex', 'x')],
                [('extras.label:eq', 'in', 'x,y')], [('extras.R&D', 'in', 'A,B'), ('extras.a=b', '=', 'c')],
        ):
            filters = [{'property': prop, 'op': op, 'value': value} for prop, op, value in clauses]
            expression = CollectionReference(system=source.uri, version='HEAD', filter=filters).build_expression()
            parser = CollectionReferenceExpressionStringParser(expression)
            parser.parse()
            self.assertEqual(parser.filter, filters, expression)
        self.assertNotEqual(
            CollectionReference(system=source.uri, version='HEAD', filter=[
                {'property': 'p', 'op': '=', 'value': 'A'}, {'property': 'p', 'op': '=', 'value': 'B'}]
            ).build_expression(),
            CollectionReference(system=source.uri, version='HEAD', filter=[
                {'property': 'p', 'op': 'in', 'value': 'A,B'}]).build_expression())

    def test_a_supplied_expression_follows_its_structured_filter_under_fhir_rules(self):
        source = OrganizationSourceFactory()
        set_fhir_rules(True)
        copied = f'{source.uri}HEAD/concepts/?concept_class=Test'
        for op, expression in (('=', copied), ('not-in', f'{source.uri}HEAD/concepts/?concept_class:not-in=Test')):
            reference = CollectionReference(expression=copied, system=source.uri, version='HEAD', filter=[
                {'property': 'concept_class', 'op': op, 'value': 'Test'}])
            self.assertEqual(reference.build_expression(), expression)
        self.assertEqual(CollectionReference(
            expression=f'{source.uri}HEAD/concepts/?concept_class=A&concept_class=B&page=2', system=source.uri,
            version='HEAD', filter=[{'property': 'concept_class', 'op': 'in', 'value': 'A, B'},
                                    {'property': 'page', 'op': '=', 'value': '2'}]).build_expression(),
            f'{source.uri}HEAD/concepts/?concept_class=A&concept_class=B&page=2')  # its own, kept as written
        self.assertEqual(CollectionReference(
            expression=f'{source.uri}HEAD/concepts/?extras.R%26D=A&extras.R%26D=B', system=source.uri, version='HEAD',
            filter=[{'property': 'extras.R&D', 'op': 'in', 'value': 'B,A'}]).build_expression(),
            f'{source.uri}HEAD/concepts/?extras.R%26D=A&extras.R%26D=B')  # a list's values in any order
        self.assertEqual(CollectionReference(
            expression=copied, system=source.uri, version='HEAD', filter=['invalid']).build_expression(), copied)

    def test_two_references_differing_only_in_their_op_are_two_expressions_under_fhir_rules(self):
        source, _ = source_with_concepts()

        def add(fhir_rules):
            set_fhir_rules(fhir_rules)
            collection = OrganizationCollectionFactory()
            references = [
                CollectionReference(system=source.uri, version='HEAD', filter=[
                    {'property': 'concept_class', 'op': op, 'value': 'Test'}]) for op in ('=', 'not-in')]
            added, errors = collection.add_references(references, collection.created_by)
            self.assertEqual(errors, {})
            return sorted(reference.expression for reference in added)

        self.assertEqual(add(True), [
            f'{source.uri}HEAD/concepts/?concept_class:not-in=Test', f'{source.uri}HEAD/concepts/?concept_class=Test'])
        self.assertEqual(add(False), [f'{source.uri}HEAD/concepts/?concept_class=Test'])  # as before: one


class RegexTest(OCLTestCase):
    def test_compile_regex(self):
        self.assertTrue(compile_regex('a|b').fullmatch('b'))
        self.assertFalse(compile_regex('a').fullmatch('ab'))
        with self.assertRaises(FilterRegexError):
            compile_regex('(')
        with self.assertRaises(FilterRegexError):
            compile_regex('(a)\\1')  # a backreference: RE2 has none

    def test_value_texts(self):
        self.assertEqual(
            value_texts([True, 1.0, 2.5, 'a', {'code': 'c'}, {'x': 1}, None]), ['true', '1', '2.5', 'a', 'c'])


@tag('es')
class FilterParityTest(OCLTestCase):
    """With FHIR's rules, OCL's keyword fields match in the database as they matched through the index"""

    def test_keyword_fields_select_what_the_index_selected(self):
        source, concepts = source_with_concepts()
        ConceptDocument().update(list(concepts.values()))
        for filters in (
                [('concept_class', '=', 'diagnosis')], [('concept_class', '=', 'DIAGNOSIS')],
                [('conceptClass', 'in', 'Symptom,test')], [('datatype', '=', 'numeric')],
                [('retired', '=', 'true')], [('retired', '=', 'false')], [('retired', '=', 'True')],
                [('locale', '=', 'fr')], [('locale', '=', 'FR')], [('locale', 'in', 'es,fr')],
                [('name_types', '=', 'SHORT')], [('description_types', '=', 'Definition')],
                [('concept_class', '=', 'Test'), ('locale', '=', 'en')], [('is_latest_version', '=', 'true')],
                [('id_lowercase', '=', 'a1')], [('id_lowercase', 'in', 'B2,c3')],
                [('q', '=', 'Alpha')], [('q', '=', 'Alpha'), ('concept_class', '=', 'diagnosis')],
        ):
            members = {}
            for fhir_rules in (False, True):
                reference = DatabaseFilterTest.reference(filters, source, fhir_rules=fhir_rules)
                members[fhir_rules] = sorted(reference.get_concepts()[0].values_list('mnemonic', flat=True))
            self.assertEqual(members[True], members[False], filters)

    def test_search_options_follow_the_search_options_toggle_as_without_fhir_rules(self):
        source, concepts = source_with_concepts()
        ConceptDocument().update(list(concepts.values()))
        options = [('excludeWildcard', '=', 'true'), ('excludeFuzzy', '=', 'true'), ('includeSearchMeta', '=', 'true')]
        snake_options = [('exclude_wildcard', '=', 'true'), ('exclude_fuzzy', '=', 'true'),
                         ('include_search_meta', '=', 'true')]
        for filters, expected_off, expected_on in (
                (options, [], ALL_CODES), (snake_options, [], ALL_CODES), ([('exactMatch', '=', 'on')], [], ALL_CODES),
                ([('exact_match', '=', 'on')], ALL_CODES, ALL_CODES),
                ([('verbose', '=', 'true')], ALL_CODES, ALL_CODES),
                ([('page', '=', '2')], ALL_CODES, ALL_CODES), ([('ExactMatch', '=', 'true')], ALL_CODES, []),
                ([('retired', '=', 'false'), *options], [], ['A1', 'D4', 'E5', 'c3']),
                ([('q', '=', 'Alpha'), *options], [], ['A1']), ([('q', '=', 'Alpha'), *snake_options], [], ['A1']),
                ([('q', '=', 'Alpha'), ('verbose', '=', 'true')], ['A1'], ['A1']),
                ([('q', '=', '1'), ('excludeWildcard', '=', 'false')], [], ['A1']),
                ([('q', '=', 'Alpah'), ('exclude_fuzzy', '=', 'false')], [], ['A1']),
                ([('q', '=', ' "Alpha" '), ('includeSearchMeta', '=', 'true')], [], ['A1']),
        ):
            for is_on, expected in ((False, expected_off), (True, expected_on)):
                for fhir_rules in (False, True):
                    with self.subTest(filters=filters, is_on=is_on, fhir_rules=fhir_rules), search_options_toggle(
                            is_on):
                        reference = DatabaseFilterTest.reference(filters, source, fhir_rules=fhir_rules)
                        self.assertEqual(
                            sorted(reference.get_concepts()[0].values_list('mnemonic', flat=True)), expected)
        with search_options_toggle(False):  # fields the index doesn't have, beside one matched in the database
            reference = DatabaseFilterTest.reference(
                [('concept', '=', 'A1'), ('exactMatch', '=', 'on'), ('exclude_wildcard', '=', 'true')], source)
            self.assertEqual(reference.get_concepts()[0].count(), 0)

    def test_a_search_option_whose_field_a_source_declares_is_still_an_option(self):
        """excludeWildcard is matched as the field exclude_wildcard without the toggle, through the index, though the
        source declares a property named so"""
        source = OrganizationSourceFactory(properties=[{'code': 'exclude_wildcard'}])
        concept = ConceptFactory(parent=source, mnemonic='x', extras={'exclude_wildcard': 'true'})
        ConceptDocument().update([concept])
        with search_options_toggle(False):
            for fhir_rules in (False, True):
                reference = DatabaseFilterTest.reference(
                    [('excludeWildcard', '=', 'true')], source, fhir_rules=fhir_rules)
                self.assertEqual(reference.get_concepts()[0].count(), 0, fhir_rules)
            reference = DatabaseFilterTest.reference([('exclude_wildcard', '=', 'true')], source)
            self.assertEqual(reference.get_concepts()[0].count(), 1)  # named as declared, it's the declared one

    def test_a_declared_q_is_a_text_search(self):
        source = OrganizationSourceFactory(properties=[{'code': 'q'}])
        alpha = ConceptFactory(parent=source, mnemonic='alpha', names=[name('Alpha')], extras={'q': 'x'})
        other = ConceptFactory(parent=source, mnemonic='other', names=[name('Other')], extras={'q': 'Alpha'})
        ConceptDocument().update([alpha, other])
        for fhir_rules in (False, True):
            reference = DatabaseFilterTest.reference([('q', '=', 'Alpha')], source, fhir_rules=fhir_rules)
            self.assertEqual(list(reference.get_concepts()[0].values_list('mnemonic', flat=True)), ['alpha'])

    def test_a_dry_run_rebuild_changes_only_the_extras_word_match(self):
        """A collection with references filtered as production's are, rebuilt with FHIR's rules off and on, and
        rebuilt off against what's stored"""
        source, concepts = source_with_concepts()
        ConceptDocument().update(list(concepts.values()))
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        collection.expansion_uri = expansion.uri
        collection.save()
        collection.add_expressions({'expressions': [
            f'{source.uri}HEAD/concepts/?retired=true',
            f'{source.uri}HEAD/concepts/?locale=es',
            f'{source.uri}HEAD/concepts/?map_source=x',
            f'{source.uri}HEAD/concepts/?extras.CLASS=chronic',
        ]}, collection.created_by)
        expansion = Collection.objects.get(id=collection.id).expansion
        self.assertEqual(sorted(expansion.concepts.values_list('mnemonic', flat=True)), ['A1', 'B2', 'c3'])

        report = ExpansionDryRun([EXPANSION_FHIR_RULES_TOGGLE], base_env='development').rebuild(expansion)

        # A1's CLASS is "Chronic Care": the index matched the word, the database matches the whole value
        self.assertEqual(report['concepts'], {'added': 0, 'removed': 1, 'changed': 0})
        self.assertEqual(list(report['references']), [f'{source.uri}HEAD/concepts/?extras.CLASS=chronic'])
        self.assertEqual(report['references'][f'{source.uri}HEAD/concepts/?extras.CLASS=chronic'][0]['before'],
                         concepts['A1'].uri)
        report = ExpansionDryRun([EXPANSION_FHIR_RULES_TOGGLE], base_env='development').rebuild_against_stored(
            expansion)
        self.assertEqual(report['concepts'], {'added': 0, 'removed': 0, 'changed': 0})


@tag('es')
class SwitchReadTest(OCLTestCase):
    """With FHIR's rules off, OCL's toggle for them is read once a build or a request, not once a reference"""

    @staticmethod
    def switch_reads(action):
        reads = []
        read = Toggle.get
        with patch.object(Toggle, 'get', side_effect=lambda name: reads.append(name) or read(name)):
            action()
        return reads.count(EXPANSION_FHIR_RULES_TOGGLE)

    def test_a_build_and_adding_references_read_the_switch_as_often_for_one_reference_as_for_many(self):
        source, concepts = source_with_concepts()
        ConceptDocument().update(list(concepts.values()))
        expressions = [
            f'{source.uri}concepts/A1/', f'{source.uri}concepts/D4/', f'{source.uri}concepts/?conceptClass=Test',
            f'{source.uri}concepts/?retired=false']

        def reads(expressions_added):
            """(the switch's reads adding the references, rebuilding the expansion from them)"""
            collection = OrganizationCollectionFactory()
            expansion = ExpansionFactory(collection_version=collection)
            collection.expansion_uri = expansion.uri
            collection.save()
            added = self.switch_reads(lambda: collection.add_expressions(
                {'expressions': expressions_added}, collection.created_by, cascade='sourcetoconcepts'))
            references = list(CollectionReference.objects.filter(collection=collection))
            self.assertEqual(len(references), len(expressions_added))
            expansion = Collection.objects.get(id=collection.id).expansion
            return added, self.switch_reads(lambda: expansion.add_references(references, force_reevaluate=True))

        self.assertEqual(reads(expressions[:1]), reads(expressions))
        self.assertEqual(reads(expressions[:1])[1], 1)
