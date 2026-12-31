import logging
import re
import threading
import time
import uuid
from contextlib import nullcontext
from datetime import timezone as dt_timezone
from urllib.parse import quote

from billiard.exceptions import WorkerLostError
from celery.result import AsyncResult
from celery_once import AlreadyQueued
from django.conf import settings
from django.contrib.contenttypes.fields import GenericRelation
from django.contrib.contenttypes.models import ContentType
from django.contrib.postgres.fields import ArrayField
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.db import models, IntegrityError, transaction
from django.db.models import Value, Q, Count, Func, Exists, OuterRef, Subquery
from django.db.models.expressions import CombinedExpression, F
from django.utils import timezone
from django.utils.functional import cached_property
from django.utils.text import get_valid_filename
from django_elasticsearch_dsl.apps import DEDConfig
from django_elasticsearch_dsl.registries import registry
from django_elasticsearch_dsl.signals import RealTimeSignalProcessor
from elasticsearch import ApiError, TransportError
from elasticsearch.helpers import BulkIndexError, parallel_bulk, streaming_bulk
from kombu.exceptions import OperationalError as KombuOperationalError
from pydash import get
from redis.exceptions import RedisError

from core.capabilities.constants import WRITE_ACTION_PUBLISH
from core.capabilities.writes import check_make_private, check_publish
from core.celery import app as celery_app
from core.common.tasks import update_collection_active_concepts_count, update_collection_active_mappings_count, \
    delete_s3_objects, batch_index_resources
from core.common.utils import reverse_resource, reverse_resource_version, parse_updated_since_param, drop_version, \
    to_parent_uri, is_canonical_uri, get_export_service, from_string_to_date, get_truthy_values, \
    canonical_url_to_url_and_version, get_current_authorized_user, encode_string, decode_string, \
    normalize_public_access, get_export_key_pattern, EXPORT_KEY_TIMESTAMP_PATTERN, is_unreadable_canonical
from core.common.utils import to_owner_uri, chunks
from core.common.utils import is_version_wildcard, version_matches, newest_version
from core.common.constants import VERSION_UNCOPYABLE_EXTRAS, REINDEX_CHUNK_SIZE
from core.settings import DEFAULT_LOCALE
from core.side_effects import refuse, is_refusing
from . import ERRBIT_LOGGER
from .checksums import ChecksumModel
from .constants import (
    ACCESS_TYPE_CHOICES, DEFAULT_ACCESS_TYPE, NAMESPACE_REGEX,
    ACCESS_TYPE_VIEW, ACCESS_TYPE_NONE, SUPER_ADMIN_USER_ID,
    HEAD, PERSIST_NEW_ERROR_MESSAGE, SOURCE_PARENT_CANNOT_BE_NONE, PARENT_RESOURCE_CANNOT_BE_NONE,
    CREATOR_CANNOT_BE_NONE, CANNOT_DELETE_ONLY_VERSION, OPENMRS_VALIDATION_SCHEMA, VALIDATION_SCHEMAS,
    DEFAULT_VALIDATION_SCHEMA, ES_REQUEST_TIMEOUT, UPDATED_BY_USERNAME_PARAM, ES_RETRYABLE_ERROR_TYPES,
    ES_TRANSIENT_STATUSES, INDEX_BATCH_SIZE, RETIRED_ACCESS_TYPE_EDIT, ROLE_CHOICES, RESERVED_VERSION_IDS,
    VERSION_ID_IS_RESERVED, VERSION_ID_CANNOT_CHANGE)
from .es import ESScript
from .exceptions import Http400, BatchIndexingError
from .fields import URIField
from .mixins import SourceContainerMixin
from .tasks import handle_save, handle_m2m_changed, seed_children_to_new_version, update_validation_schema, \
    update_source_active_concepts_count, update_source_active_mappings_count, resolve_url_registry_entries
from ..toggles.models import Toggle
from ..url_registry.constants import URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE

TRUTHY = get_truthy_values()

logger = logging.getLogger('oclapi')


class BatchIndexRun:
    """
    One batched ES indexing run (OpenConceptLab/ocl_online#241):
    - every batch is attempted, even after an earlier one failed;
    - every failed item of a batch is counted, whichever of its bulk request chunks it was in (see bulk());
    - a bulk request ES rejects for now (429, rejected execution, circuit breaker, read-only index block) is retried
      with exponential backoff. Once a batch is still rejected after all its retries, later batches get one attempt
      each until ES takes one again, so a read-only index fails a run in minutes rather than hours;
    - a failed batch is logged and sent to Errbit with the first item errors ES reported: id, status, type and
      reason, never the document;
    - finish() raises BatchIndexingError with the counts if any batch failed, so the task running it fails.
    """
    MAX_LOGGED_ERRORS = 5

    def __init__(self, document):
        self.document_name = getattr(document, '__name__', None) or str(document)
        self.batches = 0
        self.failed_batches = 0
        self.docs = 0
        self.failed_docs = 0
        self.rejected_batches = 0
        self.lasting_batches = 0  # failed for a reason that won't pass, such as a document ES won't take
        self.es_rejecting = False

    @property
    def summary(self):
        return {
            'batches': self.batches, 'failed_batches': self.failed_batches,
            'docs': self.docs, 'failed_docs': self.failed_docs
        }

    @staticmethod
    def get_error_details(error):
        """id, status, type and reason of one BulkIndexError item -- never its document source ('data')."""
        details = next(iter(error.values()), {}) if isinstance(error, dict) else {}
        cause = details.get('error')
        cause = cause if isinstance(cause, dict) else {'reason': cause}
        reason = cause.get('reason')
        return {
            'id': details.get('_id'), 'status': details.get('status'),
            'type': cause.get('type'), 'reason': None if reason is None else str(reason)[:500]
        }

    @classmethod
    def is_rejected_error(cls, error):
        """Whether ES refused this BulkIndexError item only for now (overloaded, or the index is read-only)."""
        details = cls.get_error_details(error)
        return details['status'] == 429 or details['type'] in ES_RETRYABLE_ERROR_TYPES

    @classmethod
    def is_rejected(cls, ex):
        """Whether ES refused the write only for now (overloaded, or the index is read-only), so it's worth a retry."""
        if isinstance(ex, BulkIndexError):
            return any(map(cls.is_rejected_error, ex.errors))
        if isinstance(ex, ApiError):
            return ex.status_code == 429 or ex.error in ES_RETRYABLE_ERROR_TYPES
        return isinstance(ex, BatchIndexingError) and ex.rejected

    @classmethod
    def is_transient(cls, ex):
        """Whether an index write failed for a reason that can pass, so it's worth sending again later: ES unreachable,
        timed out, busy or refusing writes, or a broker or worker lost; not a document ES won't take"""
        if isinstance(ex, (TransportError, WorkerLostError, KombuOperationalError, RedisError)):
            return True
        if isinstance(ex, BulkIndexError):
            return bool(ex.errors) and all(
                cls.is_rejected_error(error) or cls.get_error_details(error)['status'] in ES_TRANSIENT_STATUSES
                for error in ex.errors)
        if isinstance(ex, ApiError):
            return ex.status_code in ES_TRANSIENT_STATUSES or cls.is_rejected(ex)
        # a run's own verdict: one that ES rejected for now may also hold a document it won't take
        return isinstance(ex, BatchIndexingError) and ex.transient

    @staticmethod
    def bulk(doc, actions, parallel=True, **kwargs):
        """
        Sends actions through the ES bulk helpers and, once every chunk has been sent, raises one BulkIndexError
        with every failed item (in the helpers' {op_type: item} shape). Their own raise_on_error stops at the first
        failed chunk -- parallel_bulk drops the other chunks' errors, streaming_bulk never sends the later chunks --
        so a batch spanning chunks would be under-counted. Request-level errors (e.g. a 429 ApiError) still raise.
        """
        if refuse('search index write', doc):  # here: the guard is this thread's, not its workers'
            return
        client = doc._get_connection()  # pylint: disable=protected-access
        if parallel:
            if doc.django.queryset_pagination and 'chunk_size' not in kwargs:
                kwargs['chunk_size'] = doc.django.queryset_pagination  # as django_elasticsearch_dsl's parallel_bulk
            results = parallel_bulk(client, actions, raise_on_error=False, **kwargs)
        else:
            results = streaming_bulk(client, actions, raise_on_error=False, **kwargs)
        errors = [item for ok, item in results if not ok]
        if errors:
            raise BulkIndexError(f'{len(errors)} document(s) failed to index.', errors)

    @classmethod
    def describe(cls, ex, limit=MAX_LOGGED_ERRORS):
        if isinstance(ex, BulkIndexError):
            details = [cls.get_error_details(error) for error in ex.errors[:limit]]
            return f'{len(ex.errors)} document(s) failed to index, first {len(details)}: {details}'
        return f'{ex.__class__.__name__}: {str(ex)[:1000]}'

    def retry_rejected(self, bulk_func):
        """Returns bulk_func(), retrying it with exponential backoff while ES rejects it for now."""
        attempts = 1 if self.es_rejecting else max(settings.ES_BULK_RETRY_MAX_ATTEMPTS, 1)
        attempt = 1
        while True:
            try:
                return bulk_func()
            except (BulkIndexError, ApiError) as ex:
                if attempt >= attempts or not self.is_rejected(ex):
                    raise
                wait = settings.ES_BULK_RETRY_BACKOFF_SECONDS * 2 ** (attempt - 1)
                attempt += 1
                logger.warning(
                    '%s bulk request rejected by Elasticsearch (%s), retrying in %ss (attempt %s of %s)',
                    self.document_name, self.describe(ex, 1), wait, attempt, attempts
                )
                time.sleep(wait)

    def attempt(self, start, batch, index_func):
        """Runs index_func(batch). A failure is logged and counted, not raised, so it can't stop the next batches."""
        self.batches += 1
        self.docs += len(batch)
        try:
            index_func(batch)
            self.es_rejecting = False
        except Exception as ex:  # pylint: disable=broad-except
            self.es_rejecting = self.is_rejected(ex)
            if self.es_rejecting:
                self.rejected_batches += 1
            if not self.is_transient(ex):
                self.lasting_batches += 1
            self.failed_batches += 1
            if isinstance(ex, BulkIndexError):
                failed_docs = len(ex.errors)
            elif isinstance(ex, BatchIndexingError) and ex.summary:
                failed_docs = ex.summary['failed_docs']
            else:
                failed_docs = len(batch)
            self.failed_docs += failed_docs
            message = (f'{self.document_name} batch (start={start}, size={len(batch)}) failed to index '
                       f'{failed_docs} document(s): {self.describe(ex)}')
            logger.error(message)
            ERRBIT_LOGGER.log(BatchIndexingError(message))

    def refresh(self, doc):
        """Refreshes the run's index once, if it sent any docs. A failed refresh is only logged."""
        if not self.docs:
            return
        try:
            doc._index.refresh()  # pylint: disable=protected-access
        except Exception as ex:  # pylint: disable=broad-except
            logger.warning('%s index refresh after batch indexing failed: %s', self.document_name, ex)

    def finish(self):
        """Returns the run's summary, or raises BatchIndexingError with it if any batch failed."""
        if self.failed_batches:
            message = (f'{self.document_name} indexing failed: {self.failed_batches} of {self.batches} batch(es) '
                       f'and {self.failed_docs} of {self.docs} document(s) failed to index')
            if self.rejected_batches:
                message += f', {self.rejected_batches} batch(es) still rejected by Elasticsearch after retries'
            raise BatchIndexingError(
                message, self.summary, bool(self.rejected_batches), transient=not self.lasting_batches)
        return self.summary


class Role(models.Model):
    """A role a user can have, such as in an organization. The rows are in core/fixtures/roles.yaml."""
    class Meta:
        db_table = 'roles'

    name = models.CharField(max_length=100, unique=True, choices=ROLE_CHOICES)
    description = models.TextField(blank=True, default='')


INDEXING_SETTINGS = ('ELASTICSEARCH_DSL_AUTO_REFRESH', 'ELASTICSEARCH_DSL_AUTOSYNC', 'ES_SYNC')
# the pauses open in this process, and the indexing settings the first found: what the last to end puts back
_INDEXING_PAUSES = {'count': 0, 'before': {}}
_INDEXING_PAUSES_LOCK = threading.Lock()


class BaseModel(models.Model):
    """
    Base model from which all resources inherit.
    Contains timestamps and is_active field for logical deletion.
    """
    class Meta:
        abstract = True
        indexes = [
            models.Index(fields=['-updated_at']),
            models.Index(fields=['-created_at']),
            models.Index(fields=['is_active']),
        ]

    # what a retired 'Edit' is stored as
    public_access_for_retired_edit = ACCESS_TYPE_VIEW

    id = models.BigAutoField(primary_key=True)
    public_access = models.CharField(
        max_length=16, choices=ACCESS_TYPE_CHOICES, default=DEFAULT_ACCESS_TYPE, blank=True
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_by = models.ForeignKey(
        'users.UserProfile',
        related_name='%(app_label)s_%(class)s_related_created_by',
        related_query_name='%(app_label)s_%(class)ss_created_by',
        on_delete=models.DO_NOTHING,
        default=SUPER_ADMIN_USER_ID,
    )
    updated_by = models.ForeignKey(
        'users.UserProfile',
        related_name='%(app_label)s_%(class)s_related_updated_by',
        related_query_name='%(app_label)s_%(class)ss_updated_by',
        on_delete=models.DO_NOTHING,
        default=SUPER_ADMIN_USER_ID,
    )
    is_active = models.BooleanField(default=True)
    extras = models.JSONField(null=True, blank=True, default=dict)
    uri = models.TextField(null=True, blank=True)
    _index = True

    @property
    def events(self):
        from core.events.models import Event
        return Event.get_two_way_events_for(self.uri)

    def update_extras(self, key, value):
        self.extras = self.extras or {}
        self.extras[key] = value
        try:
            self.save(update_fields=['extras'])
        except:  # pylint: disable=bare-except
            pass

    @property
    def model_name(self):
        return self.__class__.__name__

    @property
    def app_name(self):
        return self.__module__.split('.')[1]

    def index(self):
        if not get(settings, 'TEST_MODE', False):
            handle_save.apply_async((self.app_name, self.model_name, self.id), queue='indexing', permanent=False)

    @property
    def should_index(self):
        if getattr(self, '_index', None) is not None:
            return self._index
        return True

    def soft_delete(self):
        if self.is_active:
            self.is_active = False
            self.save()

    def undelete(self):
        if not self.is_active:
            self.is_active = True
            self.save()

    @staticmethod
    def get_encoded_str_variations(value):
        return [
            value, encode_string(value, safe=' '), encode_string(value, safe='+'),
            encode_string(value, safe='+%'), encode_string(value, safe='% +'),
            decode_string(value), decode_string(value, False)
        ]
    def clean_fields(self, exclude=None):
        self.public_access = normalize_public_access(self.public_access, self.public_access_for_retired_edit)
        super().clean_fields(exclude=exclude)

    def save(self, *args, force_insert=False, force_update=False, using=None, update_fields=None):
        self.public_access = normalize_public_access(self.public_access, self.public_access_for_retired_edit)
        super().save(
            *args, force_insert=force_insert, force_update=force_update, using=using, update_fields=update_fields)

    def is_same_access(self, public_access):
        """Whether `public_access` is the access this row has as loaded, in any case, the retired Edit as stored"""
        def normalized(value):
            return (normalize_public_access(value, self.public_access_for_retired_edit) or '').lower()
        return normalized(public_access) == normalized(self.public_access)

    @classmethod
    def get_fields_but_access(cls):
        """Every column a save writes but public_access"""
        fields = cls._meta.concrete_fields
        return [field.name for field in fields if not field.primary_key and field.name != 'public_access']

    def save_keeping_access(self):
        """
        Saves every column but public_access, so a concurrent write's access stays (a write that never sets the access,
        from a row loaded at request start), then reads back the access the row has now.
        """
        self.save(update_fields=self.get_fields_but_access())
        self.refresh_from_db(fields=['public_access'])

    def save_only(self, *fields, updated_by=None):
        """
        Saves `fields`, and when and (if given) by whom, so whatever a concurrent write changed stays, then reads back
        the row as it is now.
        """
        if updated_by:
            self.updated_by = updated_by
            fields = (*fields, 'updated_by')
        self.save(update_fields=[*fields, 'updated_at'])
        self.refresh_from_db()

    @property
    def is_versioned(self):
        return False

    # the stored public_access values that let the public view, for querysets (is_public_access reads the same)
    PUBLIC_ACCESS_VALUES = (ACCESS_TYPE_VIEW, RETIRED_ACCESS_TYPE_EDIT)

    @staticmethod
    def is_public_access(public_access):
        """Whether a public_access value lets the public view: View, or the retired Edit."""
        return (normalize_public_access(public_access) or '').lower() == ACCESS_TYPE_VIEW.lower()

    @property
    def public_can_view(self):
        return self.is_public_access(self.public_access)

    @property
    def resource_type(self):
        return get(self, 'OBJECT_TYPE')

    @property
    def resource_version_type(self):
        return get(self, 'OBJECT_VERSION_TYPE') or self.resource_type

    @property
    def url(self):
        if self.uri:
            return self.uri

        return self.calculate_uri()

    def calculate_uri(self):
        if self.is_versioned and not self.is_head:
            uri = reverse_resource_version(self, self.view_name)
        else:
            uri = reverse_resource(self, self.view_name)

        return uri

    @property
    def view_name(self):
        return self.get_default_view_name()

    def get_default_view_name(self):
        entity_name = self.__class__.__name__.lower()

        if self.is_versioned and not self.is_head:
            return f"{entity_name}-version-detail"

        return f"{entity_name}-detail"

    @classmethod
    def pause_indexing(cls):
        """
        Turns indexing off until this pause ends with resume_indexing. Pauses nest and may overlap across threads:
        indexing stays off while any is open, and the last to end puts back the settings the first found.
        """
        with _INDEXING_PAUSES_LOCK:
            if not _INDEXING_PAUSES['count']:
                _INDEXING_PAUSES['before'] = {name: get(settings, name) for name in INDEXING_SETTINGS}
            _INDEXING_PAUSES['count'] += 1
            cls.toggle_indexing(False)

    @classmethod
    def resume_indexing(cls):
        """Ends one pause (call it once per pause_indexing); the last open pause puts back the settings."""
        with _INDEXING_PAUSES_LOCK:
            if not _INDEXING_PAUSES['count']:
                return
            _INDEXING_PAUSES['count'] -= 1
            if not _INDEXING_PAUSES['count']:
                for name, value in _INDEXING_PAUSES['before'].items():
                    setattr(settings, name, value)
                _INDEXING_PAUSES['before'] = {}

    @staticmethod
    def toggle_indexing(state=True):
        for name in INDEXING_SETTINGS:
            setattr(settings, name, state)

    @staticmethod
    def get_exact_or_criteria(attr, values, decode=False):
        criteria = Q()

        if isinstance(values, str):
            values = values.split(',')

        for value in values:
            criteria = criteria | Q(**{f'{attr}': decode_string(value) if decode else value})

        return criteria

    @staticmethod
    def queue_index_resources(resource, filters, *args, **options):
        """
        Indexes the concepts or mappings `filters` selects (batch_index_resources) once the caller's transaction
        commits, at once outside one, so the task reads them as committed and a rollback sends nothing. A send the
        broker refuses is recorded as a failed Task (Task.send_index) and logged. In tests, at once and inline.
        """
        task_args = (resource, filters, *args)
        if get(settings, 'TEST_MODE', False):
            batch_index_resources(*task_args)
            return
        from core.tasks.models import Task
        transaction.on_commit(lambda: Task.send_index(batch_index_resources, task_args, **options), robust=True)

    @staticmethod
    def batch_index(    # pylint: disable=too-many-arguments
            queryset, document, single_batch=False, prefetch=None, select_related=None, partial_doc=None, parallel=True,
            refresh=None
    ):
        if partial_doc:
            version = partial_doc.get('_append_source_version')
            flag = partial_doc.get('is_in_latest_source_version')
            flag_only = set(partial_doc) <= {'_append_source_version', 'is_in_latest_source_version', 'verified'}
            if version or (flag is not None and flag_only):
                # Scripted, never upserted: a doc missing from ES is full-indexed, not stubbed with flags only
                return BaseModel.batch_index_source_version_append(
                    queryset, document, version, flag, single_batch, bool(parallel), partial_doc.get('verified')
                )
            return BaseModel.batch_index_partial(queryset, document, single_batch, partial_doc, bool(parallel))
        return BaseModel.batch_index_full(
            single_batch, queryset, document, prefetch, select_related, bool(parallel), refresh)

    @staticmethod
    def document_has_field(document, field):
        return field in document._doc_type.mapping  # pylint: disable=protected-access

    @staticmethod
    def batch_index_source_version_append(  # pylint: disable=too-many-arguments
            queryset, document, version=None, is_in_latest_source_version=None, single_batch=False, parallel=True,
            verified=None
    ):
        """
        Partial-update: append `version` (if given) to each resource's `source_version` list, and optionally
        set `is_in_latest_source_version`, without recomputing the rest of the document. Never upserts: docs
        not yet present in ES are full-indexed.
        """
        if get(settings, 'TEST_MODE', False):
            return None

        index_name = document()._index._name  # pylint: disable=protected-access
        params = {}
        if version:
            params['version'] = version
        if is_in_latest_source_version is not None:
            params['is_in_latest_source_version'] = is_in_latest_source_version
        if verified is not None and BaseModel.document_has_field(document, 'verified'):  # concepts only
            params['verified'] = verified

        def get_actions(batch_ids):
            for rid in batch_ids:
                yield {
                    '_op_type': 'update',
                    '_index': index_name,
                    '_id': rid,
                    'retry_on_conflict': 3,
                    'script': {'source': ESScript.APPEND_SOURCE_VERSION_SCRIPT, 'params': params},
                }

        return BaseModel.batch_index_partial_by_ids(
            queryset, document, get_actions, single_batch, parallel,
            on_bulk_error=lambda err: BaseModel.full_index_missing_docs_or_raise(err, queryset, document)
        )

    @staticmethod
    def batch_index_full(  # pylint: disable=too-many-arguments
            single_batch: bool, queryset, document, prefetch, select_related, parallel=True, refresh=None):
        """
        Full (re)index, INDEX_BATCH_SIZE docs a batch (single_batch: all in one). Every batch is attempted; if any
        failed, raises BatchIndexingError with the counts once they all have (see BatchIndexRun). Returns the run's
        summary. refresh (default: the document's auto_refresh) refreshes the index once after the last batch, not
        per bulk.
        """
        if get(settings, 'TEST_MODE', False):
            return None

        doc = document()

        if prefetch:
            queryset = queryset.prefetch_related(*prefetch)
        if select_related:
            queryset = queryset.select_related(*select_related)

        refresh = doc.django.auto_refresh if refresh is None else refresh
        run = BatchIndexRun(document)

        def index_batch(objects):
            run.retry_rejected(lambda: BatchIndexRun.bulk(
                doc, doc._get_actions(objects, 'index'), parallel))  # pylint: disable=protected-access

        if single_batch:
            run.attempt(0, list(queryset.all()), index_batch)
        else:
            batch_size = INDEX_BATCH_SIZE
            start = 0
            while True:
                batch = list(queryset.order_by('-id')[start:start+batch_size])
                if not batch:
                    break
                run.attempt(start, batch, index_batch)
                start += batch_size

        if refresh:
            run.refresh(doc)
        return run.finish()

    @staticmethod
    def batch_index_partial_by_ids(  # pylint: disable=too-many-arguments,too-many-locals
            queryset, document, get_actions, single_batch=False, parallel=True, on_bulk_error=None, refresh=None,
            after_batch=None
    ):
        """
        Shared batching loop. get_actions(batch_ids) must yield ES action dicts. after_batch(batch_ids), if given, is
        called once each batch's bulk write has returned, whether or not it failed.

        A BulkIndexError still left after BatchIndexRun's retries goes to `on_bulk_error` (default:
        full_index_missing_docs_or_raise). Every batch is attempted; if any failed, raises BatchIndexingError
        with the counts once they all have. Returns the run's summary. refresh as in batch_index_full.
        """
        if get(settings, 'TEST_MODE', False):
            return None

        doc = document()
        refresh = doc.django.auto_refresh if refresh is None else refresh
        run = BatchIndexRun(document)

        def index_batch(ids):
            try:
                run.retry_rejected(lambda: BatchIndexRun.bulk(doc, get_actions(ids), parallel))
            except BulkIndexError as err:
                if on_bulk_error is None:
                    BaseModel.full_index_missing_docs_or_raise(err, queryset, document)
                else:
                    on_bulk_error(err)
            finally:
                if after_batch:
                    after_batch(ids)

        if single_batch:
            run.attempt(0, list(queryset.all().values_list('id', flat=True)), index_batch)
        else:
            batch_size = INDEX_BATCH_SIZE
            start = 0
            id_qs = queryset.order_by('-id').values_list('id', flat=True)
            # Keyset paging, so each page costs the same; a union can't be filtered, so it pages by offset
            keyset = not id_qs.query.combinator
            batch = list(id_qs[start:start + batch_size])
            while batch:
                run.attempt(start, batch, index_batch)
                start += batch_size
                batch = list(id_qs.filter(id__lt=batch[-1])[:batch_size] if keyset else id_qs[start:start + batch_size])

        if refresh:
            run.refresh(doc)
        return run.finish()

    @staticmethod
    def full_index_missing_docs_or_raise(err, queryset, document, prefetch=None, select_related=None):
        """
        Handles a BulkIndexError from a single scripted/partial-update batch: full-indexes the docs that were
        missing (404) from ES so they get created with every field, then re-raises for any non-404 (genuine)
        failures. If that full index failed too, raises one BatchIndexingError counting the genuine failures plus
        the missing docs still failing, and keeping whether ES rejected it. If ES rejected some of the batch for now
        (429 / read-only), the missing docs aren't full-indexed (that would be rejected too) but re-raised.
        """
        missing = [e for e in err.errors if e.get('update', {}).get('status') == 404]
        real_errors = [e for e in err.errors if e.get('update', {}).get('status') != 404]
        if missing and not any(map(BatchIndexRun.is_rejected_error, real_errors)):
            try:
                # Docs not yet in ES -- full index so they appear with all fields
                BaseModel.batch_index_full(
                    single_batch=False, queryset=queryset.filter(id__in={e['update']['_id'] for e in missing}),
                    document=document, prefetch=prefetch or [], select_related=select_related or [], refresh=False
                )
                missing = []
            except BatchIndexingError as ex:
                if not real_errors:
                    raise
                real_error = BulkIndexError(f'{len(real_errors)} document(s) failed to index.', real_errors)
                raise BatchIndexingError(
                    f'{BatchIndexRun.describe(real_error)}; full-indexing the {len(missing)} missing document(s) '
                    f'failed too: {ex}',
                    {'failed_docs': len(real_errors) + get(ex, 'summary.failed_docs', len(missing))}, ex.rejected
                ) from err
        if real_errors:
            errors = real_errors + missing
            raise BulkIndexError(f'{len(errors)} document(s) failed to index.', errors) from err

    @staticmethod
    def batch_index_partial(queryset, document, single_batch, partial_doc, parallel=True):
        index_name = document()._index._name  # pylint: disable=protected-access

        def get_actions(ids):
            for object_id in ids:
                yield {
                    '_op_type': 'update',
                    '_index': index_name,
                    '_id': object_id,
                    'doc': partial_doc,
                }

        # No upsert: a doc missing from ES 404s and is full-indexed by batch_index_partial_by_ids' default handler
        return BaseModel.batch_index_partial_by_ids(queryset, document, get_actions, single_batch, parallel)

    @staticmethod
    @transaction.atomic
    def batch_delete(queryset):
        for obj in queryset.filter():
            obj.delete()

    def record_create_event(self):
        from core.events.models import Event
        self.record_event(Event.CREATED)

    def record_event(self, event_type):
        from core.events.models import Event
        Event.record(self, event_type)

    def record_joined_ocl_event(self):
        from core.events.models import Event
        self.record_event(Event.JOINED)

    def __repr__(self):
        parts = []
        current = self
        while current is not None:
            if current.is_versioned and not current.is_head:
                parts.append(f"{current.resource_version_type}:{current.mnemonic}:{current.version}")
            else:
                parts.append(f"{current.resource_type}:{current.mnemonic}")
            current = get(current, 'parent')

        return "/".join(reversed(parts))


class CommonLogoModel(models.Model):
    logo_path = models.TextField(null=True, blank=True)

    class Meta:
        abstract = True

    @property
    def logo_url(self):
        url = None
        if self.logo_path:
            url = get_export_service().public_url_for(self.logo_path)

        return url

    @property
    def logo_key(self):
        """The storage key the logo upload (BaseLogoView) writes to."""
        return self.uri[1:] + 'logo.png'

    def lock_logo(self):
        """Locks this object's row till the transaction ends, so logo uploads and deletes run one at a time."""
        return type(self)._base_manager.select_for_update().values_list('logo_path', flat=True).get(id=self.id)

    def upload_base64_logo(self, data, name, updated_by):
        with transaction.atomic():
            self.lock_logo()
            self.logo_path = get_export_service().upload_base64(data, self.uri[1:] + name, False, True)
            self.save_only('logo_path', updated_by=updated_by)

    def remove_logo(self, updated_by):
        """
        Clears the logo, then deletes its file if it's at the key an upload writes to. If the file can't be deleted
        it stays in storage: by then the object has no logo.
        """
        with transaction.atomic():
            path = self.lock_logo()
            self.logo_path = None
            self.save_only('logo_path', updated_by=updated_by)
            if path != self.logo_key:
                return
            try:
                get_export_service().remove(path)
            except Exception:  # pylint: disable=broad-exception-caught
                logger.warning('Could not delete the removed logo %s', path, exc_info=True)


class BaseResourceModel(BaseModel, CommonLogoModel):
    """
    A base resource has a mnemonic that is unique across all objects of its type.
    A base resource may contain sub-resources.
    (An Organization is a base resource, but a Concept is not.)
    """
    mnemonic = models.CharField(max_length=255, validators=[RegexValidator(regex=NAMESPACE_REGEX)],)
    mnemonic_attr = 'mnemonic'

    class Meta:
        abstract = True
        indexes = [
            models.Index(fields=['mnemonic']),
        ] + BaseModel.Meta.indexes

    def __str__(self):
        return str(self.mnemonic)


class VersionedModel(BaseResourceModel):
    version = models.CharField(max_length=255)
    released = models.BooleanField(default=False, blank=True, null=True)
    retired = models.BooleanField(default=False)
    is_latest_version = models.BooleanField(default=True)
    LATEST_ROW_ORDER = ('-is_active', '-created_at', '-id')  # of rows flagged latest, where a race left more than one
    name = models.TextField()
    full_name = models.TextField(null=True, blank=True)
    default_locale = models.TextField(default=DEFAULT_LOCALE, blank=True)
    supported_locales = ArrayField(models.CharField(max_length=20), null=True, blank=True)
    website = models.TextField(null=True, blank=True)
    description = models.TextField(null=True, blank=True)
    external_id = models.TextField(null=True, blank=True)
    custom_validation_schema = models.TextField(blank=True, null=True)

    class Meta:
        abstract = True
        indexes = [
            models.Index(fields=['retired']),
        ] + BaseResourceModel.Meta.indexes

    @property
    def is_versioned(self):
        return True

    @property
    def versioned_resource_type(self):
        return self.resource_type

    @property
    def versions(self):
        return self.__class__.objects.filter(**{self.mnemonic_attr: self.mnemonic}).order_by('-created_at')

    @property
    def active_versions(self):
        return self.versions.filter(is_active=True)

    @property
    def released_versions(self):
        return self.active_versions.filter(released=True)

    @property
    def num_versions(self):
        return self.versions.count()

    @property
    def sibling_versions(self):
        return self.versions.exclude(id=self.id)

    @property
    def prev_version(self):
        return self.sibling_versions.filter(
            is_active=True, created_at__lte=self.created_at
        ).order_by('-created_at').first()

    @property
    def prev_version_uri(self):
        if hasattr(self, '_prev_version_uri'):  # loaded for a whole page by SourceChildMixin.load_list_fields
            return self._prev_version_uri
        return get(self, 'prev_version.uri')

    @property
    def is_head(self):
        return self.version == HEAD

    def get_head(self):
        return self if self.is_head else self.active_versions.filter(version=HEAD).first()

    head = property(get_head)

    @property
    def versioned_object_url(self):
        return drop_version(self.uri)

    @classmethod
    def get_version(cls, mnemonic, version=HEAD, filters=None):
        if not filters:
            filters = {}
        return cls.objects.filter(**{cls.mnemonic_attr: mnemonic, **filters}, version=version).first()

    def get_latest_version(self):
        return self.active_versions.filter(is_latest_version=True).order_by(*self.LATEST_ROW_ORDER).first()

    def get_last_version(self):
        return self.active_versions.order_by('-created_at').first()

    def get_latest_released_version(self, exclude_head=False):
        """The newest released version that isn't retired; exclude_head skips a HEAD flagged released"""
        versions = self.released_versions.filter(retired=False)
        if exclude_head:
            versions = versions.exclude(version=HEAD)
        return versions.order_by('-created_at').first()

    @property
    def repository_key(self):
        """What identifies the repository it's a version of: its type, owner and short code, read exactly"""
        return type(self).__name__, self.organization_id, self.user_id, self.mnemonic

    def get_repository_q(self, prefix=''):
        """The versions of the repository it is a version of"""
        return Q(**{
            f'{prefix}organization_id': self.organization_id, f'{prefix}user_id': self.user_id,
            f'{prefix}mnemonic': self.mnemonic})

    @property
    def declared_version_algorithm(self):
        """How its versions are ordered, if it says (version_order_key); None: by when they were created"""
        return None

    def get_newest_released_version(self, spec=None):
        """
        The version rules' latest release: the newest released version that isn't retired and that `spec` names (a
        version or a wildcard, version_matches; none names any), by the declared version algorithm, else the most
        recently created. HEAD, which has no version to match or rank, only as get_latest_released_version() has it,
        with neither a spec nor an algorithm.
        """
        algorithm = self.declared_version_algorithm
        if not spec and not algorithm:
            return self.get_latest_released_version()
        versions = self.released_versions.filter(retired=False).exclude(version=HEAD)
        rows = versions.order_by('-created_at').values_list('id', 'version')
        named = [(version_id, version) for version_id, version in rows if version_matches(spec, version)]
        if not named:
            return None
        if algorithm:
            chosen = newest_version([version for _, version in named], algorithm)
            named = [row for row in named if row[1] == chosen]
        return versions.filter(id=named[0][0]).first()

    @property
    def is_latest_released(self):
        latest_released = self.get_latest_released_version()
        return bool(self.released and latest_released and self.id == latest_released.id)

    @classmethod
    def find_latest_released_version_by(cls, filters):
        return cls.objects.filter(**filters, released=True).order_by('-created_at').first()

    def get_url_kwarg(self):
        if self.is_head:
            return self.get_resource_url_kwarg()
        return self.get_version_url_kwarg()

    @property
    def versions_url(self):
        return drop_version(self.uri) + 'versions/'


class ReferenceResolution:
    """
    How ConceptContainerModel.resolve_reference_expression picks a repository and the version it answers with: the
    rules $resolveReference has always used. A caller with stricter rules (FHIR's, core.fhir.resolve) passes a
    subclass; the resolver itself holds none of them.

    With `version_rules` (an expansion evaluation's, core.collections.evaluation), a wildcard named names the newest
    release it matches, and a repository that declares a version algorithm has its latest release by it
    (VersionedModel.get_newest_released_version). It's read only for those two, so a resolution that meets neither
    never asks. Without, a version names itself only and the latest release is the most recently created, as
    $resolveReference answers.
    """
    version_rules = False

    def repository(self, criteria):
        """The repository a canonical URL or an OCL path matches: the lowest-id one, a Source before a Collection."""
        from core.repos.models import Repository
        return Repository.get(criteria)

    def canonical_criteria(self, criteria):
        """What a repository matching a canonical URL must also be, where no registry entry decides."""
        return criteria

    def owner_repository(self, owner, url):
        """The repository of an owner a canonical URL (or url|version) names."""
        return owner.find_repo_by_canonical_url(url)

    def entry_repository(self, entry):
        """The repository a registry entry points at now."""
        return entry.find_repo()

    def version(self, repository, version):
        """The repository's version named, else its latest release, else itself; None when no version is so named."""
        if version:
            version = decode_string(version)
            # one named exactly so first; else the wildcard's newest
            if is_version_wildcard(version) and self.version_rules:
                return repository.versions.filter(version=version).first() or \
                    repository.get_newest_released_version(version)
            return repository.versions.filter(version=version).first()
        if repository.is_head:
            if repository.declared_version_algorithm and self.version_rules:
                return repository.get_newest_released_version() or repository
            return repository.get_latest_released_version() or repository
        return repository

    def unresolved(self):
        from core.sources.models import Source
        return Source()


class ConceptContainerModel(VersionedModel, ChecksumModel):
    """
    A sub-resource is an object that exists within the scope of its parent resource.
    Its mnemonic is unique within the scope of its parent resource.
    (A Source is a sub-resource, but an Organization is not.)
    """
    organization = models.ForeignKey('orgs.Organization', on_delete=models.CASCADE, blank=True, null=True)
    user = models.ForeignKey('users.UserProfile', on_delete=models.CASCADE, blank=True, null=True)
    _background_process_ids = ArrayField(models.CharField(max_length=255), default=list, null=True, blank=True)

    canonical_url = URIField(null=True, blank=True)
    identifier = models.JSONField(null=True, blank=True, default=dict)
    contact = models.JSONField(null=True, blank=True, default=dict)
    jurisdiction = models.JSONField(null=True, blank=True, default=dict)
    publisher = models.TextField(null=True, blank=True)
    purpose = models.TextField(null=True, blank=True)
    copyright = models.TextField(null=True, blank=True)
    revision_date = models.DateTimeField(null=True, blank=True)
    text = models.TextField(null=True, blank=True)  # for about description (markup)
    snapshot = models.JSONField(null=True, blank=True, default=dict)
    verification = models.JSONField(null=True, blank=True, default=None)
    experimental = models.BooleanField(null=True, blank=True, default=None)
    meta = models.JSONField(null=True, blank=True)
    active_concepts = models.IntegerField(null=True, blank=True, default=None)
    active_mappings = models.IntegerField(null=True, blank=True, default=None)
    # when a member last left, or a collection gained references or switched expansions: what no member's
    # updated_at shows
    last_child_removal_at = models.DateTimeField(null=True, blank=True)
    custom_validation_schema = models.CharField(
        choices=VALIDATION_SCHEMAS, default=DEFAULT_VALIDATION_SCHEMA, max_length=100
    )
    client_configs = GenericRelation(
        'client_configs.ClientConfig', object_id_field='resource_id', content_type_field='resource_type'
    )
    url_registry_entries = GenericRelation(
        'url_registry.URLRegistry', object_id_field='repo_id', content_type_field='repo_type'
    )
    followers = GenericRelation('users.Follow', object_id_field='following_id', content_type_field='following_type')
    external_exports = GenericRelation(
        'repos.RepoExternalExport', object_id_field='resource_id', content_type_field='resource_type'
    )

    class Meta:
        abstract = True
        indexes = [
                      models.Index(fields=['version'])
                  ] + VersionedModel.Meta.indexes

    def save(self, *args, force_insert=False, force_update=False, using=None, update_fields=None):
        tracks_changes = hasattr(self, 'get_dirty_fields')  # sources and collections
        if self.released or (tracks_changes and not self._state.adding and self.VERIFIED_OVERRIDES_FIELDS & set(
                self.get_dirty_fields())):  # pylint: disable=no-member
            transaction.on_commit(self.forget_anonymous_verified_overrides, robust=True)
        if not force_insert and not self._state.adding and self.pk is not None and tracks_changes and (
                'last_child_removal_at' not in self.get_dirty_fields()):  # pylint: disable=no-member
            # written by its own update unless this instance set it, so a save from an older copy can't undo a mark
            deferred = self.get_deferred_fields()
            fields = update_fields if update_fields is not None else [
                field.name for field in self._meta.concrete_fields
                if not field.primary_key and field.attname not in deferred]
            update_fields = [field for field in fields if field != 'last_child_removal_at']
        super().save(*args, force_insert=force_insert, force_update=force_update, using=using,
                     update_fields=update_fields)

    @property
    def is_collection(self):
        from core.collections.models import Collection
        return self.resource_type == Collection.OBJECT_TYPE

    @property
    def should_set_active_concepts(self):
        return self.active_concepts is None

    @property
    def should_set_active_mappings(self):
        return self.active_mappings is None

    @property
    def is_openmrs_schema(self):
        return self.custom_validation_schema == OPENMRS_VALIDATION_SCHEMA

    def update_children_counts(self, sync=False):
        self.update_concepts_count(sync)
        self.update_mappings_count(sync)

    def clear_counted_cache(self, field):
        # a version's cached lists carry its stored count; HEAD's lists aren't cached
        if not self.is_head:
            (self.clear_concepts_cache if field == 'active_concepts' else self.clear_mappings_cache)()

    def update_mappings_count(self, sync=False):
        if sync or get(settings, 'TEST_MODE'):
            before = self.active_mappings
            self.set_active_mappings()
            self.save(update_fields=['active_mappings'])
            if before != self.active_mappings:
                self.clear_counted_cache('active_mappings')
        elif self.__class__.__name__ == 'Source':
            self.queue_count_task(update_source_active_mappings_count)
        elif self.__class__.__name__ == 'Collection':
            self.queue_count_task(update_collection_active_mappings_count)

    def update_concepts_count(self, sync=False):
        if sync or get(settings, 'TEST_MODE'):
            before = self.active_concepts
            self.set_active_concepts()
            self.save(update_fields=['active_concepts'])
            if before != self.active_concepts:
                self.clear_counted_cache('active_concepts')
        elif self.__class__.__name__ == 'Source':
            self.queue_count_task(update_source_active_concepts_count)
        elif self.__class__.__name__ == 'Collection':
            self.queue_count_task(update_collection_active_concepts_count)

    def queue_count_task(self, job):
        # Queued once the caller's transaction commits: a worker counting before then reads the members
        # as they were, e.g. none after a collection's first references are added. A failure to queue is
        # logged: it fails neither the committed write nor the other count.
        user = get_current_authorized_user() or self.updated_by

        def queue():
            from core.tasks.models import Task
            task = Task.new(name=job.__name__, queue='concurrent', user=user)
            queued = False
            try:
                job.apply_async((self.id,), task_id=task.id, queue='concurrent')
                queued = True
            except AlreadyQueued:
                pass
            finally:
                if not queued:  # no task to show
                    task.delete()

        transaction.on_commit(queue, robust=True)

    @property
    def last_child_update(self):
        """When this version's members last changed: an edit or add (a member's updated_at) or a removal"""
        member_updates = [update for update in (self.last_concept_update, self.last_mapping_update) if update]
        updates = [*member_updates, self.last_child_removal_at]
        if not member_updates:  # an empty repository: its own edits count too
            updates.append(self.updated_at)
        updates = [update for update in updates if update]
        return max(updates) if updates else timezone.now()

    @classmethod
    def mark_child_removal(cls, ids):
        """
        Records that members left these versions now, so a HEAD export (keyed on last_child_update) that still lists
        them stops being served. An update, so the version's updated_at and save side effects are left alone.
        """
        ids = {_id for _id in ids if _id}
        removed_at = timezone.now()
        if ids:
            cls.objects.filter(id__in=ids).update(last_child_removal_at=removed_at)
        return removed_at

    def mark_own_child_removal(self):
        """mark_child_removal for this version, kept on this instance too, so its export key here is the new one"""
        self.last_child_removal_at = self.mark_child_removal([self.id])
        self.__dict__.pop('version_export_path', None)

    def get_last_child_update_from_export_url(self, export_url):
        generic_path = self.get_version_export_path(suffix=None)
        if generic_path not in export_url:
            generic_path = self.get_legacy_version_export_path(suffix=None)
        try:
            last_child_updated_at = export_url.split(generic_path)[1].split('?')[0].replace('.zip', '')
            return from_string_to_date(last_child_updated_at.replace('_', ' ')).isoformat()
        except:  # pylint: disable=bare-except
            return None

    @classmethod
    def get_base_queryset(cls, params):
        username = params.get('user', None)
        org = params.get('org', None)
        version = params.get('version', None)
        is_latest = params.get('is_latest', None) in TRUTHY
        updated_since = parse_updated_since_param(params)
        updated_by = params.get(UPDATED_BY_USERNAME_PARAM, None)

        queryset = cls.objects.filter(is_active=True)
        if username:
            queryset = queryset.filter(cls.get_exact_or_criteria('user__username', username))
        if org:
            queryset = queryset.filter(cls.get_exact_or_criteria('organization__mnemonic', org))
        if version:
            queryset = queryset.filter(cls.get_exact_or_criteria('version', version, True))
        if is_latest:
            queryset = queryset.filter(is_latest_version=True)
        if updated_since:
            queryset = queryset.filter(updated_at__gte=updated_since)
        if updated_by:
            queryset = queryset.filter(updated_by__username=updated_by)

        return queryset

    @property
    def concepts_url(self):
        return reverse_resource(self, 'concept-list')

    @property
    def mappings_url(self):
        return reverse_resource(self, 'mapping-list')

    @property
    def parent(self):
        return self.organization if self.organization_id else self.user

    @property
    def parent_id(self):
        return self.organization_id or self.user_id

    @property
    def parent_url(self):
        return to_owner_uri(self.uri)

    @property
    def parent_resource(self):
        return get(self, 'parent.mnemonic')

    @property
    def parent_resource_type(self):
        return get(self, 'parent.resource_type')

    @property
    def versions(self):
        return super().versions.filter(
            organization_id=self.organization_id, user_id=self.user_id
        ).order_by('-created_at')

    def delete(  # pylint: disable=arguments-differ,too-many-locals
            self, using=None, keep_parents=False, force=False, sync=False):
        from core.collections.models import Expansion
        head = self.head if self.released and not self.is_head else None
        other_versions = list(self.versions.exclude(id=self.id)) if self.is_head else []
        deleting = {self.id, *(version.id for version in other_versions)}
        export_paths = self.get_export_paths_to_delete(deleting)
        deleted_urls = [self.url]
        canonical_urls = {self.canonical_url}
        if self.is_head:
            for other_version in other_versions:
                other_version.clear_cache()
                export_paths += other_version.get_export_paths_to_delete(deleting)
                deleted_urls.append(other_version.url)
                canonical_urls.add(other_version.canonical_url)
        elif self.is_latest_version:
            prev_version = self.prev_version
            if not force and not prev_version:
                raise ValidationError({'detail': CANNOT_DELETE_ONLY_VERSION})
            if prev_version:
                prev_version.is_latest_version = True
                prev_version.save()

        # before the rows go, while expansions still record these versions and their locks
        after_delete = Expansion.before_repository_delete(self, [self, *other_versions])
        registry_entry_ids = self.unlink_url_registry_entries(deleting)
        if self.is_head:
            self.versions.exclude(id=self.id).delete()

        self.delete_pins()
        self.delete_following()
        self.delete_version_changelogs(deleted_urls)
        self.delete_version_checksum_maps(deleted_urls)

        super().delete(using=using, keep_parents=keep_parents)
        after_delete()
        self.delete_export_paths(export_paths, sync)
        self.post_delete_actions()
        self.relink_url_registry_entries(registry_entry_ids, canonical_urls - {None, ''})
        if head:  # its verified flag in search follows its latest release, which this one may have been
            transaction.on_commit(head.index, robust=True)
        transaction.on_commit(self.forget_anonymous_verified_overrides, robust=True)

    def queue_children_reindex(self, concept_ids, mapping_ids, user=None):
        """
        Indexes again these concepts and mappings, whose documents name what they belonged to: a deleted version's
        former members, whose links are gone, or the rows a seed superseded. REINDEX_CHUNK_SIZE a Task on the
        indexing queue, with its arguments saved so it can be rerun; a chunk that can't be queued is left as a failed
        Task. user: who the Tasks belong to (and can cancel them), by default this repository's last editor.
        """
        self.queue_resources_reindex(concept_ids, mapping_ids, user or self.updated_by)

    @staticmethod
    def queue_resources_reindex(concept_ids, mapping_ids, user):
        """queue_children_reindex, for a caller with no repository to name: user, who the Tasks belong to, must exist"""
        from core.tasks.models import Task
        for resource, ids in (('concept', concept_ids), ('mapping', mapping_ids)):
            for chunk in chunks(sorted(ids), REINDEX_CHUNK_SIZE):
                args = [resource, {'id__in': chunk}]
                if get(settings, 'TEST_MODE', False):
                    batch_index_resources(*args)
                    continue
                task = Task.new(queue='indexing', user=user, name=batch_index_resources.name, args=args)
                try:
                    batch_index_resources.apply_async(args, task_id=task.id, queue='indexing', persist_args=True)
                except Exception as ex:  # pylint: disable=broad-except
                    Task.record_index_failure(batch_index_resources.name, task.id, args, ex)

    def unlink_url_registry_entries(self, repo_ids):
        """
        Unlinks (saved, so reindexed) the registry entries linked to these rows of this repository before the rows
        are deleted: url_registry_entries is a GenericRelation, which would delete them with the rows. Returns
        their ids for relink_url_registry_entries.
        """
        from core.url_registry.models import URLRegistry
        entries = list(URLRegistry.objects.filter(
            repo_type=ContentType.objects.get_for_model(self), repo_id__in=repo_ids))
        for entry in entries:
            entry.unlink()
        return [entry.id for entry in entries]

    def relink_url_registry_entries(self, entry_ids, canonical_urls):
        """
        After a delete: every active entry that was linked to a deleted row, and every active entry of this
        repository's namespace naming one of the deleted rows' canonical URLs, linked or not, is re-resolved
        (lookup_entry). An entry resolves in its own namespace only, so no other can have pointed at the rows. A retry
        of a delete that failed part-way so finds, by URL, the entries the failed attempt unlinked. The link is a cache
        that resolution never reads, so a failure here only leaves it stale until the next delete, retry or write that
        relinks.
        """
        from core.url_registry.models import URLRegistry
        for entry in URLRegistry.objects.filter(
                Q(id__in=entry_ids) | Q(url__in=canonical_urls, namespace=self.parent_url), is_active=True):
            entry.lookup_entry()

    def get_export_key_prefixes(self, with_expansion=True, deleting=()):
        prefix = self.get_version_export_path(suffix=None, with_expansion=with_expansion)
        prefixes = [(prefix, get_export_key_pattern(prefix))]
        if self.owns_legacy_export_path(with_expansion, deleting):
            legacy_prefix = self.get_legacy_version_export_path(suffix=None, with_expansion=with_expansion)
            prefixes.append((legacy_prefix, get_export_key_pattern(legacy_prefix)))
        return prefixes

    def delete_export_keys(self):
        service = get_export_service()
        for prefix, key_pattern in self.get_export_key_prefixes():
            service.delete_objects(prefix, key_pattern=key_pattern)

    def get_servable_export_key_prefixes(self):
        """The prefixes of the exports it can serve: its own, and the one from before it had an expansion"""
        prefixes = self.get_export_key_prefixes()
        if self.get_version_export_path(suffix=None, with_expansion=False) != prefixes[0][0]:
            prefixes += self.get_export_key_prefixes(with_expansion=False)
        return prefixes

    def get_stored_released(self):
        """Whether its row says it's released, as stored now"""
        return bool(type(self).objects.filter(id=self.id).values_list('released', flat=True).first())

    def delete_export_once_release_stored(self):
        """
        Once its release or un-release is stored (a save that failed before writing keeps the export), the exports made
        before it are deleted, and when it had one, a new one is queued: those who only download find one again
        """
        if self.get_stored_released() == bool(self.released) and self.delete_export_made_before_release_change():
            try:
                self.queue_export(self.updated_by)
            except Exception:  # pylint: disable=broad-except
                # the change stays saved; an export is made when one is asked for
                logger.exception('Queuing an export of %s failed', self.uri)

    def delete_export_if_release_changed(self, exported_as_released):
        """
        After an export of it is uploaded: a release or un-release saved while it was written deleted the exports before
        it, but not this one, which says otherwise, so it's deleted too. True when it was
        """
        if self.is_head or self.get_stored_released() == exported_as_released:
            return False
        self.delete_export_made_before_release_change()
        return True

    def delete_export_made_before_release_change(self):
        """
        A version's export says whether it's released, and it's served whatever its date, so once a release or an
        un-release is saved, every export it can serve that was made before is deleted. True when there was one, of any
        expansion it has: the release may also have changed its default
        """
        try:
            service = get_export_service()
            had_export = False
            for prefix, key_pattern in self.get_servable_export_key_prefixes():
                try:
                    had_export = service.has_path(prefix, key_pattern=key_pattern) or had_export
                except Exception:  # pylint: disable=broad-except
                    had_export = True  # it can't be told: there may be one, and the others are deleted all the same
                service.delete_objects(prefix, key_pattern=key_pattern)
            return had_export
        except Exception:  # pylint: disable=broad-except
            # the change stays saved; the export is made again once it's deleted
            logger.exception('Deleting the export of %s after its release changed failed', self.uri)
            return False

    def wait_until_exportable(self):
        """
        Waits until what its export lists is all there, and says whether it can be exported: a source version's always
        can
        """
        return True

    @staticmethod
    def get_export_task_function():
        """The Celery task that writes its export"""
        raise NotImplementedError

    def queue_export(self, user=None, retry=0):
        """
        Queues a new export of this version, with its id stored on the task so get_export_task finds it. False when one
        is already queued or being made. retry: how many exports of it were lost before this one
        """
        from core.tasks.models import Task
        export_task = self.get_export_task_function()
        task = Task.new(queue='default', user=user, name=export_task.__name__, retry=retry)
        try:
            export_task.apply_async((self.id,), queue=task.queue, task_id=task.id, persist_args=True)
            return True
        except AlreadyQueued:
            task.delete()
            return False
        except Exception:
            task.delete()
            raise

    def get_export_paths_to_delete(self, deleting=()):
        """
        Also the prefixes without the default expansion: a version exported before it had one keeps that export.
        deleting: ids of the versions deleted with this one, as in owns_legacy_export_path.
        """
        prefixes = self.get_export_key_prefixes(deleting=deleting)
        if self.get_version_export_path(suffix=None, with_expansion=False) != prefixes[0][0]:
            prefixes += self.get_export_key_prefixes(with_expansion=False, deleting=deleting)
        return prefixes + [(path, None) for path in self.external_exports.values_list('file_path', flat=True)]

    @staticmethod
    def delete_export_paths(export_paths, sync=False):
        for export_path, key_pattern in export_paths:
            if sync:
                delete_s3_objects(export_path, key_pattern)
            else:
                delete_s3_objects.apply_async((export_path, key_pattern), queue='default', permanent=False)

    def get_concepts_cache_keys(self):
        return self.__get_resources_cache_keys('concepts')

    def get_mappings_cache_keys(self):
        return self.__get_resources_cache_keys('mappings')

    def __get_resources_cache_keys(self, resources):
        return f'repo_cache:body:{self.uri}{resources}/', f'repo_cache:headers:{self.uri}{resources}/'

    def post_delete_actions(self):
        return self.clear_cache()

    def clear_cache(self):
        concepts_cleared = self.clear_concepts_cache()
        mappings_cleared = self.clear_mappings_cache()
        return concepts_cleared, mappings_cleared

    def clear_concepts_cache(self):
        return self.__clear_resource_cache(*self.get_concepts_cache_keys())

    def clear_mappings_cache(self):
        return self.__clear_resource_cache(*self.get_mappings_cache_keys())

    @staticmethod
    def __clear_resource_cache(body_key, headers_key):
        try:
            return cache.delete_pattern(f'{body_key}*') + cache.delete_pattern(f'{headers_key}*')
        except:  # pylint: disable=bare-except
            return False

    def delete_pins(self):
        if self.is_head:
            from core.pins.models import Pin
            Pin.objects.filter(resource_type__model=self.resource_type.lower(), resource_id=self.id).delete()

    def delete_following(self):
        if self.is_head:
            from core.users.models import Follow
            Follow.objects.filter(following_type__model=self.resource_type.lower(), following_id=self.id).delete()

    def get_active_concepts(self):
        return self.get_concepts_queryset().filter(is_active=True, retired=False)

    def get_active_mappings(self):
        return self.get_mappings_queryset().filter(is_active=True, retired=False)

    active_concepts_queryset = property(get_active_concepts)
    active_mappings_queryset = property(get_active_mappings)

    # how resolve_reference_expression found this instance: by a canonical URL (is_fqdn) or an OCL path, and the URL
    is_fqdn = False
    resolution_url = None

    @cached_property
    def repository_head(self):
        """The repository's HEAD: itself for a HEAD, else its active HEAD, or None."""
        return self.head

    @cached_property
    def repository_public_access(self):
        """The public_access of the repository, its active HEAD's, or None without one. A query may annotate it."""
        head = self.repository_head
        return head.public_access if head and head.is_active else None

    @cached_property
    def repository_canonical_url(self):
        """The canonical URL of the repository, its HEAD's. A query may annotate it."""
        head = self.repository_head
        return head.canonical_url if head else None

    def has_parent_edit_access(self, user):
        """The owner's has_edit_access, without reading a user-owned repository's owner."""
        if user.is_staff:
            return True

        if self.organization_id:
            return self.parent.is_member(user)

        return self.user_id == user.id

    def has_edit_access(self, user):
        return self.has_parent_edit_access(user)

    @property
    def is_publicly_viewable(self):
        """A version is public only while its HEAD is, as it keeps the access it had when the HEAD is made private."""
        if not self.public_can_view:
            return False
        head = self.head
        return head is None or head.public_can_view

    def has_view_access(self, user):
        if self.is_publicly_viewable:
            return True

        return bool(user and user.is_authenticated and self.has_parent_edit_access(user))

    def get_view_access_criteria(self, user_field):
        """has_view_access as a query on a UserProfile foreign key, e.g. the user who saved a row."""
        if self.public_can_view:
            return Q()
        criteria = Q(**{f'{user_field}__is_staff': True})
        if self.organization_id:
            return criteria | Q(**{f'{user_field}__organizations__id': self.organization_id})
        return criteria | Q(**{f'{user_field}_id': self.user_id})

    @classmethod
    def get_viewable_versions_criteria(cls, user):
        """
        has_view_access as a query on the active repository versions `user` can view: public ones whose HEAD is
        public too, and their own or their orgs' otherwise. None for staff, who can view every version. An inactive
        version (deleted, or its owner's deactivated) is left out, as its own lists answer 404.
        """
        if get(user, 'is_staff'):
            return None
        private_heads = cls.objects.filter(version=HEAD, is_active=True).exclude(
            public_access__in=cls.PUBLIC_ACCESS_VALUES)
        criteria = Q(public_access__in=cls.PUBLIC_ACCESS_VALUES)
        if get(user, 'is_authenticated'):
            own = Q(user_id=user.id) | Q(organization_id__in=user.organizations.values('id'))
            criteria |= own
            # Their own and their orgs' versions have their own or their orgs' HEADs, which the check leaves out.
            # That keeps the check outside the OR, where the database can run it once for all versions.
            private_heads = private_heads.exclude(own)
        criteria &= Q(is_active=True)
        # A version shares its mnemonic and owner with its HEAD (its active one, as `head` reads it). The owner is an
        # org or a user: one check each, as the database can join on either and not on one or the other.
        for owner in ('organization_id', 'user_id'):
            criteria &= ~Exists(private_heads.filter(mnemonic=OuterRef('mnemonic'), **{owner: OuterRef(owner)}))
        return criteria

    @classmethod
    def get_viewable(cls, queryset, user):
        """The repositories of `queryset` `user` can view (get_viewable_versions_criteria)."""
        criteria = cls.get_viewable_versions_criteria(user)
        return queryset if criteria is None else queryset.filter(criteria)

    @classmethod
    def get_version_ids_hidden_by_head(cls, user):
        """
        The ids of the active versions with public access of their own that only their HEAD hides from `user`, or None
        when `user` can view every version.
        """
        viewable = cls.get_viewable_versions_criteria(user)
        if viewable is None:
            return None
        return list(cls.objects.filter(
            ~viewable, is_active=True, public_access__in=cls.PUBLIC_ACCESS_VALUES).values_list('id', flat=True))

    @classmethod
    def get_verified_overrides_for(cls, user):
        """
        The repositories (HEAD ids) `user` sees verified otherwise than the index flags them, as (those verified to
        them only, those unverified to them only). The index flags a repository by its newest release (is_verified),
        while a list says it of the newest release the requester can view (get_latest_viewable_release): they differ
        only for a public repository of someone else's with a release that isn't public. None for staff, who can
        view every version.
        """
        if get(user, 'is_staff'):
            return None
        if not get(user, 'is_authenticated'):  # the same for every anonymous requester, so read once and kept
            key = cls.get_anonymous_verified_overrides_key()
            overrides = cls.read_verified_overrides_cache(lambda: cache.get(key)) if key else None
            if overrides is None:
                overrides = cls.query_verified_overrides(user)
                if key:
                    cls.read_verified_overrides_cache(
                        lambda: cache.set(key, overrides, timeout=cls.VERIFIED_OVERRIDES_TIMEOUT))
            return overrides
        return cls.query_verified_overrides(user)

    # the anonymous answer of get_verified_overrides_for is kept under a generation that any version's save or delete
    # drops, so an answer still being computed during a change lands on a key nobody reads (as RepoCache's summaries)
    VERIFIED_OVERRIDES_GENERATION_KEY = 'verified_overrides:generation'
    VERIFIED_OVERRIDES_TIMEOUT = 60 * 60  # a change that bypasses save (a bulk update) shows within this
    VERIFIED_OVERRIDES_FIELDS = {'released', 'public_access', 'verification', 'retired', 'is_active'}  # what it reads

    @classmethod
    def get_anonymous_verified_overrides_key(cls):
        """None when the cache doesn't answer. The generation is read before the overrides are computed."""
        def read():
            generation = cache.get(cls.VERIFIED_OVERRIDES_GENERATION_KEY)
            if generation is None:
                cache.add(cls.VERIFIED_OVERRIDES_GENERATION_KEY, uuid.uuid4().hex,
                          timeout=cls.VERIFIED_OVERRIDES_TIMEOUT)
                generation = cache.get(cls.VERIFIED_OVERRIDES_GENERATION_KEY)  # another request's, if it was first
            return generation
        generation = cls.read_verified_overrides_cache(read)
        return f'verified_overrides:{cls.OBJECT_TYPE}:anonymous:{generation}' if generation else None

    @staticmethod
    def forget_anonymous_verified_overrides():
        ConceptContainerModel.read_verified_overrides_cache(
            lambda: cache.delete(ConceptContainerModel.VERIFIED_OVERRIDES_GENERATION_KEY))

    @staticmethod
    def read_verified_overrides_cache(call):
        """The search goes on without the cache when it doesn't answer"""
        try:
            return call()
        except Exception:  # pylint: disable=broad-except
            logger.warning('Could not use the verified overrides cache', exc_info=True)
            return None

    @classmethod
    def query_verified_overrides(cls, user):
        """get_verified_overrides_for's answer, from the database, for a requester who isn't staff"""
        # A version shares its mnemonic and owner with its HEAD. One of organization_id and user_id is NULL, and
        # NULL never equals, so the OR matches on the owner that is set.
        releases = cls.objects.filter(
            Q(mnemonic=OuterRef('mnemonic')) & (
                Q(organization_id=OuterRef('organization_id')) | Q(user_id=OuterRef('user_id'))),
            is_active=True, released=True, retired=False).order_by('-created_at')
        public = Q(public_access__in=cls.PUBLIC_ACCESS_VALUES)
        heads = cls.objects.filter(public, Exists(releases.exclude(public)), version=HEAD, is_active=True)
        if get(user, 'is_authenticated'):
            heads = heads.exclude(user_id=user.id).exclude(organization_id__in=user.organizations.values('id'))
        verified, unverified = [], []
        for head_id, indexed, viewed in heads.annotate(
                _indexed=Subquery(releases.values('verification')[:1]),
                _viewed=Subquery(releases.filter(public).values('verification')[:1])
        ).values_list('id', '_indexed', '_viewed'):
            if bool(indexed) != bool(viewed):
                (verified if viewed else unverified).append(head_id)
        return verified, unverified

    def get_viewable_versions(self, user):
        """Its repository's versions that `user` can view."""
        return self.get_viewable(self.versions, user)

    def get_viewable_version_counts(self, user):
        return self.get_viewable_versions(user).aggregate(
            total=Count('id'), released=Count('id', filter=Q(released=True)))

    def get_latest_viewable_release(self, user):
        """get_latest_released_version, of the versions `user` can view."""
        return self.get_viewable_versions(user).filter(is_active=True, released=True, retired=False).first()

    @classmethod
    def get_newest_version(cls, versions, user, released=False, viewable_only=True):
        """
        The newest of `versions` (releases only, when `released`) that `user` can view, or of them all when not
        `viewable_only`.
        """
        if released:
            versions = versions.filter(released=True)
        if viewable_only:
            versions = cls.get_viewable(versions, user)
        return versions.order_by('-created_at').first()

    @classmethod
    def find_latest_release_for(cls, filters, user):
        """find_latest_released_version_by, of the versions `user` can view: what `latest` in a URL names to them."""
        return cls.get_newest_version(cls.objects.filter(**filters, released=True), user)

    @classmethod
    def load_previous_version_uris(cls, versions, user):
        """Sets each version's _prev_version_uri, as get_previous_version_uri finds it, from one query for the page."""
        repo_fields = ('organization_id', 'user_id', 'mnemonic')
        repos = {tuple(getattr(version, field) for field in repo_fields) for version in versions}
        siblings = {}
        for *repo, version_id, created_at, uri in cls.get_viewable(cls.objects.filter(
                Q(organization_id__in={repo[0] for repo in repos}) | Q(user_id__in={repo[1] for repo in repos}),
                mnemonic__in={repo[2] for repo in repos}, is_active=True
        ), user).order_by('-created_at').values_list(*repo_fields, 'id', 'created_at', 'uri'):
            siblings.setdefault(tuple(repo), []).append((version_id, created_at, uri))
        for version in versions:
            repo = tuple(getattr(version, field) for field in repo_fields)
            version._prev_version_uri = next((  # pylint: disable=protected-access
                uri for version_id, created_at, uri in siblings.get(repo, [])
                if version_id != version.id and created_at <= version.created_at), None)

    def get_previous_version_uri(self, user):
        """The URI of the newest version before this one that `user` can view."""
        if not hasattr(self, '_prev_version_uri'):  # loaded for a whole page by load_previous_version_uris
            self.load_previous_version_uris([self], user)
        return self._prev_version_uri

    @staticmethod
    def get_version_url_kwarg():
        return 'version'

    def set_parent(self, parent_resource):
        parent_resource_type = parent_resource.resource_type

        if parent_resource_type == 'Organization':
            self.organization = parent_resource
        elif parent_resource_type in ['UserProfile', 'User']:
            self.user = parent_resource

    @staticmethod
    def cascade_children_to_expansion(**kwargs):
        pass

    def update_mappings(self):
        pass

    def seed_references(self):
        pass

    @property
    def should_auto_expand(self):
        return True

    @classmethod
    def persist_new(cls, obj, created_by, **kwargs):
        errors = {}
        parent_resource = kwargs.pop('parent_resource', None) or obj.parent
        if not parent_resource:
            errors['parent'] = PARENT_RESOURCE_CANNOT_BE_NONE
            return errors
        obj.set_parent(parent_resource)
        user = created_by
        if not user:
            errors['created_by'] = CREATOR_CANNOT_BE_NONE
        if errors:
            return errors

        obj.created_by = user
        obj.updated_by = user
        try:
            obj.full_clean()
        except ValidationError as ex:
            errors.update(get(ex, 'message_dict', {}) or get(ex, 'error_dict', {}))
        if errors:
            return errors

        persisted = False
        obj.version = HEAD
        obj.store_blank_access_as_none()
        check_make_private(user, obj, None)  # a new private repository: the capability policy may refuse it
        try:
            obj.save(**kwargs)
            if obj.id:
                obj.post_create_actions()
            persisted = True
        except IntegrityError as ex:
            errors.update({'__all__': ex.args})
        finally:
            if not persisted:
                errors['non_field_errors'] = PERSIST_NEW_ERROR_MESSAGE.format(cls.__name__)
        return errors

    @staticmethod
    def get_version_id_error(version):
        """Why a new version can't take `version` as its id, or None: an id named as a route is read as that route"""
        return VERSION_ID_IS_RESERVED.format(version) if version in RESERVED_VERSION_IDS else None

    def get_version_id_change_error(self, stored_version):
        """Why an edit can't save this row over its stored one with id `stored_version`, or None: an id is fixed once
        made, so an edit can't rename a version, or make HEAD one"""
        return VERSION_ID_CANNOT_CHANGE if self.version != stored_version else None

    @classmethod
    def persist_new_version(cls, obj, user=None, **kwargs):
        """Persist a repository version and schedule its children snapshot."""
        errors = {}
        version_error = cls.get_version_id_error(obj.version)
        if version_error:
            errors['version'] = [version_error]
            return errors

        obj.is_active = True
        sync = kwargs.pop('sync', False)
        expansion = kwargs.pop('expansion', None)
        holds_import_claim = kwargs.pop('holds_import_claim', False)
        if user:
            obj.created_by = user
            obj.updated_by = user
        repo_resource_name = obj.__class__.__name__
        head = obj.head
        if not head:
            errors[repo_resource_name.lower()] = 'Version Head not found.'
            return errors

        cls.persist_new_version_in_transaction(obj, head, user, sync, expansion, holds_import_claim, **kwargs)
        return errors

    @classmethod
    def persist_new_version_in_transaction(  # pylint: disable=too-many-arguments
            cls, obj, head, user, sync, expansion=None, holds_import_claim=False, **kwargs):
        """`expansion`: what an expansion create is given (Collection.cascade_children_to_expansion), for its seed to
        make once its references are copied. holds_import_claim: the copy of HEAD claims it for the import that made
        the version (Task.claim_import_targets), until it's copied, so another import can't write to it first."""
        is_test_mode = get(settings, 'TEST_MODE', False)
        with transaction.atomic():
            # Serialize version creation with destructive child operations on the HEAD repository.
            head = cls.objects.select_for_update().get(id=head.id)
            obj.apply_version_metadata_to_head(head)
            obj.update_version_data(head)
            obj.store_blank_access_as_none()  # a HEAD stored blank before blanks were stored as None
            obj.save(**kwargs)

            if obj.id:
                obj.sibling_versions.update(is_latest_version=False)

            task_args = (obj.resource_type.lower(), obj.id, not is_test_mode, sync)
            if is_test_mode or sync:
                seed_children_to_new_version(*task_args, expansion=expansion)
            else:
                from core.tasks.models import Task
                # the expansion rides on the task record, so a worker on older code still takes the message
                task = Task.new(
                    queue='default',
                    user=user,
                    name=seed_children_to_new_version.__name__,
                    args=task_args,
                    kwargs={'expansion': expansion} if expansion else None,
                    import_targets=[head.uri] if holds_import_claim else None,
                )

                # Mark the version as processing before the response goes out
                obj.add_processing(task.id)

                def enqueue_seed_task():
                    """Queue snapshot seeding only after its repository version is committed."""
                    obj.send_processing_task(task, lambda: seed_children_to_new_version.apply_async(
                        task_args,
                        task_id=task.id,
                        queue='default',
                        persist_args=True
                    ))

                transaction.on_commit(enqueue_seed_task)

    def index_resources_for_self_as_latest_released(self, only_update=False):  # pylint: disable=unused-argument
        pass

    def store_blank_access_as_none(self):
        """A blank access is private (public_can_view): it's stored as None, the value the lists read as private"""
        if self.public_access == '':
            self.public_access = ACCESS_TYPE_NONE

    def apply_version_metadata_to_head(self, head):
        pass

    @classmethod
    def persist_changes(cls, obj, updated_by, original_schema, **kwargs):  # pylint: disable=too-many-locals,too-many-branches,too-many-statements
        """
        Saves `obj` over its stored row. With keep_private=True the save never makes a private row viewable: it reads
        the stored row under a row lock held through the save, and keeps that row's access when it's private, so a
        concurrent write that makes it private isn't overwritten (a FHIR update, whose resource carries no access).
        The tasks the save queues go once its transaction ends. keep_access=True keeps the stored row's access whatever
        it is (a REST edit that sends no access): the save leaves the column out, so a concurrent write's access stays
        with no lock. A blank access is stored as None instead, so that save writes it, under the lock. A save that
        sets an access others can view, when the request's own check didn't ask about publishing (a version under a
        private HEAD), reads the stored row under the lock too and asks then, so a write that made it viewable
        meanwhile, such as publishing its HEAD, isn't published unasked. A source's save, and the cascade of its access
        and activity to its concepts and mappings, run in one transaction. Outside a caller's transaction, a failed
        enqueue of the row's search index is raised once the save commits, unless keep_private=True, which only logs it.
        revalidates_schema=False: the write can't change the validation schema, so no revalidation is queued.
        """
        keep_private = kwargs.pop('keep_private', False)
        keep_access = kwargs.pop('keep_access', False)
        sets_viewable_access = not keep_private and not keep_access and obj.public_can_view and get(
            obj, '_checked_write_action') != WRITE_ACTION_PUBLISH
        lock = keep_private or sets_viewable_access or (
            keep_access and cls.objects.filter(id=obj.id, public_access='').exists())
        is_source = cls.__name__ == 'Source'
        # a source's concepts and mappings take its access in its save's transaction, so lists never show them apart
        cascade_atomically = is_source and not lock
        # a REST edit gets a failed enqueue of its search index, as under autocommit; a FHIR update only logs it
        reports_enqueue_error = not keep_private and not transaction.get_connection().in_atomic_block
        obj._index_enqueue_error = None  # pylint: disable=protected-access
        errors = {}
        parent_resource = kwargs.pop('parent_resource', obj.parent)
        if not parent_resource:
            errors['parent'] = SOURCE_PARENT_CANNOT_BE_NONE

        queue_schema_update_task = kwargs.pop('revalidates_schema', True) and obj.is_validation_necessary()
        try:
            with transaction.atomic() if lock or cascade_atomically else nullcontext():
                stored_rows = cls.objects.filter(id=obj.id)
                # an access edit locks before comparing, so an overlapping one waits and sees its access; one sending
                # no access doesn't. No key update, so a child write's foreign-key check isn't blocked
                locks_row = lock or (cascade_atomically and not keep_access)
                original_repo = (stored_rows.select_for_update(no_key=True) if locks_row else stored_rows).first()
                if keep_access or (keep_private and not original_repo.public_can_view):
                    obj.public_access = original_repo.public_access
                obj.store_blank_access_as_none()

                # a collection's counts, and its references' results, are its default expansion's
                is_expansion_switched = not is_source and obj.expansion_uri != original_repo.expansion_uri
                should_reindex_resources = is_source and obj.released != original_repo.released
                is_release_changed = not obj.is_head and bool(obj.released) != bool(original_repo.released)
                concepts_reindex_filters = obj.get_concepts_reindex_filters(original_repo) if is_source else None
                should_sync_vectors = is_source and (
                    bool(obj.has_semantic_match_algorithm) != bool(original_repo.has_semantic_match_algorithm))

                obj._should_update_public_access = is_source and obj.public_access != original_repo.public_access  # pylint: disable=protected-access
                obj._should_update_is_active = is_source and obj.is_active != original_repo.is_active  # pylint: disable=protected-access

                try:
                    obj.full_clean()
                except ValidationError as ex:
                    errors.update(get(ex, 'message_dict', {}) or get(ex, 'error_dict', {}))
                version_error = obj.get_version_id_change_error(original_repo.version)
                if version_error:
                    errors['version'] = [version_error]

                if errors:
                    return errors

                if updated_by:
                    obj.updated_by = updated_by
                # a row made private, or moved while private: the capability policy may refuse it
                check_make_private(obj.updated_by, obj, original_repo)
                if sets_viewable_access:  # as stored now, which a concurrent write may have changed
                    check_publish(obj.updated_by, obj, original_repo)
                if queue_schema_update_task:
                    target_schema = obj.custom_validation_schema
                    obj.custom_validation_schema = original_schema

                if keep_access and not lock:
                    kwargs['update_fields'] = cls.get_fields_but_access()
                obj._index_enqueue_reaches_write = reports_enqueue_error  # pylint: disable=protected-access
                try:
                    obj.save(**kwargs)
                finally:
                    obj._index_enqueue_reaches_write = False  # pylint: disable=protected-access
                    # even if the save fails after writing; a rolled-back one keeps its export
                    if is_release_changed:
                        transaction.on_commit(obj.delete_export_once_release_stored, robust=True)
                if keep_access and not lock:  # the access the row has now, which a concurrent write may have changed
                    obj.refresh_from_db(fields=['public_access'])

            if obj._index_enqueue_error:  # pylint: disable=protected-access
                raise obj._index_enqueue_error  # pylint: disable=protected-access

            if queue_schema_update_task:
                from core.tasks.models import Task
                task = Task.new(queue='default', user=updated_by, name=update_validation_schema.__name__)
                update_validation_schema.apply_async(
                    (obj.app_name, obj.id, target_schema), task_id=task.id, queue='default')
            if should_reindex_resources:
                if not obj.released:
                    obj.index_resources_for_self_as_unreleased()
                elif not obj.is_awaiting_members:  # else the seed task indexes the release, with its members written
                    obj.index_resources_for_self_as_latest_released(only_update=True)
            if concepts_reindex_filters is not None:
                obj.index_concepts_async(obj.updated_by, **concepts_reindex_filters)
            if should_sync_vectors:
                obj.sync_concept_vectors_async(obj.updated_by)
            if is_expansion_switched:
                obj.post_default_expansion_switch()

        except IntegrityError as ex:
            errors.update({'__all__': ex.args})
        except AlreadyQueued as ex:
            errors.update({'__all__': 'Already Queued'})

        return errors

    def validate_child_concepts(self):
        # If source is being configured to have a validation schema
        # we need to validate all concepts
        # according to the new schema
        from core.concepts.validators import ValidatorSpecifier

        concepts = self.get_active_concepts()
        failed_concept_validations = []

        validator = ValidatorSpecifier().with_validation_schema(
            self.custom_validation_schema
        ).with_repo(self).with_reference_values().get()

        for concept in concepts:
            try:
                validator.validate(concept)
            except ValidationError as validation_error:
                concept_validation_error = {
                    'mnemonic': concept.mnemonic,
                    'url': concept.url,
                    'errors': get(validation_error, 'message_dict') or get(validation_error, 'error_dict'),
                }
                failed_concept_validations.append(concept_validation_error)

        return failed_concept_validations

    @property
    def is_verified(self):
        """A version is verified by its own record, a repository (its HEAD) by the one of its latest release."""
        return bool(get(self.get_latest_released_version() if self.is_head else self, 'verification'))

    def update_version_data(self, head):
        self.description = self.description or head.description
        self.name = head.name
        self.full_name = head.full_name
        self.website = head.website
        self.public_access = head.public_access
        self.supported_locales = head.supported_locales
        self.default_locale = head.default_locale
        self.external_id = head.external_id
        self.organization = head.organization
        self.user = head.user
        self.canonical_url = head.canonical_url
        self.identifier = head.identifier
        self.contact = head.contact
        self.jurisdiction = head.jurisdiction
        self.publisher = head.publisher
        self.purpose = head.purpose
        self.copyright = head.copyright
        self.revision_date = head.revision_date
        self.text = head.text
        self.experimental = head.experimental
        self.verification = None
        self.custom_validation_schema = head.custom_validation_schema
        self.extras = {
            key: value for key, value in (head.extras or {}).items()
            if key not in VERSION_UNCOPYABLE_EXTRAS
        }

    def generate_checksum(self, checksum_type='standard'):
        # bookkeeping extras (e.g. export time) are not content
        extras = self.extras
        self.extras = {key: value for key, value in (extras or {}).items() if key not in VERSION_UNCOPYABLE_EXTRAS}
        try:
            return super().generate_checksum(checksum_type)
        finally:
            self.extras = extras

    def add_processing(self, process_id):
        if not process_id:
            return
        if self.id:
            self.__class__.objects.filter(id=self.id).exclude(
                _background_process_ids__contains=[process_id]
            ).update(
                _background_process_ids=CombinedExpression(
                    F('_background_process_ids'),
                    '||',
                    Value([process_id], ArrayField(models.CharField(max_length=255)))
                )
            )
        if process_id not in (self._background_process_ids or []):
            if self._background_process_ids is None:
                self._background_process_ids = []
            self._background_process_ids.append(process_id)

    def send_processing_task(self, task, send):
        """Calls `send` to queue `task`, which marks this row processing. If it can't be queued, the mark goes and the
        task is failed, so the row isn't left processing, and the error is raised."""
        try:
            send()
        except Exception as ex:
            from core.tasks.models import Task
            self.remove_processing(task.id)
            try:
                Task.on_failure(ex, task.id, None, None, None)
            except Exception as cleanup_ex:  # pylint: disable=broad-exception-caught
                ERRBIT_LOGGER.log(cleanup_ex)  # the write gets the enqueue's error, not this one
            raise

    def remove_processing(self, process_id):
        if self.id:
            try:
                self.__class__.objects.filter(id=self.id).update(
                    _background_process_ids=Func(
                        F('_background_process_ids'),
                        Value(process_id, output_field=models.CharField(max_length=255)),
                        function='array_remove'
                    )
                )
            except Exception as ex:  # pylint: disable=broad-except
                ERRBIT_LOGGER.log(ex)
        if self._background_process_ids and process_id in self._background_process_ids:
            self._background_process_ids.remove(process_id)

    def remove_processing_many(self, process_ids):
        for process_id in process_ids:
            self.remove_processing(process_id)

    @property
    def is_processing(self):  # pylint: disable=too-many-branches
        background_ids = self._background_process_ids
        if not background_ids:
            return False

        falsy_ids = [process_id for process_id in background_ids if not process_id]
        valid_ids = [process_id for process_id in background_ids if process_id]

        if falsy_ids:
            self.remove_processing_many(falsy_ids)

        if not valid_ids:
            return False

        finished_ids = set()
        try:
            # Batch-resolve all task statuses in a single round-trip to the result backend instead of
            # one AsyncResult() lookup per id - HEAD versions can accumulate thousands of stale ids.
            for task_id, _ in celery_app.backend.get_many(
                valid_ids, interval=0, timeout=None, max_iterations=1
            ):
                finished_ids.add(task_id)
        except Exception:  # pylint: disable=broad-except
            finished_ids = set()
        unresolved_ids = [process_id for process_id in valid_ids if process_id not in finished_ids]
        if unresolved_ids:
            # its result expired, or its worker died (fail_lost_tasks): its row says it ended
            from core.tasks.models import Task
            finished_ids.update(Task.objects.filter(
                id__in=unresolved_ids, state__in=Task.FINISHED_STATES).values_list('id', flat=True))

        still_processing = False
        for process_id in valid_ids:
            if process_id in finished_ids:
                self.remove_processing(process_id)
            else:
                still_processing = True

        return still_processing

    def clear_processing(self):
        self._background_process_ids = []
        try:
            self.save(update_fields=['_background_process_ids'])
        except:  # pylint: disable=bare-except
            pass

    def get_supported_locales(self):
        locales = [self.default_locale]
        if self.supported_locales:
            # to maintain the order of default locale always first
            locales += [locale for locale in self.supported_locales if locale != self.default_locale]
        return locales

    @property
    def is_exporting(self):
        is_processing = self.is_processing

        if is_processing:
            for process_id in self._background_process_ids:
                res = AsyncResult(process_id)
                task_name = res.name
                if task_name and task_name.startswith('core.common.tasks.export_'):
                    return True

        return False

    def url_registry_entries_to_resolve(self):
        """
        The active registry entries a change to this row's canonical URL may move: those linked to it, and those naming
        its URL in its namespace, which resolve to the namespace's lowest-id row with the URL.
        """
        from core.url_registry.models import URLRegistry
        linked = Q(repo_type=ContentType.objects.get_for_model(self), repo_id=self.id)
        named = Q(url=self.canonical_url, namespace=self.parent_url) if self.canonical_url else Q(pk__in=[])
        return URLRegistry.objects.filter(linked | named, is_active=True)

    def resolve_url_registry_entries_later(self):
        """
        For a row created with, or given, a canonical URL: once the change commits, the resolve_url_registry_entries
        task points the entries it may move at what they resolve to now. The request asks only whether there are any.
        """
        if self.url_registry_entries_to_resolve().exists():
            args = (self.id, self.resource_type)  # this row's, whatever the instance becomes before the commit
            transaction.on_commit(
                lambda: resolve_url_registry_entries.apply_async(args, queue='default', permanent=False))

    @cached_property
    def version_export_path(self):
        return self.get_version_export_path_at(self.last_child_update)

    def get_version_export_path_at(self, last_child_update):
        """The key of this version's export of its content as of last_child_update"""
        return self.get_version_export_path(suffix=f"{last_child_update.strftime('%Y-%m-%d_%H%M%S')}.zip")

    def get_version_export_path(self, suffix='*', with_expansion=True):
        owner = self.parent
        owner_type = f'{owner.get_url_kwarg()}s'
        # each dynamic part is one segment, so a version like 'a/b' can't pass for version 'a' with expansion 'b'
        parts = [owner.mnemonic, f'{self.resource_type.lower()}s', self.mnemonic, self.version]
        expansion = get(self, 'expansion.mnemonic') if with_expansion else None
        if expansion:
            parts.append(expansion)
        path = f"{owner_type}/" + '/'.join(quote(part, safe='') for part in parts) + '.'

        if suffix:
            path += suffix

        return path

    def get_legacy_version_export_path(self, suffix='*', with_expansion=True):
        """
        Pre-unique export key prefix. It has no repo type and forces a 'v' on the version, so versions '1.8' and 'v1.8',
        or a source and a collection of the same name, build the same one.
        """
        version = self.version
        if not version.lower().startswith('v'):
            version = f"v{version}"

        owner = self.parent
        owner_mnemonic = owner.mnemonic
        owner_type = f'{owner.get_url_kwarg()}s'
        path = f"{owner_type}/{owner_mnemonic}/{owner_mnemonic}_{self.mnemonic}_{version}"
        expansion = get(self, 'expansion.mnemonic') if with_expansion else None
        if expansion:
            path = f"{path}_{expansion}"
        path = f'{path}.'

        if suffix:
            path += suffix

        return path

    def owns_legacy_export_path(self, with_expansion=True, deleting=()):
        """
        True when no other source or collection version builds this version's legacy export prefix, so the keys
        under it can only be its own. Underscores in the old format also let a version stand in for an expansion
        (version 'a_b' and version 'a' with expansion 'b'), so every version of the owner whose mnemonic could
        be part of the prefix is compared, not only this one's name variants: with its default expansion and
        without (an export made before it had one). deleting: ids of this model's versions deleted with this one (a
        HEAD's), which can't keep a prefix from it.
        """
        from core.sources.models import Source
        from core.collections.models import Collection

        legacy_path = self.get_legacy_version_export_path(suffix=None, with_expansion=with_expansion)
        mnemonic = str(self.mnemonic)
        mnemonics = [mnemonic[:i] for i in range(1, len(mnemonic) + 1)]
        mnemonic_criteria = Q(mnemonic__in=mnemonics) | Q(mnemonic__startswith=mnemonic)
        for model in (Source, Collection):
            candidates = model.objects.filter(
                mnemonic_criteria, organization_id=self.organization_id, user_id=self.user_id)
            for candidate in candidates:
                if isinstance(self, model) and (candidate.id == self.id or candidate.id in deleting):
                    continue
                if legacy_path in (candidate.get_legacy_version_export_path(suffix=None, with_expansion=False),
                                   candidate.get_legacy_version_export_path(suffix=None)):
                    return False
        return True

    def get_external_export_path(self, key, filename):
        base_path = self.get_version_export_path(suffix=None).rstrip('.')
        safe_filename = get_valid_filename(filename)
        return f"{base_path}/external/{key}_{safe_filename}"

    def get_export_path(self):
        service = get_export_service()
        if self.is_head:
            if service.exists(self.version_export_path):
                return self.version_export_path
            legacy = self.__legacy_head_export_path()
            if service.exists(legacy) and self.owns_legacy_export_path():
                return legacy
            return self.version_export_path
        prefix = self.get_version_export_path(suffix=None)
        key = service.get_last_key_from_path(prefix, key_pattern=get_export_key_pattern(prefix))
        if not key and self.owns_legacy_export_path():
            legacy_prefix = self.get_legacy_version_export_path(suffix=None)
            key = service.get_last_key_from_path(legacy_prefix, key_pattern=get_export_key_pattern(legacy_prefix))
        return key or self.version_export_path

    def __legacy_head_export_path(self):
        last_update = self.last_child_update.strftime('%Y-%m-%d_%H%M%S')
        return self.get_legacy_version_export_path(suffix=f"{last_update}.zip")

    def get_export_download_name(self, export_path):
        """
        Name a client saves the export under, set on the signed URL:
        [owner-type]_[owner]_[repo-type]_[repo]_[repo-version]_[expansion]_[date].zip
        date (UTC) is a released version's release time (get_released_at), else when the export was written to
        storage; never the content's last change the key carries. It's left out when neither can be read: a migrated
        key's write time is the copy's, so a release is never dated by it. A key without a timestamp right after this
        version's prefix isn't this version's export: it gets no name (None), and the download keeps its storage name.
        Characters that aren't safe in a filename become '-'.
        """
        # current (2026-09-30_123456) or legacy (20260930123456) key timestamp
        is_own_key = re.fullmatch(
            re.escape(self.get_version_export_path(suffix=None)) + EXPORT_KEY_TIMESTAMP_PATTERN, export_path
        ) or re.fullmatch(
            re.escape(self.get_legacy_version_export_path(suffix=None)) + EXPORT_KEY_TIMESTAMP_PATTERN, export_path)
        if not is_own_key:
            return None

        parts = (get(self, 'expansion_uri') or self.uri).strip('/').split('/')
        # the uri percent-encodes the version, HEAD's uri has none and an expansion uri follows it with 'expansions',
        # so the version comes from the model
        parts[4:6] = [self.version]
        if self.released and not self.is_head:
            dated_at = self.get_released_at()
        else:
            dated_at = get_export_service().last_modified(export_path)
        if dated_at:
            if timezone.is_aware(dated_at):
                dated_at = dated_at.astimezone(dt_timezone.utc)
            parts.append(dated_at.strftime('%Y-%m-%d_%H%M%S'))
        return '_'.join(re.sub(r'[^A-Za-z0-9._@-]+', '-', part) for part in parts) + '.zip'

    def get_released_at(self):
        """
        When this version was last released: its latest Released event, else its Created event if it was created
        released (only sources record one). None when neither was recorded. revision_date can't serve: a new version
        takes HEAD's. A Created event timed exactly at created_at is seed_events' backfill, whose snapshot is from
        the deploy, not the creation, so only a later one counts.
        """
        from core.events.models import Event
        events = Event.objects.filter(
            referenced_object_url=self.uri, created_at__gte=self.created_at).order_by('-created_at')
        return events.filter(event_type=Event.RELEASED).values_list('created_at', flat=True).first() or events.filter(
            event_type=Event.CREATED, created_at__gt=self.created_at, _referenced_object__released=True
        ).values_list('created_at', flat=True).first()

    def has_export(self):
        service = get_export_service()
        if self.is_head:
            return service.exists(self.version_export_path) or (
                service.exists(self.__legacy_head_export_path()) and self.owns_legacy_export_path())
        prefix = self.get_version_export_path(suffix=None)
        if service.has_path(prefix, key_pattern=get_export_key_pattern(prefix)):
            return True
        legacy_prefix = self.get_legacy_version_export_path(suffix=None)
        return service.has_path(
            legacy_prefix, key_pattern=get_export_key_pattern(legacy_prefix)) and self.owns_legacy_export_path()

    def can_view_all_content(self, user):
        if get(user, 'is_anonymous'):
            return False
        return bool(get(user, 'is_staff') or self.is_publicly_viewable or (user and (self.user_id == user.id or (
            self.organization_id and self.organization.members.filter(id=user.id).exists()))))

    def can_be_viewed_by(self, viewer):
        """can_view_all_content for a user or an org (a collection's owner evaluating its references): an org views
        public versions and its own"""
        from core.orgs.models import Organization
        if isinstance(viewer, Organization):
            return self.is_publicly_viewable or self.organization_id == viewer.id
        return self.can_view_all_content(viewer)

    @classmethod
    def resolve_expression_to_version(cls, expression, namespace=None):
        """`namespace` is the namespace of an expression that doesn't name its own (a dict without the key, or a url)"""
        url = expression
        version = None
        instance = None
        resolved_registry_entry = None
        if isinstance(expression, dict) and get(expression, 'url'):
            url = expression['url']
            namespace = expression.get('namespace', namespace)
            version = expression.get('version', None)
        if url:
            instance, resolved_registry_entry = cls.resolve_reference_expression(url, namespace, version)
        return instance, resolved_registry_entry

    @classmethod
    def resolve_reference_expression(cls, url, namespace=None, version=None, resolution=None):
        """
        resolves to repository version according to this process:

        1. If canonical URL provided:
            - Owner's URL Registry: If namespace is set in the request (and not global) and an owner-specific
            canonical URL registry is defined for the namespace, attempt to resolve with the
            namespace-specific canonical URL registry:
                -- If the canonical URL is defined in the owner's registry, return the matching repo/repo version
                from the namespace specified in the registry entry or return 404 not found
                -- If no matching entry in the registry, then continue
            - Repos in the namespace: If namespace is set in the request (and not global), attempt to resolve the
             canonical URL with the repos defined in the namespace:
                -- If the canonical URL matches a repo/repo version in the namespace, then return the repo/repo version
                -- If unresolved, then continue
            - Global URL Registry: If namespace is undefined or explicitly set to global in the request, or if URL
             did not match an entry in the owner-specific registry and did not match a repo in the namespace, attempt
             to resolve the canonical URL with the Global Canonical URL Registry:
                -- If the canonical URL is defined in the global registry, return the matching repo/repo version from
                 the namespace specified in the registry entry or return 404 not found
                -- If no matching entry in the global registry, then return 404 not found (even if the canonical URL
                is defined somewhere else in OCL)
        2. Else if relative URL provided:
            - Return the repository directly using the relative URL, or return 404 if not found

        Resolving reads only: it never writes a registry entry. `resolution` (a ReferenceResolution, the default)
        decides which repository each step finds and the version the answer is.
        """
        resolution = resolution or ReferenceResolution()

        resolution_url, version, is_canonical = cls.__get_resolution_url(url, version)
        # a url naming no version as written, or one given apart with a NUL, which no version holds: none is so named
        if is_unreadable_canonical(url) or '\x00' in decode_string(version or ''):
            return cls.resolve_repo(None, version, is_canonical, resolution_url, resolution), None
        instance = None
        is_global_namespace = not namespace or namespace == '/'
        criteria = models.Q(is_active=True, retired=False)

        from core.url_registry.models import URLRegistry
        registry_entry = None
        if is_canonical:
            if Toggle.get(URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE):
                registry_entry = None
                if not is_global_namespace:
                    owner = SourceContainerMixin.get_object_from_namespace(namespace)
                    if owner:
                        registry_entry = owner.url_registry_entries.filter(is_active=True, url=resolution_url).first()
                        instance = resolution.entry_repository(registry_entry) if registry_entry else \
                            resolution.owner_repository(owner, resolution_url)

                if is_global_namespace or (not registry_entry and not instance):
                    registry_entry = URLRegistry.get_active_global_entries().filter(url=resolution_url).first()
                    if registry_entry:
                        instance = resolution.entry_repository(registry_entry)

                return cls.resolve_repo(instance, version, is_canonical, resolution_url, resolution), registry_entry

            criteria = resolution.canonical_criteria(criteria & models.Q(canonical_url=resolution_url))
            if namespace:
                criteria &= models.Q(models.Q(user__uri=namespace) | models.Q(organization__uri=namespace))
        else:
            uri = resolution_url if resolution_url.endswith('/') else resolution_url + '/'
            # a version named by its own URL (/orgs/O/sources/S/v1/, by position) still resolves once it's retired,
            # as url|version does
            names_version = uri.strip('/').count('/') == 4
            criteria = models.Q(is_active=True, uri=uri) if names_version else criteria & models.Q(uri=uri)

        return cls.resolve_repo(
            resolution.repository(criteria), version, is_canonical, resolution_url, resolution), registry_entry

    @classmethod
    def resolve_repo(  # pylint: disable=too-many-arguments
            cls, instance, version, is_canonical, resolution_url, resolution=None):
        resolution = resolution or ReferenceResolution()
        instance = (resolution.version(instance, version) if instance else None) or resolution.unresolved()

        instance.is_fqdn = is_canonical
        instance.resolution_url = resolution_url
        if is_canonical and instance.id and not instance.canonical_url:
            instance.canonical_url = resolution_url
        return instance

    @staticmethod
    def __get_resolution_url(url, version):
        lookup_url, extracted_version = canonical_url_to_url_and_version(url)
        version = version or extracted_version
        lookup_url = lookup_url.split('?')[0]
        is_canonical = is_canonical_uri(lookup_url) or is_canonical_uri(url)
        resolution_url = lookup_url if is_canonical else to_parent_uri(lookup_url)
        return resolution_url, version, is_canonical

    def clean(self):
        if not self.custom_validation_schema:
            self.custom_validation_schema = DEFAULT_VALIDATION_SCHEMA

        super().clean()

        if self.released and not self.revision_date:
            self.revision_date = timezone.now()

        if self.is_head:  # only a version is verified: HEAD never keeps a verification record
            self.verification = None

    @property
    def map_types_count(self):
        return self.get_active_mappings().aggregate(count=Count('map_type', distinct=True))['count']

    @property
    def concept_class_count(self):
        return self.get_active_concepts().aggregate(count=Count('concept_class', distinct=True))['count']

    @property
    def datatype_count(self):
        return self.get_active_concepts().aggregate(count=Count('datatype', distinct=True))['count']

    @property
    def retired_concepts_count(self):
        return self.get_concepts_queryset().filter(retired=True).count()

    @property
    def retired_mappings_count(self):
        return self.get_mappings_queryset().filter(retired=True).count()

    has_partial_facets = False  # whether a facets search of this object was answered without all of its index
    CONCEPT_BREAKDOWN_FACETS = ('conceptClass', 'datatype', 'locale', 'nameTypes', 'updatedBy')
    MAPPING_BREAKDOWN_FACETS = ('mapType', 'updatedBy')

    @property
    def concepts_distribution(self):
        return {'active': self.active_concepts, **self.get_concepts_breakdown()}

    @property
    def mappings_distribution(self):
        return {'active': self.active_mappings, **self.get_mappings_breakdown()}

    def get_concepts_breakdown(self):
        facets = self.get_concept_facets(only=self.CONCEPT_BREAKDOWN_FACETS)
        return {
            'retired': self.retired_concepts_count,
            'concept_class': self._to_clean_facets(facets.conceptClass or []),
            'datatype': self._to_clean_facets(facets.datatype or []),
            'locale': self._to_clean_facets(facets.locale or []),
            'name_type': self._to_clean_facets(facets.nameTypes or []),
            'contributors': self._to_clean_facets(facets.updatedBy or [])
        }

    def get_mappings_breakdown(self):
        facets = self.get_mapping_facets(only=self.MAPPING_BREAKDOWN_FACETS)
        return {
            'retired': self.retired_mappings_count,
            'map_type': self._to_clean_facets(facets.mapType or []),
            'contributors': self._to_clean_facets(facets.updatedBy or [])
        }

    def get_concepts_extras_distribution(self):
        return self.get_distinct_extras_keys(self.get_concepts_queryset(), 'concepts')

    @staticmethod
    def get_distinct_extras_keys(queryset, resource):
        return set(queryset.exclude(retired=True).extra(
            select={'key': f"jsonb_object_keys({resource}.extras)"}).values_list('key', flat=True))

    def get_name_locales_queryset(self):
        from core.concepts.models import ConceptName
        return ConceptName.objects.filter(concept__in=self.get_active_concepts(), retired=False)

    @property
    def concept_names_distribution(self):
        locales = self.get_name_locales_queryset()
        locales_total = locales.distinct('locale').count()
        names_total = locales.distinct('type').count()
        return {'locales': locales_total, 'names': names_total}

    def get_name_locale_distribution(self):
        return self._get_distribution(self.get_name_locales_queryset(), 'locale')

    def get_name_type_distribution(self):
        return self._get_distribution(self.get_name_locales_queryset(), 'type')

    def get_concept_class_distribution(self):
        return self._get_distribution(self.get_active_concepts(), 'concept_class')

    def get_datatype_distribution(self):
        return self._get_distribution(self.get_active_concepts(), 'datatype')

    def get_map_type_distribution(self):
        return self._get_distribution(self.get_active_mappings(), 'map_type')

    @staticmethod
    def _get_distribution(queryset, field):
        return list(queryset.values(field).annotate(count=Count('id')).values(field, 'count').order_by('-count'))

    def get_concept_facets(self, filters=None, only=None):
        from core.concepts.search import ConceptFacetedSearch
        return self._get_resource_facets(ConceptFacetedSearch, filters, parent=None if only else self, only=only)

    def get_mapping_facets(self, filters=None, only=None):
        from core.mappings.search import MappingFacetedSearch
        return self._get_resource_facets(MappingFacetedSearch, filters, only=only)

    def _get_resource_facets(self, facet_class, filters=None, **kwargs):
        search = facet_class(query='', filters=self._get_resource_facet_filters(filters), **kwargs)
        search.params(request_timeout=ES_REQUEST_TIMEOUT)
        try:
            response = search.execute()
        except TransportError as ex:  # pragma: no cover
            ERRBIT_LOGGER.log(ex)
            raise Http400(detail=get(ex, 'info') or get(ex, 'error') or str(ex)) from ex

        if not response.success():
            self.has_partial_facets = True
        return response.facets

    def _to_clean_facets(self, facets, remove_self=False):
        _facets = []
        for facet in facets:
            _facet = facet[:2]
            if remove_self:
                if facet[0] != self.mnemonic:
                    _facets.append(_facet)
            else:
                _facets.append(_facet)
        return _facets

    def get_changelog_task_by_name(self, name):
        from core.tasks.models import Task
        if not name:
            return None
        prev_version = self.prev_version
        if not prev_version:
            return None
        return Task.find(
            name__iendswith=name, args__0=prev_version.uri, args__1=self.uri)

    @property
    def states(self):
        return self.get_tasks_info('state')

    @property
    def tasks(self):
        return self.get_tasks_info('id')

    def get_tasks_info(self, attribute=None):
        from core.tasks.serializers import TaskListSerializer
        tasks = self.get_tasks()

        result = {}
        for task_name, task in tasks.items():
            if task:
                result[task_name] = (get(task, attribute) or None) if attribute else TaskListSerializer(task).data

        return result

    def get_tasks(self):
        seed_task = self.get_seed_new_version_task()
        index_concepts_task = self.get_index_concepts_task()
        index_mappings_task = self.get_index_mappings_task()
        export_task = self.get_export_task()
        changelog_task = self.get_changelog_task() if hasattr(self, 'get_changelog_task') else None

        return {
            'seeded_concepts': seed_task,
            'seeded_mappings': seed_task,
            'indexed_concepts': index_concepts_task,
            'indexed_mappings': index_mappings_task,
            'exported': export_task,
            'changelog': changelog_task,
        }

    def upload_external_export(self, key, file, user, description=None):
        from core.repos.models import RepoExternalExport
        return RepoExternalExport.upsert(self, key, file, user, description)


def on_commit_reaching_write(instance, send):
    """
    Calls `send` once the transaction commits, at once under autocommit, where its error reaches the write. In a
    transaction it's robust, so later callbacks (a version's seed task) still run. In persist_changes' own transaction,
    the error is kept on the instance for persist_changes to raise once committed, as the write's.
    """
    reaches_write = getattr(instance, '_index_enqueue_reaches_write', False)

    def call():
        try:
            send()
        except Exception as ex:  # pylint: disable=broad-exception-caught
            if not reaches_write:
                raise
            if not getattr(instance, '_index_enqueue_error', None):
                instance._index_enqueue_error = ex  # pylint: disable=protected-access

    connection = transaction.get_connection(using=instance._state.db)  # pylint: disable=protected-access
    connection.on_commit(call, robust=connection.in_atomic_block)


class SearchDocumentDelete(models.Model):
    """
    A deleted row whose search documents are still to be deleted. Written in the delete's own transaction, so a
    committed delete can't lose its documents' cleanup, even if its process ends right after, and a rolled back one
    leaves none. drain() deletes the documents and then the rows: queued once the delete commits, and every few
    minutes by beat for what that missed. A row ES fails stays, counted in attempts, for the next drain.
    One commit hook a transaction, not one a row: Django pops its hooks from the front of a list.
    """
    class Meta:
        db_table = 'search_document_deletes'

    id = models.BigAutoField(primary_key=True)
    app_label = models.CharField(max_length=100)
    model_name = models.CharField(max_length=100)
    resource_id = models.BigIntegerField()
    attempts = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    CHUNK_SIZE = 1000
    MAX_REPORTED_IDS = 20
    _local = threading.local()

    @classmethod
    def get_queued_hooks(cls):
        """{database: the commit hook list a drain is queued from}; Django swaps it on commit and rollback"""
        if not hasattr(cls._local, 'hooks'):
            cls._local.hooks = {}
        return cls._local.hooks

    @classmethod
    def add(cls, instance):
        using = instance._state.db or 'default'  # pylint: disable=protected-access
        meta = instance._meta  # pylint: disable=protected-access
        cls.objects.using(using).create(app_label=meta.app_label, model_name=meta.model_name, resource_id=instance.pk)
        connection = transaction.get_connection(using)
        hooks = cls.get_queued_hooks()
        if hooks.get(using) is not connection.run_on_commit:
            hooks[using] = connection.run_on_commit
            connection.on_commit(lambda: cls.queue_drain(using), robust=True)

    @classmethod
    def queue_drain(cls, using):
        from core.common.tasks import delete_search_documents
        cls.get_queued_hooks().pop(using, None)
        try:
            delete_search_documents.apply_async(queue='indexing')
        except Exception as ex:  # pylint: disable=broad-except
            logger.warning('Could not queue the search document deletes, beat drains them: %s', ex)

    @classmethod
    def drain(cls):
        """
        Every pending row, CHUNK_SIZE at a time, each chunk in a transaction that skips rows another drain holds. Rows
        whose documents are gone (or ES never had) are deleted; the rest count an attempt and go to Errbit. A failure of
        one model or index fails its rows only, so later ones still drain; ES unreachable or rejecting requests ends the
        run. Returns {'deleted': n, 'failed': n}.
        """
        summary = {'deleted': 0, 'failed': 0}
        last_id = 0
        while True:
            with transaction.atomic():
                rows = list(cls.objects.select_for_update(skip_locked=True).filter(
                    id__gt=last_id).order_by('id')[:cls.CHUNK_SIZE])
                if not rows:
                    return summary
                last_id = rows[-1].id
                unavailable = None
                try:
                    failed, errors = cls.delete_documents(rows)
                except Exception as ex:  # pylint: disable=broad-except
                    failed, errors, unavailable = rows, [ex], ex
                failed_ids = {row.id for row in failed}
                cls.objects.filter(id__in=[row.id for row in rows if row.id not in failed_ids]).delete()
                if failed:
                    cls.objects.filter(id__in=failed_ids).update(attempts=F('attempts') + 1)
                    cls.report(failed, errors)
            summary['deleted'] += len(rows) - len(failed)
            summary['failed'] += len(failed)
            if unavailable:
                return summary

    @classmethod
    def delete_documents(cls, rows):
        """
        Deletes these rows' documents. Returns the rows ES failed for, but not one whose document it didn't have, and
        the errors that failed a model's rows as a whole. Raises what shows ES can't take requests now
        (is_es_unavailable), which no later row would get past either.
        """
        from django.apps import apps
        by_model = {}
        for row in rows:
            by_model.setdefault((row.app_label, row.model_name), {})[row.resource_id] = row
        failed, errors = [], []
        for (app_label, model_name), model_rows in by_model.items():
            try:
                failed_ids = set()
                for document in registry.get_documents([apps.get_model(app_label, model_name)]):
                    if not document.django.ignore_signals:
                        failed_ids |= cls.delete_from(document, sorted(model_rows))
            except Exception as ex:  # pylint: disable=broad-except
                if cls.is_es_unavailable(ex):
                    raise
                failed_ids = set(model_rows)
                errors.append(ex)
            failed += [model_rows[_id] for _id in sorted(failed_ids) if _id in model_rows]
        return failed, errors

    @staticmethod
    def is_es_unavailable(ex):
        """ES unreachable, or rejecting requests for now (overloaded, read-only)"""
        return isinstance(ex, (TransportError, ConnectionError)) or BatchIndexRun.is_rejected(ex)

    @staticmethod
    def delete_from(document, ids):
        """Deletes these documents from its index. Returns the ids ES failed to delete, not one it didn't have"""
        doc = document()
        index_name = doc._index._name  # pylint: disable=protected-access
        try:
            BatchIndexRun.bulk(
                doc, ({'_op_type': 'delete', '_index': index_name, '_id': _id} for _id in ids), parallel=False,
                refresh=doc.django.auto_refresh)
        except BulkIndexError as ex:
            failed = set()
            for error in ex.errors:
                details = BatchIndexRun.get_error_details(error)
                if details['status'] == 404:
                    continue
                if details['id'] is None:  # can't tell which: every one counts
                    return set(ids)
                failed.add(int(details['id']))
            return failed
        return set()

    @classmethod
    def report(cls, rows, errors=()):
        ids = [f'{row.app_label}.{row.model_name}:{row.resource_id}' for row in rows[:cls.MAX_REPORTED_IDS]]
        message = (f'Search documents of {len(rows)} deleted row(s) could not be deleted, after up to '
                   f'{max(row.attempts for row in rows) + 1} attempt(s), first {len(ids)}: {ids}')
        if errors:
            message += ': ' + '; '.join(BatchIndexRun.describe(error) for error in errors[:3])
        logger.error(message)
        ERRBIT_LOGGER.log(BatchIndexingError(message))


class CelerySignalProcessor(RealTimeSignalProcessor):
    """Indexes what's saved, and what an m2m change touches, once committed: a rollback sends nothing, and the task
    reads the rows as committed. A send the broker refuses is recorded as a failed Task (Task.send_index). Not while
    side effects are refused (core.side_effects): what a request-time evaluation saves is rolled back, so it's
    skipped quietly, not refused row by row"""
    def handle_save(self, sender, instance, **kwargs):
        if is_refusing():
            return
        if settings.ES_SYNC and instance.__class__ in registry.get_models() and instance.should_index:
            if get(settings, 'TEST_MODE', False):
                handle_save(instance.app_name, instance.model_name, instance.id)
            else:
                from core.tasks.models import Task
                args = (instance.app_name, instance.model_name, instance.id)  # once committed: the row as saved
                on_commit_reaching_write(instance, lambda: Task.send_index(handle_save, args))

    def handle_m2m_changed(self, sender, instance, action, **kwargs):
        if is_refusing():
            return
        if settings.ES_SYNC and instance.__class__ in registry.get_models() and instance.should_index:
            if get(settings, 'TEST_MODE', False):
                handle_m2m_changed(instance.app_name, instance.model_name, instance.id, action)
            else:
                from core.tasks.models import Task
                args = (instance.app_name, instance.model_name, instance.id, action)
                on_commit_reaching_write(instance, lambda: Task.send_index(handle_m2m_changed, args))

    def handle_delete(self, sender, instance, **kwargs):
        """Deletes the row's documents once the delete commits (SearchDocumentDelete), not at once inside it"""
        if is_refusing() or instance.__class__ not in registry.get_models() or not DEDConfig.autosync_enabled():
            return
        if get(settings, 'TEST_MODE', False):
            super().handle_delete(sender, instance, **kwargs)
        else:
            SearchDocumentDelete.add(instance)
