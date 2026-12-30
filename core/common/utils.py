# pylint: disable=cyclic-import # only occurring in dev env
import csv
import hashlib
import json
import mimetypes
import os
import random
import re
import shutil
import tempfile
import time
import uuid
import zipfile
from collections.abc import MutableMapping  # pylint: disable=no-name-in-module,deprecated-class
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import NamedTuple, Optional
from threading import local
from urllib import parse

import requests
from celery_once import AlreadyQueued, QueueOnce
from dateutil import parser
from django.conf import settings
from django.db import transaction
from django.urls import NoReverseMatch, reverse, get_resolver
from django.utils import timezone
from djqscsv import csv_file_for
from pydash import flatten, compact, get
from requests import ConnectTimeout
from requests.auth import HTTPBasicAuth
from rest_framework.utils import encoders

from core.common.constants import UPDATED_SINCE_PARAM, BULK_IMPORT_QUEUES_COUNT, CURRENT_USER, REQUEST_URL, \
    TEMP_PREFIX, HEAD, EXPORT_TIME_EXTRA, RETIRED_ACCESS_TYPE_EDIT, ACCESS_TYPE_VIEW, LIST_DEFAULT_LIMIT, \
    WILDCARDS, SEMVER, DATE, INTEGER
from core.settings import EXPORT_SERVICE


def cd_temp():
    cwd = os.getcwd()
    tmpdir = tempfile.mkdtemp()
    os.chdir(tmpdir)
    return cwd


def csv_cell(value, serializer=None):
    if value is None:
        return ''
    if serializer:
        return serializer(value)
    return value.isoformat() if isinstance(value, datetime) else value


def write_rows_to_csv(rows, headers, filename=None, field_serializer_map=None):
    """Writes dict rows under `headers` to a CSV file in the current directory, with a BOM for Excel."""
    field_serializer_map = field_serializer_map or {}
    filename = filename or 'export'
    if not filename.endswith('.csv'):
        filename += '.csv'
    with open(filename, 'w', encoding='utf-8', newline='') as csv_file:
        csv_file.write('\ufeff')
        writer = csv.DictWriter(csv_file, headers)
        writer.writeheader()
        writer.writerows(
            {key: csv_cell(value, field_serializer_map.get(key)) for key, value in row.items()} for row in rows)
    return csv_file


def write_csv_to_s3(data, requester, headers=None, **kwargs):
    """
    Uploads `data` as a zipped CSV to the requester's own downloads folder and returns its URL. `data` is a values
    queryset, or dict rows when `headers` is given. The temp files are removed even when the upload raises.
    """
    cwd = cd_temp()
    tmp_dir_path = os.getcwd()
    try:
        if headers is None:
            csv_file = csv_file_for(data, **kwargs)
            csv_file.close()
        else:
            csv_file = write_rows_to_csv(data, headers, kwargs.get('filename'), kwargs.get('field_serializer_map'))
        zip_file_name = csv_file.name + '.zip'
        with zipfile.ZipFile(zip_file_name, 'w', zipfile.ZIP_DEFLATED) as zip_file:
            zip_file.write(csv_file.name)

        key = f'downloads/reader/{requester}/' + zip_file.filename
        get_export_service().upload_file(
            key=key, file_path=os.path.abspath(zip_file.filename), binary=True,
            metadata={'ContentType': 'application/zip'}, headers={'content-type': 'application/zip'}
        )
    finally:
        os.chdir(cwd)  # an upload that raises must not leave the process inside the temp directory
        shutil.rmtree(tmp_dir_path, ignore_errors=True)
    return get_export_service().url_for(key)


def compact_dict_by_values(_dict):
    copied_dict = _dict.copy()
    for key, value in copied_dict.copy().items():
        if not value:
            copied_dict.pop(key)

    return copied_dict


def reverse_resource(resource, viewname, args=None, kwargs=None, **extra):
    """
    Generate the URL for the view specified as viewname of the object specified as resource.
    """
    kwargs = kwargs or {}
    parent = resource
    while parent is not None:
        if not hasattr(parent, 'get_url_kwarg'):
            return NoReverseMatch(f'Cannot get URL kwarg for {resource}')  # pragma: no cover

        if parent.is_versioned and not parent.is_head:
            from core.collections.models import Collection
            from core.sources.models import Source
            if isinstance(parent, (Source, Collection)):
                head = parent.get_latest_version()
            else:
                head = parent.head

            if head:
                kwargs.update({head.get_url_kwarg(): head.mnemonic})

            version = parent.version if is_url_encoded_string(
                parent.version) else encode_string(parent.version, safe=' ')

            kwargs.update({parent.get_url_kwarg(): version})
            parent_resource_url_kwarg = parent.get_resource_url_kwarg()
            if parent_resource_url_kwarg not in kwargs:
                kwargs.update({parent_resource_url_kwarg: parent.mnemonic})
        else:
            kwargs.update({parent.get_url_kwarg(): parent.mnemonic})
        parent = parent.parent if hasattr(parent, 'parent') else None
        allowed_kwargs = get_kwargs_for_view(viewname)
        for key in kwargs.copy():
            if key not in allowed_kwargs:
                kwargs.pop(key)

    return reverse(viewname=viewname, args=args, kwargs=kwargs, **extra)


def reverse_resource_version(resource, viewname, args=None, kwargs=None, **extra):
    """
    Generate the URL for the view specified as viewname of the object that is
    versioned by the object specified as resource.
    Assumes that resource extends ResourceVersionMixin, and therefore has a versioned_object attribute.
    """
    from core.collections.models import Collection
    from core.sources.models import Source
    if isinstance(resource, (Source, Collection)):
        head = resource.get_latest_version()
    else:
        head = resource.head

    kwargs = kwargs or {}
    if head:
        kwargs.update({head.get_url_kwarg(): head.mnemonic})
    version = resource.version if is_url_encoded_string(resource.version) else encode_string(resource.version, safe=' ')
    kwargs.update({resource.get_url_kwarg(): version})
    resource_url_kwarg = resource.get_resource_url_kwarg()

    if resource_url_kwarg not in kwargs:
        kwargs[resource_url_kwarg] = resource.mnemonic

    return reverse_resource(resource, viewname, args, kwargs, **extra)


def get_kwargs_for_view(view_name):
    resolver = get_resolver()
    patterns = resolver.reverse_dict.getlist(view_name)
    return list(set(flatten([p[0][0][1] for p in patterns])))


def parse_updated_since_param(params):
    return from_string_to_date(params.get(UPDATED_SINCE_PARAM))


def from_string_to_date(date_string):  # pylint: disable=inconsistent-return-statements
    if not isinstance(date_string, str):
        return date_string
    if date_string:
        try:
            return parser.parse(date_string)
        except ValueError:
            pass
        return None


def parse_boolean_query_param(request, param, default=None):
    val = request.query_params.get(param, default)
    if val is None:
        return None
    for boolean in [True, False]:
        if str(boolean).lower() == val.lower():
            return boolean
    return None  # pragma: no cover


def get_query_params_from_url_string(url):
    try:
        return dict(parse.parse_qsl(parse.urlsplit(url).query))
    except:  # pylint: disable=bare-except  # pragma: no cover
        return {}


def get_class(kls):
    parts = kls.split('.')
    module = ".".join(parts[:-1])
    _module = __import__(module)
    for comp in parts[1:]:
        _module = getattr(_module, comp)
    return _module


EXPORT_BATCH_SIZE = 1000


class HeadExportSnapshot(NamedTuple):
    """What a HEAD export lists, as of one point in time (take_head_export_snapshot). Ids in export order (-id)."""
    concept_ids: list
    mapping_ids: list
    reference_ids: list
    prev_version_uris: Optional[dict]
    last_child_update: datetime


@contextmanager
def one_snapshot():
    """
    A read-only transaction whose queries all see the database as it was at its first one (REPEATABLE READ). Inside a
    transaction that's already open (as in tests) its queries run in that one.
    """
    connection = transaction.get_connection()
    outermost = not connection.in_atomic_block
    with transaction.atomic():
        if outermost:
            with connection.cursor() as cursor:
                cursor.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
        yield


def take_head_export_snapshot(version, concept_ids, mapping_ids, filters):
    """
    The members of a HEAD version (a source's active latest versions, from its member ids; a collection's expansion
    members and references) and their previous versions' uris (a source's), all as of one point in time, in a short
    transaction. The export then reads their rows at its own pace while the repo is edited. Members, and their previous
    versions, are looked up a page at a time, as the export's pages read them, so no query here can become a scan of
    the concept or mapping table. The version's last child update is read just before, so the export's key is never
    newer than its content: an edit in between makes the export look stale, not current.
    """
    from core.concepts.models import Concept
    from core.mappings.models import Mapping
    is_source = version.resource_type == 'Source'
    last_child_update = version.last_child_update

    def members(model, ids):
        """
        (id, versioned_object_id) of each member, in export order. A source lists one version of each: if earlier
        concurrent edits left two flagged latest, the newest, as repair_duplicate_latest_versions keeps. A row
        without a versioned object is listed as it is.
        """
        rows = []
        for batch in chunks(list(ids), EXPORT_BATCH_SIZE):
            rows += model.objects.filter(id__in=batch, **filters).values_list('id', 'versioned_object_id')
        if is_source:
            rows = list({
                (versioned_object_id or f'row {row_id}'): (row_id, versioned_object_id)
                for row_id, versioned_object_id in sorted(rows)
            }.values())
        return sorted(rows, reverse=True)

    with one_snapshot():
        concepts = members(Concept, concept_ids)
        mappings = members(Mapping, mapping_ids)
        reference_ids = [] if is_source else list(version.references.order_by('-id').values_list('id', flat=True))
        prev_version_uris = None
        if is_source:
            prev_version_uris = {}
            for batch in chunks([versioned_object_id for _, versioned_object_id in concepts], EXPORT_BATCH_SIZE):
                prev_version_uris.update(Concept.objects.filter(
                    versioned_object_id__in=batch, is_active=True, is_latest_version=False,
                ).order_by('versioned_object_id', '-created_at').distinct(
                    'versioned_object_id'
                ).values_list('versioned_object_id', 'uri'))
    return HeadExportSnapshot(
        [concept_id for concept_id, _ in concepts], [mapping_id for mapping_id, _ in mappings], reference_ids,
        prev_version_uris, last_child_update)


def offset_id_batches(queryset, id_field, batch_size):
    """A released version's member ids, a page at a time by offset: its membership doesn't change during an export"""
    start = 0
    while True:
        batch_ids = list(
            queryset.order_by(f'-{id_field}')[start:start + batch_size].values_list(id_field, flat=True))
        if not batch_ids:
            return
        yield batch_ids
        start += batch_size


def write_export_file(
        version, resource_type, resource_serializer_type, logger, start_time
):
    """
    Builds the export zip of a version in a temp directory and uploads it. The working directory is restored and
    the temp files are removed even when serializing or uploading raises, so a failed export leaves no state behind.
    One that a release or un-release made out of date while it was written is deleted, and written once more from the
    version as it is then: a new export can't be queued while this one runs. Not when the version is gone by then, or
    its default expansion's build failed.
    """
    for attempt in range(2):
        cwd = cd_temp()
        tmp_dir_path = os.getcwd()
        logger.info(f'Writing export file to tmp directory: {cwd}')
        try:
            written = _write_export_file(version, resource_type, resource_serializer_type, logger, start_time)
        finally:
            os.chdir(cwd)
            if not get(settings, 'TEST_MODE', False):
                logger.info(f'Removing tmp {tmp_dir_path}.')
                shutil.rmtree(tmp_dir_path, ignore_errors=True)
        if written or attempt:
            return
        # read again whole, its key too: the change may also have given it another default expansion, to wait for
        version = type(version).objects.filter(id=version.id).first()
        if version and not version.wait_until_exportable():
            logger.info('Its default expansion failed to build, so it is not written again.')
            return
        if not (version and type(version).objects.filter(id=version.id).exists()):  # also once the wait ends
            logger.info('Its version was deleted meanwhile, so it is not written again.')
            return


def _write_export_file(
        version, resource_type, resource_serializer_type, logger, start_time
):  # pylint: disable=too-many-statements,too-many-locals,too-many-branches
    """
    A HEAD export lists its version as it was at a snapshot taken when it starts (take_head_export_snapshot), however
    the repo is edited while it runs, and its key names that point in time. A released version's export pages its
    members by offset.
    """
    from core.concepts.models import Concept
    from core.mappings.models import Mapping

    logger.info(f'Found {resource_type} version {version.version}.  Looking up resource...')
    logger.info(f'Found {resource_type} {version.mnemonic}.  Serializing attributes...')

    resource_serializer = get_class(resource_serializer_type)(version)
    data = resource_serializer.data
    exported_as_released = bool(data.get('released'))
    resource_string = json.dumps(data, cls=encoders.JSONEncoder)
    logger.info('Done serializing attributes.')

    batch_size = EXPORT_BATCH_SIZE
    is_collection = resource_type == 'collection'

    concepts_qs = Concept.objects.none()
    mappings_qs = Mapping.objects.none()

    if is_collection:
        if version.expansion_uri:
            expansion = version.expansion
            if expansion:
                concepts_qs = Concept.expansion_set.through.objects.filter(expansion_id=version.expansion.id)
                mappings_qs = Mapping.expansion_set.through.objects.filter(expansion_id=version.expansion.id)
    else:
        concepts_qs = Concept.sources.through.objects.filter(source_id=version.id)
        mappings_qs = Mapping.sources.through.objects.filter(source_id=version.id)

    concept_id_field = 'concept_id' if hasattr(concepts_qs.model, 'concept_id') else 'id'
    mapping_id_field = 'mapping_id' if hasattr(mappings_qs.model, 'mapping_id') else 'id'

    filters = {}

    if not is_collection:
        filters['is_active'] = True
        if version.is_head:
            filters['is_latest_version'] = True

    snapshot = take_head_export_snapshot(
        version, concepts_qs.values_list(concept_id_field, flat=True),
        mappings_qs.values_list(mapping_id_field, flat=True), filters
    ) if version.is_head else None
    if snapshot is not None:
        # the snapshot settled which rows are listed: a row of it that's been edited since is still listed as it was
        row_filters = {}
        concept_batches = chunks(snapshot.concept_ids, batch_size)
        mapping_batches = chunks(snapshot.mapping_ids, batch_size)
        all_prev_version_uris = snapshot.prev_version_uris
    else:
        row_filters = filters
        concept_batches = offset_id_batches(concepts_qs, concept_id_field, batch_size)
        mapping_batches = offset_id_batches(mappings_qs, mapping_id_field, batch_size)
        all_prev_version_uris = None
    # every row of a source HEAD's snapshot was its latest version then
    as_latest_version = snapshot is not None and not is_collection

    with open('export.json', 'w') as out:
        out.write(f'{resource_string[:-1]}, "concepts": [')

        concept_serializer_class = get_class('core.concepts.serializers.ConceptVersionExportSerializer')
        is_source_version = not is_collection and not version.is_head  # lists only the version's own hierarchy
        hierarchy = ['parent_concepts'] if is_source_version else [
            'parent_concepts', 'child_concepts',
            'versioned_object__parent_concepts', 'versioned_object__child_concepts']
        written_concepts = False
        private_names = {}  # {row id: hash of the name written} of private concepts, for the mappings that link them
        start = 0
        for batch_ids in concept_batches:
            logger.info(f'Serializing concepts {start + 1:d} - {start + len(batch_ids):d}...')
            queryset = Concept.objects.filter(
                id__in=batch_ids).filter(**row_filters).select_related(
                'parent', 'parent__organization', 'parent__user', 'created_by', 'updated_by', 'versioned_object'
            ).prefetch_related(
                'names', 'descriptions', *hierarchy
            ).order_by('-id')
            concept_versions = list(queryset)
            if concept_versions:
                if as_latest_version:
                    for concept_version in concept_versions:
                        concept_version.is_latest_version = True
                if written_concepts:
                    out.write(', ')
                context = {'prev_version_uris': all_prev_version_uris}
                if is_source_version:
                    context['version_hierarchy'] = concept_serializer_class.get_version_hierarchy(
                        version, concept_versions)
                data = concept_serializer_class(concept_versions, many=True, context=context).data
                concept_string = json.dumps(data, cls=encoders.JSONEncoder)
                out.write(concept_string[1:-1])
                written_concepts = True
                private_names.update({
                    concept_version.id: hash(concept_version.display_name) for concept_version in concept_versions
                    if not concept_version.parent.is_publicly_viewable})
            start += batch_size

        if written_concepts:
            logger.info('Done serializing concepts.')

        if is_collection:
            references_qs = version.references

            out.write('], "references": [')
            reference_serializer_class = get_class(
                'core.collections.serializers.CollectionReferenceDetailSerializer')
            if snapshot is not None:
                reference_batches = chunks(snapshot.reference_ids, batch_size)
            else:
                reference_batches = offset_id_batches(references_qs, 'id', batch_size)
            written_references = False
            start = 0
            for batch_ids in reference_batches:
                logger.info(f'Serializing references {start + 1:d} - {start + len(batch_ids):d}...')
                references = list(references_qs.filter(id__in=batch_ids).order_by('-id'))
                if references:
                    if written_references:
                        out.write(', ')
                    reference_serializer = reference_serializer_class(references, many=True)
                    reference_string = json.dumps(reference_serializer.data, cls=encoders.JSONEncoder)
                    out.write(reference_string[1:-1])
                    written_references = True
                start += batch_size
            if written_references:
                logger.info('Done serializing references.')

        out.write('], "mappings": [')

        mapping_serializer_class = get_class('core.mappings.serializers.MappingVersionExportSerializer')
        written_mappings = False
        start = 0
        for batch_ids in mapping_batches:
            logger.info(f'Serializing mappings {start + 1:d} - {start + len(batch_ids):d}...')
            queryset = Mapping.objects.filter(
                id__in=batch_ids).filter(**row_filters).select_related(
                'parent', 'parent__organization', 'parent__user',
                'from_source', 'from_source__organization', 'from_source__user',
                'to_source', 'to_source__organization', 'to_source__user',
                'from_concept', 'from_concept__parent',
                'to_concept', 'to_concept__parent',
                'created_by', 'updated_by',
            ).prefetch_related('from_concept__names', 'to_concept__names').order_by('-id')
            mapping_versions = list(queryset)
            if mapping_versions:
                if as_latest_version:
                    for mapping_version in mapping_versions:
                        mapping_version.is_latest_version = True
                if written_mappings:
                    out.write(', ')
                Mapping.load_export_links(mapping_versions, private_names)
                data = mapping_serializer_class(mapping_versions, many=True).data
                mapping_string = json.dumps(data, cls=encoders.JSONEncoder)
                out.write(mapping_string[1:-1])
                written_mappings = True
            start += batch_size

        if written_mappings:
            logger.info('Done serializing mappings.')

        end_time = str(round((time.time() - start_time) + 2, 2))
        out.write('], "export_time": ' + json.dumps(f"{end_time}secs", cls=encoders.JSONEncoder) + '}')

    version.update_extras(EXPORT_TIME_EXTRA, end_time)

    with zipfile.ZipFile('export.zip', 'w', zipfile.ZIP_DEFLATED) as _zip:
        _zip.write('export.json')

    file_path = os.path.abspath('export.zip')
    logger.info(file_path)
    logger.info('Done compressing.  Uploading...')

    s3_key = version.get_version_export_path_at(snapshot.last_child_update) if snapshot is not None else \
        version.version_export_path
    export_service = get_export_service()
    if version.is_head:
        version.delete_export_keys()

    upload_status_code = export_service.upload_file(
        key=s3_key, file_path=file_path, binary=True, metadata={'ContentType': 'application/zip'},
        headers={'content-type': 'application/zip'}
    )
    logger.info(f'Upload response status: {str(upload_status_code)}')

    if version.delete_export_if_release_changed(exported_as_released):
        logger.info('Its version was released or un-released meanwhile, so it was deleted.')
        return False

    uploaded_path = export_service.url_for(s3_key)
    logger.info(f'Uploaded to {uploaded_path}.')
    return True


def get_api_base_url():
    return settings.API_BASE_URL


def to_snake_case(string):
    # from https://www.geeksforgeeks.org/python-program-to-convert-camel-case-string-to-snake-case/
    return ''.join(['_' + i.lower() if i.isupper() else i for i in string]).lstrip('_')


def to_camel_case(string):
    # from https://www.geeksforgeeks.org/python-convert-snake-case-string-to-camel-case/?ref=rp
    temp = string.split('_')
    return str(temp[0] + ''.join(ele.title() for ele in temp[1:]))


def flower_get(url, **kwargs):
    """
    Returns a flower response from the given endpoint url.
    :param url:
    :return:
    """
    return requests.get(
        f'http://{settings.FLOWER_HOST}:{settings.FLOWER_PORT}/{url}',
        auth=HTTPBasicAuth(settings.FLOWER_USER, settings.FLOWER_PASSWORD),
        **kwargs
    )


def es_get(url, **kwargs):
    """
    Returns an es response from the given endpoint url.
    :param url:
    :return:
    """
    auth = None
    if settings.ES_USER and settings.ES_PASSWORD:
        auth = HTTPBasicAuth(settings.ES_USER, settings.ES_PASSWORD)

    if settings.ES_HOSTS:
        for es_host in settings.ES_HOSTS.split(','):
            try:
                return requests.get(
                    f'{settings.ES_SCHEME}://{es_host}/{url}', auth=auth,
                    **kwargs
                )
            except ConnectTimeout:
                continue
    else:
        return requests.get(
            f'{settings.ES_SCHEME}://{settings.ES_HOST}:{settings.ES_PORT}/{url}', auth=auth,
            **kwargs
        )

    return None


def queue_bulk_import(  # pylint: disable=too-many-arguments,too-many-locals
        to_import, import_queue, username, update_if_exists, threads=None, inline=False, sub_task=False, index=None,
        isolated_version=False, file_name=None
):
    """
    Used to queue bulk imports. It assigns a bulk import task to a specified import queue or a random one.
    If requested by the root user, the bulk import goes to the priority queue.

    :param to_import:
    :param import_queue:
    :param username:
    :param update_if_exists:
    :param threads:
    :param inline:
    :param sub_task:
    :param index: inline imports only: whether to index the imported concepts and mappings when each part finishes
        (None: whether the import is small enough, see should_index_import)
    :param file_name: the name of the file it came from, for the list of imports
    :return: task
    """

    from core.common.tasks import bulk_import_parts_inline, bulk_import_parallel_inline, bulk_import_inline, bulk_import
    args = (to_import, username, update_if_exists)
    if inline:
        if sub_task:
            task_func = bulk_import_parts_inline
        elif threads:
            task_func = bulk_import_parallel_inline
            args = (to_import, username, update_if_exists, threads)
        else:
            # BulkImportInlineView reaches this with threads=None
            task_func = bulk_import_inline
        args = (*args, index, True) if isolated_version else (*args, index)
    else:
        task_func = bulk_import
    task = get_queue_task_names(import_queue, username, name=task_func.__name__, file_name=file_name)

    try:
        task_func.apply_async(args, task_id=task.id, queue=task.queue)
    except AlreadyQueued as ex:
        if task:
            task.delete()
        raise ex

    return task


def get_queue_task_names(import_queue, username, **kwargs):
    if username in ['root', 'ocladmin'] and import_queue != 'concurrent':
        queue_id = 'bulk_import_root'
    elif import_queue == 'concurrent':
        queue_id = import_queue
    elif import_queue:
        # assigning to one of 4 queues processed in order
        hash_value = hashlib.sha256((username + import_queue).encode()).hexdigest()
        queue_id = 'bulk_import_' + str(int(hash_value[:2], 16) % BULK_IMPORT_QUEUES_COUNT)
    else:
        # assigning randomly to one of 4 queues processed in order
        queue_id = 'bulk_import_' + str(random.randrange(0, BULK_IMPORT_QUEUES_COUNT))

    from core.tasks.models import Task
    return Task.new(queue=queue_id, username=username, import_queue=import_queue, **kwargs)


def to_database_upper(values):
    """Each value as PostgreSQL's UPPER gives it, which iexact compares by"""
    values = list(values)
    if not values:
        return {}
    with transaction.get_connection().cursor() as cursor:
        cursor.execute('SELECT value, UPPER(value) FROM unnest(%s::text[]) AS value', [values])
        return dict(cursor.fetchall())


def drop_version(expression):
    if not expression:
        return expression

    parts = expression.split('/')

    if len(parts) <= 4:
        return expression

    resource = parts[-4]
    name = parts[-3]
    version = parts[-2]
    if resource in ['concepts', 'mappings', 'sources', 'collections'] and name and version:
        return '/'.join(parts[:-2]) + '/'

    return expression


def is_versioned_uri(expression):
    return expression != drop_version(expression)


def to_parent_uri(expression):
    if not expression:
        return expression
    splitter = None
    if '/concepts/' in expression:
        splitter = '/concepts/'
    elif '/mappings/' in expression:
        splitter = '/mappings/'
    elif '/references/' in expression:
        splitter = '/references/'
    elif '/expansions/' in expression:
        splitter = '/expansions/'

    if splitter:
        return expression.split(splitter)[0] + '/'

    return expression


def to_owner_uri(expression):
    return '/' + '/'.join(compact(expression.split('/'))[:2]) + '/'


def to_parent_kwargs_from_uri(expression):
    if not expression:
        return {}
    # Parse positionally: /orgs|users / owner / repo_type / repo / version / ...
    parent_uri = to_parent_uri(expression)
    parts = parent_uri.strip('/').split('/')
    if len(parts) < 4:
        return {}
    version = parts[4] if len(parts) > 4 else HEAD
    return {
        'owner_type': 'Organization' if parts[0] == 'orgs' else 'User',
        'owner': parts[1],
        'repo_type': f"{parts[2][0].upper()}{parts[2][1:]}",
        'repo': parts[3],
        'version': version,
        'url': '/' + '/'.join(parts[:5]) + '/',
    }


def separate_version(expression):
    versionless_expression = drop_version(expression)
    if expression != versionless_expression:
        return expression.replace(versionless_expression, '').replace('/', ''), versionless_expression

    return None, expression


def canonical_url_to_url_and_version(canonical_url):
    return split_canonical(canonical_url)


def split_canonical(value):
    """
    A canonical reference's (url, version): it splits at the first |, so a second one stays in the version, and a url
    without one has None.
    """
    url, separator, version = value.partition('|')
    return url, version if separator else None


def is_unreadable_canonical(value, decodes_version=True):
    """Whether a url|version names no version as written: with more than one | (one in a version is written %7C), or a
    NUL character; for a reader that decodes the version as lookups do (decodes_version), one once it's decoded too"""
    _, version = split_canonical(value)
    return value.count('|') > 1 or '\x00' in value or (decodes_version and '\x00' in decode_string(version or ''))


def generate_temp_version():
    return f"{TEMP_PREFIX}{str(uuid.uuid4())[:8]}"


def startswith_temp_version(value):
    return value.startswith(TEMP_PREFIX)


def jsonify_safe(value):
    if isinstance(value, dict):
        return value

    try:
        return json.loads(value)
    except:  # pylint: disable=bare-except
        return value


def web_url():
    url = settings.WEB_URL
    if url:
        return url
    env = settings.ENV
    if not env or env in ['development', 'ci']:
        return 'http://localhost:4000'

    if env == 'production':
        return "https://app.openconceptlab.org"

    return f"https://app.{env}.openconceptlab.org"


def get_resource_class_from_resource_name(resource):  # pylint: disable=too-many-return-statements
    if not resource:
        return resource

    name = resource.lower()
    if 'concept' in name:
        from core.concepts.models import Concept
        return Concept
    if 'mapping' in name:
        from core.mappings.models import Mapping
        return Mapping
    if 'user' in name:
        from core.users.models import UserProfile
        return UserProfile
    if 'org' in name:
        from core.orgs.models import Organization
        return Organization
    if 'source' in name:
        from core.sources.models import Source
        return Source
    if 'collection' in name and 'reference' not in name and 'expansion' not in name:
        from core.collections.models import Collection
        return Collection
    if 'reference' in name:
        from core.collections.models import CollectionReference
        return CollectionReference
    if 'expansion' in name:
        from core.collections.models import Expansion
        return Expansion

    return None


def get_resource_class_from_resource_uri(uri):  # pylint: disable=too-many-return-statements
    if not uri:
        return uri

    name = uri.lower()
    if '/concepts/' in name:
        from core.concepts.models import Concept
        return Concept
    if '/mappings/' in name:
        from core.mappings.models import Mapping
        return Mapping
    if '/expansions/' in name:
        from core.collections.models import Expansion
        return Expansion
    if '/references/' in name:
        from core.collections.models import CollectionReference
        return CollectionReference
    if '/sources/' in name:
        from core.sources.models import Source
        return Source
    if '/collections/' in name:
        from core.collections.models import Collection
        return Collection
    if name.startswith('/users/'):
        from core.users.models import UserProfile
        return UserProfile
    if name.startswith('/orgs/'):
        from core.orgs.models import Organization
        return Organization

    return None


def get_content_type_from_resource_name(resource):
    content_type = None

    model = get_resource_class_from_resource_name(resource)
    if model:
        from django.contrib.contenttypes.models import ContentType
        content_type = ContentType.objects.get_for_model(model)

    return content_type


def flatten_dict(dikt, parent_key='', sep='__'):
    items = []
    for key, val in dikt.items():
        new_key = parent_key + sep + key if parent_key else key

        if isinstance(val, MutableMapping):
            items.extend(flatten_dict(val, new_key, sep=sep).items())
        # elif isinstance(val, list):
        #     for i, _v in enumerate(val, start=0):
        #         if isinstance(_v, dict):
        #             items.extend(flatten_dict(_v, "{}__{}".format(key, i)).items())
        #         else:
        #             items.append(("{}__{}".format(key, i), str(_v)))
        else:
            _val = str(val).replace('-', '_')
            items.append((new_key, _val))
    return dict(items)


def flatten_extras(dikt, sep='__'):
    def resolve(_dikt):
        resolved = {}
        for key, val in _dikt.items():
            if isinstance(val, MutableMapping):
                resolved[key] = val['value'] if 'value' in val else resolve(val)
            else:
                resolved[key] = val
        return resolved

    return flatten_dict(resolve(dikt), sep=sep)


def get_bulk_import_celery_once_lock_key(async_result):
    """
    The celery_once lock key of a queued bulk import, built by its task from the args it was sent, so it matches the
    lock however they were passed. None for a task that takes no celery_once lock.
    """
    from core.celery import app
    task = app.tasks.get(async_result.name)
    if not isinstance(task, QueueOnce) or not (async_result.args or async_result.kwargs):
        return None
    return task.get_key(async_result.args, async_result.kwargs)


def guess_extension(file=None, name=None):
    extension = None
    if file or name:
        if file:
            name = file.name
        _, extension = os.path.splitext(name)

        if not extension:
            extension = mimetypes.guess_extension(name)
    return extension


def is_csv_file(file=None, name=None):
    return is_file_extension('csv', file, name)


def is_zip_file(file=None, name=None):
    return is_file_extension('zip', file, name)


def is_file_extension(extension, file=None, name=None):
    if not file and not name:
        return False

    file_extension = guess_extension(file=file, name=name)

    return file_extension and file_extension.endswith(extension)


def is_url_encoded_string(string, lower=True):
    encoded_string = encode_string(decode_string(string), safe=' ')

    if lower:
        return string.lower() == encoded_string.lower()

    return string == encoded_string


def decode_string(string, plus=True):
    return parse.unquote_plus(string) if plus else parse.unquote(string)


def encode_string(string, **kwargs):
    return parse.quote(string, **kwargs)


def to_parent_uri_from_kwargs(params):
    if not params:
        return None

    owner_type, owner, parent_type, parent = None, None, None, None

    if 'org' in params:
        owner_type = 'orgs'
        owner = params.get('org')
    elif 'user' in params:
        owner_type = 'users'
        owner = params.get('user')

    if 'source' in params:
        parent_type = 'sources'
        parent = params.get('source')
    elif 'collection' in params:
        parent_type = 'collections'
        parent = params.get('collection')

    return '/' + '/'.join(compact([owner_type, owner, parent_type, parent, params.get('version', None)])) + '/'


def api_get(url, user, **kwargs):
    response = requests.get(
        settings.API_BASE_URL + url, headers=user.auth_headers,
        **kwargs
    )
    return response.json()


thread_locals = local()


def set_current_user(func):
    setattr(thread_locals, CURRENT_USER, func.__get__(func, local))  # pylint: disable=unnecessary-dunder-call


def set_request_url(func):
    setattr(thread_locals, REQUEST_URL, func.__get__(func, local))  # pylint: disable=unnecessary-dunder-call


def get_current_user():
    current_user = getattr(thread_locals, CURRENT_USER, None)
    if callable(current_user):
        current_user = current_user()  # pylint: disable=not-callable

    return current_user


def get_current_authorized_user():
    user = get_current_user()
    return user if user and user.is_authenticated else None


def get_request_url():
    request_url = getattr(thread_locals, REQUEST_URL, None)
    if callable(request_url):
        request_url = request_url()  # pylint: disable=not-callable

    return request_url


def nested_dict_values(_dict):
    for value in _dict.values():
        if isinstance(value, dict):
            yield from nested_dict_values(value)
        else:
            yield value


def chunks(lst, size):
    """Yield successive n-sized chunks from lst."""
    for i in range(0, len(lst), size):
        yield lst[i:i + size]


def es_id_in(search, ids):
    if ids:
        return search.query("terms", _id=ids)
    return search


def es_to_pks(search, size):
    """Ids of all hits, at most size, in one request: unsorted pages skip or repeat hits across shard copies.
    Elasticsearch refuses a partial answer, so a failed shard raises instead of returning fewer hits."""
    response = search.source(False).params(allow_partial_search_results=False)[0:size].execute()
    pks = [hit.meta.id for hit in response.hits]
    if response.hits.total.value > len(pks):
        raise ValueError(f'{response.hits.total.value} hits, more than the {size} read at once')
    return pks


def id_batches(queryset, batch_size=1000):
    """The queryset's ids in id order, each list starting after the last id read, so rows added or removed during
    the read can't make a batch skip or repeat a row; a union can't be filtered, so it pages by offset"""
    id_qs = queryset.order_by('id').values_list('id', flat=True)
    keyset = not id_qs.query.combinator
    start, ids = 0, list(id_qs[:batch_size])
    while ids:
        yield ids
        start += batch_size
        ids = list(id_qs.filter(id__gt=ids[-1])[:batch_size] if keyset else id_qs[start:start + batch_size])


def split_list_by_condition(items, predicate):
    include, exclude = [], []
    for item in items:
        (exclude, include)[predicate(item)].append(item)

    return include, exclude


def map_type_key(map_type):
    """An OCL map type as relationships are read by: upper case, a run of spaces, hyphens and underscores a hyphen, so
    SAME-AS, SAME AS and Same As are one (design D27)."""
    return re.sub(r'[\s_-]+', '-', (map_type or '').strip().upper()).strip('-')


def is_canonical_uri(string):
    return ':' in string


def get_export_service():
    parts = EXPORT_SERVICE.split('.')
    klass = parts[-1]
    mod = __import__('.'.join(parts[0:-1]), fromlist=[klass])
    return getattr(mod, klass)()


def get_start_of_month(date=timezone.now().date()):
    return date.replace(day=1)


def get_end_of_month(date=timezone.now().date()):
    next_month = date.replace(day=28) + timedelta(days=4)
    return next_month - timedelta(days=next_month.day)


def get_prev_month(date=timezone.now().date()):
    return date.replace(day=1) - timedelta(days=1)


def to_int(value, default_value):
    try:
        return int(value) or default_value
    except (ValueError, TypeError):
        return default_value


def cap_page_size(limit):
    """`limit` as an int, at most settings.LIST_MAX_LIMIT: it keeps one page of a heavy list a short request."""
    return min(to_int(limit, LIST_DEFAULT_LIMIT), settings.LIST_MAX_LIMIT)


def parse_id(value):
    # Plain ASCII digits within bigint range only: '²'.isdigit() is True but int('²') raises (a 500).
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 18:
        return int(value)
    return None


def get_event_metadata(request):
    """The request's X-OCL-Event-Metadata JSON object (oclmap's attribution bag), or {} if it's missing or malformed."""
    raw = request.META.get('HTTP_X_OCL_EVENT_METADATA')
    if not raw:
        return {}
    try:
        metadata = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return metadata if isinstance(metadata, dict) else {}


def generic_sort(_list):
    def compare(item):
        if isinstance(item, (int, float, str, bool)):
            return item
        return str(item)
    return sorted(_list, key=compare)


def get_falsy_values():
    return ['false', False, 'False', 0, '0', 'None', 'null']


def normalize_public_access(value, retired_edit_as=ACCESS_TYPE_VIEW):
    # 'Edit' is retired, so it is stored as retired_edit_as ('View' unless the model says otherwise)
    if isinstance(value, str) and value.lower() == RETIRED_ACCESS_TYPE_EDIT.lower():
        return retired_edit_as
    return value


def get_truthy_values():
    return ['true', True, 'True', 1, '1']


def get_date_range_label(start_date, end_date):
    start = from_string_to_date(start_date)
    end = from_string_to_date(end_date)

    start_month = start.strftime('%B')
    end_month = end.strftime('%B')

    if start.year == end.year:
        if start_month == end_month:
            return f"{start.day:02d} - {end.day:02d} {start_month} {start.year}"
        return f"{start.day:02d} {start_month} - {end.day:02d} {end_month} {start.year}"

    return f"{start.day:02d} {start_month} {start.year} - {end.day:02d} {end_month} {end.year}"


def format_url_for_search(url):
    if url:
        return url.replace('/', '_').replace(':', '_')
    return url


def clean_term(term):
    return term.lower().replace(' ', '').replace('-', '').replace('_', '')


def get_lm_model():
    """The language model: the one loaded at startup, or else loaded now."""
    model = settings.LM
    if not model:
        from sentence_transformers import SentenceTransformer
        model = SentenceTransformer(settings.LM_MODEL_NAME)
    return model


def get_embeddings(txt):
    if settings.LM_DISABLED:
        return None
    return get_lm_model().encode(str(txt))


def encode_texts(texts):
    """
    Embeddings for a list of texts, from one batched model call (OpenConceptLab/ocl_online#247). Where the model is
    disabled, None for each text.
    """
    if not texts:
        return []
    if settings.LM_DISABLED:
        return [None] * len(texts)
    return list(get_lm_model().encode([str(text) for text in texts], batch_size=settings.LM_ENCODE_BATCH_SIZE))


EXPORT_KEY_TIMESTAMP_PATTERN = r'(\d{4})-?(\d{2})-?(\d{2})_?(\d{6})\.zip'


def get_export_key_pattern(prefix):
    """
    Pattern for a version's own export keys under its export prefix, so a sibling version's keys
    (1.8.24.1 under 1.8.24.) don't match.
    """
    return re.escape(prefix) + EXPORT_KEY_TIMESTAMP_PATTERN


def drop_key_deep(value, key):
    """A copy of a JSON value with `key` removed from every dict in it, at any depth."""
    if isinstance(value, dict):
        return {name: drop_key_deep(val, key) for name, val in value.items() if name != key}
    if isinstance(value, list):
        return [drop_key_deep(item, key) for item in value]
    return value


def get_url_origin(url):
    """(scheme, host[:port]) of a URL with a host, lowercased, default port left out; None for a path or bad URL."""
    try:
        parsed = parse.urlparse(url)
        host, port = parsed.hostname, parsed.port
    except (ValueError, TypeError, AttributeError):
        return None
    if not host:
        return None
    scheme = parsed.scheme.lower()
    return scheme, host if port in (None, {'http': 80, 'https': 443}.get(scheme)) else f'{host}:{port}'


# Version strings: which versions a version names, and which of several versions is the newest.
#
# - A version names itself only. A wildcard names every version that has its other segments: a segment that is x, X or
#   * matches anything there, and a wildcard last matches whatever follows (1.x.x and 1.x both name 1.2.0, 1.0.x names
#   1.0.0 and 1.0.1-draft). A shorter version isn't a wildcard: as the HL7 Terminology Ecosystem IG's version cases have
#   it, 1 doesn't name 1.0.0 or 1.2.0. No version names every version.
# - The newest is by a version algorithm (FHIR's version-algorithm codes): semver (semver.org 2.0.0, pre-releases before
#   their release, build metadata ignored), integer, date (ISO 8601: year, month, day), alpha (as text) and natural
#   (runs of digits compared as numbers). Versions that don't all fit it are ordered as semver when they all are, else
#   natural (version_order_key). A repository that declares no algorithm doesn't use this order: its newest
#   release is the most recently created (VersionedModel.get_newest_released_version).
def is_version_wildcard(spec):
    """Whether a version is a wildcard: one of its segments is x, X or *."""
    return isinstance(spec, str) and any(segment in WILDCARDS for segment in spec.split('.'))


def version_matches(spec, version):
    """Whether `spec` (a version, a wildcard, or none) names `version`."""
    if not spec or version is None or not is_version_wildcard(spec):
        return not spec or spec == version
    wanted, have = spec.split('.'), version.split('.')
    if wanted[-1] in WILDCARDS:  # a wildcard last matches whatever follows
        wanted.pop()
        have = have[:len(wanted)]
    have += ['*'] * (len(wanted) - len(have))  # a shorter version: its missing segments match only wildcards
    return len(have) == len(wanted) and all(
        segment in WILDCARDS or segment == own for segment, own in zip(wanted, have))


def semver_sort_key(version):
    """semver.org's precedence as a sort key, or None when the version isn't semver."""
    found = SEMVER.match(version)
    if not found:
        return None
    major, minor, patch, pre = found.groups()
    if pre is None:
        return int(major), int(minor), int(patch), (1,)
    identifiers = tuple((0, int(part)) if part.isdigit() else (1, part) for part in pre.split('.'))
    return int(major), int(minor), int(patch), (0, identifiers)


def natural_sort_key(version):
    """Runs of digits as numbers, the rest as text."""
    return tuple((0, int(part)) if part.isdecimal() else (1, part) for part in re.split(r'(\d+)', version))


KEYS = {  # each algorithm's sort key, None for a version it doesn't fit
    'semver': semver_sort_key,
    'integer': lambda version: int(version) if INTEGER.match(version) else None,
    'date': lambda version: version if DATE.match(version) else None,
    'alpha': lambda version: version,
    'natural': natural_sort_key,
}


def version_order_key(versions, algorithm=None):
    """
    The one sort key that orders these versions, oldest first: the algorithm's when every one fits it, else semver's
    when every one is semver, else natural.
    """
    for key in (KEYS.get(algorithm), semver_sort_key):
        if key and all(key(version) is not None for version in versions):
            return key
    return natural_sort_key


def newest_version(versions, algorithm=None):
    """The newest of the versions (None left out) by their version_order_key, or None; of two as new, the first."""
    known = [version for version in versions if version is not None]
    return max(known, key=version_order_key(known, algorithm)) if known else None


def fhir_spelling(code):
    """A stored code as FHIR's operations spell it, decoded as core.fhir.ops.concepts.fhir_code decodes it"""
    return decode_string(code, plus=False)


def holdable(codes):
    """The codes PostgreSQL can hold: none with a NUL, which a decoded %00 gives"""
    return [code for code in codes if '\x00' not in code]
