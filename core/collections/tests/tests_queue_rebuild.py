"""
Expansion.queue_rebuild: an expansion's rebuild queued as the API's re-evaluate route queues it (marked processing,
refused while it's built or exported, sent once the caller's transaction commits), and its task's keep_locks.
"""
from django.test import override_settings
from mock import Mock, patch

from core.collections.constants import EXPANSION_IS_PROCESSING, VERSION_IS_EXPORTING
from core.collections.models import Collection, Expansion
from core.collections.tests.factories import ExpansionFactory, OrganizationCollectionFactory
from core.common.tasks import seed_children_to_expansion
from core.common.tests import OCLTestCase
from core.tasks.models import Task


class QueueRebuildTest(OCLTestCase):
    def setUp(self):
        super().setUp()
        self.collection = OrganizationCollectionFactory()
        self.expansion = ExpansionFactory(collection_version=self.collection, mnemonic='e1')
        self.collection.expansion_uri = self.expansion.uri
        self.collection.save()

    @patch('core.collections.models.seed_children_to_expansion')
    def test_it_is_marked_and_queued_once_the_transaction_commits(self, seed):
        seed.__name__ = seed_children_to_expansion.__name__
        for keep_locks, args in (
                (True, [self.expansion.id, True, True, True]), (False, [self.expansion.id, True, True])):
            with self.subTest(keep_locks=keep_locks):
                Expansion.objects.filter(id=self.expansion.id).update(is_processing=False, build_queued_at=None)
                expansion = Expansion.objects.get(id=self.expansion.id)
                with override_settings(TEST_MODE=False), self.captureOnCommitCallbacks() as callbacks:
                    self.assertIsNone(expansion.queue_rebuild(keep_locks=keep_locks))
                    self.assertFalse(seed.apply_async.called)  # not before the commit
                self.assertTrue(Expansion.objects.get(id=expansion.id).is_processing)
                for callback in callbacks:
                    callback()

                self.assertEqual(list(seed.apply_async.call_args.args[0]), args)
                self.assertEqual(seed.apply_async.call_args.kwargs['queue'], 'indexing')
                task = Task.objects.get(id=seed.apply_async.call_args.kwargs['task_id'])
                self.assertEqual(task.args, args)
                self.assertIsNotNone(Expansion.objects.get(id=expansion.id).build_queued_at)
                seed.reset_mock()

    @patch('core.collections.models.seed_children_to_expansion')
    def test_it_is_refused_while_it_is_built_or_its_version_exports_it(self, seed):
        Expansion.objects.filter(id=self.expansion.id).update(is_processing=True)
        with override_settings(TEST_MODE=False), self.captureOnCommitCallbacks() as callbacks:
            self.assertEqual(Expansion.objects.get(id=self.expansion.id).queue_rebuild(), EXPANSION_IS_PROCESSING)
        self.assertTrue(Expansion.objects.get(id=self.expansion.id).is_processing)  # another's mark, kept

        Expansion.objects.filter(id=self.expansion.id).update(is_processing=False)
        with override_settings(TEST_MODE=False), self.captureOnCommitCallbacks() as more, \
                patch.object(Collection, 'is_exporting', new=True):
            self.assertEqual(Expansion.objects.get(id=self.expansion.id).queue_rebuild(), VERSION_IS_EXPORTING)
        self.assertFalse(Expansion.objects.get(id=self.expansion.id).is_processing)  # its own mark, taken off

        self.assertEqual([*callbacks, *more], [])
        seed.apply_async.assert_not_called()
        self.assertFalse(Task.objects.filter(name__iendswith=seed_children_to_expansion.__name__).exists())

    def test_its_task_keeps_the_locks_when_asked(self):
        for args, keep_locks in (((True, True, True), True), ((True, True), False)):
            with self.subTest(keep_locks=keep_locks), patch.object(Expansion, 'seed_children') as seed_children, \
                    patch.object(Expansion, 'update_health', Mock()), \
                    patch.object(Expansion, 'update_collection_counts', Mock()):
                seed_children_to_expansion(self.expansion.id, *args)

                seed_children.assert_called_once_with(index=True, force_reevaluate=True, keep_locks=keep_locks)
