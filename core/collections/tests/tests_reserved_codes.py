"""
Reserved codes in OCL's expansions (core.collections.reserved_members): under FHIR's rules, a code in a reserved code
space of a source version (core.sources.reserved_codes) is a member when a reference lists it, every one of them is a
member of a reference to all of the code system (which can't list them), and a filter never selects one.
"""
from django.db import connection, transaction
from django.db.models import F
from mock import patch

from core.collections.constants import (
    EXPANSION_FHIR_RULES_TOGGLE, EXPANSION_LOCKED_REPO_VERSION_TOGGLE, READD_RESERVED_ATTEMPTS)
from core.collections.evaluation import ExpansionEvaluation
from core.collections.models import Collection, CollectionReference, Expansion
from core.collections.tests.factories import OrganizationCollectionFactory, ExpansionFactory
from core.common.constants import ACCESS_TYPE_NONE
from core.common.tasks import readd_references_to_expansion_on_references_removal
from core.common.tests import OCLTestCase, OCLAPITestCase
from core.concepts.tests.factories import ConceptFactory
from core.sources.models import Source
from core.sources.tests.factories import OrganizationSourceFactory
from core.toggles.models import Toggle
from core.url_registry.constants import URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE
from core.users.models import UserProfile

CANONICAL = 'http://example.org/cs/ec-base'
OTHER = 'http://example.org/cs/ec-other'
SPACES = [{'pattern': 'X.+', 'display': ''}, {'pattern': 'Z.+', 'display': 'Local Code'}]


def set_toggle(name, value):
    Toggle.objects.update_or_create(name=name, defaults={'dev': value, 'is_active': True})


class ReservedMembersMixin:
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


class ReservedMembersTest(ReservedMembersMixin, OCLTestCase):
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
        self.assertEqual(apart, [self.entry('X98'), self.entry('X99'), self.entry('X99', self.version2)])

    def test_reserved_codes_are_kept_in_one_order_whatever_order_their_references_come_in(self):
        """By source version, then code: the references are read in no order, which the database can change"""
        self.release_two()
        for code, version in (('X99', '2.0'), ('X98', '1.0'), ('X99', '1.0'), ('X97', '2.0')):
            self.listed(code, version=version)

        _, reserved, _ = self.build()

        self.assertEqual(reserved, [
            self.entry('X98'), self.entry('X99'), self.entry('X97', self.version2), self.entry('X99', self.version2)])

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


class ReservedEditsTest(ReservedMembersMixin, OCLTestCase):
    """Edits of a collection's default expansion under FHIR's rules, as the API makes them"""

    def setUp(self):
        super().setUp()
        set_toggle(EXPANSION_LOCKED_REPO_VERSION_TOGGLE, True)
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, True)
        self.user = UserProfile.objects.get(username='ocladmin')
        self.expansion = ExpansionFactory(collection_version=self.collection, mnemonic='autoexpand-HEAD')
        self.collection.expansion_uri = self.expansion.uri
        self.collection.save()

    def stored_from(self, *references):
        for fields in references:
            reference = CollectionReference(collection=self.collection, system=CANONICAL, **fields)
            reference.expression = reference.build_expression()
            reference.save()
        Expansion.objects.get(id=self.expansion.id).seed_children(index=False, force_reevaluate=True)

    def reserved(self):
        """(code, or 'all' with the codes it leaves out; version label) of each entry"""
        return sorted(((entry.get('code') or ('all', *entry.get('except', [])), entry['version'])
                       for entry in Expansion.objects.get(id=self.expansion.id).reserved_codes), key=str)

    def edit(self, include=True, **fields):
        collection = Collection.objects.get(id=self.collection.id)
        added, errors = collection.add_references(
            [CollectionReference(system=CANONICAL, include=include, **fields)], self.user)
        self.assertEqual(errors, {})
        return added[0]

    def remove(self, **fields):
        collection = Collection.objects.get(id=self.collection.id)
        references = collection.references.filter(**fields)
        self.assertTrue(references.exists())
        collection.remove_references(references)

    def test_references_added(self):
        """As a rebuild has them, whether or not the expansion keeps versions apart. A code a concept has isn't one"""
        for others in ((), ({'code': 'A1', 'version': '1.0'}, {'code': 'A1', 'version': '2.0'})):
            with self.subTest(others), transaction.atomic():
                if others:
                    self.release_two()
                self.stored_from({'code': 'A2', 'version': '1.0'}, *others)
                for fields in ({'code': 'XA'}, {'code': 'XB'}, {'code': 'X1'}, {'code': 'Q1'}):
                    reference = self.edit(version='1.0', **fields)
                    self.assertEqual(reference.unresolved_reason, 'found_nothing' if fields['code'] == 'Q1' else None)
                self.assertEqual(self.reserved(), [('XA', '1.0'), ('XB', '1.0')])
                self.edit(version='1.0')
                self.edit(include=False, version='1.0', code='XC')
                before = self.reserved()
                self.assertCountEqual(before, [('XA', '1.0'), ('XB', '1.0'), (('all', 'XC'), '1.0')])
                self.remove(code='XA')
                self.edit(version='1.0', code='XA')
                self.assertEqual(self.reserved(), before)
                Expansion.objects.get(id=self.expansion.id).seed_children(index=False, force_reevaluate=True)
                self.assertEqual(self.reserved(), before)
                transaction.set_rollback(True)

    def test_the_first_reference(self):
        self.edit(code='XA')
        self.assertEqual((self.reserved(), Expansion.objects.get(id=self.expansion.id).versions_apart), (
            [('XA', '1.0')], False))

    def test_an_expansion_built_without_the_rules(self):
        """It has none until it's rebuilt under them"""
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, False)
        self.stored_from({'code': 'A1'}, {'code': 'XA'})
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, True)
        self.edit(code='XB')
        self.edit()
        self.remove(code='XB')
        self.assertEqual(self.reserved(), [])

    def test_an_expansion_with_its_own_parameters_built_without_the_rules(self):
        """Nor has one whose edits evaluate their references, as a default with other parameters does"""
        Expansion.objects.filter(id=self.expansion.id).update(
            parameters={**self.expansion.parameters, 'activeOnly': True}, is_automatic=None)
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, False)
        self.stored_from({'code': 'A1'}, {'code': 'XA'})
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, True)
        for fields in ({'code': 'XB'}, {}):
            self.edit(**fields)
            self.assertEqual(self.reserved(), [])
        self.remove(code='XB')
        self.assertEqual(self.reserved(), [])

    def test_a_reference_removed(self):
        """Its code goes, and the others' stay, whether or not the expansion keeps versions apart"""
        for others in ((), ({'code': 'A1', 'version': '1.0'}, {'code': 'A1', 'version': '2.0'})):
            with self.subTest(others), transaction.atomic():
                if others:
                    self.release_two()
                self.stored_from({'code': 'A2', 'version': '1.0'}, {'code': 'XA', 'version': '1.0'}, {
                    'code': 'XB', 'version': '1.0'}, *others)
                self.assertEqual(Expansion.objects.get(id=self.expansion.id).versions_apart, bool(others))
                self.assertEqual(self.reserved(), [('XA', '1.0'), ('XB', '1.0')])
                members = set(self.expansion.concepts.values_list('mnemonic', flat=True))
                self.remove(code='XA')
                self.assertEqual(self.reserved(), [('XB', '1.0')])
                self.assertEqual(set(self.expansion.concepts.values_list('mnemonic', flat=True)), members)
                transaction.set_rollback(True)

    def test_a_code_another_reference_lists(self):
        """It stays while one is left, in the version that one resolves to"""
        self.release_two()
        self.stored_from({'code': 'XA', 'version': '1.0'}, {'code': 'XA'}, {'code': 'XA', 'version': '2.0'})
        self.assertEqual(self.reserved(), [('XA', '1.0'), ('XA', '2.0')])
        self.remove(version='2.0')
        self.assertEqual(self.reserved(), [('XA', '1.0'), ('XA', '2.0')])
        self.remove(version='1.0')
        self.assertEqual(self.reserved(), [('XA', '2.0')])
        self.remove(code='XA')
        self.assertEqual(self.reserved(), [])

    def test_a_reference_to_all_of_a_code_system(self):
        """Its entry goes, but a listed code stays, and so does another code system's entry, without what's excluded"""
        other = OrganizationSourceFactory(canonical_url=OTHER, reserved_code_spaces=SPACES)
        self.add(code='XA')
        self.add()
        self.add(code='XC', include=False)
        CollectionReference(collection=self.collection, system=OTHER, expression=OTHER).save()
        CollectionReference(
            collection=self.collection, system=OTHER, code='XB', include=False, expression=f'{OTHER}#XB').save()
        self.stored_from()
        before = [(('all', 'XB'), other.version), (('all', 'XC'), '1.0'), ('XA', '1.0')]
        self.assertCountEqual(self.reserved(), before)
        self.remove(system=CANONICAL, code=None)
        self.assertCountEqual(self.reserved(), [before[0], before[2]])
        self.remove(system=OTHER, code=None)
        self.assertCountEqual(self.reserved(), [before[2]])

    def test_a_code_a_newer_version_defined(self):
        """With versionsMatch true the newest version that holds it keeps it: a concept there, then the older's
        reserved code once that goes"""
        self.release_two()
        defined = ConceptFactory(parent=self.head, mnemonic='X99')
        defined.get_latest_version().sources.add(self.version2)
        self.expansion.parameters = {'versionsMatch': 'true'}
        self.expansion.save()
        for newer in ({'code': 'X99'}, {'filter': [{'property': 'code', 'op': 'in', 'value': 'X99'}]}):
            with self.subTest(newer), transaction.atomic():
                self.stored_from({'code': 'X99', 'version': '1.0'}, {'version': '2.0', **newer})
                self.assertEqual(self.reserved(), [])
                self.assertEqual(self.expansion.concepts.count(), 1)
                self.remove(version='2.0')
                self.assertEqual(self.reserved(), [('X99', '1.0')])
                transaction.set_rollback(True)

    def test_removals_whose_tasks_run_late(self):
        """Each works them out from the references left, not from what it read before"""
        self.stored_from({'code': 'A1'}, {'code': 'XA'}, {'code': 'XB'})
        args = []
        with patch('core.collections.models.readd_references_to_expansion_on_references_removal') as readd:
            for code in ('XA', 'XB'):
                self.remove(code=code)
                args.append(readd.call_args.args)
        for each in reversed(args):
            readd_references_to_expansion_on_references_removal(*each)
        self.assertEqual(self.reserved(), [])

    def test_a_removal_while_another_s_task_runs(self):
        """The first task read XB's reference before it went"""
        self.stored_from({'code': 'A1'}, {'code': 'XA'}, {'code': 'XB'})
        add_references, removed = Expansion.add_references, []

        def removed_meanwhile(expansion, references, *args, **kwargs):
            if not removed:
                removed.append(CollectionReference.objects.filter(code='XB').delete())
            return add_references(expansion, references, *args, **kwargs)
        with patch.object(Expansion, 'add_references', removed_meanwhile):
            self.remove(code='XA')
        self.assertTrue(removed)
        self.assertEqual(self.reserved(), [])

    def test_with_the_rules_off(self):
        """An edit leaves them"""
        self.stored_from({'code': 'A1'}, {'code': 'XA'}, {})
        before = self.reserved()
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, False)
        self.edit(code='XC', include=False)
        self.edit(code='XB')
        self.assertEqual(self.reserved(), before)

    def test_a_removal_with_the_rules_off(self):
        """No concept version goes with a reserved code's reference"""
        self.release_two()
        newer = ConceptFactory(
            parent=self.head, mnemonic='A1', version='newer', versioned_object=self.head.concepts_set.get(
                mnemonic='A1', id=F('versioned_object_id')), is_latest_version=False)
        self.version2.concepts.remove(*self.version2.concepts.filter(mnemonic='A1'))
        newer.sources.add(self.version2)
        self.stored_from({'code': 'A1', 'version': '1.0'}, {'code': 'A1', 'version': '2.0'}, {'code': 'XA'})
        members = set(self.expansion.concepts.values_list('id', flat=True))
        self.assertEqual(len(members), 2)
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, False)
        self.remove(code='XA')
        self.assertEqual(set(self.expansion.concepts.values_list('id', flat=True)), members)

    def test_a_removal_of_a_reserved_code_with_the_rules_off(self):
        """Its re-add can't work them out again: the expansion holds none, and is no longer one built under the rules,
        so none comes back when they're on again until it's rebuilt; its health is out of date"""
        self.stored_from({'code': 'A1'}, {'code': 'XA'}, {'code': 'XB'})
        self.assertEqual(self.reserved(), [('XA', '1.0'), ('XB', '1.0')])
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, False)
        with patch.object(Expansion, 'mark_health_out_of_date', autospec=True) as out_of_date:
            self.remove(code='XA')
        out_of_date.assert_called()
        expansion = Expansion.objects.get(id=self.expansion.id)
        self.assertEqual(
            [self.reserved(), expansion.versions_apart, expansion.built_under_fhir_rules], [[], None, None])
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, True)
        self.edit(code='XC')
        self.assertEqual(self.reserved(), [])

    def test_a_removal_whose_references_keep_changing(self):
        """Its re-add tries a few times, then says its reserved codes may be out of date"""
        self.stored_from({'code': 'A1'}, {'code': 'XA'}, {'code': 'XB'})
        add_references, calls = Expansion.add_references, []

        def another_meanwhile(expansion, references, *args, **kwargs):
            calls.append(1)
            CollectionReference.objects.create(
                collection=self.collection, system=CANONICAL, code=f'X{len(calls)}', expression=f'/x/{len(calls)}/')
            return add_references(expansion, references, *args, **kwargs)
        with patch.object(Expansion, 'add_references', another_meanwhile), \
                patch.object(Expansion, 'mark_health_out_of_date', autospec=True) as out_of_date, \
                self.assertLogs('oclapi', 'WARNING') as logged:
            self.remove(code='XA')
        self.assertEqual(len(calls), READD_RESERVED_ATTEMPTS)
        out_of_date.assert_called()
        self.assertIn('kept changing while its reserved codes were worked out again', '\n'.join(logged.output))

    def test_a_second_reference_to_all_of_it(self):
        """One entry, with what's excluded from it"""
        self.stored_from({'version': '1.0'}, {'code': 'XC', 'include': False})
        before = self.reserved()
        self.assertEqual(before, [(('all', 'XC'), '1.0')])
        self.edit()
        self.assertEqual(self.reserved(), before)

    def test_every_reference_removed(self):
        self.stored_from({'code': 'A1'}, {'code': 'XA'}, {})
        self.assertEqual(len(self.reserved()), 2)
        Collection.objects.get(id=self.collection.id).delete_references('*')
        self.assertEqual(self.reserved(), [])

    def test_a_removal_of_something_else_leaves_them(self):
        self.stored_from({'code': 'A1'}, {'code': 'XA'}, {})
        before = self.reserved()
        self.assertEqual(len(before), 2)
        self.remove(code='A1')
        self.assertEqual(self.reserved(), before)


class ExpansionsCSVTest(OCLAPITestCase):
    """The expansions CSV lists the fields the API shows"""
    @patch('core.common.mixins.write_csv_to_s3')
    def test_supplements_used_and_reserved_codes_are_not_columns(self, write_csv):
        write_csv.return_value = 'https://csv-url'
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection, mnemonic='e1')
        Expansion.objects.filter(id=expansion.id).update(
            supplements_used=[{'url': 'http://example.org/cs/supplement', 'version': '1.0'}],
            reserved_codes=[{'url': 'http://example.org/cs', 'version': '1.0', 'code': 'X99'}])
        token = collection.created_by.get_token()

        for url in (collection.uri + 'HEAD/expansions/?csv=true', collection.uri + 'expansions/?csv=true'):
            with self.subTest(url=url):
                write_csv.reset_mock()
                response = self.client.get(url, HTTP_AUTHORIZATION=f'Token {token}')
                self.assertEqual((response.status_code, response.data), (200, {'url': 'https://csv-url'}))
                write_csv.assert_called_once()
                rows = list(write_csv.call_args.args[0])
                self.assertEqual([row['mnemonic'] for row in rows], ['e1'])
                self.assertIn('health', rows[0])
                for name in ('supplements_used', 'reserved_codes'):  # by its name or its column's
                    column = Expansion._meta.get_field(name).verbose_name  # pylint: disable=protected-access
                    self.assertFalse({name, column} & set(rows[0]), name)
                    self.assertNotIn(column, write_csv.call_args.kwargs.get('headers') or [])
