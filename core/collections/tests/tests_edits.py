"""
Tests for an edit to a stored expansion (MemberVersions). An expansion keeps the rules it was built
under until something builds it from all its references. An edit of one built before FHIR's rules (versions_apart null)
does what it does without them. An edit of one built under them (False, or True once it keeps two versions of a source
apart) changes only what the references it adds or removes select. The edits go through the collection, as the API makes
them, with the toggles production has on.

`source` (1.0.0: code1, code2, code3; 2.0.0: code1, a new version of code2, code4) is the source two versions of which
an expansion can record. `live` has no release, so it's read at its HEAD, which changes: an include of all of it, or a
filter or a cascade there, would select more if it were evaluated again.
"""
import random
import re
from functools import partial

from django.db import connection, transaction
from django.db.models import Q
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from mock import Mock, patch

from core.collections.constants import EXPANSION_FHIR_RULES_TOGGLE, EXPANSION_LOCKED_REPO_VERSION_TOGGLE, \
    INTENSIONAL_REFERENCE_RESOURCE_VERSIONS_TOGGLE, RESOURCE_VERSION_REPO_RESOLUTION_TOGGLE
from core.collections.constants import VERSIONS_MATCH
from core.collections.models import Collection, CollectionReference, ConceptMembership, Expansion
from core.collections.tests.tests_member_versions import MemberVersionsTestMixin, new_version, set_toggle, ALL, \
    CODE_SYSTEM, MEMBERSHIPS_TABLE, VALUE_SET
from core.common.tasks import readd_references_to_expansion_on_references_removal
from core.common.tests import OCLTestCase
from core.concepts.models import Concept
from core.concepts.tests.factories import ConceptFactory
from core.mappings.models import Mapping
from core.mappings.tests.factories import MappingFactory
from core.sources.models import Source
from core.sources.tests.factories import OrganizationSourceFactory
from core.tasks.models import Task
from core.users.models import UserProfile

LIVE = 'http://example.org/CodeSystem/live'
READD_TASK = 'core.common.tasks.readd_references_to_expansion_on_references_removal'
TWO_VERSIONS = ({'version': '1.0.0'}, {'version': '2.0.0'})


class EditsTestMixin(MemberVersionsTestMixin):
    def setUp(self):
        super().setUp()
        for toggle in (EXPANSION_LOCKED_REPO_VERSION_TOGGLE, RESOURCE_VERSION_REPO_RESOLUTION_TOGGLE,
                       INTENSIONAL_REFERENCE_RESOURCE_VERSIONS_TOGGLE):
            set_toggle(toggle, True)
        self.user = UserProfile.objects.get(username='ocladmin')
        # the default expansion as OCL makes it: an add to it reads what was saved for the references
        self.expansion.mnemonic = self.expansion.auto_generated_mnemonic
        self.expansion.is_automatic = True  # recorded, so the version parameters some tests give keep it so
        self.expansion.save()
        self.collection.expansion_uri = self.expansion.uri
        self.collection.save()
        self.parameters = self.expansion.parameters

    def with_parameters(self, **parameters):
        """The expansion's, with these: those of an earlier run aren't kept"""
        self.expansion.parameters = {**self.parameters, **parameters}
        self.expansion.save()

    def rules(self, is_on=True):
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, is_on)

    def stored_from(self, *references, under=True):
        """The expansion built from these references, under FHIR's rules or before them; the switch is on afterwards"""
        for fields in references:
            self.reference(**fields)
        self.rules(under)
        self.rebuild()
        self.collection_now().update_children_counts()
        self.rules()

    def rebuild(self):
        self.stored_expansion().seed_children(index=False, force_reevaluate=True, keep_locks=True)

    def live_source(self):
        """`live`, with kept and other, and a mapping from kept to other"""
        self.live = OrganizationSourceFactory(canonical_url=LIVE, organization=self.source.organization)
        self.kept, self.other = [ConceptFactory(parent=self.live, mnemonic=code) for code in ('kept', 'other')]
        MappingFactory(parent=self.live, from_concept=self.kept, to_concept=self.other)

    def live_source_changes(self):
        """What an evaluation would now select besides: a concept, and a mapping from kept to it"""
        since = ConceptFactory(parent=self.live, mnemonic='since')
        MappingFactory(parent=self.live, from_concept=self.kept, to_concept=since)

    def collection_now(self):
        return Collection.objects.get(id=self.collection.id)

    def stored_expansion(self):
        return Expansion.objects.get(id=self.expansion.id)

    @property
    def state(self):
        return self.stored_expansion().versions_apart

    def rows_now(self):
        return set(self.stored_expansion().concepts.values_list('id', flat=True))

    def mappings_now(self):
        return set(self.stored_expansion().mappings.values_list('id', flat=True))

    def memberships(self):
        return set(ConceptMembership.objects.filter(expansion_id=self.expansion.id).values_list(
            'concept__mnemonic', 'source_version__version'))

    def add(self, *codes):
        """Adds (version or None, code) of `source`, as the API does"""
        expressions = [
            f'{self.source.uri}{f"{version}/" if version else ""}concepts/{code}/' for version, code in codes]
        added, errors = self.collection_now().add_expressions(
            {'expressions': expressions}, self.user, False, False, True)
        self.assertEqual((len(added), errors), (len(expressions), {}))

    def add_reference(self, include=True, **fields):
        fields.setdefault('system', CODE_SYSTEM)
        added, errors = self.collection_now().add_references(
            [CollectionReference(include=include, **fields)], self.user)
        self.assertEqual((len(added), errors), (1, {}))
        return added[0]

    def remove(self, **fields):
        references = self.collection_now().references.filter(**fields)
        self.assertTrue(references.exists())
        self.collection_now().remove_references(references)


class BuiltBeforeTest(EditsTestMixin, OCLTestCase):
    """An expansion built before FHIR's rules, edited while they're on"""

    def test_an_add_and_a_removal(self):
        """As without them: code2 is a member in one version, the newest, and an add of the older one changes nothing"""
        self.stored_from(*TWO_VERSIONS, under=False)
        before = self.rows_now()
        self.assertEqual(before, {
            self.rows['code1'].id, self.code2_v2.id, self.rows['code3'].id, self.rows['code4'].id})
        self.add(('1.0.0', 'code2'))
        self.assertEqual((self.rows_now(), self.state), (before, None))
        self.remove(version='2.0.0')
        self.assertEqual((self.rows_now(), self.state), (
            {self.rows['code1'].id, self.rows['code2'].id, self.rows['code3'].id}, None))
        self.assertFalse(ConceptMembership.objects.exists())

    def test_a_reference_with_value_sets(self):
        self.value_set({'version': '1.0.0', 'code': 'code2'})
        self.stored_from({'version': '2.0.0'}, under=False)
        before = self.rows_now()
        self.add_reference(system=None, valueset=[VALUE_SET])
        self.assertEqual((self.rows_now(), self.state), (before, None))

    def test_the_reference_added_is_read_under_the_rules_in_force(self):
        """1.0.x is a version under them alone; what it selects joins the members as without them, one version each"""
        self.stored_from({'version': '2.0.0'}, under=False)
        before = self.rows_now()
        self.add_reference(version='1.0.x')
        self.assertEqual((self.rows_now(), self.state), (before | {self.rows['code3'].id}, None))

    def test_whatever_the_collection_s_counts_say(self):
        """They can be missing, or 0 by the time a removal's task runs: the re-add, and a refresh of what's saved, are
        given all the references, and are no first build"""
        self.stored_from({'version': '1.0.0', 'code': 'code2'}, *TWO_VERSIONS, under=False)
        self.remove(version='2.0.0')
        for counts in (None, 0):
            self.collection.__class__.objects.filter(id=self.collection.id).update(
                active_concepts=counts, active_mappings=counts)
            with self.subTest(counts):
                readd_references_to_expansion_on_references_removal(self.expansion.id, [0])
                self.assertIsNone(self.state)
                self.stored_expansion().refresh_reference_results()
                self.assertIsNone(self.state)
                self.add(('2.0.0', 'code4' if counts is None else 'code2'))
                self.assertIsNone(self.state)

    def test_its_release_and_its_rebuild_are_built_under_the_rules(self):
        self.stored_from(*TWO_VERSIONS, under=False)
        release = Collection(
            mnemonic=self.collection.mnemonic, organization=self.collection.organization, version='r1', released=True)
        self.assertFalse(Collection.persist_new_version(release, self.user, sync=True))
        expansion = Collection.objects.get(id=release.id).expansion
        self.assertEqual((expansion.versions_apart, expansion.concept_memberships.count()), (True, len(ALL)))
        self.assertIsNone(self.state)
        self.rebuild()
        self.assertEqual((self.state, self.memberships()), (True, ALL))


class BuiltUnderTest(EditsTestMixin, OCLTestCase):
    def test_a_new_collection(self):
        """One version of a source, then a second, each reference added on its own"""
        self.rebuild()
        self.rules()
        self.rebuild()
        self.assertIs(self.state, False)
        self.add(('1.0.0', 'code2'))
        self.assertEqual((self.state, self.memberships()), (False, set()))
        self.add(('2.0.0', 'code2'))
        self.assertEqual((self.state, self.memberships()), (True, {('code2', '1.0.0'), ('code2', '2.0.0')}))

    def test_the_first_references_of_an_empty_collection(self):
        """Made before the rules, and first added to under them. With another reference there already, even one that
        selects nothing or takes away, it's no first add"""
        for other, states in ((None, (False, True)), ({'code': 'code3', 'include': False}, (None, None)),
                              ({'code': 'none'}, (None, None))):
            with self.subTest(other), transaction.atomic():
                if other:
                    self.reference(**other)
                self.rules()
                self.add(('1.0.0', 'code2'))
                self.assertIs(self.state, states[0])
                self.add(('2.0.0', 'code2'))
                self.assertIs(self.state, states[1])
                transaction.set_rollback(True)

    def test_an_edit_that_brings_a_second_version(self):
        """Each member is recorded in the version it came from, and only what's added is evaluated, though `live` would
        give more by now"""
        self.live_source()
        self.stored_from({'version': '1.0.0'}, {'system': LIVE}, {
            'system': LIVE, 'code': 'kept', 'cascade': 'sourcetoconcepts'})
        members, mappings = self.rows_now(), self.mappings_now()
        self.assertIs(self.state, False)
        self.live_source_changes()
        evaluated, get_concepts = [], CollectionReference.get_concepts

        def recorded(reference, *args, **kwargs):
            evaluated.append(reference.expression)
            return get_concepts(reference, *args, **kwargs)
        with patch.object(CollectionReference, 'get_concepts', recorded):
            self.add(('2.0.0', 'code4'), ('2.0.0', 'code2'))
        self.assertEqual({expression for expression in evaluated if LIVE in expression}, set())
        self.assertEqual(self.rows_now(), members | {self.rows['code4'].id, self.code2_v2.id})
        self.assertEqual(self.mappings_now(), mappings)
        self.assertEqual((self.state, self.memberships()), (True, {
            ('code1', '1.0.0'), ('code2', '1.0.0'), ('code3', '1.0.0'), ('code4', '2.0.0'), ('code2', '2.0.0'),
            ('kept', 'HEAD'), ('other', 'HEAD')}))

    def test_it_meets_the_second_version_part_way(self):
        """The first of several references added names the one recorded; the third brings the second"""
        self.stored_from({'version': '1.0.0', 'code': 'code1'})
        self.add(('1.0.0', 'code3'), ('1.0.0', 'code2'), ('2.0.0', 'code4'), ('2.0.0', 'code2'))
        self.assertEqual(self.memberships(), {
            ('code1', '1.0.0'), ('code2', '1.0.0'), ('code2', '2.0.0'), ('code3', '1.0.0'), ('code4', '2.0.0')})

    def test_a_reference_with_value_sets(self):
        self.value_set({'version': '1.0.0', 'code': 'code2'})
        self.stored_from({'version': '2.0.0', 'code': 'code4'})
        self.add_reference(system=None, valueset=[VALUE_SET])
        self.assertEqual((self.state, self.memberships()), (True, {('code4', '2.0.0'), ('code2', '1.0.0')}))

    def test_an_exclusion_that_was_there(self):
        """One of a concept class `other` has had since the build: it takes away only what an add brings in, whether or
        not versions are kept apart yet, and what's saved for it stays, as without the rules that applies to every
        member. (With a version parameter, the references of a default expansion are always evaluated.)"""
        for references, parameters in (
                (({'version': '1.0.0'},), {}), (({'version': '1.0.0'},), {'system-version': f'{CODE_SYSTEM}|1.0.0'}),
                (TWO_VERSIONS, {})):
            with self.subTest(references=references, parameters=parameters), transaction.atomic():
                self.with_parameters(**parameters)
                self.live_source()
                gone = ConceptFactory(parent=self.live, mnemonic='gone', concept_class='Gone')
                self.stored_from(*references, {'system': LIVE}, {'system': LIVE, 'include': False, 'filter': [
                    {'property': 'concept_class', 'op': '=', 'value': 'Gone'}]})
                members, exclusion = self.rows_now(), self.collection.references.get(include=False)
                self.assertIn(self.other.id, members)
                self.assertIs(self.state, len(references) > 1)
                Concept.objects.filter(versioned_object_id=self.other.id).update(concept_class='Gone')
                for fields in ({'version': '1.0.0', 'code': 'code1'}, {'system': LIVE, 'code': 'gone'}):
                    self.add_reference(**fields)
                    self.assertEqual(self.rows_now(), members)
                self.assertEqual(set(exclusion.concepts.values_list('id', flat=True)), {gone.id})
                transaction.set_rollback(True)

    def test_an_exclusion_added(self):
        """It takes from every member it selects, in every version it doesn't state"""
        self.stored_from(*TWO_VERSIONS)
        self.add_reference(code='code2', include=False)
        self.assertEqual(self.memberships(), ALL - {('code2', '1.0.0'), ('code2', '2.0.0')})
        self.add_reference(code='code1', version='1.0.0', include=False)
        self.assertEqual(self.memberships(), {('code1', '2.0.0'), ('code3', '1.0.0'), ('code4', '2.0.0')})

    def test_an_exclusion_of_mappings_that_was_there(self):
        self.live_source()
        self.stored_from(*TWO_VERSIONS, {'system': LIVE, 'reference_type': 'mappings'})
        self.reference(system=LIVE, reference_type='mappings', include=False)
        before = self.mappings_now()
        self.assertEqual(len(before), 1)
        self.add(('1.0.0', 'code1'))
        self.assertEqual(self.mappings_now(), before)

    def test_switched_off_again(self):
        """An edit leaves one version of a concept, the newest, as OCL's do, and nothing is evaluated again"""
        self.live_source()
        self.stored_from(*TWO_VERSIONS, {'system': LIVE})
        before = self.rows_now()
        self.live_source_changes()
        self.rules(False)
        with CaptureQueriesContext(connection) as queries:
            self.add(('2.0.0', 'code4'))
        self.assertEqual((self.rows_now(), self.state), (before - {self.rows['code2'].id}, None))
        self.assertFalse([query for query in queries.captured_queries if MEMBERSHIPS_TABLE in query['sql']])


    def test_edited_while_they_were_off(self):
        """In the one version it has, so each member's version is still known once they're on again"""
        self.stored_from({'version': '1.0.0', 'code': 'code1'}, {'version': '1.0.0', 'code': 'code3'})
        self.rules(False)
        self.add(('1.0.0', 'code2'))
        self.remove(code='code3')
        self.assertIs(self.state, False)
        self.rules()
        self.add(('2.0.0', 'code2'))
        self.assertEqual((self.state, self.memberships()), (
            True, {('code1', '1.0.0'), ('code2', '1.0.0'), ('code2', '2.0.0')}))


class RemovalTest(EditsTestMixin, OCLTestCase):
    """A removal from an expansion built under the rules"""

    def test_what_it_did_not_select_stays(self):
        """Whether or not it keeps versions apart, and though `live` would give more by now"""
        self.live_source()
        for references in (({'version': '1.0.0'},), TWO_VERSIONS):
            with self.subTest(references), transaction.atomic():
                self.stored_from(*references, {'version': '1.0.0', 'code': 'code1'}, {'system': LIVE}, {
                    'system': LIVE, 'code': 'kept', 'cascade': 'sourcetoconcepts'})
                before = self.rows_now(), self.mappings_now(), self.memberships()
                self.live_source_changes()
                self.remove(code='code1')
                self.assertEqual((self.rows_now(), self.mappings_now(), self.memberships()), before)
                transaction.set_rollback(True)

    def test_what_others_selected_too(self):
        """It comes back where they select it: code1 in 2.0.0, and code2 in 1.0.0 once 2.0.0's goes"""
        self.stored_from(*TWO_VERSIONS, {'version': '2.0.0', 'code': 'code2'})
        self.remove(version='2.0.0', code='code2')
        self.assertEqual(self.memberships(), ALL)
        self.remove(version='2.0.0')
        self.assertEqual(self.memberships(), {('code1', '1.0.0'), ('code2', '1.0.0'), ('code3', '1.0.0')})

    def test_with_versions_match_the_older_version_comes_back(self):
        """versionsMatch true keeps code1 and code2 once, in 2.0.0"""
        self.with_parameters(**{VERSIONS_MATCH: 'true'})
        self.stored_from(*TWO_VERSIONS)
        self.assertNotIn(('code2', '1.0.0'), self.memberships())
        self.remove(version='2.0.0')
        self.assertEqual(self.memberships(), {('code1', '1.0.0'), ('code2', '1.0.0'), ('code3', '1.0.0')})

    def test_with_version_parameters_the_version_they_give_comes_back(self):
        """force-system-version reads every reference in 1.0.0"""
        self.with_parameters(**{'force-system-version': f'{CODE_SYSTEM}|1.0.0'})
        self.stored_from({'version': '2.0.0'}, {'version': '1.0.0', 'code': 'code2'})
        before = self.rows_now()
        self.assertIn(self.rows['code2'].id, before)
        self.remove(code='code2')
        self.assertEqual(self.rows_now(), before)
        self.assertEqual(self.memberships(), {('code1', '1.0.0'), ('code2', '1.0.0'), ('code3', '1.0.0')})

    def test_a_reference_with_value_sets_alone(self):
        self.value_set({'version': '1.0.0', 'code': 'code1'})
        self.stored_from({'system': None, 'valueset': [VALUE_SET]}, {'version': '2.0.0', 'code': 'code1'})
        self.assertEqual(self.memberships(), {('code1', '1.0.0'), ('code1', '2.0.0')})
        self.remove(code='code1')
        self.assertEqual(self.memberships(), {('code1', '1.0.0')})

    def test_an_include_and_an_exclusion_at_once(self):
        """code2 comes back as 1.0.0 gives it: the exclusion that took it there goes too"""
        self.stored_from(*TWO_VERSIONS, {'version': '2.0.0', 'code': 'code2'},
                   {'version': '1.0.0', 'code': 'code2', 'include': False})
        self.assertEqual(self.memberships(), ALL - {('code2', '1.0.0')})
        self.remove(code='code2')
        self.assertEqual(self.memberships(), ALL)

    def test_mappings(self):
        """One another include selected stays, and the others go"""
        self.live_source()
        self.stored_from(*TWO_VERSIONS, {'system': LIVE, 'reference_type': 'mappings'}, {
            'system': LIVE, 'code': 'kept', 'cascade': 'sourcetoconcepts'})
        before = self.mappings_now()
        self.assertEqual(len(before), 1)
        self.remove(cascade='sourcetoconcepts')
        self.assertEqual(self.mappings_now(), before)
        self.remove(reference_type='mappings', system=LIVE)
        self.assertEqual(self.mappings_now(), set())

    def test_what_is_saved_for_the_others(self):
        """It changes for the concepts removed alone, and stays all they selected"""
        self.live_source()
        self.stored_from(*TWO_VERSIONS, {'system': LIVE}, {'system': LIVE, 'code': 'other'})
        whole = self.collection.references.get(system=LIVE, code=None)
        self.live_source_changes()
        self.remove(code='other')
        self.assertEqual(set(whole.concepts.values_list('id', flat=True)), {self.kept.id, self.other.id})

    def test_a_value_set_that_changed_since(self):
        """It listed code2 in 1.0.0, and lists it in 2.0.0 now. Once code2's own reference goes, the value set's brings
        it in there, and takes it along when it goes"""
        value_set = self.value_set({'version': '1.0.0', 'code': 'code2'})
        self.stored_from({'system': None, 'valueset': [VALUE_SET]}, {'version': '1.0.0', 'code': 'code2'})
        value_set.references.update(version='2.0.0')
        self.build(None, value_set.expansion)
        self.remove(code='code2')
        self.assertEqual(self.memberships(), {('code2', '2.0.0')})
        self.assertEqual(set(self.collection.references.get().concepts.values_list('id', flat=True)), {
            self.code2_v2.id})
        self.remove(system=None)
        self.assertEqual((self.rows_now(), self.memberships()), (set(), set()))

    def test_a_release_since(self):
        """The reference left selects code2 in the newest version with that concept version: there alone"""
        self.stored_from({'version': '1.0.0', 'code': 'code2'}, {
            'code': 'code2', 'resource_version': self.code2_v2.version})
        self.assertEqual(self.memberships(), {('code2', '1.0.0'), ('code2', '2.0.0')})
        self.release('3.0.0', self.rows['code1'], self.code2_v2)
        self.remove(version='1.0.0')
        self.assertEqual(self.memberships(), {('code2', '3.0.0')})

    def test_an_excluded_concept_when_the_reference_left_no_longer_resolves(self):
        """What was saved for it still joins the members, and the exclusion still takes code1 from that"""
        self.stored_from({'version': '1.0.0'}, {'system': self.source.uri, 'version': '1.0.0', 'code': 'code1'}, {
            'version': '1.0.0', 'code': 'code1', 'include': False})
        self.assertIs(self.state, False)
        before = self.rows_now()
        self.assertNotIn(self.rows['code1'].id, before)
        Source.objects.filter(mnemonic=self.source.mnemonic).update(canonical_url='http://example.org/moved')
        self.remove(code='code1', include=True)
        self.assertEqual(self.rows_now(), before)

    def test_with_the_switch_off_and_its_task_with_it_on(self):
        """The same as with it on: `since` isn't selected by what's removed"""
        self.live_source()
        self.stored_from(*TWO_VERSIONS, {'system': LIVE}, {'version': '1.0.0', 'code': 'code1'})
        before = self.rows_now(), self.memberships()
        self.live_source_changes()
        self.rules(False)
        with patch(READD_TASK.replace('core.common.tasks', 'core.collections.models')) as readd:
            readd.name = READD_TASK
            self.remove(code='code1')
        self.rules()
        readd_references_to_expansion_on_references_removal(*readd.call_args.args)
        self.assertEqual((self.rows_now(), self.memberships()), before)

    def test_a_re_add_that_fails_part_way_can_run_again(self):
        """The include that's left still says what it selected of the concepts and mappings removed, as it did before"""
        self.live_source()
        self.stored_from(*TWO_VERSIONS, {'system': LIVE, 'code': 'kept', 'cascade': 'sourcetoconcepts'}, {
            'system': LIVE, 'code': 'other'}, {'system': LIVE, 'reference_type': 'mappings'})
        before, mappings = self.rows_now(), self.mappings_now()
        cascade = self.collection.references.get(code='kept')
        saved = [set(saved.values_list('id', flat=True)) for saved in (cascade.concepts, cascade.mappings)]
        removed = self.collection.references.filter(Q(code='other') | Q(reference_type='mappings', system=LIVE))
        removed_ids = list(removed.values_list('id', flat=True))
        with patch(READD_TASK.replace('core.common.tasks', 'core.collections.models')) as readd:
            readd.name = READD_TASK
            self.collection_now().remove_references(removed)
        selected = readd.call_args.args[2]
        self.assertTrue(selected['concepts'] and selected['mappings'])
        with patch.object(type(cascade.mappings), 'add', side_effect=ValueError), self.assertRaises(ValueError):
            Expansion.save_selected(cascade, [self.kept.id], [1], {
                rel: set(roots) for rel, roots in selected.items()})
        self.assertEqual(saved, [set(saved.values_list('id', flat=True)) for saved in (
            cascade.concepts, cascade.mappings)])
        readd_references_to_expansion_on_references_removal(self.expansion.id, removed_ids, selected)
        self.assertEqual((self.rows_now(), self.mappings_now()), (before, mappings))

    def test_a_concept_with_no_versioned_object(self):
        """As a few old ones have none: the removal works, and takes it"""
        self.stored_from(*TWO_VERSIONS, {'version': '2.0.0', 'code': 'code4'}, {'version': '2.0.0', 'code': 'code1'})
        Concept.objects.filter(id=self.rows['code4'].id).update(versioned_object_id=None)
        before = self.rows_now()
        self.remove(code__in=['code4', 'code1'])
        self.assertEqual(self.rows_now(), before - {self.rows['code4'].id})

    def test_a_code_that_finds_another_concept_now(self):
        """kept, and KEPT, which found it where codes ignore case. Once the source has a KEPT, the removal of the first
        brings in neither"""
        self.live_source()
        Source.objects.filter(id=self.live.id).update(case_sensitive=False)
        self.stored_from(*TWO_VERSIONS, {'system': LIVE, 'code': 'kept'}, {'system': LIVE, 'code': 'KEPT'})
        self.assertIn(self.kept.id, self.rows_now())
        before, upper = self.rows_now(), ConceptFactory(parent=self.live, mnemonic='KEPT')
        self.remove(code='kept')
        self.assertEqual(self.rows_now(), before - {self.kept.id})
        self.assertNotIn(upper.id, self.collection.references.get(code='KEPT').concepts.values_list('id', flat=True))

    def test_an_exclusion_of_a_concept_version_is_not_left_unresolved(self):
        self.stored_from(*TWO_VERSIONS, {'version': '1.0.0', 'code': 'code1'}, {
            'code': 'code3', 'resource_version': self.rows['code3'].version, 'include': False})
        self.assertFalse(self.stored_expansion().unresolved_repo_versions)
        self.remove(code='code1')
        self.assertFalse(self.stored_expansion().unresolved_repo_versions)
        self.assertNotIn(self.rows['code3'].id, self.rows_now())

    @patch('core.collections.models.Expansion.is_health_on', Mock(return_value=False))
    @patch('core.collections.models.Collection.update_children_counts', Mock())
    @patch('core.collections.models.batch_index_resources', Mock())
    @patch('core.collections.models.readd_references_to_expansion_on_references_removal')
    def test_its_task(self, readd):
        """It's given what they selected, whether or not versions are kept apart, and runs after the commit"""
        readd.name = READD_TASK
        for references in (({'version': '2.0.0'},), TWO_VERSIONS):
            with self.subTest(references), transaction.atomic():
                self.stored_from(*references, {'version': '2.0.0', 'code': 'code4'})
                reference = self.collection.references.get(code='code4')
                with override_settings(TEST_MODE=False), self.captureOnCommitCallbacks() as callbacks:
                    self.remove(code='code4')
                    self.assertFalse(readd.apply_async.called)
                for callback in callbacks:
                    callback()
                args = [self.expansion.id, [reference.id], {'concepts': [self.heads['code4'].id], 'mappings': []}]
                self.assertEqual(list(readd.apply_async.call_args.args[0]), args)
                self.assertEqual(Task.objects.get(name=READD_TASK).args, args)
                readd.reset_mock()
                transaction.set_rollback(True)

    def test_a_task_that_ran_clears_no_earlier_one(self):
        """One that failed may have been of other concepts, so it's still there to run again. A re-add of them all, as
        for an expansion built before the rules, clears it"""
        failed, some, whole = [Task.new(queue='default', user=self.user, name=READD_TASK, args=args) for args in (
            [self.expansion.id, [1], {'concepts': [2], 'mappings': []}],
            [self.expansion.id, [3], {'concepts': [4], 'mappings': []}], [self.expansion.id, [5]])]
        Task.objects.filter(id=failed.id).update(state='FAILURE')
        some.clear_superseded_readd_references_tasks()
        self.assertTrue(Task.objects.filter(id=failed.id).exists())
        whole.clear_superseded_readd_references_tasks()
        self.assertFalse(Task.objects.filter(id=failed.id).exists())


class LargeExpansionTest(EditsTestMixin, OCLTestCase):
    """What a query sends or reads must not grow with the square of the members (200,000 memberships took minutes)"""

    def statements(self, edit):
        with CaptureQueriesContext(connection) as queries:
            edit()
        return [query['sql'] for query in queries.captured_queries]

    def test_no_statement_compares_the_memberships_with_each_other(self):
        self.stored_from(*TWO_VERSIONS, {'version': '1.0.0', 'code': 'code1'})
        for edit in (lambda: self.add(('2.0.0', 'code2')), lambda: self.remove(code='code1'), self.rebuild):
            statements = [sql for sql in self.statements(edit) if MEMBERSHIPS_TABLE in sql]
            self.assertTrue(statements)
            self.assertEqual([sql for sql in statements if 'NOT (' in sql or 'EXISTS' in sql], [])

    @patch('core.common.mixins.MAX_ROOTS_IN_QUERY', 1)
    def test_a_removal_s_task_sends_a_long_list_once(self):
        """Not with the queries of each reference left that it evaluates: none of these selects `alone`"""
        self.live_source()
        alone = ConceptFactory(parent=self.live, mnemonic='alone')
        cascades = [{'system': LIVE, 'code': 'kept', 'cascade': cascade} for cascade in (
            'sourcetoconcepts', 'sourcemappings', {'method': 'sourcetoconcepts', 'cascade_levels': 1})]
        sent = []
        for others in (cascades[:1], cascades):
            with transaction.atomic():
                self.stored_from(*TWO_VERSIONS, {'system': LIVE}, *others)
                sent.append(len([sql for sql in self.statements(lambda: self.remove(system=LIVE, code=None))
                                 if re.search(rf'versioned_object_id" IN \([^)]*\b{alone.id}\b', sql)]))
                transaction.set_rollback(True)
        self.assertTrue(sent[0])
        self.assertEqual(sent[0], sent[1])


class SwitchOffTest(EditsTestMixin, OCLTestCase):
    def test_never_on(self):
        """With the switch off an edit runs the statements it did before expansions kept the rules they were built under
        (their number then), and none on memberships"""
        self.stored_from(*TWO_VERSIONS, {'version': '1.0.0', 'code': 'code3', 'include': False}, under=False)
        self.rules(False)
        for label, edit, expected in (
                ('an add', lambda: self.add((None, 'code4')), 69),
                ('an add of an older version', lambda: self.add(('1.0.0', 'code2')), 67),
                ('an exclusion', lambda: self.add_reference(code='code1', version='1.0.0', include=False), 65),
                # (its re-add reads the references in no fixed order, so the number varies)
                ('a removal', lambda: self.remove(version='2.0.0'), None)):
            with self.subTest(label), CaptureQueriesContext(connection) as queries:
                edit()
            statements = [query['sql'] for query in queries.captured_queries]
            self.assertEqual([sql for sql in statements if MEMBERSHIPS_TABLE in sql], [])
            if expected:
                self.assertEqual(len([sql for sql in statements if any(table in sql for table in (
                    'collection_expansions', 'collections_referenced', 'toggles'))]), expected)
        self.assertIsNone(self.state)


class RandomEditsTest(EditsTestMixin, OCLTestCase):
    """
    Random edits of random expansions while the switch is on, their sources changing meanwhile. Whatever they are:
    - of one built before the rules, an edit leaves the members, recorded versions and saved results it leaves with the
      switch off, and it stays one built before;
    - of one built under them, an edit changes only the concepts and mappings the references it adds or removes select
      (an exclusion in any version it applies to), and each member of one that keeps versions apart has a membership;
    - once all its references are removed, one at a time, nothing is left of one built under them;
    - while its sources stay as they were, a removal leaves what a rebuild from the references left gives.
    RUNS and FIRST can be larger elsewhere: a run is one expansion and its edits, the same for the same number.
    """
    RUNS, FIRST = 12, 1

    def setUp(self):
        super().setUp()
        self.sources = []
        for name in ('alpha', 'beta', 'gamma'):
            source = OrganizationSourceFactory(
                canonical_url=f'http://example.org/CodeSystem/{name}', organization=self.source.organization)
            heads = [ConceptFactory(parent=source, mnemonic=f'{name[0]}{index}') for index in range(5)]
            mappings = [MappingFactory(
                parent=source, from_concept=heads[index], to_concept=heads[index + 1], map_type='Same As')
                for index in range(3)]
            rows = [head.get_latest_version() for head in heads]
            map_rows = [mapping.get_latest_version() for mapping in mappings]
            # gamma has no release
            for label, held, edited in (('1.0', range(0, 4), (1, 2)), ('2.0', range(0, 5), (2, 3)),
                                        ('3.0', range(1, 5), (4,))) if name != 'gamma' else ():
                self.release(label, *(rows[index] for index in held), *map_rows, source=source)
                for index in edited:
                    rows[index] = new_version(heads[index])
            self.sources.append((source, heads))

    def random_fields(self, rng, versions=(None, None, '1.0', '2.0', '3.0', 'HEAD')):
        source, heads = rng.choice(self.sources)
        fields = {'system': source.canonical_url, 'version': rng.choice(versions)}
        kind = rng.choice(['code', 'code', 'code', 'all', 'cascade', 'concept version', 'mappings', 'value sets'])
        if kind in ('code', 'cascade'):
            fields['code'] = rng.choice(heads).mnemonic
        if kind == 'cascade':
            fields['cascade'] = rng.choice(['sourcetoconcepts', 'sourcemappings'])
        if kind == 'concept version':
            head = rng.choice(heads)
            row = rng.choice(Concept.objects.filter(versioned_object_id=head.id).exclude(id=head.id).order_by('id'))
            fields.update(code=row.mnemonic, resource_version=row.version)
        if kind == 'mappings':
            fields['reference_type'] = 'mappings'
        if kind == 'value sets':
            fields['valueset'] = [VALUE_SET]
            if rng.random() < .5:
                fields['system'] = fields['version'] = None
        return fields

    def new_reference(self, fields, include):
        reference = CollectionReference(include=include, created_by=self.user, **fields)
        reference.collection = self.collection_now()
        reference.expression = reference.build_expression()
        return reference

    def build_randomly(self, rng, under):
        versions = {'versions': [None]} if rng.random() < .5 else {}  # half start with one version of each source
        self.value_set(*({**fields, 'reference_type': 'concepts'} for fields in (
            self.random_fields(rng, **versions) for _ in range(4)) if not fields.get('valueset')))
        self.with_parameters(**rng.choice([
            {}, {}, {}, {VERSIONS_MATCH: 'true'}, {VERSIONS_MATCH: 'false'},
            {'system-version': 'http://example.org/CodeSystem/alpha|2.0'},
            {'force-system-version': 'http://example.org/CodeSystem/beta|1.0'}] if under else [{}]))
        for _ in range(rng.randint(1, 5)):
            reference = self.new_reference(self.random_fields(rng, **versions), include=rng.random() > .2)
            if not self.collection.references.filter(expression=reference.expression).exists():
                reference.evaluate()
                reference.save()
        self.stored_from(under=under)
        self.rules(under)
        self.rebuild()  # the second follows the version locks the first recorded, as a later one does
        if rng.random() < .3:  # as some have none
            Collection.objects.filter(id=self.collection.id).update(active_concepts=None, active_mappings=None)

    def source_changes(self, rng):
        """A concept added, with a mapping to it; one edited; or a release of the concepts as they are"""
        source, heads = rng.choice(self.sources)
        change = rng.choice(['concept', 'edit', 'release'])
        if change == 'concept':
            since = ConceptFactory(parent=source, mnemonic=f'{heads[0].mnemonic}-{rng.random()}')
            MappingFactory(parent=source, from_concept=rng.choice(heads), to_concept=since, map_type='Same As')
        elif change == 'edit':
            new_version(rng.choice(heads))
        else:
            self.release(f'since-{rng.random()}', *(head.get_latest_version() for head in heads[1:]), source=source)

    def everything(self):
        expansion = self.stored_expansion()
        return {
            'concepts': self.rows_now(), 'mappings': self.mappings_now(),
            **{relation: set(getattr(expansion, relation).values_list('uri', flat=True))
               for relation in Expansion.REPO_VERSION_RELATIONS},
            'saved': {reference.expression: set(reference.concepts.values_list('id', flat=True))
                      for reference in self.collection.references.all()}}

    @staticmethod
    def roots(ids, klass=Concept):
        return set(klass.objects.filter(id__in=ids).values_list('versioned_object_id', flat=True))

    def with_the_switch_off(self, edit):
        """What an edit would leave with the switch off: rolled back"""
        with transaction.atomic():
            self.rules(False)
            edit()
            everything = self.everything()
            transaction.set_rollback(True)
        return everything

    def random_edit(self, rng):
        """(its kind, what it does, of a removal what was selected: versioned object ids by 'concepts', 'mappings')"""
        kind = rng.choice(['include', 'include', 'exclude', 'remove'])
        if kind == 'remove':
            references = list(self.collection.references.filter(include=True).order_by('id'))
            if not references:
                return None
            reference = rng.choice(references)
            return kind, lambda: self.remove(id=reference.id), self.selected(reference)
        reference = partial(self.new_reference, self.random_fields(rng), kind == 'include')  # a new one for each try
        if self.collection.references.filter(expression=reference().expression).exists():
            return None
        return kind, lambda: self.collection_now().add_references([reference()], self.user), None

    def selected(self, reference):
        return {'concepts': self.roots(reference.concepts.values_list('id', flat=True)),
                'mappings': self.roots(reference.mappings.values_list('id', flat=True), Mapping)}

    def check_edit(self, kind, before, after, selected):
        """Of an edit of one built under the rules"""
        if kind == 'exclude':  # it can apply in other versions than its own, so to more than what's saved for it
            self.assertLessEqual(after['concepts'], before['concepts'])
            self.assertLessEqual(after['mappings'], before['mappings'])
        else:
            selected = selected or self.selected(self.collection.references.order_by('-id').first())
            for field, klass in (('concepts', Concept), ('mappings', Mapping)):
                self.assertLessEqual(self.roots(before[field] ^ after[field], klass), selected[field])
        if self.state:
            self.assertEqual(after['concepts'], set(ConceptMembership.objects.filter(
                expansion_id=self.expansion.id).values_list('concept_id', flat=True)))

    def edit_once(self, number, under, seen):
        rng = random.Random(number)
        self.build_randomly(rng, under)
        for _ in range(rng.randint(2, 5)):
            if rng.random() < .6:
                self.source_changes(rng)
            edit = self.random_edit(rng)
            if edit is None:
                continue
            kind, action, selected = edit
            state, is_first = self.state, not self.collection.references.exists()
            before, off = self.everything(), self.with_the_switch_off(action) if state is None else None
            self.rules()
            action()
            if state is not None or is_first:
                self.check_edit(kind, before, self.everything(), selected)
            else:
                self.assertEqual((self.everything(), self.state), (off, None))
            seen.add((kind, state, self.state))
        if self.state is not None:  # (one built before can keep what its references no longer select, as it does now)
            references = list(self.collection.references.order_by('id'))
            for reference in rng.sample(references, len(references)):
                self.remove(id=reference.id)
            self.assertEqual((self.rows_now(), self.mappings_now(), self.memberships()), (set(), set(), set()))

    def run_each(self, run):
        for number in range(self.FIRST, self.FIRST + self.RUNS):
            with self.subTest(number), transaction.atomic():
                run(number)
                transaction.set_rollback(True)

    def test_built_before(self):
        seen = set()
        self.run_each(lambda number: self.edit_once(number, False, seen))
        self.assertLessEqual({(kind, None, None) for kind in ('include', 'exclude', 'remove')}, seen)

    def test_built_under(self):
        seen = set()
        self.run_each(lambda number: self.edit_once(number, True, seen))
        self.assertLessEqual({(kind, True, True) for kind in ('include', 'exclude', 'remove')} | {
            ('include', False, True)}, seen)

    def remove_once(self, number):
        rng = random.Random(number)
        self.build_randomly(rng, True)
        includes = list(self.collection.references.filter(include=True).order_by('id'))
        if includes:
            removed = rng.sample(includes, rng.choice([1, 1, min(2, len(includes))]))
            self.remove(id__in=[reference.id for reference in removed])
            left = self.stored_expansion().get_rebuild_snapshot()
            self.rebuild()
            rebuilt = self.stored_expansion().get_rebuild_snapshot()
            for field in ('concepts', 'mappings', 'concept_versions'):
                self.assertEqual(left.get(field), rebuilt.get(field), field)

    def test_a_removal_and_a_rebuild(self):
        self.run_each(self.remove_once)
