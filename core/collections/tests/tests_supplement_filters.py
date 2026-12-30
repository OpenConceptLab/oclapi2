"""
A reference's property filter under FHIR's rules reads the supplements in use (core.sources.supplements): a property a
supplement declares selects by the supplement's values as well as the code system's own, as one merged concept has
them. Under OCL's own rules, and with no supplement in use, a filter is applied as before.
"""
from django.db import connection
from django.db.models import Q
from django.test.utils import CaptureQueriesContext

from core.collections.constants import EXPANSION_FHIR_RULES_TOGGLE
from core.collections.evaluation import ExpansionEvaluation
from core.collections.filters import DatabaseFilter
from core.collections.models import CollectionReference, Expansion
from core.collections.tests.factories import OrganizationCollectionFactory
from core.common.tests import OCLTestCase
from core.concepts.tests.factories import ConceptFactory
from core.sources.constants import CONTENT_TYPE_SUPPLEMENT
from core.sources.models import Source
from core.sources.tests.factories import OrganizationSourceFactory
from core.toggles.models import Toggle
from core.url_registry.constants import URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE

BASE = 'http://example.org/cs/extensions'
SUPPLEMENT = 'http://example.org/cs/supplement'


def set_toggle(name, value):
    Toggle.objects.update_or_create(name=name, defaults={'dev': value, 'is_active': True})


def release(head, version, concepts, **kwargs):
    released = OrganizationSourceFactory(
        mnemonic=head.mnemonic, organization=head.organization, version=version, released=True,
        canonical_url=head.canonical_url, content_type=head.content_type, supplements=head.supplements,
        properties=head.properties, **kwargs)
    for concept in concepts:
        concept.get_latest_version().sources.add(released)
    return released


class SupplementPropertyFilterTest(OCLTestCase):
    def setUp(self):
        super().setUp()
        with connection.cursor() as cursor:
            cursor.execute('SET LOCAL statement_timeout = 0')
        set_toggle(URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE, False)
        Toggle.objects.filter(name=EXPANSION_FHIR_RULES_TOGGLE).delete()
        base = OrganizationSourceFactory(canonical_url=BASE)
        extras = {'c3': {'prop1': 'value1'}}  # the code system's own value of a property it doesn't declare
        self.base = release(base, '1.0.0', [ConceptFactory(parent=base, mnemonic=code, extras=extras.get(code, {}))
                                            for code in ('c1', 'c2', 'c3', 'c4')])
        supplement = OrganizationSourceFactory(
            canonical_url=SUPPLEMENT, content_type=CONTENT_TYPE_SUPPLEMENT, supplements=BASE,
            properties=[{'code': 'prop1', 'type': 'string'}])
        self.supplement = release(supplement, '0.1.1', [
            ConceptFactory(parent=supplement, mnemonic=code, concept_class='', datatype='', names=[], extras=extras)
            for code, extras in (('c1', {'prop1': 'other'}), ('c2', {'prop1': 'value1'}))])
        self.collection = OrganizationCollectionFactory(declared_supplements=[f'{SUPPLEMENT}|0.1.1'])

    def members(self, *filters, codes=None, fhir_rules=True, supplements=(), declared=True, version=None):
        """The codes the collection's one reference, with these filter entries, selects (in the code system's newest
        release, or `version`)"""
        if not declared:
            self.collection.declared_supplements = []
            self.collection.save()
        CollectionReference(
            collection=self.collection, system=BASE, version=version, expression=BASE, filter=list(filters)).save()
        with ExpansionEvaluation(fhir_rules=fhir_rules, supplements=supplements).at_request_time(
                seconds=30) as evaluation:
            with evaluation.narrowed_to(codes):
                expansion = Expansion.build_at_request_time(self.collection, evaluation)
            return set(expansion.concepts.values_list('mnemonic', flat=True))

    @staticmethod
    def entry(op, value):
        return {'property': 'prop1', 'op': op, 'value': value}

    def test_a_filter_on_a_property_a_declared_supplement_defines_selects_by_its_values(self):
        self.assertEqual(self.members(self.entry('=', 'value1')), {'c2', 'c3'})

    def test_a_named_supplement_counts_as_a_declared_one_does(self):
        self.assertEqual(self.members(self.entry('=', 'value1'), supplements=[SUPPLEMENT], declared=False),
                         {'c2', 'c3'})

    def test_in_head_the_supplements_values_count_too(self):
        ConceptFactory(parent=self.base.head, mnemonic='c5', extras={'prop1': 'value1'})  # in no release

        self.assertEqual(self.members(self.entry('=', 'value1'), version='HEAD'), {'c2', 'c3', 'c5'})

    def test_each_supplement_in_use_gives_its_own_codes_the_value(self):
        second = OrganizationSourceFactory(
            canonical_url=f'{SUPPLEMENT}-2', content_type=CONTENT_TYPE_SUPPLEMENT, supplements=BASE,
            properties=[{'code': 'prop1', 'type': 'string'}])
        release(second, '1.0.0', [ConceptFactory(
            parent=second, mnemonic='c4', concept_class='', datatype='', names=[], extras={'prop1': 'value1'})])
        self.collection.declared_supplements += [f'{SUPPLEMENT}-2|1.0.0']
        self.collection.save()

        self.assertEqual(self.members(self.entry('=', 'value1')), {'c2', 'c3', 'c4'})

    def test_a_filter_on_no_extras_value_refuses_an_alternative_it_would_ignore(self):
        for prop in ('display', 'concept_class'):
            with self.subTest(prop=prop), self.assertRaises(AssertionError):
                DatabaseFilter(prop, '=', 'value1', None, None, also=Q(mnemonic='c4'))
        DatabaseFilter('prop1', '=', 'value1', None, None, declared=True, also=Q(mnemonic='c4'))

    def test_a_code_passes_every_filter(self):
        concept_in = {'property': 'concept', 'op': 'in', 'value': 'c1,c2'}

        self.assertEqual(self.members(concept_in, self.entry('=', 'value1')), {'c2'})

    def test_narrowed_to_a_code_the_supplement_doesnt_give_the_value(self):
        concept_in = {'property': 'concept', 'op': 'in', 'value': 'c1,c2'}

        self.assertEqual(self.members(concept_in, self.entry('=', 'value1'), codes={'c1'}), set())
        self.assertEqual(self.members(concept_in, self.entry('=', 'value1'), codes={'c2'}), {'c2'})

    def test_each_op_reads_the_code_systems_values_and_the_supplements(self):
        """The supplement gives C4 the value too: that's c4's only where the code system ignores case"""
        spelled = ConceptFactory(parent=self.supplement.head, mnemonic='C4', concept_class='', datatype='', names=[],
                                 extras={'prop1': 'value1'})
        spelled.get_latest_version().sources.add(self.supplement)
        expected = {  # what each op selects of the others, and whether it selects a concept that has value1
            ('=', 'value1'): ({'c2', 'c3'}, True),
            ('in', 'value1,other'): ({'c1', 'c2', 'c3'}, True),
            ('not-in', 'value1'): ({'c1'}, False),
            ('exists', 'true'): ({'c1', 'c2', 'c3'}, True),
            ('exists', 'false'): (set(), False),
            ('regex', 'val.*'): ({'c2', 'c3'}, True),
        }
        for case_sensitive in (True, False):
            Source.objects.filter(mnemonic=self.base.mnemonic).update(case_sensitive=case_sensitive)
            for (op, value), (others, selects_the_value) in expected.items():
                with self.subTest(op=op, value=value, case_sensitive=case_sensitive):
                    CollectionReference.objects.filter(collection=self.collection).delete()
                    self.assertEqual(self.members(self.entry(op, value)),
                                     others | ({'c4'} if selects_the_value != case_sensitive else set()))

    def test_a_code_passes_each_filter_the_supplement_answers(self):
        self.assertEqual(self.members(self.entry('in', 'value1,other'), self.entry('regex', 'o.*')), {'c1'})
        CollectionReference.objects.filter(collection=self.collection).delete()
        self.assertEqual(self.members(self.entry('regex', 'o.*'), self.entry('=', 'value1')), set())

    def test_filters_a_supplement_answers_read_the_code_system_once_however_many(self):
        """Its codes are a condition on the same rows. As an alternative to a subquery of them, PostgreSQL reads every
        concept OCL stores, and each filter repeats the ones before it"""
        for case_sensitive in (True, False):
            Source.objects.filter(mnemonic=self.base.mnemonic).update(case_sensitive=case_sensitive)
            for filters in ([self.entry('=', 'value1')],
                            [self.entry('=', 'value1'), self.entry('in', 'value1,other'),
                             self.entry('exists', 'true')]):
                with self.subTest(filters=len(filters), case_sensitive=case_sensitive):
                    CollectionReference.objects.filter(collection=self.collection).delete()
                    with CaptureQueriesContext(connection) as queries:
                        self.assertEqual(self.members(*filters), {'c2', 'c3'})
                    selecting = [query['sql'] for query in queries if "IN ('c2')" in query['sql']]
                    self.assertTrue(selecting)
                    self.assertEqual({sql.count(f'"source_id" = {self.base.id}') for sql in selecting}, {1})

    def test_with_no_supplement_in_use_a_property_nothing_declares_selects_nothing(self):
        self.assertEqual(self.members(self.entry('=', 'value1'), declared=False), set())

    def test_under_ocls_own_rules_a_supplement_isnt_read(self):
        self.assertEqual(self.members(self.entry('=', 'value1'), fhir_rules=False), set())

    def test_a_reference_reads_the_supplements_of_the_evaluation_it_is_under(self):
        reference = CollectionReference(collection=self.collection, system=BASE, expression=BASE, filter=[
            self.entry('=', 'value1')])
        self.collection.declared_supplements = []
        named, unnamed = ExpansionEvaluation(fhir_rules=True, supplements=[SUPPLEMENT]), ExpansionEvaluation(
            fhir_rules=True)

        reference.set_evaluation(named)
        self.assertEqual(list(reference.get_filter_supplements(self.base)), ['prop1'])
        reference.set_evaluation(unnamed)
        self.assertEqual(reference.get_filter_supplements(self.base), {})

    def test_a_supplements_value_is_its_newest_row_of_the_code(self):
        older = self.supplement.concepts.get(mnemonic='c2')
        newer = ConceptFactory(
            parent=older.parent, mnemonic='c2', version='2', versioned_object=older.versioned_object,
            concept_class='', datatype='', names=[], extras={'prop1': 'value2'})
        newer.sources.add(self.supplement)

        self.assertEqual(self.members(self.entry('=', 'value1')), {'c3'})
        CollectionReference.objects.filter(collection=self.collection).delete()
        self.assertEqual(self.members(self.entry('=', 'value2')), {'c2'})

    def test_a_reference_in_no_collection_reads_the_supplements_its_evaluation_names(self):
        reference = CollectionReference(system=BASE, expression=BASE, filter=[self.entry('=', 'value1')])

        reference.set_evaluation(ExpansionEvaluation(fhir_rules=True, supplements=[SUPPLEMENT]))
        self.assertEqual(list(reference.get_filter_supplements(self.base)), ['prop1'])
        reference.set_evaluation(ExpansionEvaluation(fhir_rules=True))
        self.assertEqual(reference.get_filter_supplements(self.base), {})

    def test_a_code_stored_percent_encoded_meets_the_supplements_code_as_the_merge_matches_them(self):
        stored = ConceptFactory(parent=self.base.head, mnemonic='X1%26Y')
        stored.get_latest_version().sources.add(self.base)
        spelled = ConceptFactory(parent=self.supplement.head, mnemonic='X1&Y', concept_class='', datatype='', names=[],
                                 extras={'prop1': 'value1'})
        spelled.get_latest_version().sources.add(self.supplement)

        self.assertEqual(self.members(self.entry('=', 'value1')), {'c2', 'c3', 'X1%26Y'})

    def test_a_supplement_code_postgresql_cant_hold_decoded_selects_nothing_more(self):
        odd = ConceptFactory(parent=self.supplement.head, mnemonic='X%00Y', concept_class='', datatype='', names=[],
                             extras={'prop1': 'value1'})
        odd.get_latest_version().sources.add(self.supplement)

        self.assertEqual(self.members(self.entry('=', 'value1')), {'c2', 'c3'})
