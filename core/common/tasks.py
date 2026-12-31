import json
import time
from contextlib import contextmanager, suppress
from datetime import datetime
from json import JSONDecodeError

from billiard.exceptions import WorkerLostError
from celery import chord, current_task, signature
from celery.states import REVOKED, STARTED, READY_STATES
from celery.utils.log import get_task_logger
from dateutil.relativedelta import relativedelta
from django.apps import apps
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.mail import EmailMessage
from django.core.management import call_command
from django.core.paginator import Paginator
from django.db import DEFAULT_DB_ALIAS, connection, transaction
from django.db.models import Exists, OuterRef
from django.template.loader import render_to_string
from django.utils import timezone
from django_elasticsearch_dsl.registries import registry
from django_redis import get_redis_connection
from pydash import get, compact

from core.celery import app
from core.common import ERRBIT_LOGGER
from core.common.constants import CONFIRM_EMAIL_ADDRESS_MAIL_SUBJECT, PASSWORD_RESET_MAIL_SUBJECT
from core.common.exceptions import BatchIndexingError, StaleReplayRefused
from core.common.utils import write_export_file, web_url, get_resource_class_from_resource_name, get_export_service, \
    get_date_range_label
from core.concepts.embeddings import sync_concept_vectors
from core.importers.constants import DEFERRED_INDEX_QUEUED_SECONDS
from core.reports.models import ResourceUsageReport
from core.sources.constants import SEED_MEMBERS_WRITTEN
from core.side_effects import refuse
from core.tasks.models import QueueOnceCustomTask, OneQueuedCopyTask, Task, HandOffTask, IndexTask
from core.tasks.constants import UNMARKED_BUILD_REPLAY_MESSAGE
from core.tasks.utils import get_stuck_work_lines, STUCK_WORK_PREFIX

logger = get_task_logger(__name__)

INDEXING_QUEUE = 'indexing'
INDEXING_JOB_BATCH_SIZE = 5
INDEXING_JOB_GRACE_PERIOD_MINUTES = 5  # let a freshly picked up job show up in the worker's active set
INDEXING_JOB_INSPECT_TIMEOUT = 10


@app.task(base=QueueOnceCustomTask)
def delete_organization(org_id):
    from core.orgs.models import Organization
    logger.info('Finding org...')

    org = Organization.objects.filter(id=org_id).first()

    if not org:
        logger.info('Not found org %s', org_id)
        return None

    try:
        logger.info('Found org %s.  Beginning purge...', org.mnemonic)
        org.delete(sync=True)
        logger.info('Purge complete!')
        return True
    except Exception as ex:
        logger.error('Org delete failed for %s with exception %s', org.mnemonic, ex.args)
        ERRBIT_LOGGER.log(ex)
        return False


@app.task(base=QueueOnceCustomTask)
def delete_source(source_id):
    from core.sources.models import Source
    logger.info('Finding source...')

    source = Source.objects.filter(id=source_id).first()

    if not source:
        logger.info('Not found source %s', source_id)
        return None

    try:
        logger.info('Found source %s', source.mnemonic)
        logger.info('Beginning concepts purge...')
        source.batch_delete(source.concepts_set)
        logger.info('Beginning mappings purge...')
        source.batch_delete(source.mappings_set)
        logger.info('Beginning versions and self purge...')
        source.delete(force=True)
        logger.info('Delete complete!')
        return True
    except Exception as ex:
        logger.info('Source delete failed for %s with exception %s', source.mnemonic, ex.args)
        ERRBIT_LOGGER.log(ex)
        return False


@app.task(base=QueueOnceCustomTask)
def delete_collection(collection_id):
    from core.collections.models import Collection
    logger.info('Finding collection...')

    collection = Collection.objects.filter(id=collection_id).first()

    if not collection:
        logger.info('Not found collection %s', collection_id)
        return None

    try:
        logger.info('Found collection %s.  Beginning purge...', collection.mnemonic)
        collection.references.all().delete()
        collection.delete(force=True)  # its expansions go with it; their members are indexed again
        logger.info('Delete complete!')
        return True
    except Exception as ex:
        logger.info('Collection delete failed for %s with exception %s', collection.mnemonic, ex.args)
        ERRBIT_LOGGER.log(ex)
        return False


EXPORT_ONCE = {'timeout': settings.EXPORT_ONCE_TIMEOUT_SECONDS}
IMPORT_ONCE = {'timeout': settings.IMPORT_ONCE_TIMEOUT_SECONDS}


@app.task(base=QueueOnceCustomTask, bind=True, once=EXPORT_ONCE)
def export_source(self, version_id):
    start_time = time.time()
    from core.sources.models import Source
    logger.info('Finding source version...')

    version = Source.objects.filter(id=version_id).select_related(
        'organization', 'user'
    ).first()

    if not version:  # pragma: no cover
        logger.info('Not found source version %s', version_id)
        return

    version.add_processing(self.request.id)
    try:
        logger.info('Found source version %s.  Beginning export...', version.version)
        write_export_file(
            version,
            'source', 'core.sources.serializers.SourceVersionExportSerializer',
            logger,
            start_time
        )
        logger.info('Export complete!')
    finally:
        version.remove_processing(self.request.id)


@app.task(base=QueueOnceCustomTask, bind=True, once=EXPORT_ONCE)
def export_collection(self, version_id):
    start_time = time.time()
    from core.collections.models import Collection
    logger.info('Finding collection version...')

    version = Collection.objects.filter(id=version_id).select_related(
        'organization', 'user'
    ).first()

    if not version:  # pragma: no cover
        logger.info('Not found collection version %s', version_id)
        return

    version.add_processing(self.request.id)

    try:
        if not version.wait_until_exportable():
            logger.info('Not exporting collection version %s: its expansion failed to build', version.version)
            return
        if not Collection.objects.filter(id=version.id).first():  # deleted while waiting, which ends the wait
            logger.info('Not exporting collection version %s: it was deleted meanwhile', version.version)
            return
        logger.info('Found collection version %s.  Beginning export...', version.version)
        write_export_file(
            version,
            'collection', 'core.collections.serializers.CollectionVersionExportSerializer',
            logger,
            start_time
        )
        logger.info('Export complete!')
    finally:
        version.remove_processing(self.request.id)


@app.task(bind=True)
def add_references(  # pylint: disable=too-many-arguments,too-many-locals
        self, user_id, data, collection_id, cascade=False, transform=False
):
    from core.users.models import UserProfile
    from core.collections.models import Collection
    from core.capabilities.constants import WRITE_ACTION_EDIT
    from core.capabilities.writes import get_write_refusal, get_write_target
    user = UserProfile.objects.get(id=user_id)
    collection = Collection.objects.filter(id=collection_id).first()
    if not collection:
        return [], {'error': 'Collection not found'}, []
    refusal = get_write_refusal(user, get_write_target(collection), WRITE_ACTION_EDIT)
    if refusal is not None:  # writable when queued, the collection may be read-only by now: the body, as a 4th item
        return [], {}, [], refusal
    head = collection.get_head()
    head.add_processing(self.request.id)

    try:
        (added_references, errors) = collection.add_expressions(
            data, user, cascade, transform, True)
    finally:
        head.remove_processing(self.request.id)

    if errors:
        logger.info('Errors while adding references....')
        logger.info(errors)

    unresolved = [
        [reference.id, reference.unresolved_reason] for reference in added_references
        if reference.include and reference.unresolved_reason]
    added_ids = [reference.id for reference in added_references]
    if collection.added_pairs:  # the 4th is the refusal's place
        return [added_ids, errors, unresolved, None, collection.added_pairs]
    return added_ids, errors, unresolved


# QueueOnce, as export_source: its after_return replaces AsyncTask's, which stores a result as str(), so the
# task's record keeps this one as JSON for a queued conversion's caller. The same request twice at once gets 409
@app.task(base=QueueOnceCustomTask, bind=True)
def convert_references(self, user_id, collection_id, conversions):
    """Swaps a HEAD collection's resource-versioned references for repo-versioned or unversioned ones"""
    from core.users.models import UserProfile
    from core.collections.models import Collection
    from core.collections.reference_conversions import ReferenceConversions
    from core.capabilities.constants import WRITE_ACTION_EDIT
    from core.capabilities.writes import get_write_refusal, get_write_target
    user = UserProfile.objects.get(id=user_id)
    collection = Collection.objects.filter(id=collection_id).first()
    if not collection:
        return {'error': 'Collection not found'}
    refusal = get_write_refusal(user, get_write_target(collection), WRITE_ACTION_EDIT)
    if refusal is not None:  # writable when queued, the collection may be read-only by now
        return {'refusal': refusal}
    if not collection.has_edit_access(user):  # an editor when queued may not be one by now
        return {'error': 'You no longer have edit access to this collection'}
    collection.add_processing(self.request.id)
    try:
        return {'results': ReferenceConversions(collection, user).convert(conversions, user)}
    finally:
        collection.remove_processing(self.request.id)


def __handle_save(instance):
    if instance and not refuse('search index write', instance):  # indexes from worker threads, past the guard
        registry.update(instance)
        registry.update_related(instance)


def __handle_pre_delete(instance):
    if instance and not refuse('search index write', instance):
        registry.delete_related(instance)


@app.task(base=IndexTask, ignore_result=True)
def handle_save(app_name, model_name, instance_id):
    __handle_save(apps.get_model(app_name, model_name).objects.filter(id=instance_id).first())


@app.task(base=IndexTask, ignore_result=True)
def handle_m2m_changed(app_name, model_name, instance_id, action):
    instance = apps.get_model(app_name, model_name).objects.filter(id=instance_id).first()
    if instance:
        if action in ('post_add', 'post_remove', 'post_clear'):
            __handle_save(instance)
        elif action in ('pre_remove', 'pre_clear'):
            __handle_pre_delete(instance)


@app.task(ignore_result=True, base=OneQueuedCopyTask)
def delete_search_documents():
    """
    Deletes the search documents of deleted rows, as their deletes recorded them (SearchDocumentDelete.drain). Queued
    once a delete commits, and by beat every few minutes for what failed or was never queued. While one copy waits to
    run, the next ones aren't queued; copies that run at once each skip the rows another holds.
    """
    from core.common.models import SearchDocumentDelete
    return SearchDocumentDelete.drain()


@app.task(ignore_result=True)
def handle_pre_delete(app_name, model_name, instance_id):
    __handle_pre_delete(apps.get_model(app_name, model_name).objects.filter(id=instance_id).first())


@app.task(base=QueueOnceCustomTask)
def populate_indexes(app_names=None):  # app_names has to be an iterable of strings
    __run_search_index_command('--populate', app_names)


@app.task(base=QueueOnceCustomTask)
def rebuild_indexes(app_names=None):  # app_names has to be an iterable of strings
    __run_search_index_command('--rebuild', app_names)


def __run_search_index_command(command, app_names=None):
    if not command:
        return

    # Builds a new timestamped index and swaps the alias to it; without this a rebuild breaks an aliased index.
    extra_args = ['--use-alias'] if command == '--rebuild' else []
    # --use-alias renames the shared registry Index objects and never renames them back; this process outlives the task.
    names = {index: index._name for index in registry.get_indices()}  # pylint: disable=protected-access
    try:
        # refresh=False: no refresh per bulk chunk; the 1s refresh interval makes the docs searchable.
        if app_names:
            call_command(
                'search_index', f'{command}', '-f', '--models', *app_names, '--parallel', *extra_args, refresh=False)
        else:
            call_command('search_index', command, '-f', '--parallel', *extra_args, refresh=False)
    finally:
        for index, name in names.items():
            index._name = name  # pylint: disable=protected-access


@app.task(base=QueueOnceCustomTask, retry_kwargs={'max_retries': 0}, once=IMPORT_ONCE, refuse_stale_replay=True)
def bulk_import(to_import, username, update_if_exists):
    from core.importers.models import BulkImport
    return BulkImport(content=to_import, username=username, update_if_exists=update_if_exists).run()


@app.task(
    base=QueueOnceCustomTask, bind=True, retry_kwargs={'max_retries': 0}, once=IMPORT_ONCE, refuse_stale_replay=True)
def bulk_import_parallel_inline(  # pylint: disable=too-many-arguments
        self, to_import, username, update_if_exists, threads=5, index=None, isolated_version=False):
    from core.importers.models import BulkImportParallelRunner
    try:
        importer = BulkImportParallelRunner(
            content=to_import, username=username, update_if_exists=update_if_exists,
            parallel=threads, self_task_id=self.request.id, index=index, isolated_version=isolated_version,
            prepare=False)
        refusal = importer.claim_import_targets()
        if refusal:
            Task.refuse_import(self.request.id, refusal)
        importer.prepare()
    except JSONDecodeError as ex:
        return {'error': f"Invalid JSON ({ex.msg})"}
    except ValidationError as ex:
        return {'error': f"Invalid Input ({'; '.join(ex.messages)})"}
    return importer.run()


@app.task(
    bind=True, base=QueueOnceCustomTask, retry_kwargs={'max_retries': 0}, once=IMPORT_ONCE, refuse_stale_replay=True)
def bulk_import_inline(  # pylint: disable=too-many-arguments
        self, to_import, username, update_if_exists, index=None, isolated_version=False):
    from core.importers.models import BulkImportInline
    importer = BulkImportInline(
        content=to_import, username=username, update_if_exists=update_if_exists, index=index,
        isolated_version=isolated_version, self_task_id=self.request.id, prepare=False)
    refusal = importer.claim_import_targets()
    if refusal:
        Task.refuse_import(self.request.id, refusal)
    importer.prepare()
    return importer.run()


# pylint: disable=too-many-arguments
@app.task(
    bind=True, base=QueueOnceCustomTask, retry_kwargs={'max_retries': 0}, once=IMPORT_ONCE, refuse_stale_replay=True)
def bulk_import_new(  # pylint: disable=too-many-arguments
        self, path, username, owner_type, owner, import_type='default', index=None, isolated_version=False,
        update_if_exists=True):
    from core.importers.importer import Importer
    task_id = self.request.id
    task = Task.objects.filter(id=task_id).first()
    if task and task.has_import_plan:  # a message sent again: its import already queued its subtasks
        self.ignore(task)
    return Importer(
        task_id, path, username, owner_type, owner, import_type, index, isolated_version, update_if_exists).run()


# pylint: disable=too-many-arguments
@app.task(retry_kwargs={'max_retries': 0}, compression='gzip', refuse_stale_replay=True)
def bulk_import_subtask(  # pylint: disable=too-many-arguments
        path, username, owner_type, owner, resource_type, files, index=True, isolated=False, isolated_version=False,
        previous_subtask_ids=None, import_task_id=None, update_if_exists=True):
    from core.importers.importer import ImporterSubtask
    return ImporterSubtask(
        path, username, owner_type, owner, resource_type, files, index, isolated, isolated_version,
        previous_subtask_ids, import_task_id, update_if_exists).run()


@app.task(retry_kwargs={'max_retries': 0}, compression='gzip', refuse_stale_replay=True)
def bulk_import_queue(task_queue):
    """
    Schedules an import's next group of subtasks and, after the last group, import_finisher, the end of the queue. That
    also runs when a group, or this task, fails, since no later group is scheduled then. Nothing runs of an import that
    was given up before this started it (Task.start_import_subtasks).
    """
    tasks = task_queue.pop(0)
    if not task_queue:
        return signature(tasks).apply_async()
    if not Task.start_import_subtasks(signature(task_queue[-1]).args[0]):  # import_finisher's argument
        return None
    return chord(
        tasks, bulk_import_queue.si(task_queue).on_error(signature(task_queue[-1]))).apply_async(queue='concurrent')


@app.task(retry_kwargs={'max_retries': 0})
def bulk_import_subtask_empty():
    """Used if group has only one task to prevent celery from converting the group to a single task"""
    return []


@app.task(bind=True, default_retry_delay=5, max_retries=12)
def import_finisher(self, task_id):
    """Ends an import once its subtasks are done, or one of them failed (ImportTask.finish)."""
    from core.importers.importer import ImportTask
    task = Task.objects.filter(id=task_id).exclude(state=REVOKED).first()
    if not task:
        return
    if task.state == STARTED:  # bulk_import_new still runs, and saves its result as it ends: subtasks can end before
        raise self.retry()
    import_task = ImportTask.import_task_from_json(task.result_all)
    if import_task:
        import_task.finish(task)


@app.task(bind=True, retry_kwargs={'max_retries': 0}, refuse_stale_replay=True)
def bulk_import_parts_inline(self, input_list, username, update_if_exists, index=True, isolated=False):  # pylint: disable=too-many-arguments
    from core.importers.models import BulkImportInline
    return BulkImportInline(
        content=None, username=username, update_if_exists=update_if_exists, input_list=input_list,
        self_task_id=self.request.id, skip_hierarchy_tasks=True, index=index, isolated=isolated
    ).run()


@app.task
def send_user_verification_email(user_id):
    from core.users.models import UserProfile
    user = UserProfile.objects.filter(id=user_id).first()
    if not user:
        return user

    html_body = render_to_string(
        'verification.html', {
            'user': user,
            'url': user.email_verification_url,
        }
    )
    mail = EmailMessage(subject=CONFIRM_EMAIL_ADDRESS_MAIL_SUBJECT, body=html_body, to=[user.email])
    mail.content_subtype = "html"
    res = mail.send()

    return mail if get(settings, 'TEST_MODE', False) else res


@app.task
def send_user_reset_password_email(user_id):
    from core.users.models import UserProfile
    user = UserProfile.objects.filter(id=user_id).first()
    if not user:
        return user

    html_body = render_to_string(
        'password_reset.html', {
            'user': user,
            'url': user.reset_password_url,
            'web_url': web_url(),
        }
    )
    mail = EmailMessage(subject=PASSWORD_RESET_MAIL_SUBJECT, body=html_body, to=[user.email])
    mail.content_subtype = "html"
    res = mail.send()

    return mail if get(settings, 'TEST_MODE', False) else res


@app.task(bind=True, refuse_stale_replay=True)
def seed_children_to_new_version(self, resource, obj_id, export=True, sync=False, expansion=None):  # pylint: disable=too-many-arguments,too-many-locals,too-many-branches,too-many-statements
    changelog_task = None
    autoexpand = True

    is_source = resource == 'source'
    is_collection = resource == 'collection'

    klass = get_resource_class_from_resource_name(resource)
    instance = klass.objects.filter(id=obj_id).first()

    if is_source:
        changelog_task = source_version_compare
    elif is_collection:
        changelog_task = collection_version_compare
        autoexpand = instance.should_auto_expand

    if instance:  # pylint: disable=too-many-nested-blocks
        task_id = self.request.id
        try:
            instance.add_processing(task_id)
            has_copied_head = is_source and instance.has_copied_head  # as a message sent again finds it
            # Compute snapshot and checksums async (moved from persist_new_version for faster HTTP response)
            head = None if has_copied_head else instance.head  # a resent message keeps HEAD's as it was copied
            if head:
                if is_source:
                    from core.sources.serializers import SourceDetailSerializer
                    instance.snapshot = SourceDetailSerializer(head).data
                elif is_collection:
                    from core.collections.serializers import CollectionDetailSerializer
                    instance.snapshot = CollectionDetailSerializer(head).data
                instance.save(update_fields=['snapshot'])
            instance.get_checksums(recalculate=True)
            if is_collection and not expansion and task_id:
                expansion = get(Task.objects.filter(id=task_id).values_list('kwargs', flat=True).first(), 'expansion')
            if is_collection and isinstance(expansion, str):  # a deprecated choice older code queued
                expansion = instance.get_legacy_expansion_data(expansion)
            instance.seed_references()
            if is_source:
                # Together, so a doc rebuilt meanwhile never sees the release hold a concept without its mappings: it
                # would get an entry with no codes for the release, which the append below keeps (MappedCodes)
                with transaction.atomic():
                    if not has_copied_head:  # a message sent again doesn't copy HEAD as it is now
                        instance.seed_concepts(index=False)
                        instance.seed_mappings(index=False)
                        instance.record_head_copied()
                    Task.release_import_targets(task_id)  # HEAD is copied: an import may write to it again
                instance.update_children_counts(sync)
                # Recorded before released is read below, so a release request is read there, indexes the release
                # itself on seeing this stage (persist_changes), or both. Both only repeats the same writes.
                instance.record_seed_stage(SEED_MEMBERS_WRITTEN)
                try:
                    # A semantic version's vectors come from this sync. Seeding copies HEAD's membership only, and the
                    # indexing below only appends this version to its members' docs, a partial update that never
                    # computes vectors: with a lexical HEAD, those docs have none, so this sync is what embeds the
                    # version; with a semantic HEAD it's a cheap, read-only check. The flag is read now, not as it was
                    # when the task started: an opt-in while seeding ran synced before any of this version's members
                    # existed. Whether or not it's still the latest release, and however its indexing below goes.
                    instance.refresh_from_db(fields=['match_algorithms', 'released'])
                    if instance.has_semantic_match_algorithm:
                        instance.sync_concept_vectors_async(instance.created_by)
                    if not (instance.released and instance.index_resources_for_self_as_latest_released()):
                        instance.index_children(sync=False, user=instance.created_by)
                except Exception:
                    # A release request may have left its indexing here: it waits for a rerun, as on a failed seed
                    instance.record_seed_stage(None)
                    raise
                if instance.released:
                    # created released, it holds HEAD's members only now, which can change their class
                    from core.collections.models import Expansion
                    Expansion.mark_health_not_current_for_repository(instance)
            elif autoexpand:
                # what an expansion create is given, made once the references are copied; else its automatic one
                instance.cascade_children_to_expansion(
                    expansion_data=dict(expansion) if isinstance(expansion, dict) else None, index=True, sync=sync)
                instance.update_children_counts(sync)

            if export:
                # a synchronous seed runs in the version's transaction: its workers wait for the commit
                db_connection = transaction.get_connection()
                db_connection.on_commit(
                    lambda: instance.queue_export(instance.updated_by), robust=db_connection.in_atomic_block)

                if is_collection:
                    if instance.compares_now:
                        instance.queue_changelog()
                else:
                    prev_version = instance.prev_version
                    if prev_version:
                        Task.queue_on_commit(
                            changelog_task, (prev_version.uri, instance.uri, True, 4, 'json', True),
                            user=instance.updated_by, persist_args=True)
        finally:
            instance.remove_processing(task_id)


@app.task(refuse_stale_replay=True)
def seed_children_to_expansion(expansion_id, index=True, force_reevaluate=False, keep_locks=False):
    """keep_locks: rebuilt keeping the versions it evaluated (Expansion.add_references), as an update of HEAD's value
    set asks (Expansion.queue_rebuild); passed only when set, so the args stay as older code queues and reads them"""
    from core.collections.models import Expansion
    # queued before a new expansion commits: read once that's ended, and marked started as before_start couldn't
    Expansion.wait_until_committed(expansion_id)
    Task.mark_started(seed_children_to_expansion.request.id)
    expansion = Expansion.objects.filter(id=expansion_id).first()
    if expansion and seed_children_to_expansion.request.get('is_replay') and not expansion.is_processing:
        # its build was given up on meanwhile, so the API's checks before sending it, as for an export, are gone
        raise StaleReplayRefused(UNMARKED_BUILD_REPLAY_MESSAGE)
    if expansion:
        was_default = expansion.is_default
        try:
            expansion.seed_children(index=index, force_reevaluate=force_reevaluate, keep_locks=keep_locks)
        except Exception:
            try:
                expansion.record_build_failed()
            except Exception:  # pylint: disable=broad-except
                # such as inside a transaction the failure broke, whose rollback decides the expansion's state
                logger.exception('Could not record the failed build of expansion %s', expansion_id)
            raise
        expansion.clear_build_failed()
        if force_reevaluate:
            # while it's still processing: an export requested meanwhile waits for it, and its file is kept
            expansion.delete_version_export()
        expansion.clear_processing(True)
        expansion.update_health()
        expansion.update_collection_counts()
        default = Expansion.get_default_of(expansion.collection_version_id)
        if default and was_default != (default.id == expansion.id):
            # switched while it was built, so the build wrote the references' results, or didn't, as it began
            default.refresh_reference_results()
        if default and default.id == expansion.id and not seed_children_to_expansion.request.called_directly:
            # a queued build of a version's default: its seed left the changelog to it (Collection.compares_now), and
            # what was compared from its members before it was built is out of date
            default.collection_version.forget_changelog(compares=True)


@app.task(ignore_result=True)
def refresh_reference_results(collection_version_id):
    from core.collections.models import Expansion
    expansion = Expansion.get_default_of(collection_version_id)
    if expansion:
        expansion.refresh_reference_results()


@app.task(ignore_result=True)
def compute_expansion_health(expansion_id):
    from core.collections.models import Expansion
    expansion = Expansion.objects.filter(id=expansion_id).first()
    # current: a run that read the change, a build's own, stored it after this was queued
    if expansion and expansion.health_is_current is not True:
        expansion.update_health()


@app.task(ignore_result=True)
def recheck_expansion_health(limit=None):
    """Nightly: queues, a batch at a time, a recompute of each default expansion whose health isn't current. A
    release, retire or delete leaves them so, and a frozen release never gets another change. One with a run queued
    (False) is taken too, in case that run never came: a duplicate is harmless, as a store checks the revision.
    The ones tried longest ago, or never, go first, so rows that fail every night don't starve the rest; the runs are
    spread over a window, one task each. Returns how many were queued"""
    from django.db.models import F
    from core.collections.constants import EXPANSION_HEALTH_RECHECK_LIMIT, EXPANSION_HEALTH_RECHECK_WINDOW_SECONDS
    from core.collections.models import Expansion
    if not Expansion.is_health_on():
        return 0
    expansion_ids = list(Expansion.objects.exclude(health_is_current=True).filter(
        is_processing=False, is_active=True, collection_version__is_active=True,
        collection_version__expansion_uri=F('uri')
    ).order_by(F('health_checked_at').asc(nulls_first=True), 'id').values_list('id', flat=True)[
        :EXPANSION_HEALTH_RECHECK_LIMIT if limit is None else min(limit, EXPANSION_HEALTH_RECHECK_LIMIT)])
    if not expansion_ids:
        return 0
    spacing = EXPANSION_HEALTH_RECHECK_WINDOW_SECONDS / len(expansion_ids)
    queued = 0
    for index, expansion_id in enumerate(expansion_ids):
        if get(settings, 'TEST_MODE', False):
            compute_expansion_health(expansion_id)
        else:
            try:
                compute_expansion_health.apply_async((expansion_id,), queue='default', countdown=int(index * spacing))
            except Exception:  # pylint: disable=broad-except
                logger.exception('Could not queue expansion health for %s', expansion_id)
                break
        queued += 1
    # only those queued count as tried, so the rest keep their place for tomorrow's batch
    Expansion.objects.filter(id__in=expansion_ids[:queued]).update(health_checked_at=timezone.now())
    return queued


@app.task
def update_validation_schema(instance_type, instance_id, target_schema):
    klass = get_resource_class_from_resource_name(instance_type)
    instance = klass.objects.get(id=instance_id)
    instance.custom_validation_schema = target_schema
    errors = {}

    failed_concept_validations = instance.validate_child_concepts() or []
    if failed_concept_validations:
        errors.update({'failed_concept_validations': failed_concept_validations})

    if errors:
        return errors

    instance.save()

    return None


@app.task(
    ignore_result=True, autoretry_for=(Exception, WorkerLostError, ), retry_kwargs={'max_retries': 2, 'countdown': 2},
    acks_late=True, reject_on_worker_lost=True
)
def process_hierarchy_for_new_concept(concept_id, initial_version_id, parent_concept_uris, create_parent_version=True):
    """
      Executed when a new concept is created with parent_concept_urls and does following:
      1. Associates parent concepts to the concept and concept latest (initial) version
      2. Creates new versions for parent concept (if asked)
    """
    from core.concepts.models import Concept
    concept = Concept.objects.filter(id=concept_id).first()

    initial_version = None
    if initial_version_id:
        initial_version = Concept.objects.filter(id=initial_version_id).first()

    # all or nothing, so a retry starts from what the failed attempt found
    with transaction.atomic():
        if create_parent_version:  # read the parents once they're locked, or a sibling's version of one is lost
            Concept.lock_hierarchy_concepts(parent_concept_uris)
        parent_concepts = Concept.get_hierarchy_concepts(parent_concept_uris)
        concept._parent_concepts = parent_concepts  # pylint: disable=protected-access
        concept.set_parent_concepts_from_uris(create_parent_version=create_parent_version)

        if initial_version:
            initial_version._parent_concepts = parent_concepts  # pylint: disable=protected-access
            initial_version.set_parent_concepts_from_uris(create_parent_version=False)


@app.task(
    ignore_result=True, autoretry_for=(Exception, WorkerLostError, ), retry_kwargs={'max_retries': 2, 'countdown': 2},
    acks_late=True, reject_on_worker_lost=True
)
def process_hierarchy_for_concept_version(
        latest_version_id, prev_version_id, parent_concept_uris, create_parent_version):
    """
      Executed when a new concept version is created with new, updated or existing hierarchy
      1. Associates parent concepts to the latest concept version.
      2. Creates new versions for removed parent concepts from previous versions.
      3. Creates new versions for parent concept (if asked)
    """
    from core.concepts.models import Concept
    latest_version = Concept.objects.filter(id=latest_version_id).first()

    prev_version = None
    old_parents = None
    if prev_version_id:
        prev_version = Concept.objects.filter(id=prev_version_id).first()
        old_parents = prev_version.parent_concept_urls

    # all or nothing, so a retry starts from what the failed attempt found
    with transaction.atomic():
        # every parent it may version, at once: two tasks that swap parents would else wait for each other
        Concept.lock_hierarchy_concepts([
            *(parent_concept_uris or [] if create_parent_version else []),
            *(uri for uri in old_parents or [] if uri not in (parent_concept_uris or []))])
        # an older version's task, run late, links only its version: the newer one's task did the rest
        is_latest = latest_version.lock_if_latest()
        parent_concepts = Concept.get_hierarchy_concepts(parent_concept_uris)
        latest_version._parent_concepts = parent_concepts  # pylint: disable=protected-access
        latest_version.set_parent_concepts_from_uris(create_parent_version and is_latest)
        if not parent_concepts:  # a sibling's task may have linked it to a parent it no longer has
            latest_version.parent_concepts.clear()
        if is_latest:
            latest_version.versioned_object.parent_concepts.set(latest_version.parent_concepts.all())

        if prev_version:
            removed_parent_urls = [
                url for url in old_parents if url not in list(latest_version.parent_concept_urls)
            ]
            latest_version.create_new_versions_for_removed_parents(removed_parent_urls)


@app.task(
    ignore_result=True, autoretry_for=(Exception, WorkerLostError, ), retry_kwargs={'max_retries': 2, 'countdown': 2},
    acks_late=True, reject_on_worker_lost=True
)
def process_hierarchy_for_new_parent_concept_version(prev_version_id, latest_version_id):
    """
      Associates latest parent version to child concepts
    """
    from core.concepts.models import Concept
    prev_version = Concept.objects.filter(id=prev_version_id).first()
    latest_version = Concept.objects.filter(id=latest_version_id).first()
    if prev_version and latest_version:
        for concept in Concept.objects.filter(parent_concepts__uri=prev_version.uri):
            concept.parent_concepts.add(latest_version)


@app.task
def delete_concept(concept_id):  # pragma: no cover
    from core.concepts.models import Concept

    queryset = Concept.objects.filter(id=concept_id)
    concept = queryset.first()
    if concept:
        parent = concept.parent
        concept.delete()
        parent.update_concepts_count()

    return 1


@app.task(base=IndexTask, ignore_result=True)
def batch_index_resources(resource, filters, update_indexed=False, refresh=None):
    model = get_resource_class_from_resource_name(resource)
    if isinstance(filters, str):
        filters = json.loads(filters)
    if model and filters is not None:
        queryset = model.objects.filter(**filters)
        try:
            model.batch_index(
                queryset, model.get_search_document(), refresh=refresh, **get_batch_index_relations(model))
        finally:
            #  Ends the import's indexing deferral even when a batch failed, so later saves index those resources
            from core.concepts.models import Concept
            from core.mappings.models import Mapping
            if update_indexed and model in [Concept, Mapping]:
                queryset.update(_index=True)

    return 1


def get_batch_index_relations(model):
    """
    The relations to load with each batch of concepts or mappings, instead of querying them for every document: the
    ones document preparation reads through the cache (16 queries per document drop to 12 for concepts and under 1
    for mappings). `sources` and `descriptions` are read with fresh queries, so prefetching them would only load them.
    """
    from core.concepts.models import Concept
    from core.mappings.models import Mapping
    select_related = ['parent', 'parent__organization', 'parent__user', 'created_by', 'updated_by']
    if model is Concept:
        return {'prefetch': ['names'], 'select_related': select_related}
    if model is Mapping:
        return {'select_related': [
            *select_related, 'from_concept__parent', 'to_concept__parent', 'from_source', 'to_source']}
    return {}


@app.task(base=IndexTask, ignore_result=True)
def index_concepts_mapped_codes(concept_ids):
    from core.concepts.models import Concept
    Concept.index_mapped_codes(Concept.objects.filter(id__in=concept_ids))


@app.task(ignore_result=True, base=OneQueuedCopyTask, queued_lock_seconds=DEFERRED_INDEX_QUEUED_SECONDS)
def run_deferred_import_indexing():
    """
    Indexes what large imports left for IMPORT_INDEX_WINDOW, while it's open (DeferredImportIndex.run). Beat sends it
    every few minutes, routed to the indexing queue. While one copy waits to run, the next ones aren't queued; one
    that starts while another runs returns at once (DeferredImportIndex.run's lock).
    """
    from core.importers.models import DeferredImportIndex
    return DeferredImportIndex.run()


def batch_index_with_summary(index_func, *args, **kwargs):
    """
    Runs a batch indexing call and records its counts (batches, failed_batches, docs, failed_docs) in the running
    task's Task.summary -- also when it fails, so a FAILURE says how much failed.
    """
    summary = None
    try:
        summary = index_func(*args, **kwargs)
        return summary
    except BatchIndexingError as ex:
        summary = ex.summary
        raise
    finally:
        task_id = current_task.request.id if current_task else None
        if task_id and isinstance(summary, dict):
            Task.objects.filter(id=task_id).update(summary=summary)


@app.task(ignore_result=True, base=QueueOnceCustomTask)
def index_expansion_concepts(expansion_id, count=None, concept_ids=None):  # pylint: disable=unused-argument
    from core.collections.models import Expansion
    expansion = Expansion.objects.filter(id=expansion_id, is_active=True).first()
    if expansion:
        from core.concepts.documents import ConceptDocument
        from core.concepts.models import Concept
        if concept_ids:
            queryset = Concept.objects.filter(id__in=concept_ids)
        else:
            queryset = expansion.concepts
        batch_index_with_summary(
            expansion.batch_index, queryset, ConceptDocument,
            prefetch=['sources', 'names', 'descriptions'],
            select_related=['parent', 'parent__organization', 'parent__user', 'created_by', 'updated_by']
        )


@app.task(ignore_result=True, base=QueueOnceCustomTask)
def index_expansion_mappings(expansion_id, count=None, mapping_ids=None):  # pylint: disable=unused-argument
    from core.collections.models import Expansion
    expansion = Expansion.objects.filter(id=expansion_id, is_active=True).first()
    if expansion:
        from core.mappings.documents import MappingDocument
        from core.mappings.models import Mapping
        if mapping_ids:
            queryset = Mapping.objects.filter(id__in=mapping_ids)
        else:
            queryset = expansion.mappings
        batch_index_with_summary(
            expansion.batch_index, queryset, MappingDocument,
            prefetch=['sources'],
            select_related=['parent', 'parent__organization', 'parent__user', 'created_by', 'updated_by']
        )


@app.task
def make_hierarchy(concept_map):
    """
    concept_map: parent uri -> child uris. Adds the links, never removes any. A child URL naming a concept version
    links that version and its concept's latest version.
    """
    from core.common.utils import drop_version
    from core.concepts.models import ImportHierarchy
    child_map, version_child_map = {}, {}
    for parent_uri, child_uris in concept_map.items():
        for child_uri in child_uris:
            target = version_child_map if drop_version(child_uri) != child_uri else child_map
            target.setdefault(child_uri, []).append(parent_uri)
    ImportHierarchy.from_uri_map(child_map).apply()
    ImportHierarchy.link_child_versions(version_child_map)


@app.task(ignore_result=True, base=QueueOnceCustomTask)
def index_source_concepts(  # pylint: disable=too-many-arguments,too-many-locals
        source_id, partial_doc=None, single_batch=False, should_prefetch=True, should_select_related=True,
        parallel=True, locales=None, exclude_locale=None, exclude_members_of=None
):
    """
    Index source concepts, or partially update existing ES documents when `partial_doc` is supplied.
    A failed partial update falls back to a full reindex -- unless ES was still refusing writes (429 / read-only
    index) after retries: a full reindex would only fail the same way, slower, so the task fails instead.
    `exclude_members_of` (a source id) leaves out the concepts that are members of that source.
    """
    from core.sources.models import Source
    source = Source.objects.filter(id=source_id).first()
    if source:
        partial_doc, exclude_members_of = source.current_release_write(partial_doc, exclude_members_of)
        partial_doc = source.with_verified(partial_doc)
    if source and partial_doc != {}:
        prefetch = ['sources', 'names', 'descriptions'] if should_prefetch else []
        select_related = [
            'parent', 'parent__organization', 'parent__user', 'created_by', 'updated_by'
        ] if should_select_related else []
        narrowed = bool(locales or exclude_locale)
        queryset = get_concepts_to_index(source, locales, exclude_locale, exclude_members_of)
        try:
            if narrowed and not partial_doc and not source.has_semantic_match_algorithm:
                index_concepts_locale_change(source, queryset, single_batch, parallel)
            else:
                index_concepts(source, queryset, partial_doc, single_batch, parallel, prefetch, select_related)
        finally:
            source.clear_concepts_cache()
        source.warm_breakdown('concepts')


@app.task(bind=True, ignore_result=True, base=HandOffTask, max_retries=None, handoff_summary_key='chunks')
def sync_source_concept_vectors(self, source_id, recheck=True):
    """
    Gives a repo version's concept docs the vectors they need and nothing else (sync_concept_vectors). Unless this
    is the recheck, one more sync is queued VECTOR_SYNC_RECHECK_SECONDS after it ends, even when it failed: a doc
    written from the flags as they were just before the change that queued this sync can land after this sync has
    checked it, and the recheck sees it (OpenConceptLab/ocl_online#247). The recheck is this task's child, so
    revoking or rerunning this task revokes it too. Not a chained task, which wouldn't run after a failure.

    Queued with its Task row, it runs in chunks (VectorSyncRun), each its own task and this one's child, and the row
    stays STARTED until the last one ends. While another sync of the version runs, it waits VECTOR_SYNC_WAIT_SECONDS
    and tries again, for as long as that one runs, keeping its arguments. Called inline, without a row, it syncs the
    whole version at once. A worker's run without a row, whose Task was rolled back or expired, does nothing.
    """
    from core.concepts.embeddings import VectorSyncRun
    from core.sources.models import Source
    source = Source.objects.filter(id=source_id).first()
    if not source:
        return None
    run = VectorSyncRun.of(self.request.id)
    if run:
        if not run.start():
            raise self.retry(countdown=settings.VECTOR_SYNC_WAIT_SECONDS, persist_args=True)
        return HandOffTask.HANDED_OFF
    if not self.request.called_directly:
        return None
    try:
        batch_index_with_summary(sync_concept_vectors, source)
    finally:
        if recheck:
            source.sync_concept_vectors_async(recheck=False, countdown=settings.VECTOR_SYNC_RECHECK_SECONDS)
    return None


@app.task(bind=True, ignore_result=True, acks_late=True, reject_on_worker_lost=True)
def sync_source_concept_vectors_chunk(self, run_id, index, before_id=None):
    """
    One chunk of a vector sync (VectorSyncRun): syncs the run's next rows, below before_id, and sends the chunk
    after it, or ends the run. A lost worker's chunk is queued again, and resumes the run. It's sent before the
    transaction that records it ends, so it first waits for that to end (is_committed), and runs only if it committed.
    """
    from core.concepts.embeddings import VectorSyncRun
    if VectorSyncRun.is_committed(run_id, self.request.id):
        VectorSyncRun.run_chunk(run_id, index, before_id, self.request.id)


def index_concepts(source, queryset, partial_doc, single_batch, parallel, prefetch, select_related):  # pylint: disable=too-many-arguments
    from core.concepts.documents import ConceptDocument
    try:
        kwargs = {'partial_doc': partial_doc} if partial_doc else {
            'prefetch': prefetch, 'select_related': select_related}
        kwargs['single_batch'] = single_batch
        kwargs['parallel'] = parallel
        batch_index_with_summary(source.batch_index, queryset, ConceptDocument, **kwargs)
    except Exception as ex:  # pragma: no cover
        if not partial_doc or (isinstance(ex, BatchIndexingError) and ex.rejected):
            raise
        logger.exception('Falling back to full concept reindex for source %s', source.id)
        batch_index_with_summary(
            source.batch_index, queryset, ConceptDocument, prefetch=prefetch, select_related=select_related,
            parallel=parallel)


def index_concepts_locale_change(source, queryset, single_batch, parallel):
    """
    A locale change on a repo whose HEAD isn't semantic only updates the docs' name fields -- except for the docs of
    rows in a semantic version, which carry vectors: they're rebuilt, so their display-name vector follows the new
    display name (reusing the vectors their names already have). Each set is attempted even when the other fails, and
    the task's summary counts both (index_in_parts). Returns it.
    """
    from core.concepts.documents import ConceptDocument
    from core.concepts.models import Concept
    in_semantic_version = Exists(Concept.sources.through.objects.filter(
        concept_id=OuterRef('id'), source__match_algorithms__contains=[source.SEMANTIC_MATCH_ALGORITHM]))
    with_vectors = queryset.filter(in_semantic_version)

    def rebuild_with_vectors():
        if not with_vectors.exists():
            return None
        return source.batch_index(
            with_vectors, ConceptDocument, single_batch=single_batch, parallel=parallel,
            **get_batch_index_relations(Concept))

    return batch_index_with_summary(
        index_in_parts,
        lambda: update_concepts_locale_fields(queryset.filter(~in_semantic_version), single_batch, parallel),
        rebuild_with_vectors)


def index_in_parts(*parts):
    """
    Runs each part, a batch indexing call that returns its run's summary, even after an earlier part failed, and
    returns their summaries summed. If any part failed, raises once they all have run: BatchIndexingError with the
    summed summary when every failure was one, else the first other error.
    """
    summaries, failures = [], []
    for part in parts:
        try:
            summaries.append(part())
        except Exception as ex:  # pylint: disable=broad-except
            failures.append(ex)
            summaries.append(getattr(ex, 'summary', None))
    summaries = [summary for summary in summaries if isinstance(summary, dict)]
    summary = {
        key: sum(get(part_summary, key, 0) for part_summary in summaries)
        for key in dict.fromkeys(key for part_summary in summaries for key in part_summary)
    } if summaries else None
    if not failures:
        return summary
    if all(isinstance(ex, BatchIndexingError) for ex in failures):
        raise BatchIndexingError(
            '; '.join(str(ex) for ex in failures), summary, any(ex.rejected for ex in failures),
            transient=all(ex.transient for ex in failures)) from failures[0]
    raise next(ex for ex in failures if not isinstance(ex, BatchIndexingError))


def exclude_source_members(queryset, source_id):
    """
    Leaves out the queryset's rows that are members of source_id. Correlated explicitly on the resource id:
    Django's exclude(sources=...) correlates on the join table's own row id, so it leaves the wrong rows out.
    NOT EXISTS, not NOT IN: Postgres can't turn NOT IN into an anti-join, and once the member list outgrows
    work_mem it rescans that list for every row (hours on a large release).
    """
    through = queryset.model.sources.through
    member_field = queryset.model._meta.model_name + '_id'  # pylint: disable=protected-access
    return queryset.filter(~Exists(through.objects.filter(source_id=source_id, **{member_field: OuterRef('id')})))


def get_concepts_to_index(source, locales=None, exclude_locale=None, exclude_members_of=None):
    from core.concepts.models import ConceptName
    queryset = source.concepts

    def named_in(**name_filters):
        return Exists(ConceptName.objects.filter(concept_id=OuterRef('id'), retired=False, **name_filters))

    if locales:
        queryset = queryset.filter(named_in(locale__in=locales))
    if exclude_locale:
        queryset = queryset.filter(~named_in(locale=exclude_locale))
    if exclude_members_of:
        queryset = exclude_source_members(queryset, exclude_members_of)

    return queryset


def update_concepts_locale_fields(queryset, single_batch=False, parallel=True):
    from core.common.models import BaseModel
    from core.concepts.documents import ConceptDocument
    from core.concepts.models import Concept

    index_name = ConceptDocument()._index._name  # pylint: disable=protected-access

    def get_actions(batch_ids):
        concepts = Concept.objects.filter(
            id__in=batch_ids).select_related('parent').prefetch_related('names')
        for concept in concepts:
            name = concept.display_name or ''
            synonyms = compact({
                n.name for n in concept.names.all() if not n.retired and n.name and n.name != name})
            yield {
                '_op_type': 'update',
                '_index': index_name,
                '_id': concept.id,
                'doc': {
                    'name': name.replace('-', '_'),
                    '_name': name.lower(),
                    'synonyms': synonyms,
                    '_synonyms': synonyms,
                },
            }

    return BaseModel.batch_index_partial_by_ids(
        queryset, ConceptDocument, get_actions, single_batch=single_batch, parallel=parallel)


@app.task(ignore_result=True, base=QueueOnceCustomTask)
def index_source_mappings(
        source_id, partial_doc=None, single_batch=False, should_prefetch=True,
        should_select_related=True, parallel=True, exclude_members_of=None
):
    """
    Index source mappings, or partially update existing ES documents when `partial_doc` is supplied.
    A failed partial update falls back to a full reindex -- unless ES was still refusing writes (429 / read-only
    index) after retries: a full reindex would only fail the same way, slower, so the task fails instead.
    `exclude_members_of` (a source id) leaves out the mappings that are members of that source.
    """
    from core.sources.models import Source
    source = Source.objects.filter(id=source_id).first()
    if source:
        partial_doc, exclude_members_of = source.current_release_write(partial_doc, exclude_members_of)
    if source and partial_doc != {}:
        from core.mappings.documents import MappingDocument
        prefetch = ['sources'] if should_prefetch else []
        select_related = [
            'parent', 'parent__organization', 'parent__user', 'created_by', 'updated_by'
        ] if should_select_related else []
        queryset = exclude_source_members(
            source.mappings, exclude_members_of) if exclude_members_of else source.mappings
        try:
            kwargs = {'partial_doc': partial_doc} if partial_doc else {
                'prefetch': prefetch, 'select_related': select_related}
            kwargs['single_batch'] = single_batch
            kwargs['parallel'] = parallel
            batch_index_with_summary(source.batch_index, queryset, MappingDocument, **kwargs)
        except Exception as ex:  # pragma: no cover
            if not partial_doc or (isinstance(ex, BatchIndexingError) and ex.rejected):
                raise
            logger.exception('Falling back to full mapping reindex for source %s', source_id)
            batch_index_with_summary(
                source.batch_index, queryset, MappingDocument, prefetch=prefetch, select_related=select_related,
                parallel=parallel)
        finally:
            source.clear_mappings_cache()
        source.warm_breakdown('mappings')


@app.task(
    autoretry_for=(Exception, WorkerLostError, ), retry_backoff=True, retry_backoff_max=600, max_retries=5,
    acks_late=True, reject_on_worker_lost=True
)
def index_dropped_source_children(source_id, concept_ids, mapping_ids, recount=True):
    """
    Reindexes one chunk of the concepts and mappings an import-seeded version dropped from HEAD, after the commit,
    and recounts HEAD when asked. Retried with backoff; its Task records a final failure.
    """
    from core.sources.models import Source
    source = Source.objects.filter(id=source_id).first()
    if source:
        source.index_dropped_children(concept_ids, mapping_ids, recount)


@app.task(
    bind=True, autoretry_for=(Exception, WorkerLostError, ), retry_backoff=True, retry_backoff_max=600,
    max_retries=2, acks_late=True, reject_on_worker_lost=True
)
def index_source_public_access(self, source_id):
    """
    Sets public_can_view on a source's concept and mapping docs from its current public_access, then its concepts' names
    in the docs of the mappings that link them. Retried from the start; the source shows as processing meanwhile. Not
    queued once, so each public_access change gets its own run.
    """
    from core.sources.models import Source
    from core.concepts.documents import ConceptDocument
    from core.mappings.documents import MappingDocument
    source = Source.objects.filter(id=source_id).first()
    if not source:
        return
    task_id = self.request.id
    source.add_processing(task_id)
    try:
        partial_doc = {'public_can_view': source.public_can_view}
        try:
            batch_index_with_summary(source.batch_index, source.concepts_set, ConceptDocument, partial_doc=partial_doc)
            batch_index_with_summary(source.batch_index, source.mappings_set, MappingDocument, partial_doc=partial_doc)
        finally:  # last: a large source's names can be in millions of docs
            source.index_names_in_mappings()
    except Exception:
        if self.request.retries < self.max_retries:
            raise
        source.remove_processing(task_id)
        raise
    source.remove_processing(task_id)


# A count task releases its QueueOnce lock as it starts, so a count queued while it runs is kept and reads what was
# committed meanwhile (one queued before it starts is dropped, as that one reads it anyway). Counts of one repo version
# and field then take turns on an advisory lock, so the last to run is the last to save.
COUNT_TASK_ONCE = {'unlock_before_run': True}


def update_active_count(model, instance_id, field):
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute(
                'SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))',
                [f'{model.__name__}.{field}.{instance_id}']
            )
        instance = model.objects.filter(id=instance_id).first()
        if instance:
            before = getattr(instance, field)
            getattr(instance, f'set_{field}')()
            if before != getattr(instance, field):
                # an update, not a save: search documents hold no counts, so there's nothing to index
                model.objects.filter(id=instance_id).update(**{field: getattr(instance, field)})
                transaction.on_commit(lambda: instance.clear_counted_cache(field))


@app.task(base=QueueOnceCustomTask, once=COUNT_TASK_ONCE)
def update_source_active_concepts_count(source_id):
    from core.sources.models import Source
    update_active_count(Source, source_id, 'active_concepts')


@app.task(base=QueueOnceCustomTask, once=COUNT_TASK_ONCE)
def update_source_active_mappings_count(source_id):
    from core.sources.models import Source
    update_active_count(Source, source_id, 'active_mappings')


@app.task(base=QueueOnceCustomTask, once=COUNT_TASK_ONCE)
def update_collection_active_concepts_count(collection_id):
    from core.collections.models import Collection
    update_active_count(Collection, collection_id, 'active_concepts')


@app.task(base=QueueOnceCustomTask, once=COUNT_TASK_ONCE)
def update_collection_active_mappings_count(collection_id):
    from core.collections.models import Collection
    update_active_count(Collection, collection_id, 'active_mappings')


@app.task
def delete_s3_objects(path, key_pattern=None):
    if path:
        get_export_service().delete_objects(path, key_pattern=key_pattern)


@app.task(ignore_result=True)
def beat_healthcheck():  # pragma: no cover
    from core.services.storages.redis import RedisService
    redis_service = RedisService()
    redis_service.set(settings.CELERYBEAT_HEALTHCHECK_KEY, str(datetime.now()), ex=120)


@app.task()
def resources_report(start_date=None, end_date=None, email=None):  # pragma: no cover
    # runs on first of every month
    # reports usage of prev month
    now = timezone.now().replace(day=1)
    start_date = start_date or now - relativedelta(months=1)
    end_date = end_date or now
    report = ResourceUsageReport(start_date=start_date, end_date=end_date)
    buff, file_name = report.generate()
    date_range_label = get_date_range_label(report.start_date, report.end_date)
    env = settings.ENV.upper()
    reports_email = email or settings.REPORTS_EMAIL
    mail = EmailMessage(
        subject=f"{env} Monthly Resources Report: {date_range_label}",
        body=f"Please find attached resources report of {env} for the period of {date_range_label}",
        to=[reports_email]
    )
    mail.attach(file_name, buff.getvalue(), 'text/csv')
    result = mail.send()
    logger.info('Resources report sent to %s, result: %s', reports_email, result)
    return result


@app.task(ignore_result=True)
def vacuum_and_analyze_db():
    from django.db import connections
    conn_proxy = connections['default']
    conn_proxy.cursor()  # init connection field
    conn = conn_proxy.connection
    old_isolation_level = conn.isolation_level
    conn.set_isolation_level(0)
    conn.cursor().execute('VACUUM ANALYZE')
    conn.set_isolation_level(old_isolation_level)


# Each finished parallel import asks for the post-import count job, and one copy runs at a time
# (OpenConceptLab/ocl_online#635). As with the count tasks below, a copy releases its QueueOnce lock as it starts, so a
# copy asked for while one runs is queued, and only one copy waits in the queue. A copy that starts while another runs
# doesn't wait on a worker: it queues itself again, so the job holds at most one worker, and each import is followed by
# a pass that starts after it ended. The queue lock expires after 10 minutes, so a copy lost after taking it (a failed
# publish) blocks later requests no longer than that; an extra copy queued after a longer wait is harmless.
POST_IMPORT_COUNTS_ONCE = {'unlock_before_run': True, 'graceful': True, 'timeout': 600}
POST_IMPORT_COUNTS_LOCK = 'post_import_update_resource_counts'
POST_IMPORT_COUNTS_REQUEUE_SECONDS = 60


@contextmanager
def try_job_lock(name):
    """
    Yields whether this process got the advisory lock `name`, which it holds until the block ends. The lock is taken
    in a transaction on a connection of its own: pgbouncer's transaction pooling keeps a session lock on no one server
    connection, and the open transaction pins it there. It's released when the connection closes, a dead worker's too.
    """
    from django.db import connections
    lock_connection = connections.create_connection(DEFAULT_DB_ALIAS)
    try:
        lock_connection.set_autocommit(False)
        with lock_connection.cursor() as cursor:
            cursor.execute('SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0))', [name])
            yield cursor.fetchone()[0]
    finally:
        lock_connection.close()


@contextmanager
def job_lock(name):
    """As try_job_lock, but waits for the lock `name`, then holds it until the block ends or its connection closes"""
    from django.db import connections
    lock_connection = connections.create_connection(DEFAULT_DB_ALIAS)
    try:
        lock_connection.set_autocommit(False)
        with lock_connection.cursor() as cursor:
            cursor.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))', [name])
        yield
    finally:
        lock_connection.close()


@app.task(base=QueueOnceCustomTask, once=POST_IMPORT_COUNTS_ONCE, ignore_result=True, reject_on_worker_lost=True)
def post_import_update_resource_counts():
    with try_job_lock(POST_IMPORT_COUNTS_LOCK) as acquired:
        if acquired:
            count_uncounted_resources()
            return
    # the copy that's counting may have read its sources before this copy's import ended
    post_import_update_resource_counts.apply_async(queue='default', countdown=POST_IMPORT_COUNTS_REQUEUE_SECONDS)


def count_uncounted_resources():
    """
    One pass of the post-import count job: recounts the concepts or mappings of each source with rows not yet counted,
    and marks those rows counted. Both lists of sources are read as the pass starts.
    """
    from core.sources.models import Source
    from core.concepts.models import Concept
    from core.mappings.models import Mapping

    to_count = [
        (model, field, list(Source.objects.filter(
            id__in=model.objects.filter(_counted__isnull=True).values('parent_id')).only('id')))
        for model, field in ((Concept, 'active_concepts'), (Mapping, 'active_mappings'))
    ]
    for model, field, sources in to_count:
        for source in sources:
            count_source_resources(source, model, field)


def count_source_resources(source, model, field):
    # The rows are marked, then counted with the count tasks' lock (update_active_count), so the total includes every
    # marked row; a row added after the mark waits for the next pass. Marking and counting are separate steps, so no
    # row lock is held while another is awaited: one transaction would deadlock with hard deletes (source, then rows)
    # or organization deletes (rows, then source). If the count fails, a row is set uncounted again for the next pass.
    try:
        model.objects.filter(parent_id=source.id, _counted__isnull=True).update(_counted=True)
        update_active_count(source.__class__, source.id, field)
    except Exception as ex:  # pylint: disable=broad-except
        logger.warning('Skipping %s count for source %s: %s', field, source.id, ex)
        with suppress(Exception):
            one_row = model.objects.filter(parent_id=source.id).values('id')[:1]
            model.objects.filter(id__in=one_row).update(_counted=None)


@app.task(ignore_result=True)
def update_mappings_source(source_id):
    # Updates mappings where mapping.to_source_url or mapping.from_source_url matches source url or canonical url
    from core.sources.models import Source
    source = Source.objects.filter(id=source_id).first()
    if source:
        source.update_mappings()


@app.task(ignore_result=True)
def update_mappings_concept(concept_id):
    # Updates mappings where mapping.to_concept or mapping.from_concepts matches concept's mnemonic and parent
    from core.concepts.models import Concept
    concept = Concept.objects.filter(id=concept_id).first()
    if concept:
        concept.update_mappings()


@app.task(ignore_result=True)
def calculate_checksums(resource_type, resource_id):
    model = get_resource_class_from_resource_name(resource_type)
    if model:
        is_source_child = model.__name__ in ('Concept', 'Mapping')
        instance = model.objects.filter(id=resource_id).first()
        if instance:
            instance.set_checksums()
            if is_source_child:
                if not instance.is_latest_version:
                    instance.get_latest_version().set_checksums()
                if not instance.is_versioned_object:
                    instance.versioned_object.set_checksums()


@app.task(ignore_result=True)
def generate_source_resources_checksums(repo_id, only_latest=False):  # pragma: no cover
    from core.sources.models import Source
    repo = Source.objects.filter(id=repo_id).first()

    def set_checksums(queryset):
        paginator = Paginator(queryset.order_by('-id'), 500)
        for page_number in paginator.page_range:
            page = paginator.page(page_number)
            for resource in page.object_list:
                resource.set_checksums()

    if repo.is_head and only_latest:
        from core.concepts.models import Concept
        from core.mappings.models import Mapping
        set_checksums(Concept.objects.filter(is_latest_version=True, parent=repo))
        set_checksums(Mapping.objects.filter(is_latest_version=True, parent=repo))
    else:
        set_checksums(repo.get_concepts_queryset())
        set_checksums(repo.get_mappings_queryset())


@app.task(ignore_result=True)
def readd_references_to_expansion_on_references_removal(expansion_id, removed_reference_ids, selected=None):
    """selected: of an expansion that keeps versions apart, what the references removed selected, the only concepts and
    mappings added again (Expansion.readd_selected)"""
    from core.collections.models import Expansion
    expansion = Expansion.objects.filter(id=expansion_id).first()
    if expansion and removed_reference_ids:
        if selected is None:
            reference_to_readd = expansion.collection_version.references.exclude(
                id__in=removed_reference_ids).order_by('id')
            expansion.add_references(reference_to_readd, True, True, False)
        else:
            expansion.readd_selected(selected, removed_reference_ids)
        # re-adding changes members after the removal marked them, so its own recompute may have read them early
        expansion.mark_health_out_of_date()
        current = Task.objects.filter(id=get(current_task, 'request.id')).first()
        if current:
            current.clear_superseded_readd_references_tasks()
        expansion.update_collection_counts()


@app.task(ignore_result=True)
def resolve_url_registry_entries(repo_id, repo_type):
    repo_klass = get_resource_class_from_resource_name(repo_type)
    repo = repo_klass.objects.filter(id=repo_id).first() if repo_klass else None
    if repo:
        for entry in repo.url_registry_entries_to_resolve():
            entry.lookup_entry()


@app.task(ignore_result=True)
def expire_old_celery_tasks():
    Task.objects.filter(updated_at__lt=timezone.now() - timezone.timedelta(days=7)).exclude(
        id__in=Task.unfinished_readd_references_tasks().values('id')).delete()


@app.task(ignore_result=True)
def expire_stale_auto_match_runs():
    from core.map_projects.models import AutomatchRun
    AutomatchRun.expire_stale()


def get_live_workers():
    """Each worker that answers, with the names of the queues it consumes: answering is itself the proof of life"""
    inspector = app.control.inspect(timeout=INDEXING_JOB_INSPECT_TIMEOUT)
    return {
        worker: {queue.get('name') for queue in queues or []}
        for worker, queues in (inspector.active_queues() or {}).items()
    }


def get_live_indexing_task_ids():
    """
    Task ids currently held by the indexing workers -- executing, prefetched or scheduled.
    Returns None when no indexing worker answers, i.e. liveness could not be established at all.
    """
    workers = [worker for worker, queues in get_live_workers().items() if INDEXING_QUEUE in queues]
    if not workers:
        return None
    return get_held_task_ids(workers)


def get_held_task_ids(workers):
    """Task ids these workers hold -- executing, prefetched or scheduled"""
    return get_worker_holdings(workers)[0]


def get_worker_holdings(workers):
    """
    The task ids these workers hold -- executing, prefetched or scheduled -- and the workers that said which tasks
    they're executing: only those say for sure that they aren't running one
    """
    inspector = app.control.inspect(destination=list(workers), timeout=INDEXING_JOB_INSPECT_TIMEOUT)
    active = inspector.active() or {}
    task_ids = set()
    for reply in (active, inspector.reserved(), inspector.scheduled()):
        for tasks in (reply or {}).values():
            for entry in tasks or []:
                task_id = entry.get('id') or get(entry, 'request.id')  # scheduled nests under request
                if task_id:
                    task_ids.add(task_id)
    return task_ids, set(active)


def is_worker_alive(worker):
    """Whether the worker answers a ping given LOST_TASK_PING_TIMEOUT_SECONDS: a busy one may miss inspect's timeout"""
    return bool(app.control.ping(destination=[worker], timeout=settings.LOST_TASK_PING_TIMEOUT_SECONDS))


SILENT_WORKER_KEY = 'silent_worker:{}'
SILENT_WORKER_MARK_SECONDS = 25 * 60  # past the next fail_lost_tasks run, 15 min on, not the one after


def was_silent_before(worker):
    """Marks the worker as missing a ping in this sweep, and says whether it did in the one before; False if unknown"""
    key = SILENT_WORKER_KEY.format(worker)
    try:
        pipeline = get_redis_connection('default').pipeline()
        pipeline.exists(key)
        pipeline.set(key, 1, ex=SILENT_WORKER_MARK_SECONDS)
        was_silent, _ = pipeline.execute()
    except Exception as ex:  # pylint: disable=broad-except
        logger.warning('Could not mark worker %s silent: %s', worker, ex)
        return False
    return bool(was_silent)


def is_no_longer_held(owner, answered, alive):
    """
    Whether there's proof that no worker runs a task no answering worker listed: its owner, the worker its result
    names, said what it runs, or missed a long ping in this sweep and the one before. One that's draining after a stop,
    or lost the broker a while, can miss one and still run it. Anything less, such as a reply missed, proves nothing.
    """
    if owner in answered:
        return True
    if owner not in alive:
        alive[owner] = is_worker_alive(owner) or not was_silent_before(owner)
    return not alive[owner]


@app.task(ignore_result=True)
def fail_lost_tasks():
    """
    Fails the tasks, other than indexing jobs (rerun_indexing_job), left STARTED by a worker that died mid-task: no
    answering worker holds them, and their owner is gone (is_no_longer_held). One with no owner on record is only
    reported. Then fails expansions that no build will end.
    """
    workers = get_live_workers()
    if workers:
        held_task_ids, answered = get_worker_holdings(workers)
        alive = {}
        failed = 0
        #  No .iterator(): a server-side cursor doesn't survive pgbouncer's transaction pooling.
        for task in Task.get_lost_candidates(held_task_ids, INDEXING_QUEUE):
            if failed >= settings.LOST_TASK_BATCH_SIZE:
                break
            if task.children_still_playing().exists():
                continue
            state, owner = task.get_result_state()
            if state in READY_STATES:  # it ended; only its row missed it
                continue
            if not owner:
                # a worker that missed every reply may run it: reported, never failed
                logger.warning(
                    '%s task %s (%s) STARTED at %s, held by no answering worker, has no worker on record',
                    STUCK_WORK_PREFIX, task.id, task.name, task.started_at.isoformat())
                continue
            if not is_no_longer_held(owner, answered, alive):
                continue
            try:
                if task.fail_as_lost(owner):
                    failed += 1
                    logger.warning('fail_lost_tasks: %s (%s) on %s was lost', task.id, task.name, owner)
            except Exception as ex:  # pylint: disable=broad-except
                logger.error('fail_lost_tasks: failed to end %s: %s', task.id, ex)
    else:
        logger.warning('fail_lost_tasks: no worker answered, skipping the task sweep')

    from core.collections.models import Expansion
    Expansion.fail_abandoned_builds()


@app.task(ignore_result=True)
def report_stuck_work():
    """Logs the expansions processing and export tasks running for over STUCK_WORK_SECONDS, a line each"""
    for line in get_stuck_work_lines():
        logger.warning(line)


@app.task(ignore_result=True)
def redrive_failed_index_tasks():
    """
    Sends again the search index writes that failed for a reason that can pass (Task.failed_index_tasks), up to
    INDEX_TASK_REDRIVE_BATCH_SIZE a run. Skipped while the search index or every indexing worker is down, when they'd
    only fail again.
    """
    from elasticsearch_dsl.connections import connections
    if not Task.failed_index_tasks().exists():
        return 0
    try:
        reachable = connections.get_connection().ping()
    except Exception:  # pylint: disable=broad-except
        reachable = False
    if not reachable:
        logger.warning('redrive_failed_index_tasks: the search index is unreachable, skipping')
        return 0
    if get_live_indexing_task_ids() is None:
        logger.warning('redrive_failed_index_tasks: no indexing worker answered, skipping')
        return 0
    return Task.redrive_failed_index_tasks(settings.INDEX_TASK_REDRIVE_BATCH_SIZE)


@app.task(ignore_result=True)
def rerun_indexing_job():
    """
    Re-queues indexing jobs left in STARTED by a worker that died without reporting back (OOM kill,
    hard restart). Liveness comes from the indexing workers themselves rather than from how long a
    job has been running -- runtime says nothing about whether anyone still owns it.
    """
    live_task_ids = get_live_indexing_task_ids()
    if live_task_ids is None:
        #  Broker unreachable or indexing workers all down. Every running job would look stranded.
        logger.warning('rerun_indexing_job: no indexing worker answered, skipping sweep')
        return

    stranded = Task.objects.filter(
        Task.queue_criteria(INDEXING_QUEUE),
        state=STARTED,
        started_at__lt=timezone.now() - timezone.timedelta(minutes=INDEXING_JOB_GRACE_PERIOD_MINUTES)
    ).exclude(id__in=live_task_ids).order_by('started_at')
    #  A job that handed on to children it queued (HandOffTask) waits for them; each is judged on its own.
    #  No .iterator(): a server-side cursor doesn't survive pgbouncer's transaction pooling.
    stranded = [task for task in stranded if not task.children_still_playing().exists()]

    for task in stranded[:INDEXING_JOB_BATCH_SIZE]:
        try:
            logger.info('rerun_indexing_job: re-queueing %s (%s) started at %s', task.id, task.name, task.started_at)
            task.rerun(force=True)
        except Exception as ex:  # pylint: disable=broad-except
            logger.error('rerun_indexing_job: failed to re-queue %s: %s', task.id, ex)


@app.task(base=QueueOnceCustomTask)
def source_version_compare(  # pylint: disable=too-many-arguments
        version1_uri, version2_uri, is_changelog, verbosity, format_type='json', save_both=False, summary=None):
    from core.sources.models import Source
    if save_both:
        return 1 if Source.save_changelog_and_comparison(version1_uri, version2_uri) else 0
    return Source.run_diff(version1_uri, version2_uri, is_changelog, verbosity, format_type, summary)


@app.task(base=QueueOnceCustomTask)
def collection_version_compare(
        version1_uri, version2_uri, is_changelog, verbosity, format_type='json', save_both=False, summary=None):
    from core.collections.models import Collection
    if save_both:
        return 1 if Collection.save_changelog_and_comparison(version1_uri, version2_uri) else 0
    return Collection.run_diff(version1_uri, version2_uri, is_changelog, verbosity, format_type, summary)


@app.task(base=QueueOnceCustomTask)
def expansion_compare(expansion1_uri, expansion2_uri, is_changelog, verbosity, format_type='json'):
    from core.collections.models import Expansion
    return Expansion.run_diff(expansion1_uri, expansion2_uri, is_changelog, verbosity, format_type)


def _record_group_change(summary, user, current, expected):
    from core.users.constants import STAFF_GROUP, SUPERADMIN_GROUP

    summary['changed'] += 1
    for name in expected - current:
        summary['gained'][name] = summary['gained'].get(name, 0) + 1
    for name in current - expected:
        summary['lost'][name] = summary['lost'].get(name, 0) + 1
    is_superuser = SUPERADMIN_GROUP in expected
    is_staff = is_superuser or STAFF_GROUP in expected
    if (is_staff, is_superuser) != (user.is_staff, user.is_superuser):
        summary['access_changes'].append(f'{user.username}: staff={is_staff} superuser={is_superuser}')
    logger.info('Keycloak group sync: user %s %s -> %s', user.id, sorted(current), sorted(expected))


def _users_of_keycloak_groups(memberships, managed):
    from django.db.models import Q
    from core.users.models import UserProfile

    ids = {name: {member['id'] for member in memberships[name]} for name in managed}
    # a Keycloak user already linked to an account is never matched to another one on username
    linked = set(UserProfile.objects.filter(
        sso_id__in=set().union(*ids.values())).values_list('sso_id', flat=True))
    usernames = {
        name: {member['username'] for member in memberships[name] if member['id'] not in linked} for name in managed}
    users = UserProfile.objects.filter(
        Q(sso_id__in=set().union(*ids.values())) |
        Q(sso_id__isnull=True, username__in=set().union(*usernames.values())) |
        Q(groups__name__in=managed), is_active=True
    ).distinct()
    return users, ids, usernames


def sync_groups_from_keycloak(dry_run=False):
    """Replaces users' Keycloak-managed groups with their Keycloak membership; no-op if Keycloak can't be read."""
    from django.contrib.auth.models import Group
    from core.services.auth.core import AuthService
    from core.services.auth.openid import OpenIDAuthService

    summary = {'changed': 0, 'gained': {}, 'lost': {}, 'access_changes': []}
    if not (AuthService.is_sso_enabled() and OpenIDAuthService.is_admin_configured()):
        return summary

    try:
        memberships = OpenIDAuthService.get_group_memberships()
    except Exception as ex:  # pylint: disable=broad-except
        logger.warning('Keycloak group sync aborted, could not read Keycloak: %s', ex)
        return summary

    managed = set(Group.objects.filter(name__in=memberships).values_list('name', flat=True))
    if not managed:
        logger.warning('Keycloak group sync aborted, no Keycloak group matches a Django group')
        return summary

    users, ids, usernames = _users_of_keycloak_groups(memberships, managed)

    for user in users:
        current = set(user.groups.values_list('name', flat=True))
        expected = (current - managed) | {
            name for name in managed if (user.sso_id in ids[name] if user.sso_id else user.username in usernames[name])}
        if current != expected:
            _record_group_change(summary, user, current, expected)
            if not dry_run:
                user.set_groups(list(expected))
    return summary


@app.task(ignore_result=True)
def sync_keycloak_groups():
    sync_groups_from_keycloak()


@app.task(ignore_result=True)
def push_user_profile_to_keycloak(user_id):
    from core.services.auth.openid import OpenIDAuthService
    from core.users.models import UserProfile

    if not OpenIDAuthService.is_admin_configured():
        return
    user = UserProfile.objects.filter(id=user_id).first()
    if user:
        OpenIDAuthService.update_user_profile(user)
