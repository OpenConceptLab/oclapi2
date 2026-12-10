"""
Tests for code system supplements in OCL's model (core.sources.supplements): finding a code system version's
supplements (OpenConceptLab/ocl_issues#3033 D1), the versions a supplement applies to (D2), which supplements an
evaluation applies (named, declared by a collection version (D10), and by default), what a caller can't see (D9), the
one merged view of a concept (D5), and what an expansion records. Under OCL's own rules nothing of it applies.
"""
from django.core.exceptions import ValidationError
from django.db import connection
from django.utils import timezone

from core.collections.constants import EXPANSION_FHIR_RULES_TOGGLE
from core.collections.evaluation import ExpansionEvaluation
from core.collections.models import Collection, Expansion, CollectionReference
from core.collections.tests.factories import OrganizationCollectionFactory, ExpansionFactory
from core.common.constants import ACCESS_TYPE_NONE
from core.common.tests import OCLTestCase
from core.concepts.constants import ANY_LANGUAGE, BASIC_NAMES_CANNOT_BE_EMPTY, ALLOWS_ANY_LANGUAGE
from core.concepts.models import Concept
from core.concepts.serializers import LocalizedNameSerializer, LocalizedDescriptionSerializer
from core.concepts.tests.factories import ConceptFactory, ConceptNameFactory, ConceptDescriptionFactory
from core.concepts.validators import BasicConceptValidator
from core.sources.constants import CONTENT_TYPE_SUPPLEMENT
from core.sources.models import Source
from core.sources.supplements import applies_to, find_supplements, merge, SupplementNotFound, SupplementUse, \
    NAMED, DECLARED, DEFAULT
from core.sources.tests.factories import OrganizationSourceFactory
from core.toggles.models import Toggle
from core.url_registry.constants import URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE
from core.url_registry.factories import OrganizationURLRegistryFactory
from core.users.tests.factories import UserProfileFactory

BASE = 'http://example.org/cs/base'
DE = 'http://example.org/cs/base-de'
NL = 'http://example.org/cs/base-nl'


def set_toggle(name, value):
    Toggle.objects.update_or_create(name=name, defaults={'dev': value, 'is_active': True})


class DeclaredSupplementsTest(OCLTestCase):
    def test_a_new_collection_version_declares_what_its_head_declares(self):
        head = OrganizationCollectionFactory(declared_supplements=[f'{DE}|1.0.0'])
        version = Collection(mnemonic=head.mnemonic, version='v1')
        version.update_version_data(head)
        self.assertEqual(version.declared_supplements, [f'{DE}|1.0.0'])

    def test_a_collection_declares_none_and_an_expansion_used_none_by_default(self):
        collection = OrganizationCollectionFactory()
        self.assertEqual(collection.declared_supplements, [])
        self.assertEqual(Expansion(collection_version=collection).supplements_used, [])


class SupplementsTestMixin:
    """A code system with releases 1.0.0 and 2.0.0 (codes c1, c2), and supplements to it"""

    def setUp(self):
        super().setUp()
        set_toggle(URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE, False)
        Toggle.objects.filter(name=EXPANSION_FHIR_RULES_TOGGLE).delete()
        self.base = OrganizationSourceFactory(canonical_url=BASE)
        self.codes = {code: ConceptFactory(parent=self.base, mnemonic=code, names=[ConceptNameFactory.build(
            name=f'Code {code}', locale='en', locale_preferred=True)]) for code in ('c1', 'c2')}
        self.v1 = self.release(self.base, '1.0.0', *self.codes.values())
        self.v2 = self.release(self.base, '2.0.0', *self.codes.values())

    @staticmethod
    def release(head, version, *concepts, **kwargs):
        release = OrganizationSourceFactory(**{
            'mnemonic': head.mnemonic, 'organization': head.organization, 'version': version, 'released': True,
            'canonical_url': head.canonical_url, 'content_type': head.content_type, 'supplements': head.supplements,
            'supplement_global': head.supplement_global, 'public_access': head.public_access, **kwargs})
        for concept in concepts:
            concept.get_latest_version().sources.add(release)
        return release

    def supplement(self, url, supplements=BASE, version='1.0.0', concepts=None, **kwargs):
        """A supplement source and its release `version`, with concepts {code: (names, extras)}"""
        head = OrganizationSourceFactory(
            canonical_url=url, content_type=CONTENT_TYPE_SUPPLEMENT, supplements=supplements, **kwargs)
        rows = [ConceptFactory(parent=head, mnemonic=code, concept_class='', datatype='', extras=extras or {},
                               names=names or []) for code, (names, extras) in (concepts or {}).items()]
        return self.release(head, version, *rows)


class AppliesToTest(SupplementsTestMixin, OCLTestCase):
    def test_an_unpinned_supplement_applies_to_every_version(self):
        supplement = self.supplement(DE, supplements=BASE)
        self.assertTrue(applies_to(supplement, self.v1))
        self.assertTrue(applies_to(supplement, self.v2))
        self.assertTrue(applies_to(supplement, self.base))

    def test_a_pinned_supplement_applies_to_the_version_it_names_only(self):
        supplement = self.supplement(DE, supplements=f'{BASE}|1.0.0')
        self.assertTrue(applies_to(supplement, self.v1))
        self.assertFalse(applies_to(supplement, self.v2))
        self.assertFalse(applies_to(supplement, self.base))  # never HEAD

    def test_a_pin_never_names_head(self):
        self.assertFalse(applies_to(self.supplement(DE, supplements=f'{BASE}|HEAD'), self.base))

    def test_a_wildcard_pin_applies_to_the_versions_it_matches(self):
        supplement = self.supplement(DE, supplements=f'{BASE}|1.x')
        self.assertTrue(applies_to(supplement, self.v1))
        self.assertFalse(applies_to(supplement, self.v2))

    def test_a_release_with_no_canonical_url_of_its_own_is_its_repositorys(self):
        release = self.release(self.base, '3.0.0')
        Source.objects.filter(id=release.id).update(canonical_url=None)
        release = Source.objects.get(id=release.id)
        supplement = self.supplement(DE, supplements=f'{BASE}|3.0.0')
        self.assertTrue(applies_to(supplement, release))
        self.assertEqual({source.id for source in find_supplements(release)}, {supplement.id, supplement.head.id})

    def test_a_supplement_applies_only_to_the_code_system_it_names(self):
        other = OrganizationSourceFactory(canonical_url='http://example.org/cs/other', version='1.0.0')
        self.assertFalse(applies_to(self.supplement(DE, supplements=BASE), other))

    def test_a_source_that_isnt_a_supplement_applies_to_nothing(self):
        source = OrganizationSourceFactory(canonical_url=DE, supplements=BASE)
        self.assertFalse(applies_to(source, self.v1))


class FindSupplementsTest(SupplementsTestMixin, OCLTestCase):
    def test_finds_the_supplement_versions_that_apply_to_a_version_by_its_canonical_url(self):
        de = self.supplement(DE, supplements=f'{BASE}|1.0.0')
        nl = self.supplement(NL, supplements=BASE)
        self.supplement('http://example.org/cs/other-de', supplements='http://example.org/cs/other')
        OrganizationSourceFactory(canonical_url='http://example.org/cs/not', supplements=BASE)  # not a supplement

        self.assertEqual({source.id for source in find_supplements(self.v1)}, {de.id, de.head.id, nl.id, nl.head.id})
        self.assertEqual({source.id for source in find_supplements(self.v2)}, {nl.id, nl.head.id})

    def test_its_query_reads_the_index_on_the_code_system_supplemented(self):
        with connection.cursor() as cursor:
            cursor.execute('SET LOCAL enable_seqscan = off')
            query, params = Source.objects.annotate(base_url=Source.supplements_base_expression()).filter(
                content_type=CONTENT_TYPE_SUPPLEMENT, base_url=BASE).query.sql_with_params()
            cursor.execute(f'EXPLAIN {query}', params)
            plan = '\n'.join(row[0] for row in cursor.fetchall())
        self.assertIn('source_supplements_base', plan)


class SupplementsForTest(SupplementsTestMixin, OCLTestCase):
    def setUp(self):
        super().setUp()
        self.collection = OrganizationCollectionFactory(organization=self.base.organization)

    def test_under_ocls_own_rules_none_apply_and_none_is_missing(self):
        self.supplement(DE)
        self.collection.declared_supplements = [DE, NL]
        for evaluation in (ExpansionEvaluation(fhir_rules=False, supplements=[DE]),
                           ExpansionEvaluation(supplements=[DE])):
            self.assertEqual(evaluation.supplements_for(self.v1, self.collection), [])
            evaluation.require_applied([self.v1], self.collection)

    def test_a_named_supplement_applies(self):
        de = self.supplement(DE)
        uses = ExpansionEvaluation(fhir_rules=True, supplements=[DE]).supplements_for(self.v1)
        self.assertEqual([(use.version.id, use.how) for use in uses], [(de.id, NAMED)])

    def test_a_supplement_a_collection_version_declares_applies(self):
        de = self.supplement(DE)
        self.collection.declared_supplements = [f'{DE}|1.0.0']
        uses = ExpansionEvaluation(fhir_rules=True).supplements_for(self.v1, self.collection)
        self.assertEqual([(use.version.id, use.how) for use in uses], [(de.id, DECLARED)])

    def test_a_supplement_neither_named_nor_declared_doesnt_apply_even_when_global(self):
        self.supplement(DE, supplement_global=True)
        self.assertEqual(ExpansionEvaluation(fhir_rules=True).supplements_for(self.v1, self.collection), [])

    def test_a_named_supplement_that_cant_be_found_is_left_out_and_not_found(self):
        evaluation = ExpansionEvaluation(fhir_rules=True, supplements=[f'{DE}|9.9.9'])
        self.assertEqual(evaluation.supplements_for(self.v1), [])
        with self.assertRaises(SupplementNotFound) as raised:
            evaluation.require_applied([self.v1])
        self.assertEqual(raised.exception.url, f'{DE}|9.9.9')

    def test_a_named_source_that_isnt_a_supplement_is_not_found(self):
        OrganizationSourceFactory(canonical_url=DE, version='1.0.0', released=True)
        evaluation = ExpansionEvaluation(fhir_rules=True, supplements=[f'{DE}|1.0.0'])
        self.assertEqual(evaluation.supplements_for(self.v1), [])
        with self.assertRaises(SupplementNotFound):
            evaluation.require_applied([self.v1])

    def test_a_named_supplement_the_caller_cant_see_is_not_found_as_an_unknown_one_is(self):
        self.supplement(DE, public_access=ACCESS_TYPE_NONE)
        self.assertEqual(ExpansionEvaluation(fhir_rules=True, supplements=[DE]).supplements_for(self.v1), [])
        with self.assertRaises(SupplementNotFound) as hidden:
            ExpansionEvaluation(fhir_rules=True, supplements=[DE]).require_applied([self.v1])
        with self.assertRaises(SupplementNotFound) as unknown:
            ExpansionEvaluation(fhir_rules=True, supplements=[NL]).require_applied([self.v1])
        self.assertEqual(str(hidden.exception).replace(DE, NL), str(unknown.exception))

    def test_a_supplement_applied_only_by_default_that_the_caller_cant_see_is_left_out_silently(self):
        hidden = self.supplement(DE, public_access=ACCESS_TYPE_NONE, supplement_global=True)
        shown = self.supplement(NL, supplement_global=True)

        class ByDefault(ExpansionEvaluation):
            has_default_supplements = True

            def default_supplements(self, base):
                return [hidden, shown]
        evaluation = ByDefault(fhir_rules=True)
        self.assertEqual([(use.version.id, use.how) for use in evaluation.supplements_for(self.v1)],
                         [(shown.id, DEFAULT)])
        evaluation.require_applied([self.v1])

    def test_its_member_sees_a_private_supplement(self):
        de = self.supplement(DE, public_access=ACCESS_TYPE_NONE)
        member = UserProfileFactory()
        de.organization.members.add(member)
        uses = ExpansionEvaluation(fhir_rules=True, supplements=[DE], caller=member).supplements_for(self.v1)
        self.assertEqual([use.version.id for use in uses], [de.id])

    def test_a_supplement_is_chosen_again_for_each_request(self):
        de = self.supplement(DE, public_access=ACCESS_TYPE_NONE)
        member = UserProfileFactory()
        de.organization.members.add(member)
        evaluation = ExpansionEvaluation(fhir_rules=True, supplements=[DE], caller=member)
        with evaluation.at_request_time(30):
            self.assertEqual([use.version.id for use in evaluation.supplements_for(self.v1)], [de.id])
        de.organization.members.remove(member)
        with evaluation.at_request_time(30):
            self.assertEqual(evaluation.supplements_for(self.v1), [])
            with self.assertRaises(SupplementNotFound):
                evaluation.require_applied([self.v1])

    def test_a_declared_supplement_reads_as_the_collections_creator_sees_it(self):
        de = self.supplement(DE, public_access=ACCESS_TYPE_NONE)
        de.organization.members.add(self.collection.created_by)
        self.collection.declared_supplements = [DE]
        uses = ExpansionEvaluation(fhir_rules=True).supplements_for(self.v1, self.collection)
        self.assertEqual([use.version.id for use in uses], [de.id])

    def test_a_pinned_supplement_doesnt_apply_to_another_version(self):
        self.supplement(DE, supplements=f'{BASE}|1.0.0')
        evaluation = ExpansionEvaluation(fhir_rules=True, supplements=[DE])
        self.assertEqual(len(evaluation.supplements_for(self.v1)), 1)
        self.assertEqual(evaluation.supplements_for(self.v2), [])

    def test_a_named_supplement_that_applies_to_none_of_the_versions_used_is_not_found(self):
        self.supplement(DE, supplements=f'{BASE}|1.0.0')
        evaluation = ExpansionEvaluation(fhir_rules=True, supplements=[DE])
        evaluation.require_applied([self.v1])
        evaluation.require_applied([self.v1, self.v2])
        with self.assertRaises(SupplementNotFound) as raised:
            evaluation.require_applied([self.v2])
        self.assertEqual(raised.exception.url, DE)

    def test_a_named_unversioned_supplement_takes_its_newest_version_that_applies(self):
        de1 = self.supplement(DE, supplements=f'{BASE}|1.0.0', version='1.0.0')
        self.release(de1.head, '2.0.0', supplements=f'{BASE}|2.0.0')
        evaluation = ExpansionEvaluation(fhir_rules=True, supplements=[DE])
        self.assertEqual([use.version.version for use in evaluation.supplements_for(self.v1)], ['1.0.0'])
        self.assertEqual([use.version.version for use in evaluation.supplements_for(self.v2)], ['2.0.0'])

    def test_a_supplement_version_is_found_as_it_is_written(self):
        de = self.supplement(DE, version='1.0.0+build.1')
        self.collection.declared_supplements = [f'{DE}|1.0.0+build.1']
        uses = ExpansionEvaluation(fhir_rules=True).supplements_for(self.v1, self.collection)
        self.assertEqual([use.version.id for use in uses], [de.id])

    def test_the_version_named_wins_over_one_declared_without_a_version(self):
        de1 = self.supplement(DE, version='1.0.0')
        self.release(de1.head, '2.0.0')
        self.collection.declared_supplements = [DE]
        uses = ExpansionEvaluation(fhir_rules=True, supplements=[f'{DE}|1.0.0']).supplements_for(
            self.v1, self.collection)
        self.assertEqual([(use.version.version, use.how) for use in uses], [('1.0.0', NAMED)])
        uses = ExpansionEvaluation(fhir_rules=True).supplements_for(self.v1, self.collection)
        self.assertEqual([(use.version.version, use.how) for use in uses], [('2.0.0', DECLARED)])

    def test_supplements_apply_named_first_then_declared(self):
        de, nl = self.supplement(DE), self.supplement(NL)
        self.collection.declared_supplements = [NL]
        uses = ExpansionEvaluation(fhir_rules=True, supplements=[DE]).supplements_for(self.v1, self.collection)
        self.assertEqual([use.version.id for use in uses], [de.id, nl.id])

    def test_a_supplement_named_that_resolves_to_a_value_set_is_not_found(self):
        value_set = OrganizationCollectionFactory(canonical_url=DE)

        class FindsValueSet(ExpansionEvaluation):
            def resolve_supplement(self, url, version=None, namespace=None):
                return value_set
        evaluation = FindsValueSet(fhir_rules=True, supplements=[DE])
        self.assertEqual(evaluation.supplements_for(self.v1), [])
        with self.assertRaises(SupplementNotFound):
            evaluation.require_applied([self.v1])

    def test_one_supplement_named_by_two_urls_applies_once(self):
        de = self.supplement(DE)
        self.collection.declared_supplements = [de.uri]
        uses = ExpansionEvaluation(fhir_rules=True, supplements=[f'{DE}|1.0.0']).supplements_for(
            self.v1, self.collection)
        self.assertEqual([(use.version.id, use.how) for use in uses], [(de.id, NAMED)])

    def test_a_declared_supplement_resolves_in_its_collections_namespace(self):
        set_toggle(URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE, True)
        de = self.supplement(DE)
        OrganizationURLRegistryFactory(
            organization=self.collection.organization, url=DE, namespace=de.organization.uri)
        self.collection.declared_supplements = [DE]
        uses = ExpansionEvaluation(fhir_rules=True).supplements_for(self.v1, self.collection)
        self.assertEqual([use.version.id for use in uses], [de.id])

    def test_unversioned_a_supplement_is_its_newest_release_the_reader_can_see(self):
        de1 = self.supplement(DE, version='1.0.0')
        self.release(de1.head, '2.0.0', public_access=ACCESS_TYPE_NONE)
        reader = UserProfileFactory()
        uses = ExpansionEvaluation(fhir_rules=True, supplements=[DE], caller=reader).supplements_for(self.v1)
        self.assertEqual([use.version.id for use in uses], [de1.id])
        evaluation = ExpansionEvaluation(fhir_rules=True, supplements=[f'{DE}|2.0.0'], caller=reader)
        self.assertEqual(evaluation.supplements_for(self.v1), [])
        with self.assertRaises(SupplementNotFound):
            evaluation.require_applied([self.v1])

    def test_a_version_an_ocl_path_names_is_pinned(self):
        de1 = self.supplement(DE, version='1.0.0')
        de2 = self.release(de1.head, '2.0.0', public_access=ACCESS_TYPE_NONE)
        evaluation = ExpansionEvaluation(fhir_rules=True, supplements=[de2.uri], caller=UserProfileFactory())
        self.assertEqual(evaluation.supplements_for(self.v1), [])

    def test_an_ocl_path_to_a_repository_with_a_query_names_no_version(self):
        de1 = self.supplement(DE, version='1.0.0')
        self.release(de1.head, '2.0.0', public_access=ACCESS_TYPE_NONE)
        evaluation = ExpansionEvaluation(
            fhir_rules=True, supplements=[f'{de1.head.uri}?verbose=true'], caller=UserProfileFactory())
        self.assertEqual([use.version.id for use in evaluation.supplements_for(self.v1)], [de1.id])

    def test_a_supplement_has_none_of_its_own(self):
        de = self.supplement(DE)
        self.assertEqual(ExpansionEvaluation(fhir_rules=True, supplements=[DE]).supplements_for(de), [])

    def test_a_supplement_use_names_its_version_and_how_it_applies(self):
        de = self.supplement(DE)
        use = SupplementUse(de, DEFAULT)
        self.assertEqual((use.url, use.label), (DE, '1.0.0'))
        self.assertEqual(use.entry(self.v1), {
            'url': DE, 'version': '1.0.0', 'id': de.id, 'base': self.v1.id, 'how': DEFAULT})


class MergeTest(SupplementsTestMixin, OCLTestCase):
    def concept(self, code, version=None):
        return (version or self.v1).concepts.get(mnemonic=code)

    def test_a_concept_merged_with_no_supplement_is_its_own_names_descriptions_and_extras(self):
        concept = self.concept('c1')
        concept.extras = {'weight': 1}
        merged = merge([concept], [])[concept.id]
        self.assertEqual((merged.concept, merged.code), (concept, 'c1'))
        self.assertEqual([(item.item.name, item.use) for item in merged.names], [('Code c1', None)])
        self.assertEqual([(item.item, item.use) for item in merged.extras], [(('weight', 1), None)])
        self.assertEqual(merged.descriptions, [])

    def test_each_supplement_item_names_the_supplement_version_it_came_from(self):
        de = self.supplement(DE, concepts={
            'c1': ([ConceptNameFactory.build(name='Code Eins', locale='de')], {'label': 'a.'})})
        ConceptDescriptionFactory(concept=de.concepts.get(mnemonic='c1'), name='Erster Code', locale='de')
        concept, use = self.concept('c1'), SupplementUse(de, NAMED)
        merged = merge([concept], [use])[concept.id]
        self.assertEqual([(item.item.name, item.use) for item in merged.names], [('Code c1', None), ('Code Eins', use)])
        self.assertEqual([(item.item.name, item.use) for item in merged.descriptions], [('Erster Code', use)])
        self.assertEqual([(item.item, item.use) for item in merged.extras], [(('label', 'a.'), use)])

    def test_supplements_follow_the_code_systems_own_items_in_the_order_given(self):
        de = self.supplement(DE, concepts={'c1': ([ConceptNameFactory.build(name='Code Eins', locale='de')], {})})
        nl = self.supplement(NL, concepts={'c1': ([ConceptNameFactory.build(name='Code Een', locale='nl')], {})})
        concept = self.concept('c1')
        merged = merge([concept], [SupplementUse(nl, NAMED), SupplementUse(de, DEFAULT)])[concept.id]
        self.assertEqual([item.item.name for item in merged.names], ['Code c1', 'Code Een', 'Code Eins'])

    def test_a_concepts_and_a_supplements_names_and_descriptions_are_in_the_order_written(self):
        """Whichever was saved last: its row moves in its table."""
        de = self.supplement(DE, concepts={'c1': ([
            ConceptNameFactory.build(name=name, locale='de') for name in ('Code Eins', 'Erster Code')], {})})
        added = de.concepts.get(mnemonic='c1')
        ConceptNameFactory(concept=self.concept('c1'), name='First code', locale='en')
        for concept, descriptions in ((self.concept('c1'), ('One', 'The first')), (added, ('Eins', 'Der erste'))):
            for description in descriptions:
                ConceptDescriptionFactory(concept=concept, name=description)

        def listed():
            concept = self.concept('c1')
            merged = merge([concept], [SupplementUse(de, NAMED)])[concept.id]
            return [item.item.name for item in merged.names], [item.item.name for item in merged.descriptions]
        written = (['Code c1', 'First code', 'Code Eins', 'Erster Code'], ['One', 'The first', 'Eins', 'Der erste'])
        self.assertEqual(listed(), written)
        for concept, name, description in ((self.concept('c1'), 'Code c1', 'One'), (added, 'Code Eins', 'Eins')):
            concept.names.filter(name=name).update(created_at=timezone.now())
            concept.descriptions.filter(name=description).update(created_at=timezone.now())
        self.assertEqual(listed(), written)

    def test_a_nameless_supplement_concept_adds_its_extras_only(self):
        de = self.supplement(DE, concepts={'c2': ([], {'prop1': 'value1'})})
        concept, use = self.concept('c2'), SupplementUse(de, NAMED)
        merged = merge([concept], [use])[concept.id]
        self.assertEqual([item.use for item in merged.names], [None])
        self.assertEqual([(item.item, item.use) for item in merged.extras], [(('prop1', 'value1'), use)])

    def test_a_name_with_no_language_is_valid_in_any_language(self):
        de = self.supplement(DE, concepts={'c1': ([ConceptNameFactory.build(name='Kid', locale=ANY_LANGUAGE)], {})})
        concept = self.concept('c1')
        names = merge([concept], [SupplementUse(de, NAMED)])[concept.id].names
        self.assertEqual([(item.item.name, item.any_language) for item in names], [('Code c1', False), ('Kid', True)])

    def test_codes_match_exactly_unless_the_code_system_isnt_case_sensitive(self):
        de = self.supplement(DE, concepts={'C1': ([ConceptNameFactory.build(name='Code Eins', locale='de')], {})})
        concept, use = self.concept('c1'), SupplementUse(de, NAMED)
        self.assertEqual(len(merge([concept], [use])[concept.id].names), 1)
        self.assertEqual(len(merge([concept], [use], case_sensitive=False)[concept.id].names), 2)

    def test_a_code_matches_in_each_spelling_ocl_stores_it_in(self):
        coded = ConceptFactory(parent=self.base, mnemonic='ND53.Y%26XK70', names=[
            ConceptNameFactory.build(name='Coded', locale='en', locale_preferred=True)])
        coded.get_latest_version().sources.add(self.v1)
        de = self.supplement(DE, concepts={
            'ND53.Y&XK70': ([ConceptNameFactory.build(name='Kodiert', locale='de')], {})})
        concept = self.concept('ND53.Y%26XK70')
        names = merge([concept], [SupplementUse(de, NAMED)])[concept.id].names
        self.assertEqual([item.item.name for item in names], ['Coded', 'Kodiert'])

    def test_codes_that_differ_as_written_keep_their_own_supplement_items(self):
        for code in ('A&B', 'A%26B'):
            ConceptFactory(parent=self.base, mnemonic=code).get_latest_version().sources.add(self.v1)
        de = self.supplement(DE, concepts={
            'A&B': ([ConceptNameFactory.build(name='Und', locale='de')], {}),
            'A%26B': ([ConceptNameFactory.build(name='Kodiert', locale='de')], {})})
        concepts = [self.concept('A&B'), self.concept('A%26B')]
        merged = merge(concepts, [SupplementUse(de, NAMED)])
        self.assertEqual([[item.item.name for item in merged[concept.id].names if item.use] for concept in concepts],
                         [['Und'], ['Kodiert']])

    def test_a_percent_escape_matches_in_mixed_case(self):
        ConceptFactory(parent=self.base, mnemonic='Aé').get_latest_version().sources.add(self.v1)
        de = self.supplement(DE, concepts={'A%C3%a9': ([ConceptNameFactory.build(name='Akzent', locale='de')], {})})
        concept = self.concept('Aé')
        names = merge([concept], [SupplementUse(de, NAMED)])[concept.id].names
        self.assertEqual([item.item.name for item in names if item.use], ['Akzent'])

    def test_codes_taken_as_written_match_only_as_written(self):
        for code in ('A&B', 'A%26B'):
            ConceptFactory(parent=self.base, mnemonic=code).get_latest_version().sources.add(self.v1)
        de = self.supplement(DE, concepts={'A&B': ([ConceptNameFactory.build(name='Und', locale='de')], {})})
        concepts = [self.concept('A&B'), self.concept('A%26B')]
        merged = merge(concepts, [SupplementUse(de, NAMED)], codes_as_written=True,
                       supplement_as_written=lambda version: True)
        self.assertEqual([[item.item.name for item in merged[concept.id].names if item.use] for concept in concepts],
                         [['Und'], []])

    def test_a_code_taken_as_written_meets_a_stored_supplements_encoded_code(self):
        ConceptFactory(parent=self.base, mnemonic='A&B').get_latest_version().sources.add(self.v1)
        de = self.supplement(DE, concepts={'A%26B': ([ConceptNameFactory.build(name='Und', locale='de')], {})})
        concept = self.concept('A&B')
        names = merge([concept], [SupplementUse(de, NAMED)], codes_as_written=True)[concept.id].names
        self.assertEqual([item.item.name for item in names if item.use], ['Und'])

    def test_an_identical_code_matches_whatever_its_case_mapping(self):
        ConceptFactory(parent=self.base, mnemonic='İ1').get_latest_version().sources.add(self.v1)
        de = self.supplement(DE, concepts={'İ1': ([ConceptNameFactory.build(name='Punkt', locale='de')], {})})
        concept = self.concept('İ1')
        names = merge([concept], [SupplementUse(de, NAMED)])[concept.id].names
        self.assertEqual([item.item.name for item in names if item.use], ['Punkt'])

    def test_a_code_whose_spelling_would_hold_a_nul_still_merges(self):
        ConceptFactory(parent=self.base, mnemonic='A%00B').get_latest_version().sources.add(self.v1)
        de = self.supplement(DE, concepts={'A%00B': ([ConceptNameFactory.build(name='Null', locale='de')], {})})
        concept = self.concept('A%00B')
        names = merge([concept], [SupplementUse(de, NAMED)])[concept.id].names
        self.assertEqual([item.item.name for item in names if item.use], ['Null'])

    def test_the_evaluation_merges_the_supplements_it_applies(self):
        de = self.supplement(DE, concepts={'c1': ([ConceptNameFactory.build(name='Code Eins', locale='de')], {})})
        concept = self.concept('c1')
        merged = ExpansionEvaluation(fhir_rules=True, supplements=[DE]).merged(self.v1, [concept])[concept.id]
        self.assertEqual([(item.item.name, getattr(item.use, 'version', None)) for item in merged.names],
                         [('Code c1', None), ('Code Eins', de)])
        merged = ExpansionEvaluation(fhir_rules=False, supplements=[DE]).merged(self.v1, [concept])[concept.id]
        self.assertEqual([item.item.name for item in merged.names], ['Code c1'])


class ExpansionRecordsSupplementsTest(SupplementsTestMixin, OCLTestCase):
    def setUp(self):
        super().setUp()
        self.collection = OrganizationCollectionFactory(organization=self.base.organization)
        self.expansion = ExpansionFactory(collection_version=self.collection, mnemonic='e1')
        CollectionReference(collection=self.collection, expression=f'{BASE}|1.0.0', system=BASE, version='1.0.0').save()

    def build(self, evaluation):
        self.expansion.add_references(
            self.collection.references.all(), index=False, is_adding_all=True, force_reevaluate=True,
            evaluation=evaluation)
        self.expansion.refresh_from_db()
        return set(self.expansion.concepts.values_list('mnemonic', flat=True))

    def test_it_records_the_supplements_it_applied_to_each_version_it_used(self):
        de = self.supplement(DE)
        self.collection.declared_supplements = [DE]
        self.collection.save()
        self.assertEqual(self.build(ExpansionEvaluation(fhir_rules=True)), {'c1', 'c2'})
        self.assertEqual(self.expansion.supplements_used, [
            {'url': DE, 'version': '1.0.0', 'id': de.id, 'base': self.v1.id, 'how': DECLARED}])

    def test_a_declared_supplement_that_applies_to_no_version_used_is_left_out_and_not_found(self):
        self.supplement(DE, supplements=f'{BASE}|2.0.0')
        self.collection.declared_supplements = [DE]
        self.collection.save()
        evaluation = ExpansionEvaluation(fhir_rules=True)
        self.assertEqual(self.build(evaluation), {'c1', 'c2'})
        self.assertEqual(self.expansion.supplements_used, [])
        with self.assertRaises(SupplementNotFound):
            evaluation.require_applied([self.v1], self.collection)

    def test_a_build_without_an_evaluation_records_them_when_ocls_toggle_turns_fhirs_rules_on(self):
        de = self.supplement(DE)
        self.collection.declared_supplements = [DE]
        self.collection.save()
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, True)
        self.build(None)
        self.assertEqual([entry['id'] for entry in self.expansion.supplements_used], [de.id])
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, False)
        self.build(None)
        self.assertEqual(self.expansion.supplements_used, [])

    def test_under_ocls_own_rules_an_expansion_is_built_as_before_and_records_none(self):
        self.supplement(DE, supplements=f'{BASE}|2.0.0')
        self.collection.declared_supplements = [DE, NL]
        self.collection.save()
        before = self.build(ExpansionEvaluation(fhir_rules=False))
        self.assertEqual(before, {'c1', 'c2'})
        self.assertEqual(self.expansion.supplements_used, [])
        self.assertEqual(self.build(None), before)
        self.assertEqual(self.expansion.supplements_used, [])
        self.assertEqual(self.expansion.unresolved_repo_versions, [])


class SupplementConceptRulesTest(OCLTestCase):
    def test_a_supplement_concept_needs_no_name(self):
        supplement = OrganizationSourceFactory(content_type=CONTENT_TYPE_SUPPLEMENT, supplements=BASE)
        BasicConceptValidator().validate(Concept(mnemonic='c1', parent=supplement))

    def test_any_other_concept_needs_a_name(self):
        for source in (OrganizationSourceFactory(), OrganizationSourceFactory(supplements=BASE)):
            with self.assertRaises(ValidationError) as raised:
                BasicConceptValidator().validate(Concept(mnemonic='c1', parent=source))
            self.assertIn(BASIC_NAMES_CANNOT_BE_EMPTY, str(raised.exception))

    def test_a_name_or_description_with_no_language_is_refused_unless_the_write_allows_it(self):
        for serializer, data in ((LocalizedNameSerializer, {'name': 'Kid', 'locale': ANY_LANGUAGE}),
                                 (LocalizedDescriptionSerializer, {'description': 'Kid', 'locale': ANY_LANGUAGE})):
            refused = serializer(data=data)
            self.assertFalse(refused.is_valid())
            self.assertEqual([str(error) for error in refused.errors['locale']], ['This field may not be blank.'])
            self.assertTrue(serializer(data=data, context={ALLOWS_ANY_LANGUAGE: True}).is_valid())
