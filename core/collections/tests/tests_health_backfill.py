import json
import os
import tempfile
from io import StringIO

from django.core.management import call_command, CommandError
from django.db.models import F
from mock import patch

from core.collections.health import EMPTY, RULES_VERSION, ExpansionHealth, HEAD_MEMBER, MISMATCH
from core.collections.models import CollectionReference, Expansion
from core.collections.tests.factories import OrganizationCollectionFactory
from core.common.management.commands.backfill_expansion_health import Command
from core.common.tests import OCLTestCase
from core.concepts.tests.factories import ConceptFactory
from core.mappings.tests.factories import MappingFactory
from core.sources.tests.factories import OrganizationSourceFactory


class ExpansionHealthBackfillTest(OCLTestCase):
    def setUp(self):
        super().setUp()
        self.collection = OrganizationCollectionFactory()
        self.expansion = self.default_expansion(self.collection)
        self.clear(self.expansion)

    @staticmethod
    def clear(expansion, **kwargs):
        Expansion.objects.filter(id=expansion.id).update(**{'health': None, 'health_is_current': None, **kwargs})

    @staticmethod
    def stored(expansion):
        return Expansion.objects.values_list('health', 'health_is_current').get(id=expansion.id)

    @staticmethod
    def default_expansion(collection):
        # the default before it seeds, as a version's own build makes it, so the seed stores current health
        return Expansion.persist(
            index=False, collection_version=collection, mnemonic='autoexpand-HEAD', claim_default=True)

    def another_expansion(self):
        return self.default_expansion(OrganizationCollectionFactory())

    def run_command(self, *args, fails=False, **kwargs):
        out = StringIO()
        if fails:
            # a run with a failure still reports every expansion, then exits non-zero
            with self.assertRaises(CommandError):
                call_command('backfill_expansion_health', *args, stdout=out, **kwargs)
        else:
            call_command('backfill_expansion_health', *args, stdout=out, **kwargs)
        return out.getvalue()

    def test_dry_run_computes_and_stores_nothing(self):
        out = self.run_command(self.expansion.uri)

        self.assertIn('DRY RUN. Rules version', out)
        self.assertIn(f'{self.expansion.uri}: None -> {EMPTY}', out)
        self.assertIn('"expansions": 1', out)
        self.assertEqual(self.stored(self.expansion), (None, None))

    def test_apply_stores_current_health(self):
        self.run_command(self.expansion.uri, apply=True)

        health, is_current = self.stored(self.expansion)
        self.assertTrue(is_current)
        self.assertEqual(health['state'], EMPTY)
        self.assertEqual(health['rules_version'], RULES_VERSION)

    def test_apply_needs_the_toggle_on(self):
        with patch.object(Expansion, 'is_health_on', return_value=False):
            with self.assertRaises(CommandError):
                self.run_command(self.expansion.uri, apply=True)

        self.assertEqual(self.stored(self.expansion), (None, None))

    def test_all_takes_only_expansions_that_need_it(self):
        current = self.another_expansion()
        not_current = self.another_expansion()
        older_rules = self.another_expansion()
        Expansion.objects.filter(id=not_current.id).update(health_is_current=False)
        Expansion.objects.filter(id=older_rules.id).update(health={'state': EMPTY, 'rules_version': 0})

        out = self.run_command(all=True)

        self.assertIn(self.expansion.uri, out)
        self.assertIn(not_current.uri, out)
        self.assertIn(older_rules.uri, out)
        self.assertNotIn(f'{current.uri}:', out)

        self.assertIn(f'{current.uri}:', self.run_command(all=True, force=True))

    def test_all_skips_and_reports_expansions_being_built(self):
        Expansion.objects.filter(id=self.expansion.id).update(is_processing=True)

        out = self.run_command(all=True, apply=True)

        self.assertIn(f'SKIPPED {self.expansion.id} {self.expansion.uri}: being built', out)
        self.assertIn('"skipped_being_built": 1', out)
        self.assertEqual(self.stored(self.expansion), (None, None))

    def test_a_uri_being_built_is_skipped_too(self):
        Expansion.objects.filter(id=self.expansion.id).update(is_processing=True)

        out = self.run_command(self.expansion.uri, apply=True)

        self.assertIn(f'SKIPPED {self.expansion.id} {self.expansion.uri}: being built', out)
        self.assertEqual(self.stored(self.expansion), (None, None))

    def test_all_skips_an_expansion_a_build_made_current_since_the_run_listed_it(self):
        current = self.another_expansion()
        with patch.object(Command, 'get_expansion_ids', return_value=[current.id]), \
                patch.object(ExpansionHealth, 'compute') as compute:
            out = self.run_command(all=True)

        compute.assert_not_called()
        self.assertIn(f'SKIPPED {current.id} {current.uri}: now current', out)
        self.assertIn('"skipped_now_current": 1', out)

    def test_all_resumes_after_an_id_and_stops_at_the_limit(self):
        second = self.another_expansion()
        third = self.another_expansion()
        self.clear(second)
        self.clear(third)

        out = self.run_command(all=True, start_after_id=self.expansion.id, limit=1)

        self.assertNotIn(f'{self.expansion.uri}:', out)
        self.assertIn(f'{second.uri}:', out)
        self.assertNotIn(f'{third.uri}:', out)

    def test_pause_waits_only_between_expansions_whose_health_was_computed(self):
        second = self.another_expansion()
        third = self.another_expansion()
        self.clear(third)
        Expansion.objects.filter(id=second.id).update(is_processing=True)
        with patch('core.common.management.commands.backfill_expansion_health.time.sleep') as sleep:
            self.run_command(self.expansion.uri, second.uri, third.uri, pause=2)

        sleep.assert_called_once_with(2)

    def test_collection_version_uri_takes_its_default_expansion(self):
        self.assertIn(f'{self.expansion.uri}:', self.run_command(self.collection.uri))

    def test_a_failure_is_reported_and_the_run_goes_on(self):
        other = self.another_expansion()
        results = [ValueError('boom'), {'state': EMPTY, 'reasons': []}]
        with patch.object(ExpansionHealth, 'compute', side_effect=results):
            out = self.run_command(self.expansion.uri, other.uri, fails=True)

        self.assertIn(f'FAILED {self.expansion.id} {self.expansion.uri}: ValueError: boom', out)
        self.assertIn(f'{other.uri}: ', out)
        self.assertIn('"failed": 1', out)

    def test_a_failure_while_applying_leaves_health_not_current(self):
        with patch.object(ExpansionHealth, 'compute', side_effect=ValueError('boom')):
            out = self.run_command(self.expansion.uri, apply=True, fails=True)

        self.assertIn(f'FAILED {self.expansion.id} {self.expansion.uri}: computing health failed', out)
        self.assertEqual(self.stored(self.expansion), (None, None))

    def test_a_change_while_applying_is_reported_as_one_whatever_it_left(self):
        computed = []

        def compute(_health):
            if not computed:
                # a repository mark while it computes leaves the row None, not False
                Expansion.objects.filter(id=self.expansion.id).update(
                    health_is_current=None, health_revision=F('health_revision') + 1)
            computed.append(1)
            return {'state': EMPTY, 'reasons': []}

        with patch.object(ExpansionHealth, 'compute', autospec=True, side_effect=compute):
            out = self.run_command(self.expansion.uri, apply=True, fails=True)

        self.assertIn(
            f'FAILED {self.expansion.id} {self.expansion.uri}: changed while it computed, so it was not stored', out)

    def test_output_has_a_line_per_expansion(self):
        with tempfile.TemporaryDirectory() as directory:
            output = os.path.join(directory, 'report.jsonl')
            self.run_command(self.expansion.uri, output=output)
            with open(output, encoding='utf-8') as file:
                reports = [json.loads(line) for line in file]

        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0]['before'], {'state': None, 'is_current': None, 'rules_version': None})
        self.assertEqual(reports[0]['health']['state'], EMPTY)
        self.assertTrue(reports[0]['is_default'])

    def test_limit_zero_runs_nothing(self):
        out = self.run_command(all=True, limit=0)

        self.assertNotIn(f'{self.expansion.uri}:', out)

    def test_an_expansion_that_isnt_its_versions_default_is_left_out(self):
        other = Expansion.persist(index=False, collection_version=self.collection, mnemonic='other')
        self.clear(other)

        self.assertNotIn(f'{other.uri}:', self.run_command(all=True))
        self.assertIn(f'SKIPPED {other.id} {other.uri}: not a default expansion', self.run_command(other.uri))

    def with_members(self):
        concept = ConceptFactory()
        mapping = MappingFactory(parent=concept.parent, from_concept=concept, to_concept=ConceptFactory())
        self.collection.add_expressions({'expressions': [concept.uri, mapping.uri]}, self.collection.created_by)
        self.clear(self.expansion)
        return self.members()

    def members(self):
        expansion = Expansion.objects.get(id=self.expansion.id)
        return (sorted(expansion.concepts.values_list('id', flat=True)),
                sorted(expansion.mappings.values_list('id', flat=True)))

    def test_a_dry_run_on_an_expansion_with_members_changes_nothing(self):
        members = self.with_members()

        out = self.run_command(self.expansion.uri)

        self.assertIn(f'{self.expansion.uri}: None ->', out)
        self.assertEqual(self.members(), members)
        self.assertEqual(self.stored(self.expansion), (None, None))

    def test_apply_on_an_expansion_with_members_changes_only_its_health(self):
        members = self.with_members()

        self.run_command(self.expansion.uri, apply=True)

        health, is_current = self.stored(self.expansion)
        self.assertTrue(is_current)
        self.assertEqual(health['members']['concepts'][HEAD_MEMBER] + health['members']['concepts'][MISMATCH], 1)
        self.assertEqual(self.members(), members)

    def test_needs_uris_or_all(self):
        with self.assertRaises(CommandError):
            self.run_command()
        with self.assertRaises(CommandError):
            self.run_command(self.expansion.uri, all=True)

    def pinned(self, system, version, namespace=None):
        reference = CollectionReference(
            expression=f'{system}{version}/concepts/c1/9/', collection=self.collection, system=system, version=version,
            code='c1', resource_version='9', namespace=namespace)
        reference.save()
        return reference

    @staticmethod
    def resource_version_entry(reference):
        # as a build stored it before it marked one whose own source wasn't found
        return {'url': reference.expression, 'namespace': reference.namespace, 'version': '9',
                'type': 'reference.resource_version'}

    @staticmethod
    def counts(health):
        return {reason['code']: reason['count'] for reason in health['reasons']
                if reason['code'] in ('unresolved_references', 'repository_not_found')}

    def backfill(self, apply=False):
        """The counts a backfill computed for the expansion, and the marks on its stored entries after it"""
        with tempfile.TemporaryDirectory() as directory:
            output = os.path.join(directory, 'report.jsonl')
            self.run_command(self.expansion.uri, output=output, apply=apply)
            with open(output, encoding='utf-8') as file:
                health = json.loads(file.readline())['health']
        stored = Expansion.objects.get(id=self.expansion.id).unresolved_repo_versions
        return self.counts(health), [entry.get('repository_not_found') for entry in stored]

    def test_a_pinned_reference_to_a_missing_source_stored_before_builds_marked_it_counts_once(self):
        """Marked only by the build's own direct miss for that reference: its source, stated version and namespace"""
        source = OrganizationSourceFactory()
        OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=source.organization, version='v2', released=True)
        missing = self.pinned('/orgs/nobody/sources/nothing/', 'v2')
        held_by_none = self.pinned(source.uri, 'v2')
        # a namespace of its own: a miss recorded in another doesn't name it
        elsewhere = self.pinned('/orgs/nobody/sources/other/', 'v2', namespace='/orgs/elsewhere/')
        # force-system-version doesn't apply to a pinned reference: its miss is another reference's
        forced = self.pinned(source.uri, 'v9')
        entries = [
            {'url': missing.system, 'namespace': None, 'version': 'v2', 'type': 'reference.system'},
            self.resource_version_entry(missing),
            self.resource_version_entry(held_by_none),
            {'url': elsewhere.system, 'namespace': '/orgs/other/', 'version': 'v2', 'type': 'reference.system'},
            self.resource_version_entry(elsewhere),
            {'url': source.uri, 'namespace': None, 'version': 'v9', 'type': 'reference.system',
             'parameter': f'{source.uri}|v9'},
            self.resource_version_entry(forced),
        ]
        expected = {'repository_not_found': 3, 'unresolved_references': 3}
        for apply in (False, True):
            with self.subTest(apply=apply):
                self.clear(self.expansion, unresolved_repo_versions=entries)
                # built with the URL registry off, recomputed with it on
                with patch.object(Expansion, 'get_system_version_namespace', new=staticmethod(lambda url: url)):
                    counts, marks = self.backfill(apply)

                self.assertEqual(counts, expected)
                # a dry run stores nothing, the marks included
                self.assertEqual(marks, [None, True, None, None, None, None, None] if apply else [None] * 7)
        # kept, so the next computation reads it as it was stored
        self.assertEqual(self.counts(ExpansionHealth(Expansion.objects.get(id=self.expansion.id)).compute()), expected)

    @patch('core.common.models.delete_s3_objects')
    def test_a_pinned_reference_whose_release_was_deleted_since_its_build_stays_unresolved(self, _delete_s3_objects):
        """Its build found the release and stored only the resource version it didn't hold"""
        source = OrganizationSourceFactory()
        release = OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=source.organization, version='v2', released=True)
        reference = self.pinned(source.uri, 'v2')
        release.delete()
        for apply in (False, True):
            with self.subTest(apply=apply):
                self.clear(self.expansion, unresolved_repo_versions=[self.resource_version_entry(reference)])

                self.assertEqual(self.backfill(apply), ({'unresolved_references': 1}, [None]))
