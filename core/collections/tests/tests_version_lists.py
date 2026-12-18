import json
import os
import tempfile
from collections import Counter
from io import StringIO

from django.core.management import call_command, CommandError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from mock import patch

from core.collections.models import CollectionReference, Expansion
from core.collections.tests.factories import OrganizationCollectionFactory, ExpansionFactory
from core.collections.version_lists import ExpansionVersionLists
from core.common.constants import ACCESS_TYPE_NONE
from core.common.tests import OCLTestCase
from core.common.utils import drop_version, one_snapshot
from core.concepts.tests.factories import ConceptFactory
from core.mappings.tests.factories import MappingFactory
from core.sources.tests.factories import OrganizationSourceFactory


class ExpansionVersionListsTest(OCLTestCase):
    def setUp(self):
        super().setUp()
        self.source = OrganizationSourceFactory()
        self.concept = ConceptFactory(parent=self.source, mnemonic='c1')
        self.member = self.concept.get_latest_version()
        self.v1 = self.release('v1')
        self.v2 = self.release('v2')
        self.member.sources.add(self.v1, self.v2)
        self.collection = OrganizationCollectionFactory()
        self.expansion = ExpansionFactory(collection_version=self.collection)
        self.collection.expansion_uri = self.expansion.uri
        self.collection.save()
        self.expansion.concepts.add(self.member)

    def release(self, version, source=None):
        source = source or self.source
        return OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=source.organization, version=version, released=True)

    def reference(self, members, include=True, **kwargs):
        reference = CollectionReference.objects.create(
            expression=self.concept.uri, collection=self.collection, system=self.source.uri, code=self.concept.mnemonic,
            reference_type='concepts', include=include, **kwargs)
        reference.concepts.set(members)
        return reference

    def rebuild(self):
        return ExpansionVersionLists(Expansion.objects.get(id=self.expansion.id)).build()

    @staticmethod
    def ids(lists, relation):
        return set(lists.after[relation])

    def test_versionless_reference_moves_its_recorded_version_to_evaluated(self):
        self.reference([self.member])
        self.expansion.explicit_source_versions.set([self.v1])

        lists = self.rebuild()
        report = lists.to_report()

        self.assertEqual(self.ids(lists, 'evaluated_source_versions'), {self.v1.id})
        self.assertEqual(self.ids(lists, 'explicit_source_versions'), set())
        self.assertEqual(report['gains_lock'], [drop_version(self.v1.uri)])
        self.assertEqual(report['changes']['explicit_source_versions'], {'added': [], 'removed': [self.v1.uri]})
        self.assertEqual(report['references'], [])

    def test_versionless_reference_takes_the_newest_recorded_version_holding_all_its_members(self):
        self.reference([self.member])
        self.expansion.explicit_source_versions.set([self.v1, self.v2])

        lists = self.rebuild()

        self.assertEqual(self.ids(lists, 'evaluated_source_versions'), {self.v2.id})
        self.assertEqual(self.ids(lists, 'explicit_source_versions'), set())
        self.assertEqual(lists.notes[0]['holders'], [self.v2.uri, self.v1.uri])
        self.assertEqual(lists.notes[0]['chosen_by'], 'recorded')

    def test_versionless_reference_with_nothing_recorded_takes_the_newest_release_holding_its_members(self):
        self.reference([self.member])
        newer = self.release('v3')

        lists = self.rebuild()

        self.assertEqual(self.ids(lists, 'evaluated_source_versions'), {self.v2.id})
        self.assertNotIn(newer.id, self.ids(lists, 'evaluated_source_versions'))
        self.assertEqual(lists.notes[0]['chosen_by'], 'release')

    def test_versionless_reference_falls_back_to_head(self):
        self.member.sources.remove(self.v1, self.v2)
        self.reference([self.member])

        lists = self.rebuild()

        self.assertEqual(self.ids(lists, 'evaluated_source_versions'), {self.source.id})
        self.assertEqual(lists.notes[0]['chosen_by'], 'HEAD')

    def added_after_v2(self, *releases):
        """A member added to the source after v2: in its HEAD, and in the releases given"""
        later = ConceptFactory(parent=self.source, mnemonic='c2').get_latest_version()
        later.sources.add(*releases)
        self.expansion.concepts.add(later)
        self.reference([self.member])
        self.reference([later])
        return later

    def test_a_release_holding_the_members_comes_before_recorded_head(self):
        v3 = self.release('v3')
        self.added_after_v2(v3)
        self.expansion.explicit_source_versions.set([self.v2, self.source])

        lists = self.assert_a_second_rebuild_changes_nothing()

        # with HEAD recorded beside it, v2 would be the lock, and a build that keeps the locks would lose c2
        self.assertEqual(self.ids(lists, 'evaluated_source_versions'), {self.v2.id, v3.id})
        self.assertEqual(self.ids(lists, 'explicit_source_versions'), set())
        self.assertEqual([note['chosen_by'] for note in lists.notes if note['recorded'] == v3.uri], ['release'])

    def test_references_settle_on_the_release_that_replaces_recorded_head(self):
        v3 = self.release('v3')
        self.member.sources.add(v3)
        self.added_after_v2(v3)
        self.expansion.evaluated_source_versions.set([self.v2, self.source])  # as an earlier rebuild left it

        lists = self.assert_a_second_rebuild_changes_nothing()

        self.assertEqual(self.ids(lists, 'evaluated_source_versions'), {v3.id})
        self.assert_a_second_rebuild_changes_nothing()

    def test_the_release_holding_the_most_members_replaces_recorded_head(self):
        v3, v4 = self.release('v3'), self.release('v4')
        self.member.sources.add(v3)
        self.added_after_v2(v3, v4)
        self.expansion.explicit_source_versions.set([self.v2, self.source])

        # v4 is newer, but a build from it would change c1

        lists = self.assert_a_second_rebuild_changes_nothing()

        self.assertEqual(self.ids(lists, 'evaluated_source_versions'), {v3.id})

    def test_a_version_another_reference_names_does_not_replace_recorded_head_when_one_holds_more(self):
        v3, v4 = self.release('v3'), self.release('v4')
        self.member.sources.add(v4)
        self.added_after_v2(v3, v4)
        self.reference([], version='v3')
        self.expansion.evaluated_source_versions.set([self.v2, self.source])
        self.expansion.explicit_source_versions.set([v3])

        lists = self.assert_a_second_rebuild_changes_nothing()

        self.assertEqual(self.ids(lists, 'evaluated_source_versions'), {v4.id})

    def test_a_release_older_than_the_lock_replaces_it_when_it_holds_more(self):
        later = self.added_after_v2(self.v1)
        self.expansion.evaluated_source_versions.set([self.v2, self.source])

        # v2 is the lock and holds c1, v1 holds both
        self.assertIn(self.v1, later.sources.all())
        lists = self.assert_a_second_rebuild_changes_nothing()

        self.assertEqual(self.ids(lists, 'evaluated_source_versions'), {self.v1.id})

    def test_the_lock_stays_when_no_other_release_holds_more(self):
        self.member.sources.add(self.release('v3'))
        self.added_after_v2()  # only HEAD holds it
        self.expansion.evaluated_source_versions.set([self.v2, self.source])

        lists = self.assert_a_second_rebuild_changes_nothing()

        self.assertEqual(self.ids(lists, 'evaluated_source_versions'), {self.v2.id, self.source.id})

    def test_heads_own_row_counts_for_the_release_holding_its_latest_version(self):
        edited = ConceptFactory(parent=self.source, mnemonic='c2')
        first = edited.get_latest_version()
        type(first).objects.filter(id=first.id).update(is_latest_version=False)
        latest = ConceptFactory(
            parent=self.source, mnemonic='c2', versioned_object=edited, version='new', is_latest_version=True)
        v3 = self.release('v3')
        self.v2.concepts.add(first)
        v3.concepts.add(self.member, latest)
        self.expansion.concepts.add(edited)
        self.reference([self.member])
        self.reference([edited])
        self.expansion.evaluated_source_versions.set([self.v2, self.source])

        # v2 and v3 both hold c1; c2 is the source's own row, with the content v3 has
        lists = self.assert_a_second_rebuild_changes_nothing()

        self.assertEqual(self.ids(lists, 'evaluated_source_versions'), {v3.id, self.source.id})

    def test_a_retired_version_another_reference_names_does_not_replace_recorded_head(self):
        v3, v4 = self.release('v3'), self.release('v4')
        self.member.sources.add(v3, v4)
        self.added_after_v2(v3, v4)
        type(v4).objects.filter(id=v4.id).update(retired=True)
        self.reference([], version='v4')
        self.expansion.evaluated_source_versions.set([self.v2, self.source])
        self.expansion.explicit_source_versions.set([v4])

        lists = self.assert_a_second_rebuild_changes_nothing()

        self.assertEqual(self.ids(lists, 'evaluated_source_versions'), {v3.id})
        self.assertEqual(self.ids(lists, 'explicit_source_versions'), {v4.id})

    def test_a_draft_another_reference_names_does_not_replace_recorded_head(self):
        draft = self.release('draft')
        type(draft).objects.filter(id=draft.id).update(released=False)
        self.added_after_v2(draft)
        self.reference([], version='draft')
        self.expansion.evaluated_source_versions.set([self.v2, self.source])
        self.expansion.explicit_source_versions.set([draft])

        lists = self.assert_a_second_rebuild_changes_nothing()

        self.assertEqual(self.ids(lists, 'evaluated_source_versions'), {self.v2.id, self.source.id})

    def test_includes_and_excludes_count_together_for_the_release_that_replaces_recorded_head(self):
        v3, v4 = self.release('v3'), self.release('v4')
        self.member.sources.add(v3)
        excluded = ConceptFactory(parent=self.source, mnemonic='c2').get_latest_version()
        excluded.sources.add(v3, v4)
        self.reference([self.member])
        self.reference([excluded], include=False)
        self.expansion.evaluated_source_versions.set([self.v2, self.source])

        lists = self.assert_a_second_rebuild_changes_nothing()

        self.assertEqual(self.ids(lists, 'evaluated_source_versions'), {v3.id})

    def test_head_stays_when_no_reference_uses_the_release_recorded_beside_it(self):
        v3 = self.release('v3')
        later = ConceptFactory(parent=self.source, mnemonic='c2').get_latest_version()
        later.sources.add(v3)
        self.expansion.concepts.set([later])
        self.reference([later])
        self.expansion.evaluated_source_versions.set([self.v2, self.source])

        lists = self.assert_a_second_rebuild_changes_nothing()

        self.assertEqual(self.ids(lists, 'evaluated_source_versions'), {self.source.id})

    def test_head_recorded_without_a_release_is_kept(self):
        # no lock on a release can stand in for it, and the next add still finds what the source has now
        v3 = self.release('v3')
        self.member.sources.add(v3)
        self.added_after_v2(v3)
        self.expansion.explicit_source_versions.set([self.source])

        lists = self.assert_a_second_rebuild_changes_nothing()

        self.assertEqual(self.ids(lists, 'evaluated_source_versions'), {self.source.id})

    def test_recorded_head_is_kept_for_members_no_release_holds(self):
        self.added_after_v2()
        self.expansion.explicit_source_versions.set([self.v2, self.source])

        lists = self.assert_a_second_rebuild_changes_nothing()

        self.assertEqual(self.ids(lists, 'evaluated_source_versions'), {self.v2.id, self.source.id})

    def test_recorded_head_the_owner_cannot_view_is_kept_for_members_no_release_holds(self):
        self.added_after_v2()
        self.source.public_access = ACCESS_TYPE_NONE
        self.source.save()
        self.expansion.explicit_source_versions.set([self.v2, self.source])

        lists = self.assert_a_second_rebuild_changes_nothing()

        self.assertEqual(self.ids(lists, 'evaluated_source_versions'), {self.v2.id, self.source.id})

    def members_split_across_v1_and_v2(self):
        other = ConceptFactory(parent=self.source, mnemonic='c2').get_latest_version()
        self.member.sources.remove(self.v2)
        other.sources.remove(self.source)
        other.sources.add(self.v2)
        self.expansion.concepts.add(other)
        return other

    def test_reference_no_one_version_holds_records_each_recorded_version_holding_some_of_its_members(self):
        other = self.members_split_across_v1_and_v2()
        self.reference([self.member, other])
        third = self.release('v3')
        self.expansion.explicit_source_versions.set([self.v1, self.v2, third])

        lists = self.rebuild()

        self.assertEqual(self.ids(lists, 'evaluated_source_versions'), {self.v1.id, self.v2.id})
        self.assertEqual(self.ids(lists, 'explicit_source_versions'), set())
        self.assertEqual(lists.notes[0]['reason'], 'no one version holds all its members')
        self.assertEqual(lists.notes[0]['partial_holders'], [self.v2.uri, self.v1.uri])

    def test_reference_no_one_version_holds_records_only_versions_that_add_members(self):
        other = self.members_split_across_v1_and_v2()
        third = self.release('v3')
        self.member.sources.add(third)
        self.reference([self.member, other])
        self.expansion.explicit_source_versions.set([self.v1, self.v2, third])

        lists = self.rebuild()

        self.assertEqual(self.ids(lists, 'evaluated_source_versions'), {third.id, self.v2.id})
        self.assertEqual(lists.notes[0]['partial_holders'], [third.uri, self.v2.uri])

    def test_reference_no_recorded_version_holds_keeps_what_is_recorded(self):
        other = self.members_split_across_v1_and_v2()
        self.reference([self.member, other])
        third = self.release('v3')
        self.expansion.explicit_source_versions.set([third])

        lists = self.rebuild()

        self.assertEqual(self.ids(lists, 'explicit_source_versions'), {third.id})
        self.assertEqual(lists.notes[0]['kept'], [third.uri])
        self.assertFalse(lists.to_report()['changed'])

    def test_reference_without_members_keeps_what_is_recorded(self):
        self.reference([])
        self.expansion.explicit_source_versions.set([self.v1])
        self.expansion.evaluated_source_versions.set([self.v2])

        lists = self.rebuild()

        self.assertEqual(self.ids(lists, 'explicit_source_versions'), {self.v1.id})
        self.assertEqual(self.ids(lists, 'evaluated_source_versions'), {self.v2.id})
        self.assertEqual(lists.notes[0]['reason'], 'it has no members')

    def test_reference_without_members_keeps_nothing_when_another_reference_records_its_repo(self):
        self.reference([self.member])
        self.reference([])
        self.expansion.explicit_source_versions.set([self.v1, self.v2])

        lists = self.rebuild()
        report = lists.to_report()

        self.assertEqual(self.ids(lists, 'evaluated_source_versions'), {self.v2.id})
        self.assertEqual(self.ids(lists, 'explicit_source_versions'), set())
        self.assertEqual(report['in_both'], [])
        self.assertEqual(lists.notes[-1]['kept'], [])
        self.assertEqual(lists.notes[-1]['reason'], 'it has no members; other references record its repo')

    def test_reference_without_members_keeps_its_lock_when_another_reference_names_a_version(self):
        self.reference([])
        self.reference([self.member], version='v2')
        self.expansion.explicit_source_versions.set([self.v2])
        self.expansion.evaluated_source_versions.set([self.v1])

        lists = self.rebuild()
        report = lists.to_report()

        self.assertEqual(self.ids(lists, 'evaluated_source_versions'), {self.v1.id})
        self.assertEqual(self.ids(lists, 'explicit_source_versions'), {self.v2.id})
        self.assertEqual(report['loses_lock'], [])
        self.assertFalse(report['changed'])

    def test_versionless_reference_keeps_its_lock_over_a_newer_version_another_reference_names(self):
        self.reference([self.member])
        self.reference([self.member], version='v2')
        self.expansion.evaluated_source_versions.set([self.v1])
        self.expansion.explicit_source_versions.set([self.v2])

        lists = self.rebuild()
        report = lists.to_report()

        self.assertEqual(self.ids(lists, 'evaluated_source_versions'), {self.v1.id})
        self.assertEqual(self.ids(lists, 'explicit_source_versions'), {self.v2.id})
        self.assertEqual(report['changes_lock'], [])
        self.assertFalse(report['changed'])

    def test_a_lock_moving_to_another_version_is_reported(self):
        self.member.sources.remove(self.v1)
        self.reference([self.member])
        self.expansion.evaluated_source_versions.set([self.v1])
        self.expansion.explicit_source_versions.set([self.v2])

        report = self.rebuild().to_report()

        self.assertEqual(report['after']['evaluated_source_versions'], [self.v2.uri])
        self.assertEqual(report['changes_lock'], [drop_version(self.v1.uri)])
        self.assertEqual((report['gains_lock'], report['loses_lock']), ([], []))

    def test_mapping_members_are_judged_like_concepts(self):
        mapping = MappingFactory(parent=self.source).get_latest_version()
        mapping.sources.add(self.v1)
        self.expansion.mappings.add(mapping)
        reference = CollectionReference.objects.create(
            expression=mapping.uri, collection=self.collection, system=self.source.uri, reference_type='mappings')
        reference.mappings.set([mapping])
        self.expansion.explicit_source_versions.set([self.v1])

        lists = self.rebuild()

        self.assertEqual(self.ids(lists, 'evaluated_source_versions'), {self.v1.id})

    def test_system_version_parameter_names_the_version_recorded(self):
        self.reference([self.member])
        Expansion.objects.filter(id=self.expansion.id).update(parameters={'system-version': self.v1.uri})

        lists = self.rebuild()

        self.assertEqual(self.ids(lists, 'evaluated_source_versions'), {self.v1.id})

    def test_query_count_does_not_grow_with_references(self):
        self.reference([self.member])
        self.reference([self.member])
        self.expansion.explicit_source_versions.set([self.v1])

        def count():
            with CaptureQueriesContext(connection) as context:
                self.rebuild().to_report()
            return len(context.captured_queries)

        two = count()
        for index in range(4):
            member = ConceptFactory(parent=self.source, mnemonic=f'more{index}').get_latest_version()
            member.sources.add(self.v1)
            self.expansion.concepts.add(member)
            self.reference([member])

        self.assertEqual(count(), two)

    def test_query_count_does_not_grow_with_resource_versioned_references(self):
        self.reference([self.member], resource_version=self.member.version)
        self.expansion.explicit_source_versions.set([self.v1])

        def count():
            with CaptureQueriesContext(connection) as context:
                self.rebuild().to_report()
            return len(context.captured_queries)

        one = count()
        for index in range(4):
            member = ConceptFactory(parent=self.source, mnemonic=f'more{index}').get_latest_version()
            member.sources.add(self.v1)
            self.expansion.concepts.add(member)
            reference = CollectionReference.objects.create(
                expression=member.uri, collection=self.collection, system=self.source.uri, code=member.mnemonic,
                resource_version=member.version, reference_type='concepts')
            reference.concepts.set([member])

        self.assertEqual(count(), one)

    def test_counts_read_once_answer_for_any_versions_as_the_database_does(self):
        v3 = self.release('v3')
        later = self.added_after_v2(v3)
        references = list(self.collection.references.order_by('id'))
        ids = [reference.id for reference in references]
        lists = ExpansionVersionLists(Expansion.objects.get(id=self.expansion.id))
        everything = [self.v1, self.v2, v3, self.source]

        for versions in (everything, [self.v1], [v3, self.source], []):
            version_ids = [version.id for version in versions]
            with self.subTest(versions=[version.version for version in versions]):
                for asked in (ids, ids[1:]):
                    self.assertEqual(
                        lists.count_members(asked, True, self.source.id, version_ids),
                        lists.query_member_counts(asked, True, self.source.id, version_ids))
        self.assertEqual(lists.count_members(ids, True, self.source.id), Counter({ids[0]: 1, ids[1]: 1}))
        self.assertEqual(
            lists.get_held_members(references[1], True, self.source.id, [self.v1, v3]),
            {v3.id: {('concept', later.id)}})

    def test_a_rebuild_of_several_passes_reads_each_references_counts_once(self):
        other = ConceptFactory(parent=self.source, mnemonic='c2').get_latest_version()
        other.sources.add(self.v2)
        self.expansion.concepts.add(other)
        self.reference([self.member])
        self.reference([other])
        self.expansion.evaluated_source_versions.set([self.v1])
        self.expansion.explicit_source_versions.set([self.v2])

        with patch.object(
                ExpansionVersionLists, 'query_member_counts', autospec=True,
                side_effect=ExpansionVersionLists.query_member_counts) as query:
            lists = self.rebuild()

        self.assertGreater(lists.passes, 1)
        asked = Counter()
        for (_, reference_ids, include, parent_id, *version_ids), _ in query.call_args_list:
            for reference_id in reference_ids:
                asked[(reference_id, include, parent_id, bool(version_ids and version_ids[0]))] += 1
        self.assertEqual(set(asked.values()), {1})

    def test_reference_naming_a_version_records_it_as_explicit(self):
        self.reference([self.member], version='v1')
        self.expansion.evaluated_source_versions.set([self.v1])

        lists = self.rebuild()
        report = lists.to_report()

        self.assertEqual(self.ids(lists, 'explicit_source_versions'), {self.v1.id})
        self.assertEqual(self.ids(lists, 'evaluated_source_versions'), set())
        self.assertEqual(report['loses_lock'], [drop_version(self.v1.uri)])

    def test_version_both_kinds_of_reference_use_is_in_both_lists(self):
        self.reference([self.member])
        self.reference([self.member], version='v1')
        self.expansion.explicit_source_versions.set([self.v1])

        lists = self.rebuild()

        self.assertEqual(self.ids(lists, 'explicit_source_versions'), {self.v1.id})
        self.assertEqual(self.ids(lists, 'evaluated_source_versions'), {self.v1.id})
        self.assertEqual(lists.to_report()['in_both'], [self.v1.uri])

    def test_resource_versioned_reference_records_the_recorded_version_holding_its_resource_version(self):
        self.reference([self.member], resource_version=self.member.version)
        self.expansion.explicit_source_versions.set([self.v1])

        lists = self.rebuild()

        self.assertEqual(self.ids(lists, 'explicit_source_versions'), {self.v1.id})
        self.assertEqual(self.ids(lists, 'evaluated_source_versions'), set())

    def test_resource_versioned_reference_with_nothing_recorded_takes_the_release_adding_would_pick(self):
        self.reference([self.member], resource_version=self.member.version)

        lists = self.rebuild()

        self.assertEqual(self.ids(lists, 'explicit_source_versions'), {self.v2.id})

    def test_exclude_reference_is_judged_by_its_own_members(self):
        excluded = ConceptFactory(parent=self.source, mnemonic='c2').get_latest_version()
        excluded.sources.add(self.v1)
        self.reference([self.member])
        self.reference([excluded], include=False)
        self.expansion.explicit_source_versions.set([self.v1])

        lists = self.rebuild()

        self.assertEqual(self.ids(lists, 'evaluated_source_versions'), {self.v1.id})

    def test_version_no_reference_uses_is_dropped(self):
        self.reference([self.member])
        other_source = OrganizationSourceFactory()
        other_release = self.release('v1', other_source)
        self.expansion.explicit_source_versions.set([self.v1, other_release])

        report = self.rebuild().to_report()

        self.assertEqual(
            report['changes']['explicit_source_versions']['removed'], sorted([other_release.uri, self.v1.uri]))
        self.assertEqual(report['after']['evaluated_source_versions'], [self.v1.uri])

    def test_versionless_value_set_records_its_recorded_version_holding_the_members(self):
        value_set = OrganizationCollectionFactory()
        release = OrganizationCollectionFactory(
            mnemonic=value_set.mnemonic, organization=value_set.organization, version='v1', released=True)
        release_expansion = ExpansionFactory(collection_version=release)
        release.expansion_uri = release_expansion.uri
        release.save()
        release_expansion.concepts.add(self.member)
        reference = CollectionReference.objects.create(
            expression=value_set.uri, collection=self.collection, valueset=[value_set.uri], reference_type='concepts')
        reference.concepts.set([self.member])
        self.expansion.explicit_collection_versions.set([release])

        lists = self.rebuild()

        self.assertEqual(self.ids(lists, 'evaluated_collection_versions'), {release.id})
        self.assertEqual(self.ids(lists, 'explicit_collection_versions'), set())

    def test_apply_writes_nothing_when_the_lists_changed_since_the_build(self):
        self.reference([self.member])
        self.expansion.explicit_source_versions.set([self.v1])
        lists = self.rebuild()
        self.expansion.evaluated_source_versions.add(self.v2)

        with self.assertRaises(RuntimeError):
            lists.apply()

        self.assertEqual(list(self.expansion.explicit_source_versions.all()), [self.v1])
        self.assertEqual(list(self.expansion.evaluated_source_versions.all()), [self.v2])

    def test_apply_writes_nothing_when_a_member_left_a_version_since_the_build(self):
        # a source edit, which changes neither the expansion's members nor its references
        self.reference([self.member])
        self.expansion.explicit_source_versions.set([self.v1])
        lists = self.rebuild()
        self.member.sources.remove(self.v1)

        with self.assertRaises(RuntimeError):
            lists.apply()

        self.assertEqual(list(self.expansion.explicit_source_versions.all()), [self.v1])
        self.assertEqual(list(self.expansion.evaluated_source_versions.all()), [])

    def test_apply_writes_nothing_when_another_version_became_latest_since_the_build(self):
        self.reference([self.member])
        self.expansion.explicit_source_versions.set([self.v1])
        lists = self.rebuild()
        self.member.unmark_latest_version(index=False)

        with self.assertRaises(RuntimeError):
            lists.apply()

        self.assertEqual(list(self.expansion.explicit_source_versions.all()), [self.v1])

    def test_apply_writes_nothing_when_the_versions_holding_a_pin_without_members_changed_since_the_build(self):
        # looked up by code and version, so the members' summary doesn't cover it
        self.reference([], resource_version=self.member.version)
        self.expansion.evaluated_source_versions.set([self.source])
        lists = self.rebuild()
        self.member.unmark_latest_version(index=False)  # leaves HEAD

        with self.assertRaises(RuntimeError):
            lists.apply()

        self.assertEqual(list(self.expansion.evaluated_source_versions.all()), [self.source])
        self.assertEqual(list(self.expansion.explicit_source_versions.all()), [])

    def test_apply_writes_nothing_when_a_member_joined_a_version_since_the_build(self):
        self.reference([self.member])
        self.expansion.explicit_source_versions.set([self.v1])
        lists = self.rebuild()
        self.member.sources.add(self.release('v3'))

        with self.assertRaises(RuntimeError):
            lists.apply()

        self.assertEqual(list(self.expansion.explicit_source_versions.all()), [self.v1])
        self.assertEqual(list(self.expansion.evaluated_source_versions.all()), [])

    def test_apply_writes_nothing_when_only_which_version_is_latest_changed_since_the_build(self):
        edited = ConceptFactory(parent=self.source, mnemonic='c2')
        first = edited.get_latest_version()
        type(first).objects.filter(id=first.id).update(is_latest_version=False)
        latest = ConceptFactory(
            parent=self.source, mnemonic='c2', versioned_object=edited, version='new', is_latest_version=True)
        v3 = self.release('v3')
        self.v2.concepts.add(first)
        v3.concepts.add(self.member, latest)
        self.expansion.concepts.add(edited)
        self.reference([self.member])
        self.reference([edited])
        self.expansion.evaluated_source_versions.set([self.v2, self.source])
        lists = self.rebuild()
        # no member joins or leaves a version, so only the latest-version lookup sees it
        type(latest).objects.filter(id=latest.id).update(is_latest_version=False)
        type(first).objects.filter(id=first.id).update(is_latest_version=True)

        reads = lists._reads  # pylint: disable=protected-access
        self.assertIn(lists.query_latest_counts, [query for query, _, _ in reads])
        with self.assertRaises(RuntimeError):
            lists.apply()

        self.assertEqual(set(self.expansion.evaluated_source_versions.values_list('id', flat=True)), {
            self.v2.id, self.source.id})

    def test_apply_writes_when_what_the_build_read_is_unchanged(self):
        self.reference([self.member])
        self.expansion.explicit_source_versions.set([self.v1])
        lists = self.rebuild()

        self.assertTrue(lists._reads)  # pylint: disable=protected-access
        self.assertFalse(lists.reads_changed())
        lists.apply()

        self.assertEqual(list(self.expansion.evaluated_source_versions.all()), [self.v1])

    def test_command_asks_the_lookups_again_only_to_apply(self):
        self.reference([self.member])
        self.expansion.explicit_source_versions.set([self.v1])
        for apply, calls in ((False, 0), (True, 1)):
            with self.subTest(apply=apply), patch.object(
                    ExpansionVersionLists, 'reads_changed', autospec=True, return_value=False) as reads_changed:
                call_command('rebuild_expansion_version_lists', self.expansion.uri, apply=apply, stdout=StringIO())

            self.assertEqual(reads_changed.call_count, calls)

    def test_command_only_changed_in_rebuilds_only_what_a_report_lists_as_changed_or_failed(self):
        self.reference([self.member])
        self.expansion.explicit_source_versions.set([self.v1])
        with tempfile.TemporaryDirectory() as directory:
            unchanged = os.path.join(directory, 'unchanged.jsonl')
            with open(unchanged, 'w', encoding='utf-8') as file:
                file.write(json.dumps({'id': self.expansion.id, 'changed': False}) + '\n\n')
                file.write(json.dumps({'id': self.expansion.id + 1000, 'changed': True}) + '\n')
            failed = os.path.join(directory, 'failed.jsonl')
            with open(failed, 'w', encoding='utf-8') as file:
                file.write(json.dumps({'id': self.expansion.id, 'error': 'ValueError: boom'}) + '\n')

            out = StringIO()
            call_command(
                'rebuild_expansion_version_lists', all=True, apply=True, only_changed_in=[unchanged], stdout=out)
            self.assertIn('"expansions": 0', out.getvalue())
            self.assertEqual(list(self.expansion.explicit_source_versions.all()), [self.v1])

            call_command(
                'rebuild_expansion_version_lists', all=True, apply=True, only_changed_in=[unchanged, failed],
                stdout=StringIO())

        self.assertEqual(list(self.expansion.explicit_source_versions.all()), [])
        self.assertEqual(list(self.expansion.evaluated_source_versions.all()), [self.v1])

    def test_command_only_changed_in_rebuilds_an_expansion_a_report_lists_as_changed(self):
        self.reference([self.member])
        self.expansion.explicit_source_versions.set([self.v1])
        with tempfile.TemporaryDirectory() as directory:
            report = os.path.join(directory, 'changed.jsonl')
            with open(report, 'w', encoding='utf-8') as file:
                file.write(json.dumps({'id': self.expansion.id, 'changed': True}) + '\n')

            call_command(
                'rebuild_expansion_version_lists', all=True, apply=True, only_changed_in=[report], stdout=StringIO())

        self.assertEqual(list(self.expansion.explicit_source_versions.all()), [])
        self.assertEqual(list(self.expansion.evaluated_source_versions.all()), [self.v1])

    def test_command_only_changed_in_names_the_report_line_it_cannot_read(self):
        self.reference([self.member])
        self.expansion.explicit_source_versions.set([self.v1])
        with tempfile.TemporaryDirectory() as directory:
            report = os.path.join(directory, 'cut.jsonl')
            with open(report, 'w', encoding='utf-8') as file:
                file.write(json.dumps({'id': self.expansion.id, 'changed': True}) + '\n{"id": 1')

            with self.assertRaisesMessage(CommandError, f'{report}:2: not a report line'):
                call_command(
                    'rebuild_expansion_version_lists', all=True, apply=True, only_changed_in=[report],
                    stdout=StringIO())

        self.assertEqual(list(self.expansion.explicit_source_versions.all()), [self.v1])

    def test_command_only_changed_in_goes_with_all(self):
        with self.assertRaises(CommandError):
            call_command(
                'rebuild_expansion_version_lists', self.expansion.uri, only_changed_in=['report.jsonl'],
                stdout=StringIO())

    def test_command_dry_run_reads_one_snapshot_and_apply_does_not(self):
        self.reference([self.member])
        for apply, calls in ((False, 1), (True, 0)):
            with self.subTest(apply=apply), patch(
                    'core.common.management.commands.rebuild_expansion_version_lists.one_snapshot',
                    wraps=one_snapshot) as snapshot:
                call_command('rebuild_expansion_version_lists', self.expansion.uri, apply=apply, stdout=StringIO())

            self.assertEqual(snapshot.call_count, calls)

    def value_set_release(self):
        value_set = OrganizationCollectionFactory()
        release = OrganizationCollectionFactory(
            mnemonic=value_set.mnemonic, organization=value_set.organization, version='v1', released=True)
        release_expansion = ExpansionFactory(collection_version=release)
        release.expansion_uri = release_expansion.uri
        release.save()
        release_expansion.concepts.add(self.member)
        return value_set, release

    def value_set_reference(self, value_set, members):
        reference = CollectionReference.objects.create(
            expression=value_set.uri, collection=self.collection, valueset=[value_set.uri], reference_type='concepts')
        reference.concepts.set(members)
        return reference

    def test_versionless_value_set_held_by_a_recorded_version_looks_up_no_releases(self):
        value_set, release = self.value_set_release()
        self.value_set_reference(value_set, [self.member])
        self.value_set_reference(value_set, [self.member])
        self.expansion.explicit_collection_versions.set([release])

        with patch.object(ExpansionVersionLists, 'releases_then_head') as releases_then_head:
            lists = self.rebuild()

        releases_then_head.assert_not_called()
        self.assertEqual(self.ids(lists, 'evaluated_collection_versions'), {release.id})

    def test_versionless_value_set_with_nothing_recorded_takes_the_release_holding_its_members(self):
        value_set, release = self.value_set_release()
        self.value_set_reference(value_set, [self.member])

        lists = self.rebuild()

        self.assertEqual(self.ids(lists, 'evaluated_collection_versions'), {release.id})
        self.assertEqual(lists.notes[0]['chosen_by'], 'release')

    def test_versionless_value_set_without_members_notes_the_version_it_resolves_to(self):
        value_set, _ = self.value_set_release()
        self.value_set_reference(value_set, [])

        lists = self.rebuild()

        self.assertEqual(len(lists.after['evaluated_collection_versions']), 1)
        self.assertEqual(lists.notes[0]['chosen_by'], 'resolved')
        self.assertEqual(lists.notes[0]['reason'], 'it has no members')

    def test_apply_writes_the_lists_and_leaves_members_as_they_are(self):
        self.reference([self.member])
        self.expansion.explicit_source_versions.set([self.v1])
        members = (list(self.expansion.concepts.all()), list(self.expansion.mappings.all()))

        self.rebuild().apply()

        self.assertEqual(list(self.expansion.explicit_source_versions.all()), [])
        self.assertEqual(list(self.expansion.evaluated_source_versions.all()), [self.v1])
        self.assertEqual((list(self.expansion.concepts.all()), list(self.expansion.mappings.all())), members)

    def test_apply_marks_stored_health_not_current(self):
        self.reference([self.member])
        self.expansion.explicit_source_versions.set([self.v1])
        Expansion.objects.filter(id=self.expansion.id).update(health={'state': 'healthy'}, health_is_current=True)
        revision = Expansion.objects.get(id=self.expansion.id).health_revision

        self.rebuild().apply()

        self.expansion.refresh_from_db()
        self.assertEqual(list(self.expansion.evaluated_source_versions.all()), [self.v1])
        self.assertIsNone(self.expansion.health_is_current)
        self.assertEqual(self.expansion.health_revision, revision + 1)

    def test_rebuilding_rebuilt_lists_changes_nothing(self):
        self.reference([self.member])
        self.reference([self.member], version='v2')
        self.expansion.explicit_source_versions.set([self.v1, self.v2])
        self.rebuild().apply()

        self.assertFalse(self.rebuild().to_report()['changed'])

    def test_command_dry_run_reports_and_writes_nothing(self):
        self.reference([self.member])
        self.expansion.explicit_source_versions.set([self.v1])
        out = StringIO()
        with tempfile.TemporaryDirectory() as directory:
            output = os.path.join(directory, 'report.jsonl')
            call_command('rebuild_expansion_version_lists', self.expansion.uri, output=output, stdout=out)
            with open(output, encoding='utf-8') as file:
                reports = [json.loads(line) for line in file]

        self.assertIn('DRY RUN. Rule:', out.getvalue())
        self.assertIn('"changed": 1', out.getvalue())
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0]['before']['explicit_source_versions'], [self.v1.uri])
        self.assertEqual(reports[0]['after']['evaluated_source_versions'], [self.v1.uri])
        self.assertEqual(list(self.expansion.explicit_source_versions.all()), [self.v1])
        self.assertEqual(list(self.expansion.evaluated_source_versions.all()), [])

    def test_command_apply_takes_a_collection_version_for_its_default_expansion(self):
        self.reference([self.member])
        self.expansion.explicit_source_versions.set([self.v1])

        call_command('rebuild_expansion_version_lists', self.collection.uri, apply=True, stdout=StringIO())

        self.assertEqual(list(self.expansion.explicit_source_versions.all()), [])
        self.assertEqual(list(self.expansion.evaluated_source_versions.all()), [self.v1])

    def test_command_all_resumes_after_an_id(self):
        self.reference([self.member])
        self.expansion.explicit_source_versions.set([self.v1])
        out = StringIO()

        call_command('rebuild_expansion_version_lists', all=True, start_after_id=self.expansion.id, stdout=out)

        self.assertNotIn(self.expansion.uri, out.getvalue())

    def test_command_reports_a_failure_and_goes_on(self):
        out = StringIO()
        with patch.object(ExpansionVersionLists, 'build', side_effect=ValueError('boom')):
            call_command('rebuild_expansion_version_lists', self.expansion.uri, stdout=out)

        self.assertIn(f'FAILED {self.expansion.id}: ValueError: boom', out.getvalue())
        self.assertIn('"failed": 1', out.getvalue())

    def private_repo_reference(self, organization=None):
        """A version-less reference to a private source whose only holders are a private release and HEAD"""
        source = OrganizationSourceFactory(public_access=ACCESS_TYPE_NONE, **(
            {'organization': organization} if organization else {}))
        member = ConceptFactory(parent=source, mnemonic='p1').get_latest_version()
        release = OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=source.organization, version='v1', released=True,
            public_access=ACCESS_TYPE_NONE)
        member.sources.add(release)
        self.expansion.concepts.add(member)
        reference = CollectionReference.objects.create(
            expression=source.uri + 'concepts/p1/', collection=self.collection, system=source.uri, code='p1',
            reference_type='concepts')
        reference.concepts.set([member])
        return release

    def test_another_owners_private_release_is_not_a_candidate(self):
        self.private_repo_reference()

        lists = self.rebuild()

        self.assertEqual(lists.after['evaluated_source_versions'], {})
        self.assertEqual(lists.notes[0]['kept'], [])

    def test_the_collection_owners_own_private_release_is_a_candidate(self):
        release = self.private_repo_reference(self.collection.organization)

        self.assertEqual(self.ids(self.rebuild(), 'evaluated_source_versions'), {release.id})

    def test_report_counts_members_whose_reported_release_changes(self):
        self.reference([self.member])
        self.expansion.explicit_source_versions.set([self.v2])
        self.expansion.evaluated_source_versions.set([self.v1])

        report = self.rebuild().to_report()

        # FHIR reported v2 (explicit pin first); the rebuild keeps the v1 lock and drops the unused v2
        self.assertEqual(report['after']['evaluated_source_versions'], [self.v1.uri])
        self.assertEqual(report['reported_release_changes'], 1)

    def test_report_counts_no_reported_release_change_when_the_pick_stays(self):
        self.reference([self.member])
        self.expansion.explicit_source_versions.set([self.v1])

        report = self.rebuild().to_report()

        self.assertTrue(report['changed'])
        self.assertEqual(report['reported_release_changes'], 0)

    def released_expansion(self):
        released = OrganizationCollectionFactory(
            mnemonic=self.collection.mnemonic, organization=self.collection.organization, version='v1', released=True)
        expansion = ExpansionFactory(collection_version=released)
        released.expansion_uri = expansion.uri
        released.save()
        expansion.explicit_source_versions.set([self.v1])
        return expansion

    def test_command_skip_released_leaves_released_versions_out(self):
        self.reference([self.member])
        self.expansion.explicit_source_versions.set([self.v1])
        released = self.released_expansion()

        out = StringIO()
        call_command('rebuild_expansion_version_lists', all=True, skip_released=True, stdout=out)
        call_command('rebuild_expansion_version_lists', released.uri, skip_released=True, stdout=out)

        self.assertIn(f'{self.expansion.uri}:', out.getvalue())
        self.assertNotIn(f'{released.uri}:', out.getvalue())

    def test_command_counts_released_and_unreleased_apart(self):
        self.reference([self.member])
        self.expansion.explicit_source_versions.set([self.v1])
        released = self.released_expansion()
        out = StringIO()

        call_command('rebuild_expansion_version_lists', self.expansion.uri, released.uri, stdout=out)

        totals = json.loads(out.getvalue().split('DRY RUN done: ')[1].splitlines()[0])
        self.assertEqual(
            {key: totals.get(key) for key in ('expansions_released', 'expansions_unreleased', 'changed_unreleased')},
            {'expansions_released': 1, 'expansions_unreleased': 1, 'changed_unreleased': 1})
        self.assertIn(f'{released.uri}: ', out.getvalue())
        self.assertIn('released', out.getvalue().split(f'{released.uri}: ')[1].splitlines()[0])

    def test_a_resource_versioned_reference_never_picks_another_owners_private_release(self):
        private = OrganizationSourceFactory(public_access=ACCESS_TYPE_NONE)
        member = ConceptFactory(parent=private, mnemonic='p1').get_latest_version()
        release = OrganizationSourceFactory(
            mnemonic=private.mnemonic, organization=private.organization, version='v1', released=True,
            public_access=ACCESS_TYPE_NONE)
        member.sources.add(release)
        reference = CollectionReference.objects.create(
            expression=member.uri, collection=self.collection, system=private.uri, code='p1',
            resource_version=member.version, reference_type='concepts')
        reference.concepts.set([member])

        lists = self.rebuild()

        self.assertEqual(self.ids(lists, 'explicit_source_versions') & {release.id, private.id}, set())

    def test_a_value_set_reference_without_members_never_records_another_owners_private_version(self):
        value_set = OrganizationCollectionFactory(public_access=ACCESS_TYPE_NONE)
        OrganizationCollectionFactory(
            mnemonic=value_set.mnemonic, organization=value_set.organization, version='v1', released=True,
            public_access=ACCESS_TYPE_NONE)
        self.value_set_reference(value_set, [])

        self.assertEqual(self.rebuild().after['evaluated_collection_versions'], {})

    def reference_with_system(self, system):
        reference = CollectionReference.objects.create(
            expression=self.concept.uri, collection=self.collection, system=system, code=self.concept.mnemonic,
            reference_type='concepts')
        reference.concepts.set([self.member])
        return reference

    def test_a_system_that_no_longer_resolves_keeps_the_versions_its_members_came_from(self):
        self.reference_with_system('/orgs/gone/sources/gone/')
        self.expansion.explicit_source_versions.set([self.v1])

        lists = self.rebuild()

        self.assertEqual(self.ids(lists, 'explicit_source_versions'), {self.v1.id})
        self.assertEqual(
            (lists.notes[0]['kept'], lists.notes[0]['reason']), ([self.v1.uri], 'its system does not resolve'))
        self.assertFalse(lists.to_report()['changed'])

    def test_a_system_resolving_to_another_repository_keeps_the_versions_its_members_came_from(self):
        elsewhere = OrganizationSourceFactory()
        self.reference_with_system(elsewhere.uri)
        self.expansion.explicit_source_versions.set([self.v1])
        out = StringIO()

        lists = self.rebuild()
        call_command('rebuild_expansion_version_lists', self.expansion.uri, stdout=out)

        self.assertEqual(self.ids(lists, 'explicit_source_versions'), {self.v1.id})
        self.assertEqual(self.ids(lists, 'evaluated_source_versions'), set())
        self.assertEqual(
            lists.notes[0]['reason'], 'its system resolves to a repository that holds none of its members')
        self.assertIn('"with_references_resolving_elsewhere": 1', out.getvalue())

    def test_a_second_rebuild_picks_the_same_evaluated_versions(self):
        # r1's member is in v1 and v2, r2's only in v2: both settle on v2, as a second rebuild would pick
        other = ConceptFactory(parent=self.source, mnemonic='c2').get_latest_version()
        other.sources.add(self.v2)
        self.expansion.concepts.add(other)
        self.reference([self.member])
        second = CollectionReference.objects.create(
            expression=other.uri, collection=self.collection, system=self.source.uri, code='c2',
            reference_type='concepts')
        second.concepts.set([other])
        self.expansion.evaluated_source_versions.set([self.v1])
        self.expansion.explicit_source_versions.set([self.v2])

        lists = self.rebuild()
        self.assertEqual(self.ids(lists, 'evaluated_source_versions'), {self.v2.id})
        moved = [note for note in lists.notes if note.get('settled_from')]
        self.assertEqual(
            [(note['recorded'], note['settled_from']) for note in moved], [(self.v2.uri, self.v1.uri)])
        lists.apply()

        self.assertFalse(self.rebuild().to_report()['changed'])

    def test_includes_and_excludes_of_a_repository_settle_together(self):
        # include r1's member is in v1 and v3, exclude r2's only in v3, from the legacy shape explicit {v1}
        v3 = self.release('v3')
        included = ConceptFactory(parent=self.source, mnemonic='m1').get_latest_version()
        included.sources.add(self.v1, v3)
        excluded = ConceptFactory(parent=self.source, mnemonic='m2').get_latest_version()
        excluded.sources.add(v3)
        self.expansion.concepts.add(included)
        for member, include in ((included, True), (excluded, False)):
            reference = CollectionReference.objects.create(
                expression=member.uri, collection=self.collection, system=self.source.uri, code=member.mnemonic,
                reference_type='concepts', include=include)
            reference.concepts.set([member])
        self.expansion.explicit_source_versions.set([self.v1])

        lists = self.rebuild()
        self.assertEqual(self.ids(lists, 'evaluated_source_versions'), {v3.id})
        lists.apply()

        self.assertFalse(self.rebuild().to_report()['changed'])

    def test_a_public_release_under_a_private_head_is_not_a_candidate(self):
        source = OrganizationSourceFactory(public_access=ACCESS_TYPE_NONE)
        member = ConceptFactory(parent=source, mnemonic='p1').get_latest_version()
        release = OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=source.organization, version='v1', released=True)
        member.sources.add(release)
        self.expansion.concepts.add(member)
        reference = CollectionReference.objects.create(
            expression=f'{source.uri}concepts/p1/', collection=self.collection, system=source.uri, code='p1',
            reference_type='concepts')
        reference.concepts.set([member])

        lists = self.rebuild()

        # the release keeps its public access, but isn't public while its HEAD is private
        self.assertNotIn(release.id, self.ids(lists, 'evaluated_source_versions'))
        self.assertNotIn(source.id, self.ids(lists, 'evaluated_source_versions'))

    def assert_a_second_rebuild_changes_nothing(self):
        lists = self.rebuild()
        self.assertTrue(lists.settled)
        lists.apply()
        self.assertFalse(self.rebuild().to_report()['changed'])
        return lists

    def test_value_set_references_of_one_repository_settle_together(self):
        # one member held by r1 and r2, another only by r2, from the legacy shape explicit {r1}
        value_set = OrganizationCollectionFactory()
        releases = []
        for version in ('v1', 'v2'):
            release = OrganizationCollectionFactory(
                mnemonic=value_set.mnemonic, organization=value_set.organization, version=version, released=True)
            expansion = ExpansionFactory(collection_version=release)
            release.expansion_uri = expansion.uri
            release.save()
            releases.append((release, expansion))
        other = ConceptFactory(parent=self.source, mnemonic='c2').get_latest_version()
        self.expansion.concepts.add(other)
        releases[0][1].concepts.add(self.member)
        releases[1][1].concepts.add(self.member, other)
        self.value_set_reference(value_set, [self.member])
        self.value_set_reference(value_set, [other])
        self.expansion.explicit_collection_versions.set([releases[0][0]])

        lists = self.assert_a_second_rebuild_changes_nothing()

        self.assertEqual(self.ids(lists, 'evaluated_collection_versions'), {releases[1][0].id})
        self.assertGreater(lists.passes, 1)

    def test_a_resource_versioned_reference_settles_with_the_lock_the_rebuild_adds(self):
        # the version-less reference adds a v1 lock, which the resource-versioned one's pick then prefers
        other = ConceptFactory(parent=self.source, mnemonic='c2').get_latest_version()
        other.sources.add(self.v1)
        self.expansion.concepts.add(other)
        self.reference([self.member], resource_version=self.member.version)
        versionless = CollectionReference.objects.create(
            expression=other.uri, collection=self.collection, system=self.source.uri, code='c2',
            reference_type='concepts')
        versionless.concepts.set([other])
        self.expansion.explicit_source_versions.set([self.v1, self.v2])

        lists = self.assert_a_second_rebuild_changes_nothing()

        self.assertEqual(self.ids(lists, 'explicit_source_versions'), {self.v1.id})
        self.assertEqual(self.ids(lists, 'evaluated_source_versions'), {self.v1.id})

    def test_a_reference_with_no_recorded_holder_at_first_settles_too(self):
        # r's members sit in v1 and v2, none recorded; q takes v2 and a named reference v1, which r then reads
        third = self.release('v3')
        members = {}
        for mnemonic, version in (('cm', self.v1), ('co', self.v2), ('cq', self.v2)):
            member = ConceptFactory(parent=self.source, mnemonic=mnemonic).get_latest_version()
            member.sources.remove(self.source)
            member.sources.add(version)
            self.expansion.concepts.add(member)
            members[mnemonic] = member
        split = CollectionReference.objects.create(
            expression=f'{self.source.uri}concepts/', collection=self.collection, system=self.source.uri,
            reference_type='concepts')
        split.concepts.set([members['cm'], members['co']])
        single = CollectionReference.objects.create(
            expression=members['cq'].uri, collection=self.collection, system=self.source.uri, code='cq',
            reference_type='concepts')
        single.concepts.set([members['cq']])
        self.reference([self.member], version='v1')
        self.expansion.explicit_source_versions.set([third])

        lists = self.assert_a_second_rebuild_changes_nothing()

        self.assertEqual(self.ids(lists, 'evaluated_source_versions'), {self.v1.id, self.v2.id})
        self.assertEqual(self.ids(lists, 'explicit_source_versions'), {self.v1.id})

    def test_command_apply_leaves_an_unsettled_expansion_alone(self):
        self.reference([self.member])
        self.expansion.explicit_source_versions.set([self.v1])
        out = StringIO()

        # one pass moves v1 to evaluated, and the cap stops before the pass that confirms it
        with patch('core.collections.version_lists.MAX_PASSES', 1):
            call_command('rebuild_expansion_version_lists', self.expansion.uri, apply=True, stdout=out)

        totals = json.loads(out.getvalue().split('APPLY done: ')[1].splitlines()[0])
        self.assertEqual((totals['unsettled'], totals['skipped_unsettled']), (1, 1))
        self.assertIn('unsettled', out.getvalue().split(f'{self.expansion.uri}: ')[1].splitlines()[0])
        self.assertEqual(list(self.expansion.explicit_source_versions.all()), [self.v1])
        self.assertEqual(list(self.expansion.evaluated_source_versions.all()), [])

    def test_command_prints_zero_totals(self):
        self.reference([self.member])
        self.expansion.evaluated_source_versions.set([self.v1])
        out = StringIO()

        call_command('rebuild_expansion_version_lists', self.expansion.uri, stdout=out)

        totals = json.loads(out.getvalue().split('DRY RUN done: ')[1].splitlines()[0])
        self.assertEqual(
            {key: totals[key] for key in (
                'changed', 'changed_released', 'changed_unreleased', 'unsettled', 'settled_after_several_passes')},
            {'changed': 0, 'changed_released': 0, 'changed_unreleased': 0, 'unsettled': 0,
             'settled_after_several_passes': 0})

    def test_command_skip_released_rechecks_a_version_released_after_selection(self):
        released = self.released_expansion()
        out = StringIO()

        with patch(
                'core.common.management.commands.rebuild_expansion_version_lists.Command.get_expansion_ids',
                return_value=[released.id]):
            call_command('rebuild_expansion_version_lists', all=True, skip_released=True, apply=True, stdout=out)

        self.assertIn('"skipped_released": 1', out.getvalue())
        self.assertEqual(list(released.explicit_source_versions.all()), [self.v1])

    def test_command_fails_on_a_bad_output_path_before_writing_anything(self):
        self.reference([self.member])
        self.expansion.explicit_source_versions.set([self.v1])

        with self.assertRaises(OSError):
            call_command(
                'rebuild_expansion_version_lists', self.expansion.uri, apply=True,
                output='/no-such-directory/report.jsonl', stdout=StringIO())

        self.assertEqual(list(self.expansion.explicit_source_versions.all()), [self.v1])

    def test_command_says_how_many_expansions_gain_a_lock(self):
        self.reference([self.member])
        self.expansion.explicit_source_versions.set([self.v1])
        out = StringIO()

        call_command('rebuild_expansion_version_lists', self.expansion.uri, stdout=out)

        self.assertIn(
            "Gaining a lock: 1 expansion(s): 0 of released and 1 of unreleased collection versions; 1 of them a HEAD's "
            "default expansion, whose next add resolves by it", out.getvalue())

    def test_command_needs_uris_or_all(self):
        with self.assertRaises(CommandError):
            call_command('rebuild_expansion_version_lists', stdout=StringIO())
        with self.assertRaises(CommandError):
            call_command('rebuild_expansion_version_lists', self.expansion.uri, all=True, stdout=StringIO())
