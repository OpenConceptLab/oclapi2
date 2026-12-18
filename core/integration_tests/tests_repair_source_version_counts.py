import json
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command, CommandError
from django.db.models import QuerySet

from core.common.tests import OCLTestCase
from core.common.utils import id_batches
from core.concepts.tests.factories import ConceptFactory
from core.mappings.tests.factories import MappingFactory
from core.sources.models import Source
from core.sources.tests.factories import OrganizationSourceFactory


class RepairSourceVersionCountsTest(OCLTestCase):
    """A stored count that no longer matches the version's members is reported, and with --apply recounted"""

    def setUp(self):
        super().setUp()
        self.source = OrganizationSourceFactory(mnemonic='MySource')
        concept = ConceptFactory(parent=self.source)
        retired_concept = ConceptFactory(parent=self.source, retired=True)
        mapping = MappingFactory(parent=self.source, from_concept=concept, to_concept=concept)
        self.version = OrganizationSourceFactory(
            mnemonic='MySource', organization=self.source.organization, version='v1', released=True)
        self.version.concepts.add(concept.get_latest_version(), retired_concept.get_latest_version())
        self.version.mappings.add(mapping.get_latest_version())
        self.version.update_children_counts(sync=True)
        Source.objects.filter(id=self.version.id).update(active_mappings=9)  # rows went without a recount

    def run_command(self, *args, **options):
        out = StringIO()
        call_command('repair_source_version_counts', *args, stdout=out, **options)
        lines = out.getvalue().splitlines()
        return [json.loads(line) for line in lines if line.startswith('{')], lines[-1]

    def get_counts(self):
        version = Source.objects.get(id=self.version.id)
        return version.active_concepts, version.active_mappings

    def test_a_dry_run_reports_a_stale_count_and_changes_nothing(self):
        stale, totals = self.run_command(all=True)

        self.assertEqual(
            stale, [{'id': self.version.id, 'uri': self.version.uri, 'released': True,
                     'active_mappings': {'stored': 9, 'members': 1}}])
        self.assertIn('"repaired": 0', totals)
        self.assertIn('"stale": 1', totals)
        self.assertEqual(self.get_counts(), (1, 9))

    @patch('core.sources.models.Source.clear_mappings_cache')
    def test_apply_recounts_the_stale_version_and_clears_its_cached_lists(self, clear_mappings_cache):
        _, totals = self.run_command(self.version.uri, apply=True)

        self.assertIn('"repaired": 1', totals)
        self.assertEqual(self.get_counts(), (1, 1))
        clear_mappings_cache.assert_called_once_with()
        stale, _ = self.run_command(all=True)
        self.assertEqual(stale, [])

    def test_head_uncounted_and_processing_versions_are_left_alone(self):
        Source.objects.filter(id=self.source.id).update(active_mappings=9)
        uncounted = OrganizationSourceFactory(
            mnemonic='MySource', organization=self.source.organization, version='v2', released=True)
        Source.objects.filter(id=uncounted.id).update(active_concepts=None, active_mappings=None)
        Source.objects.filter(id=self.version.id).update(_background_process_ids=['task-id'])

        stale, totals = self.run_command(all=True, apply=True)

        self.assertEqual(stale, [])
        self.assertIn('"skipped_processing": 1', totals)
        self.assertIn('"uncounted": 1', totals)
        self.assertEqual(Source.objects.get(id=self.source.id).active_mappings, 9)

    @patch('core.sources.models.Source.clear_concepts_cache')
    def test_include_heads_recounts_a_head_from_its_own_latest_versions(self, clear_concepts_cache):
        Source.objects.filter(id=self.source.id).update(active_concepts=0, active_mappings=0)
        self.assertEqual(self.source.concepts.filter(retired=False, is_active=True).count(), 2)  # both its versions

        stale, totals = self.run_command(self.source.uri, apply=True, include_heads=True)

        self.assertEqual(
            stale, [{'id': self.source.id, 'uri': self.source.uri, 'released': False,
                     'active_concepts': {'stored': 0, 'members': 1},
                     'active_mappings': {'stored': 0, 'members': 1}}])
        self.assertIn('"repaired": 1', totals)
        head = Source.objects.get(id=self.source.id)
        self.assertEqual((head.active_concepts, head.active_mappings), (1, 1))
        clear_concepts_cache.assert_not_called()  # a HEAD's lists aren't cached

    def test_heads_are_left_out_without_include_heads(self):
        Source.objects.filter(id=self.source.id).update(active_concepts=0, active_mappings=0)

        stale, _ = self.run_command(all=True, apply=True)

        self.assertEqual([entry['id'] for entry in stale], [self.version.id])
        self.assertEqual(Source.objects.get(id=self.source.id).active_concepts, 0)

    def test_only_zero_checks_the_versions_storing_zero(self):
        stale, totals = self.run_command(all=True, only_zero=True)  # stores 1 and 9, so neither count is 0

        self.assertEqual(stale, [])
        self.assertIn('"versions": 0', totals)

        Source.objects.filter(id=self.version.id).update(active_concepts=0)
        stale, totals = self.run_command(all=True, only_zero=True)

        self.assertEqual(
            stale, [{'id': self.version.id, 'uri': self.version.uri, 'released': True,
                     'active_concepts': {'stored': 0, 'members': 1},
                     'active_mappings': {'stored': 9, 'members': 1}}])
        self.assertIn('"versions": 1', totals)

    def test_needs_uris_or_all(self):
        with self.assertRaises(CommandError):
            self.run_command()
        with self.assertRaises(CommandError):
            self.run_command(self.source.uri)  # HEAD

    @patch('core.common.management.commands.repair_source_version_counts.BATCH_SIZE', 2)
    @patch.object(QuerySet, 'iterator', side_effect=AssertionError('a server-side cursor'))
    def test_all_walks_every_version_in_id_batches(self, _):
        ids = [self.version.id] + [
            OrganizationSourceFactory(
                mnemonic='MySource', organization=self.source.organization, version=f'v{number}', released=True).id
            for number in range(2, 7)
        ]
        Source.objects.filter(id__in=ids).update(active_concepts=5)  # each one stale, so each one is reported
        batches = []

        def record_batches(*args):
            for batch in id_batches(*args):
                batches.append(batch)
                yield batch

        with patch('core.common.management.commands.repair_source_version_counts.id_batches', record_batches):
            stale, totals = self.run_command(all=True)

        self.assertEqual([entry['id'] for entry in stale], ids)
        self.assertEqual(batches, [ids[0:2], ids[2:4], ids[4:6]])
        self.assertIn('"versions": 6', totals)

        batches.clear()
        with patch('core.common.management.commands.repair_source_version_counts.id_batches', record_batches):
            stale, totals = self.run_command(all=True, start_after_id=ids[0], limit=1)

        self.assertEqual([entry['id'] for entry in stale], [ids[1]])
        self.assertEqual(batches, [[ids[1]]])  # a batch no bigger than the limit
        self.assertIn('"versions": 1', totals)

        stale, totals = self.run_command(all=True, start_after_id=ids[0], limit=3)

        self.assertEqual([entry['id'] for entry in stale], ids[1:4])
        self.assertIn('"versions": 3', totals)

        Source.objects.filter(id__in=ids[1:5]).update(active_concepts=1, active_mappings=1)
        Source.objects.filter(id__in=[ids[0], ids[5]]).update(active_concepts=0, active_mappings=3)
        stale, totals = self.run_command(all=True, only_zero=True, start_after_id=ids[0])

        self.assertEqual([entry['id'] for entry in stale], [ids[5]])
        self.assertIn('"versions": 1', totals)
