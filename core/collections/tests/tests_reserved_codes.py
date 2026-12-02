"""
Reserved codes in OCL's expansions (core.collections.reserved_members): under FHIR's rules, a code in a reserved code
space of a source version (core.sources.reserved_codes) is a member when a reference lists it, every one of them is a
member of a reference to all of the code system (which can't list them), and a filter never selects one.
"""
from django.db import connection

from core.collections.constants import EXPANSION_FHIR_RULES_TOGGLE
from core.collections.evaluation import ExpansionEvaluation
from core.collections.models import CollectionReference, Expansion
from core.collections.tests.factories import OrganizationCollectionFactory, ExpansionFactory
from core.common.constants import ACCESS_TYPE_NONE
from core.common.tests import OCLTestCase
from core.concepts.tests.factories import ConceptFactory
from core.sources.models import Source
from core.sources.tests.factories import OrganizationSourceFactory
from core.toggles.models import Toggle
from core.url_registry.constants import URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE

CANONICAL = 'http://example.org/cs/ec-base'
SPACES = [{'pattern': 'X.+', 'display': ''}, {'pattern': 'Z.+', 'display': 'Local Code'}]


def set_toggle(name, value):
    Toggle.objects.update_or_create(name=name, defaults={'dev': value, 'is_active': True})


class ReservedMembersTest(OCLTestCase):
    def setUp(self):
        super().setUp()
        with connection.cursor() as cursor:  # no timeout of the server's own
            cursor.execute('SET LOCAL statement_timeout = 0')
        set_toggle(URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE, False)  # as in production: canonicals resolve unregistered
        self.head = OrganizationSourceFactory(canonical_url=CANONICAL, reserved_code_spaces=SPACES)
        concepts = [ConceptFactory(parent=self.head, mnemonic=code) for code in ('A1', 'A2', 'X1')]
        self.version = OrganizationSourceFactory(
            mnemonic=self.head.mnemonic, organization=self.head.organization, version='1.0', canonical_url=CANONICAL,
            released=True, reserved_code_spaces=SPACES)
        for concept in concepts:
            concept.get_latest_version().sources.add(self.version)
        self.collection = OrganizationCollectionFactory()

    def add(self, **kwargs):
        expression = f"{CANONICAL}|{kwargs['version']}" if kwargs.get('version') else CANONICAL
        CollectionReference(collection=self.collection, system=CANONICAL, expression=expression, **kwargs).save()

    def listed(self, code, include=True, version=None):
        self.add(code=code, include=include, version=version)

    def release_two(self):
        """A second release, 2.0, of the same codes and reserved code spaces"""
        self.version2 = OrganizationSourceFactory(
            mnemonic=self.head.mnemonic, organization=self.head.organization, version='2.0', canonical_url=CANONICAL,
            released=True, reserved_code_spaces=SPACES)
        for concept in self.version.concepts.all():
            concept.sources.add(self.version2)

    def build(self, codes=None, fhir_rules=True, parameters=None):
        """(the members' codes, the reserved codes entries) of the collection built under an evaluation at request
        time (narrowed to `codes`, when given)"""
        with ExpansionEvaluation(fhir_rules=fhir_rules).at_request_time(seconds=30) as evaluation:
            with evaluation.narrowed_to(codes):
                expansion = Expansion.build_at_request_time(self.collection, evaluation, parameters)
            stored = Expansion.objects.get(id=expansion.id)
            return set(expansion.concepts.values_list('mnemonic', flat=True)), stored.reserved_codes, expansion

    def entry(self, code=None, version=None):
        version = version or self.version
        entry = {'url': CANONICAL, 'version': version.version, 'id': version.id}
        return {**entry, 'code': code} if code else {**entry, 'all': True}

    def test_an_exclusion_stating_no_version_takes_a_reserved_code_away_in_every_version(self):
        self.release_two()
        self.listed('X99', version='1.0')
        self.listed('X99', version='2.0')
        self.listed('X99', include=False)

        _, reserved, _ = self.build()

        self.assertEqual(reserved, [])

    def test_an_exclusion_stating_a_version_keeps_to_it(self):
        self.release_two()
        self.listed('X99', version='1.0')
        self.listed('X99', version='2.0')
        self.listed('X99', include=False, version='2.0')

        _, reserved, _ = self.build()

        self.assertEqual(reserved, [self.entry('X99')])

    def release_defining(self, code, spaces=None):
        """A second release, 2.0, that defines `code` too, with these reserved code spaces"""
        self.version2 = OrganizationSourceFactory(
            mnemonic=self.head.mnemonic, organization=self.head.organization, version='2.0', canonical_url=CANONICAL,
            released=True, reserved_code_spaces=SPACES if spaces is None else spaces)
        for concept in self.version.concepts.all():
            concept.sources.add(self.version2)
        ConceptFactory(parent=self.head, mnemonic=code).get_latest_version().sources.add(self.version2)

    def test_an_exclusion_stating_no_version_takes_a_reserved_code_away_where_its_version_defines_it(self):
        self.release_defining('X99', spaces=[])
        self.listed('X99', version='1.0')
        self.listed('X99', include=False)

        members, reserved, _ = self.build()

        self.assertEqual(reserved, [])
        self.assertEqual(members, set())

    def test_an_exclusion_of_all_of_a_version_takes_away_only_the_reserved_codes_it_holds(self):
        self.release_two()
        Source.objects.filter(id=self.version.id).update(reserved_code_spaces=[{'pattern': 'X.+', 'display': ''}])
        Source.objects.filter(id=self.version2.id).update(reserved_code_spaces=[{'pattern': 'Z.+', 'display': ''}])
        self.listed('Z99', version='2.0')
        self.listed('X99', version='1.0')
        self.add(include=False, version='1.0')

        _, reserved, _ = self.build(parameters={'versionsMatch': 'true'})

        self.assertEqual(reserved, [self.entry('Z99', self.version2)])

    def test_versions_match_keeps_a_code_once_whether_reserved_or_defined(self):
        self.release_defining('X99')
        self.listed('X99', version='1.0')
        self.listed('X99', version='2.0')

        members, reserved, _ = self.build(parameters={'versionsMatch': 'true'})

        self.assertEqual(members, {'X99'})
        self.assertEqual(reserved, [])

    def test_versions_match_keeps_a_reserved_code_newer_than_a_concept_of_it(self):
        self.release_two()
        ConceptFactory(parent=self.head, mnemonic='X98').get_latest_version().sources.add(self.version)
        self.listed('X98', version='1.0')
        self.listed('X98', version='2.0')

        members, reserved, _ = self.build(parameters={'versionsMatch': 'true'})

        self.assertEqual(members, set())
        self.assertEqual(reserved, [self.entry('X98', self.version2)])

    def test_versions_match_ranks_a_concept_whose_code_differs_only_in_case(self):
        for version in (self.head, self.version):
            version.case_sensitive = False
            version.save()
        self.release_defining('x99')
        Source.objects.filter(id=self.version2.id).update(case_sensitive=False)
        self.listed('X99', version='1.0')
        self.listed('x99', version='2.0')

        members, reserved, _ = self.build(parameters={'versionsMatch': 'true'})

        self.assertEqual(members, {'x99'})
        self.assertEqual(reserved, [])

    def test_an_exclusion_of_all_of_a_version_reaches_the_same_patterns_whatever_their_displays(self):
        self.release_two()
        Source.objects.filter(id=self.version2.id).update(reserved_code_spaces=[
            {'pattern': 'X.+', 'display': 'Another'}, {'pattern': 'Z.+', 'display': 'Local Code'}])
        self.add(version='2.0')
        self.add(include=False, version='1.0')

        _, reserved, expansion = self.build()

        self.assertEqual(reserved, [])
        self.assertFalse(expansion.has_unlisted_members)

    def test_versions_match_keeps_a_reserved_code_once_in_its_newest_version(self):
        self.release_two()
        self.listed('X99', version='1.0')
        self.listed('X99', version='2.0')
        self.listed('X98', version='1.0')

        _, reserved, _ = self.build(parameters={'versionsMatch': 'true'})
        _, apart, _ = self.build()

        self.assertCountEqual(reserved, [self.entry('X99', self.version2), self.entry('X98')])
        self.assertEqual(apart, [self.entry('X99'), self.entry('X99', self.version2), self.entry('X98')])

    def test_an_exclusion_in_another_case_is_kept_with_all_of_a_code_system_that_isnt_case_sensitive(self):
        for version in (self.head, self.version):
            version.case_sensitive = False
            version.save()
        self.add()
        self.listed('x99', include=False)

        _, reserved, _ = self.build()
        _, narrowed, _ = self.build(codes={'X99'})

        self.assertEqual(reserved, [{**self.entry(), 'except': ['x99']}])
        self.assertEqual(narrowed, [])

    def test_a_listed_reserved_code_is_a_member(self):
        for code in ('A1', 'X99', 'Z1', 'Y1'):
            self.listed(code)

        members, reserved, expansion = self.build()

        self.assertEqual(members, {'A1'})
        self.assertCountEqual(reserved, [self.entry('X99'), self.entry('Z1')])  # Y1 is in no reserved code space
        self.assertFalse(expansion.has_unlisted_members)

    def test_a_listed_code_the_version_defines_is_its_concept(self):
        self.listed('X1')

        members, reserved, _ = self.build()

        self.assertEqual(members, {'X1'})
        self.assertEqual(reserved, [])

    def test_all_of_a_code_system_holds_its_reserved_codes_unlisted(self):
        self.add()

        members, reserved, expansion = self.build()

        self.assertEqual(members, {'A1', 'A2', 'X1'})
        self.assertEqual(reserved, [self.entry()])
        self.assertTrue(expansion.has_unlisted_members)

    def test_all_of_a_code_system_narrowed_to_codes_lists_those_in_its_reserved_code_spaces(self):
        self.add()

        members, reserved, _ = self.build(codes={'X99', 'X1', 'Y1'})

        self.assertEqual(members, {'X1'})
        self.assertEqual(reserved, [self.entry('X99')])

    def test_a_filter_never_selects_a_reserved_code(self):
        filters = (
            [{'property': 'concept', 'op': 'in', 'value': 'A1,X99'}],
            [{'property': 'concept', 'op': 'not-in', 'value': 'A1'}],
            [{'property': 'code', 'op': 'regex', 'value': 'X.*'}],
            [{'property': 'concept', 'op': 'is-not-a', 'value': 'A1'}],
        )
        for entries in filters:
            CollectionReference(
                collection=self.collection, system=CANONICAL, expression=CANONICAL, filter=entries).save()

        members, reserved, _ = self.build()
        narrowed_members, narrowed_reserved, _ = self.build(codes={'X99'})

        self.assertEqual(members, {'A1', 'A2', 'X1'})
        self.assertEqual(reserved, [])
        self.assertEqual(narrowed_members, set())
        self.assertEqual(narrowed_reserved, [])

    def test_an_exclusion_takes_a_listed_reserved_code_away(self):
        self.listed('X99')
        self.listed('X98')
        self.listed('X99', include=False)

        _, reserved, _ = self.build()

        self.assertEqual(reserved, [self.entry('X98')])

    def test_an_exclusion_of_a_reserved_code_applies_to_all_of_a_code_system_narrowed_to_it(self):
        self.add()
        self.listed('X99', include=False)

        _, reserved, _ = self.build(codes={'X99'})

        self.assertEqual(reserved, [])

    def test_an_exclusion_of_a_reserved_code_is_kept_with_all_of_a_code_system(self):
        self.add()
        self.listed('X99', include=False)
        self.listed('X98', include=False)

        _, reserved, expansion = self.build()

        self.assertEqual(reserved, [{**self.entry(), 'except': ['X98', 'X99']}])
        self.assertTrue(expansion.has_unlisted_members)

    def test_a_pattern_that_cant_run_reserves_nothing_for_all_of_a_code_system(self):
        self.version.reserved_code_spaces = [{'pattern': '(', 'display': ''}]
        self.version.save()
        self.add()

        _, reserved, expansion = self.build()

        self.assertEqual(reserved, [])
        self.assertFalse(expansion.has_unlisted_members)

    def test_an_exclusion_of_all_of_a_code_system_takes_its_reserved_codes_away(self):
        self.add()
        self.listed('X99')
        self.add(include=False)

        members, reserved, expansion = self.build()

        self.assertEqual(members, set())
        self.assertEqual(reserved, [])
        self.assertFalse(expansion.has_unlisted_members)

    def test_a_version_the_caller_cant_view_holds_none(self):
        for version in (self.head, self.version):
            version.public_access = ACCESS_TYPE_NONE
            version.save()
        self.listed('X99')
        self.add()

        members, reserved, _ = self.build()

        self.assertEqual(members, set())
        self.assertEqual(reserved, [])

    def test_under_ocls_own_rules_nothing_changes(self):
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, False)
        self.listed('A1')
        self.listed('X99')
        self.add()

        members, reserved, expansion = self.build(fhir_rules=None)

        self.assertEqual(members, {'A1', 'A2', 'X1'})
        self.assertEqual(reserved, [])
        self.assertFalse(expansion.has_unlisted_members)

    def test_an_expansion_built_by_an_api_user_holds_no_reserved_code(self):
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, False)
        self.listed('X99')
        self.add()
        expansion = ExpansionFactory(collection_version=self.collection, mnemonic='e1')
        self.collection.expansion_uri = expansion.uri
        self.collection.save()

        expansion.seed_children(index=False)

        expansion.refresh_from_db()
        self.assertEqual(set(expansion.concepts.values_list('mnemonic', flat=True)), {'A1', 'A2', 'X1'})
        self.assertEqual(expansion.reserved_codes, [])
        reference = self.collection.references.get(code='X99')
        self.assertEqual(list(reference.concepts.all()), [])
