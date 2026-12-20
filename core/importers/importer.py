import json
import logging
import os
import shutil
from datetime import datetime
from functools import cached_property
from itertools import chain, zip_longest
from typing import ClassVar

import tarfile
import tempfile
import zipfile
from zipfile import ZipFile
from celery.result import AsyncResult, result_from_tuple
from celery import group, states

import ijson
import requests
from ijson import JSONError
from kombu import uuid
from packaging.version import Version
from pydantic import BaseModel, computed_field, PrivateAttr

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.utils import timezone
from pydash import get
from rest_framework.exceptions import ValidationError

from core import settings
from core.capabilities.constants import WRITE_ACTION_EDIT
from core.capabilities.exceptions import WriteRefused
from core.capabilities.writes import BatchWriteRefusals, get_write_refusal, get_write_target
from core.common.serializers import IdentifierSerializer
from core.common.tasks import bulk_import_subtask, bulk_import_subtask_empty, bulk_import_queue
from core.concepts.models import Concept
from core.sources.constants import ISOLATED_VERSION_NEEDS_ONE_SOURCE_VERSION
from core.common.tasks import import_finisher
from core.code_systems.converter import CodeSystemConverter
from core.common.utils import get_export_service
from core.importers.constants import IMPORT_TYPE_DELETE_LINE, IMPORT_TYPE_LINE_TYPE, IMPORT_TYPE_OCL_LINES
from core.importers.models import SourceImporter, SourceVersionImporter, ConceptImporter, OrganizationImporter, \
    CollectionImporter, CollectionVersionImporter, MappingImporter, ReferenceImporter, ImportIndexer, CREATED, \
    UPDATED, FAILED, DELETED, NOT_FOUND, PERMISSION_DENIED, UNCHANGED, EXISTS, should_index_import, \
    IsolatedVersionCommit, BaseResourceImporter, BaseImporter
from core.orgs.models import Organization
from core.sources.models import Source
from core.users.models import UserProfile
from core.collections.models import Collection
from core.tasks.models import Task
from core.code_systems.serializers import CodeSystemDetailSerializer
from core.concept_maps.serializers import ConceptMapDetailSerializer
from core.value_sets.serializers import ValueSetDetailSerializer


logger = logging.getLogger('oclapi')


class ImporterUtils:

    @staticmethod
    def fetch_to_file(remote_file, local_file):
        for rf_block in remote_file.iter_content(1024):
            local_file.write(rf_block)
        local_file.flush()
        local_file.seek(0)

    @staticmethod
    def is_zipped_or_tarred(temp):
        temp.seek(0)
        is_zipped = zipfile.is_zipfile(temp)
        is_tarred = False
        if not is_zipped:
            temp.seek(0)
            is_tarred = tarfile.is_tarfile(temp)
        temp.seek(0)
        return is_zipped, is_tarred


class ImportTaskSummary(BaseModel):
    total: int = 0
    processed: int = 0
    created: int = 0
    updated: int = 0
    deleted: int = 0
    existing: int = 0
    failed: int = 0
    not_found: int = 0
    permission_denied: int = 0
    unchanged: int = 0
    failures: list = []
    dependencies: list = []
    dropped: dict | None = None

    COUNTS: ClassVar[tuple] = (
        'processed', 'created', 'updated', 'deleted', 'existing', 'failed', 'not_found', 'permission_denied',
        'unchanged')
    RESULT_COUNTS: ClassVar[dict] = {
        CREATED: 'created', UPDATED: 'updated', DELETED: 'deleted', NOT_FOUND: 'not_found',
        PERMISSION_DENIED: 'permission_denied', UNCHANGED: 'unchanged', EXISTS: 'existing'}

    def add(self, results):
        """Counts the results of a subtask"""
        for result in results:
            if isinstance(result, dict):
                self.dropped = result.get('dropped', self.dropped)
                continue
            self.processed += 1
            key = self.RESULT_COUNTS.get(result) if isinstance(result, int) else None
            if key:
                setattr(self, key, getattr(self, key) + 1)
            else:
                self.failed += 1
                self.failures.append(result)

    def add_counts(self, task_summary):
        """Adds the counts of a task's summary, as to_task_summary gives them"""
        task_summary = task_summary if isinstance(task_summary, dict) else {}
        for key in self.COUNTS:
            setattr(self, key, getattr(self, key) + (task_summary.get(self.task_summary_key(key)) or 0))
        self.dropped = task_summary.get('dropped') or self.dropped

    @staticmethod
    def task_summary_key(key):
        return 'exists' if key == 'existing' else key

    def to_task_summary(self):
        """
        The summary a running import keeps on its task, as one without import_type does (notify_progress), with what a
        seed dropped once its version subtask ended
        """
        counts = {self.task_summary_key(key): getattr(self, key) for key in self.COUNTS}
        return {
            'total': self.total, 'processed': self.processed,
            **{key: counts.get(key, 0) for key in BaseImporter.COUNTED_RESULTS},
            **({'dropped': self.dropped} if self.dropped else {})}


class ResourceKind:
    """
    A resource's kind (`of`), read from a stream of ijson events, one top-level resource after another. A resource
    starts and ends at the top level, as ijson.items reads it: an object held by a key "" has a resource's prefix, ''.
    """
    @staticmethod
    def of(resource):
        """A resource's type: its resourceType if it has one, a FHIR resource's, else its type, an OCL line's"""
        resource_type = resource.get('resourceType')
        return resource_type if resource_type and isinstance(resource_type, str) else resource.get('type')

    KEY_FIELDS = {'id', 'map_type', 'from_concept_url', 'from_concept_code', 'to_concept_url', 'to_concept_code'}

    def __init__(self):
        self.fhir_type = self.type = None
        self.depth = 0
        self.fields = {}  # the resource's own KEY_FIELDS, for its line key

    def starts(self, event):
        """Whether an event, not read yet, starts a resource"""
        return not self.depth and event == 'start_map'

    def read(self, prefix, event, value):
        """Takes in an event. Returns whether it ends a resource, whose kind is then known."""
        if event in {'end_map', 'end_array'}:
            self.depth -= 1
            return not self.depth and event == 'end_map'
        if self.starts(event):
            self.fhir_type = self.type = None
            self.fields = {}
        elif self.depth == 1 and prefix in self.KEY_FIELDS and event in {'string', 'number'}:
            self.fields[prefix] = value
        elif self.depth == 1 and prefix in {'resourceType', 'type'} and event != 'map_key':
            value = value if event == 'string' else None  # the last value of a key repeated, as a dict keeps it
            if prefix == 'type':
                self.type = value
            else:
                self.fhir_type = value or None
        if event in {'start_map', 'start_array'}:
            self.depth += 1
        return False

    @property
    def value(self):
        return self.fhir_type or self.type

    def get_ocl_type(self):
        """The OCL type this resource is a line of, whatever the case it's written in, or None"""
        if self.fhir_type or not self.type:
            return None
        return next((ocl_type for ocl_type in ResourceImporter.get_resource_types()
                     if ocl_type.lower() == self.type.lower()), None)


class ImportTask(BaseModel):
    import_task: tuple = ()
    _import_async_result: AsyncResult = PrivateAttr(default=None)
    time_started: datetime = timezone.now()
    _time_finished: datetime = PrivateAttr(default=None)
    dependencies: list = []
    subtask_ids: list = []
    subtask_lines: list = []  # of each subtask: [type, file, start index, end index] of the lines it imports
    initial_summary: ImportTaskSummary = ImportTaskSummary()
    _ready_subtasks: int = PrivateAttr(default=0)  # counted with the summary, as is whether one of them failed
    _has_failed_subtask: bool = PrivateAttr(default=False)
    _ending: bool = PrivateAttr(default=False)  # finish() counts the subtasks, whatever an earlier finisher returned
    _progress: dict = PrivateAttr(default=None)  # the summary on its task, which its subtasks add to as they end

    @staticmethod
    def import_task_from_async_result(async_result: AsyncResult):
        if async_result and async_result.state == 'SUCCESS' and async_result.result.get('import_task', None):
            return ImportTask(**async_result.result)
        return None

    @staticmethod
    def import_task_from_json(result_json):
        if get(result_json, 'import_task', None):
            return ImportTask(**result_json)
        return None

    @staticmethod
    def import_task_of(task):
        """The import a task runs, with the progress its subtasks recorded on it, else None"""
        import_task = ImportTask.import_task_from_json(task.result_all)
        if import_task:
            import_task._progress = task.summary  # pylint: disable=protected-access
        return import_task

    @property
    def import_async_result(self):
        if self._import_async_result:
            return self._import_async_result

        if self.import_task:
            self._import_async_result = result_from_tuple(self.import_task)
            return self._import_async_result
        return None

    def revoke(self):
        import_final_task = self.import_async_result
        import_final_task.revoke()
        for task_id in self.subtask_ids:
            child = AsyncResult(task_id)
            child.revoke(terminate=True, signal='SIGKILL')  # one that runs stops writing, as a legacy import's parts do

    @import_async_result.setter
    def import_async_result(self, import_async_result):
        self._import_async_result = import_async_result
        if import_async_result:
            self.import_task = import_async_result.as_tuple()

    @cached_property
    def finisher_state(self):
        """import_finisher's state, read once: the result backend keeps no copy of a state that isn't final"""
        return self.import_async_result.state if self.import_async_result else None

    @property
    def has_finisher_ended(self):
        return self.finisher_state in states.READY_STATES

    @computed_field
    @property
    def time_finished(self) -> datetime:
        if self._time_finished:
            return self._time_finished
        if self.has_finisher_ended:  # an import the previous finisher ended
            self._time_finished = get(self.import_async_result.result, 'time_finished')
            return self._time_finished
        return None

    @time_finished.setter
    def time_finished(self, value):
        self._time_finished = value

    @computed_field
    @cached_property
    def summary(self) -> ImportTaskSummary:  # pylint: disable=too-many-branches
        if not self._ending and self.has_finisher_ended and \
                get(self.import_async_result.result, 'final_summary'):  # the previous finisher's, while it's kept
            return ImportTaskSummary(**self.import_async_result.result['final_summary'])
        summary = self.initial_summary.model_copy(deep=True)

        if not self.import_async_result:
            return summary
        if not self._ending:  # counted as each subtask ended, in any order (add_progress)
            summary.add_counts(self._progress)
            return summary

        for task_id, lines in zip_longest(self.subtask_ids, self.subtask_lines, fillvalue=()):
            child = AsyncResult(task_id)
            if not child.ready():
                break  # a later group wasn't scheduled: the lines from here on weren't imported
            self._ready_subtasks += 1
            results = child.result
            if isinstance(results, Exception):  # its worker was lost, say, so nothing says what it imported
                self._has_failed_subtask = True
                count = sum(end - start for _, _, start, end in lines)
                summary.processed += count
                summary.failed += count
                summary.failures.append(
                    f'{self.name_lines(lines) or "Some lines"} may not have been imported, due to: {results}')
                continue
            summary.add(results if isinstance(results, list) else [results])
        return summary

    @staticmethod
    def add_progress(import_task_id, results):
        """
        Adds a subtask's results to the summary on its import's task as it ends, so a poll reads no subtask's result.
        The row's lock keeps the counts of subtasks that end together. import_finisher counts them all again.
        """
        with transaction.atomic():
            task = Task.objects.select_for_update().filter(id=import_task_id).first()
            import_task = ImportTask.import_task_from_json(task.result_all) if task else None
            if not import_task or task.state == states.REVOKED:
                return  # ended: its final summary stays
            summary = import_task.initial_summary
            summary.add_counts(task.summary)
            summary.add(results)
            Task.objects.filter(id=task.id).update(summary=summary.to_task_summary())

    @staticmethod
    def name_lines(lines):
        """`Concept 51 to 150 of a.json`: the 51st to 150th Concept lines of that file."""
        merged = []
        for resource_type, file, start, end in lines:
            if merged and merged[-1][:2] == [resource_type, file] and merged[-1][3] == start:
                merged[-1][3] = end
            else:
                merged.append([resource_type, file, start, end])
        return ', '.join(
            f"{resource_type} {start + 1} to {end}{f' of {file}' if file else ''}"
            for resource_type, file, start, end in merged)

    def set_result(self, task):
        """The import's result so far, as the fields of its task. Nothing is saved."""
        task.result = self.model_dump_json(include={'json', 'report', 'detailed_summary'})
        task.finished_at = self.time_finished
        if not self._ending:
            task.summary = self.summary.to_task_summary()
            return
        task.summary = {
            **{key: getattr(self.summary, key) for key in (
                'total', 'processed', 'created', 'updated', 'deleted', 'failed', 'not_found', 'permission_denied',
                'unchanged', 'dependencies')},
            'exists': self.summary.existing
        }

    def finish(self, task):
        """
        Ends the import: its result is saved with its task, since the subtasks' expire. It failed if a subtask did: no
        later group was scheduled then, and the report names the lines left out. A cancelled import stays cancelled.
        """
        self._ending = True
        self.time_finished = timezone.now()
        summary = self.summary
        if self._ready_subtasks < len(self.subtask_ids):
            lines = self.name_lines(chain(*self.subtask_lines[self._ready_subtasks:]))
            summary.failures.append(f'The import stopped before {lines or "its last lines"}.')
        self.set_result(task)
        task.state = states.FAILURE if self._has_failed_subtask or self._ready_subtasks < len(self.subtask_ids) \
            else states.SUCCESS
        task.import_targets = None  # the import has ended, so another may write to its sources
        with transaction.atomic():
            if type(task).objects.select_for_update().filter(id=task.id).exclude(state=states.REVOKED).exists():
                task.save()

    @computed_field
    def json(self) -> str:  # pylint: disable=arguments-differ
        return self.model_dump(exclude={'json', 'import_task', 'initial_summary', 'subtask_lines'})

    @computed_field
    def report(self) -> str:
        return self.detailed_summary

    @computed_field
    def elapsed_seconds(self) -> int:
        if self.time_finished:
            return (self.time_finished - self.time_started).total_seconds()
        return (timezone.now() - self.time_started).total_seconds()

    @computed_field
    def detailed_summary(self) -> str:
        summary = self.summary
        failures = ''
        count = 1
        for failure in summary.failures:
            failures += f" {count}) {failure}"
            count += 1
        return f"Started: {self.time_started} | Processed: {summary.processed}/{summary.total} | " \
               f"Created: {summary.created} | Updated: {summary.updated} | " \
               f"Deleted: {summary.deleted} | Existing: {summary.existing} | " \
               f"Permission Denied: {summary.permission_denied} | " \
               f"Unchanged: {summary.unchanged} | Dependencies: {summary.dependencies} | " \
               f"Failed: {summary.failed} | " \
               f"{f'Not Found: {summary.not_found} | ' if summary.not_found else ''}" \
               f"{f'Dropped: {summary.dropped} | ' if summary.dropped else ''}" \
               f"Time: {self.elapsed_seconds}secs | " \
               f"Failures: {failures} "


class Importer:
    task_id: str
    path: str
    username: str
    owner_type: str
    owner: str
    import_type: str = 'default'
    index: bool | None = None  # None: whether the import is small enough (should_index_import)
    isolated_version: bool = False
    update_if_exists: bool = True
    MIN_BATCH_SIZE: int = 50
    IMPORT_CACHE: str = "import_cache/"
    LINE_KEY_IMPORTERS: ClassVar[dict] = {'Concept': ConceptImporter, 'Mapping': MappingImporter}

    # pylint: disable=too-many-arguments
    def __init__(  # pylint: disable=too-many-arguments
            self, task_id, path, username, owner_type, owner, import_type='default', index=None,
            isolated_version=False, update_if_exists=True):
        super().__init__()
        self.task_id = task_id
        self.path = path
        self.username = username
        self.owner_type = owner_type
        self.owner = owner
        self.import_type = import_type
        self.index = index
        self.isolated_version = isolated_version
        self.update_if_exists = update_if_exists
        self.version_lines = []
        self.line_keys = {}  # resource type -> file -> each line's key (get_line_key), for a seed's lines
        self.content_targets = set()
        self.fhir_resources = []  # (url, id) of a seed's CodeSystems and ConceptMaps, whose sources it claims
        self.source_line_uris = set()  # the sources a seed's Source lines write, by their id
        self.content_lines = []  # what preflight needs of each Concept and Mapping line in a seeding import

    def validate_versioning(self, resources, resource_types):
        if not self.isolated_version:
            return resource_types
        try:
            if sum(get(resources, 'Source Version', {}).values()) != 1:
                raise ValidationError(ISOLATED_VERSION_NEEDS_ONE_SOURCE_VERSION)
            Source.validate_import_targets(self.version_lines[0], self.content_targets)
            IsolatedVersionCommit(
                self.version_lines[0], UserProfile.objects.filter(username=self.username).first(), True).preflight(
                    self.content_lines)
        except DjangoValidationError as ex:
            raise ValidationError(ex.message_dict if hasattr(ex, 'error_dict') else ex.messages) from ex
        return self.get_isolated_version_resource_types(resource_types)

    def get_refused_result(self, refusal, resources, time_started, dependencies):
        """
        Nothing imports: the version line, the one line processed, fails with the capability policy's body, as a
        refused line does in a subtask.
        """
        import_task = ImportTask(time_started=time_started, dependencies=dependencies)
        import_task.initial_summary.total = sum(sum(files.values()) for files in resources.values())
        import_task.initial_summary.processed = import_task.initial_summary.failed = 1
        import_task.initial_summary.failures = [
            f"Failed to import resource with id {get(self.version_lines, '0.id')} from {self.path} to "
            f"{self.owner_type}/{self.owner} by {self.username} due to: {json.dumps(refusal.detail, default=str)}"]
        import_task.time_finished = timezone.now()
        return import_task.model_dump()

    def claim_import_targets(self):
        """
        A seed claims its version's source, and those of its lines, for this import (Task.claim_import_targets), or the
        import stops. Sources its user can't edit aren't claimed: its lines into them fail.
        """
        targets = {*self.content_targets, *(Source.get_import_target(line) for line in self.version_lines[:1])}
        user = UserProfile.objects.filter(username=self.username).first()
        uris = Source.get_claimable_uris({
            *(Source.get_import_target_uri(target) for target in targets), *self.source_line_uris,
            *ResourceImporter.get_fhir_source_uris(self.owner_type, self.owner, self.fhir_resources)}, user)
        refusal = Task.claim_import_targets(self.task_id, uris, user)
        if refusal:
            raise ValidationError(refusal)

    @staticmethod
    def get_isolated_version_resource_types(resource_types):
        resource_types = [_type for _type in resource_types if _type != 'Source Version']
        resource_types.insert(resource_types.index('Mapping') + 1, 'Source Version')
        return resource_types

    def is_npm_import(self) -> bool:
        return self.import_type == 'npm'

    def download(self):
        """Copies a file the import names by URL to this import's own file, which its subtasks read."""
        if not self.path.startswith('/'):  # not local path
            key = self.path
            protocol_index = key.find('://')
            if protocol_index:
                key = key[protocol_index+3:]
            key = f'{self.task_id}_' + key.replace('/', '_')  # this import's copy: its parts read it later
            if settings.DEBUG:
                file_url = os.path.join(settings.MEDIA_ROOT, 'import_uploads')
                os.makedirs(file_url, exist_ok=True)
                file_url = os.path.join(file_url, key)

                with requests.get(self.path, stream=True) as import_file:
                    if not import_file.ok:
                        raise ImportError(f"Failed to GET {self.path}, responded with {import_file.status_code}")
                    with open(file_url, 'wb') as temp:
                        shutil.copyfileobj(import_file.raw, temp)
                self.path = file_url
            else:
                upload_service = get_export_service()
                if not (self.path.startswith(self.IMPORT_CACHE) and upload_service.exists(self.path)):
                    # if not already uploaded by the view
                    if not key.startswith(self.IMPORT_CACHE):
                        key = self.IMPORT_CACHE + key

                    with requests.get(self.path, stream=True) as import_file:
                        if not import_file.ok:
                            raise ImportError(f"Failed to GET {self.path}, responded with {import_file.status_code}")
                        upload_service.upload(key, import_file.raw,
                                              metadata={'ContentType': 'application/octet-stream'},
                                              headers={'content-type': 'application/octet-stream'})
                    self.path = key

    def run(self):  # pylint: disable=too-many-locals
        time_started = timezone.now()
        resource_types = ['CodeSystem', 'ValueSet', 'ConceptMap']
        resource_types.extend(ResourceImporter.get_resource_types())
        self.download()

        resources = {}
        dependencies = []

        self.prepare_resources(self.path, resource_types, dependencies, [], resources)
        self.claim_import_targets()  # before preflight reads the sources, so it reads what this import writes over
        try:
            resource_types = self.validate_versioning(resources, resource_types)
        except WriteRefused as ex:
            Task.release_import_targets(self.task_id)
            return self.get_refused_result(ex, resources, time_started, dependencies)
        except BaseException:
            Task.give_up_import(self.task_id)
            raise
        try:
            self.index = should_index_import(self.index, sum(sum(files.values()) for files in resources.values()))
            tasks = self.prepare_tasks(resource_types, dependencies, resources)
            if tasks:  # its claim then ends with the import (ImportTask.finish)
                return self.queue_import(tasks, resources, time_started, dependencies)
        except BaseException:
            Task.give_up_import(self.task_id)
            raise
        Task.release_import_targets(self.task_id)  # nothing to import

        import_task = ImportTask(time_started=time_started, dependencies=dependencies)
        import_task.initial_summary.dependencies = dependencies
        import_task.time_finished = timezone.now()
        return import_task.model_dump()

    def queue_import(self, tasks, resources, time_started, dependencies):
        """Queues the import's subtasks, and returns its plan."""
        # Return the task id of the chain to track the end of execution.
        # We do not wait for the end of execution of tasks here to free up worker and memory.
        # It is also to be able to pick up running tasks in the event of restart and not having to handle restarting
        # the main task.
        result = ImportTask(time_started=time_started, subtask_lines=self.get_subtask_lines(tasks),
                            dependencies=dependencies)

        for _, files in resources.items():
            for _, count in files.items():
                result.initial_summary.total += count

        result.initial_summary.dependencies = dependencies
        # In the future we will let the user approve the import before scheduling tasks.
        self.schedule_tasks(tasks, result)
        return result.model_dump(exclude={'summary'})

    def prepare_resources(self, path, resource_types, dependencies, visited_dependencies, resources):
        # pylint: disable=too-many-locals,too-many-branches
        with open(path, 'rb') if path.startswith('/') else tempfile.NamedTemporaryFile() as temp:
            request_path = path
            if not path.startswith('/'):  # not local file
                if path.startswith(self.IMPORT_CACHE):
                    request_path = get_export_service().url_for(path)
                remote_file = requests.get(request_path, stream=True)
                ImporterUtils.fetch_to_file(remote_file, temp)

            is_zipped, is_tarred = ImporterUtils.is_zipped_or_tarred(temp)
            if is_zipped:
                if self.is_npm_import():
                    package_json = zipfile.Path(temp, "package/package.json")
                    if package_json.is_file():
                        with package_json.open(mode="r") as package_file:
                            self.traverse_dependencies(package_file, path, resource_types, dependencies,
                                                       visited_dependencies, resources)

                with ZipFile(temp) as package:
                    files = package.namelist()
                    for file_path in files:
                        if self.is_importable_file(file_path):
                            with package.open(file_path) as json_file:
                                self.categorize_resources(json_file, path, file_path, resource_types, resources)
            elif is_tarred:
                with tarfile.open(fileobj=temp, mode='r') as package:
                    if self.is_npm_import():
                        try:
                            with package.extractfile('package/package.json') as package_file:
                                self.traverse_dependencies(package_file, path, resource_types, dependencies,
                                                           visited_dependencies, resources)
                        except KeyError:
                            pass

                    for file_path in package.getnames():
                        if self.is_importable_file(file_path):
                            with package.extractfile(file_path) as json_file:
                                self.categorize_resources(json_file, path, file_path, resource_types, resources)
            else:
                self.categorize_resources(temp, path, '', resource_types, resources)

            if not dependencies:
                dependencies.append(path)

    # pylint: disable=too-many-locals
    def traverse_dependencies(self, package_file, path, resource_types, dependencies, visited_dependencies, resources):
        # Implements Deep First Search algorithm
        visited_dependencies.append(path)

        package_json = json.loads(package_file.read())
        for package_name, package_version in package_json.get('dependencies', {}).items():
            if package_version.endswith('.x'):
                # Fetch the latest patch version
                packages = requests.get('https://packages.simplifier.net/' + package_name)
                if packages.ok:
                    versions_list = list(packages.json().get('versions', {}).keys())
                    versions_list.sort(key=Version, reverse=True)
                    package_major_version = package_version.removesuffix('.x')
                    found_version = None
                    for version in versions_list:
                        if version.startswith(package_major_version):
                            found_version = version
                            break
                    if found_version:
                        package_version = found_version
                    else:
                        raise LookupError(f'No version matching {package_version} found in {versions_list} for package '
                                          f'{package_name}')
            dependency_path = f'https://packages.simplifier.net/{package_name}/{package_version}/'
            if dependency_path not in dependencies:
                if dependency_path in visited_dependencies:
                    # Found circular dependency... Ignore and continue.
                    continue

                if dependency_path == 'https://packages.simplifier.net/hl7.fhir.r4.core/4.0.1/':
                    # Do not import the core package if it's on the list of dependencies
                    visited_dependencies.append(dependency_path)
                    dependencies.append(dependency_path)
                    continue
                self.prepare_resources(dependency_path, resource_types, dependencies, visited_dependencies, resources)

        dependencies.append(path)

    def prepare_tasks(self, resource_types, packages, resources):
        tasks = []
        task_batch_size = self.calculate_batch_size(resources)

        # Import in groups in order. Resources within groups are imported in parallel.
        for package in packages:
            # Import dependencies in order.
            for resource_type in resource_types:
                # Import resource types in order.
                files = []
                groups = []
                ranges = [[]]  # each subtask's lines, by the file's key in resources
                batch_size = task_batch_size
                for path_key, count in resources.get(resource_type).items():
                    if not path_key.startswith(package):
                        continue

                    start_index = 0
                    while start_index < count:
                        if (count - start_index) < batch_size:
                            # If a file contains less than batch resources then include in a single task.
                            end_index = count
                        else:
                            # If a file contains more than batch resources then split in multiple tasks in batches.
                            end_index = start_index + batch_size
                        filepath = path_key.removeprefix(package)
                        filepath = filepath.removeprefix('/')
                        files.append({"filepath": filepath, "start_index": start_index, "end_index": end_index})
                        ranges[-1].append((path_key, start_index, end_index))

                        batch_size -= end_index - start_index
                        start_index = end_index

                        if batch_size <= 0:
                            groups.append({"path": package, "username": self.username, "owner_type": self.owner_type,
                                           "owner": self.owner, "resource_type": resource_type, "files": files})
                            files = []
                            ranges.append([])
                            batch_size = task_batch_size

                if files:
                    # Append last task to the group
                    groups.append({"path": package, "username": self.username, "owner_type": self.owner_type,
                                   "owner": self.owner, "resource_type": resource_type, "files": files})

                if groups:
                    tasks.append(self.merge_tasks_sharing_lines(resource_type, groups, ranges))
        return tasks

    @staticmethod
    def get_subtask_lines(tasks):
        return [[
            [subtask['resource_type'], f"{subtask['path']}/{file['filepath']}" if file['filepath'] else '',
             file['start_index'], file['end_index']] for file in subtask['files']
        ] for subtask in chain(*tasks)]

    def calculate_batch_size(self, resources):
        # Count all items to determine batch size
        all_count = 0
        for _, item in resources.items():
            for _, count in item.items():
                all_count += count
        if all_count > 50000:
            task_batch_size = round(all_count / 1000)
        else:
            task_batch_size = self.MIN_BATCH_SIZE
        return task_batch_size

    def schedule_tasks(self, tasks, import_task=None):
        """
        Queues the import's subtasks, and with them import_finisher. The import's task records its plan, `import_task`,
        before any of it runs, so the finisher can end the import even if the process running this one is lost.
        """
        subtask_ids = []
        group_queue = []
        for task in tasks:
            group_tasks = []
            previous_subtask_ids = list(subtask_ids)
            for group_task in task:
                # TODO: create 2 queues for new bulk import subtasks: bulk_import_subtask and bulk_import_subtask_root
                subtask_id = uuid()
                subtask_ids.append(subtask_id)
                args = (group_task['path'], group_task['username'], group_task['owner_type'], group_task['owner'],
                        group_task['resource_type'], group_task['files'], self.index)
                is_version = self.isolated_version and group_task['resource_type'] == 'Source Version'
                if self.isolated_version:
                    args = (*args, True, is_version, *((previous_subtask_ids, self.task_id) if is_version else ()))
                # sent only when false, so a worker of an older release isn't sent an argument it doesn't know
                kwargs = {} if self.update_if_exists else {'update_if_exists': False}
                if self.task_id and not is_version:  # so it adds its results to the import's summary as it ends
                    kwargs['import_task_id'] = self.task_id
                group_tasks.append(bulk_import_subtask.si(*args, **kwargs).set(task_id=subtask_id))
            if len(group_tasks) == 1:  # Prevent celery from converting group to a single task
                group_tasks.append(bulk_import_subtask_empty.si())

            group_queue.append(group(group_tasks))

        final_task_id = uuid()
        finisher = import_finisher.si(self.task_id).set(task_id=final_task_id, queue='concurrent')
        finisher.link_error(finisher.clone())  # once more if its own worker is lost
        group_queue.append(finisher)

        # We pass the final task id to be able to track the end of execution and track progress.
        final_task = AsyncResult(final_task_id)
        if import_task:
            import_task.import_task = final_task.as_tuple()
            import_task.subtask_ids = subtask_ids
            Task.objects.filter(id=self.task_id).update(
                result=json.dumps(import_task.model_dump(exclude={'summary'}), default=str))

        # Celery cannot handle chain of groups that have hundreds of tasks thus we use a task that schedules
        # a group of tasks once the previous group is done.
        bulk_import_queue.si(group_queue).apply_async(queue='concurrent', link_error=finisher)

        return final_task, subtask_ids

    def is_importable_file(self, file_name):
        return file_name.endswith('.json') and ((self.is_npm_import() and file_name.startswith('package/')
                                                 and file_name.count('/') == 1)
                                                or not self.is_npm_import())

    def categorize_resources(self, json_file, path, file_path, resource_types, resources):
        for resource_type in resource_types:
            if resource_type not in resources:
                resources.update({resource_type: {}})

        try:
            # a seed's lines are built as its subtasks read them, for its preflight to check the values they import
            parser = ijson.parse(
                json_file, multiple_values=True, allow_comments=True, use_float=bool(self.isolated_version))
            builder = None  # the current resource, built whole only for a seeding import
            # Expect {"resourceType": ""}{"resourceType": ""} or {"type": ""}{"type": ""}
            kind = ResourceKind()
            is_package_file = self.is_npm_import() and file_path  # one resource, as a package's file
            for prefix, event, value in parser:
                starts = kind.starts(event)
                is_read = kind.read(prefix, event, value)
                builder = self.collect_seeding_line(builder, starts, is_read, event, value)
                if is_read or (kind.fhir_type and is_package_file):
                    self.check_line(kind)
                    # Remember count of resources of the given type within a file
                    if kind.value in resource_types:
                        path_key = path + '/' + file_path if file_path else path
                        resources[kind.value][path_key] = resources[kind.value].get(path_key, 0) + 1
                        self.add_line_key(kind, path_key)
                    if is_package_file:
                        break
        except JSONError as json_error:
            raise JSONError(f'Failed to process {path}/{file_path}') from json_error

    def add_line_key(self, kind, path_key):
        """Keeps what a seed's Concept or Mapping line writes, so prepare_tasks runs lines of one resource together."""
        importer = self.LINE_KEY_IMPORTERS.get(kind.value)
        if self.isolated_version and importer:
            self.line_keys.setdefault(kind.value, {}).setdefault(path_key, []).append(
                importer.get_line_key(kind.fields))

    def merge_tasks_sharing_lines(self, resource_type, groups, ranges):
        """
        The subtasks of a resource type, those that hold lines writing the same resource made one, so two never write it
        at once. ranges: each subtask's (file, start, end) lines. Lines keep their order.
        """
        keys = self.line_keys.get(resource_type)
        if not keys:
            return groups
        roots = list(range(len(groups)))

        def find(index):
            while roots[index] != index:
                roots[index] = roots[roots[index]]
                index = roots[index]
            return index

        owners = {}
        for index, group_ranges in enumerate(ranges):
            for path_key, start, end in group_ranges:
                for key in keys.get(path_key, [])[start:end]:
                    if not key:
                        continue
                    if key not in owners:
                        owners[key] = index
                        continue
                    first, second = sorted((find(owners[key]), find(index)))
                    roots[second] = first
        merged = {}
        for index, subtask in enumerate(groups):
            root = find(index)
            if root in merged:
                merged[root]['files'].extend(subtask['files'])
            else:
                merged[root] = subtask
        return list(merged.values())

    def check_line(self, kind):
        """Refuses an OCL line, unless the import seeds a version and its type is written as the importers read it."""
        ocl_type = kind.get_ocl_type()
        if ocl_type and not self.isolated_version:
            raise ValidationError(IMPORT_TYPE_OCL_LINES)
        if ocl_type and ocl_type != kind.value:
            raise ValidationError(IMPORT_TYPE_LINE_TYPE)

    @staticmethod
    def starts_with_ocl_line(file):
        """Whether a file's first resource is an OCL line: not a FHIR resource, nor a package, which isn't JSON."""
        kind = ResourceKind()
        try:
            for prefix, event, value in ijson.parse(file, multiple_values=True, allow_comments=True):
                if kind.read(prefix, event, value) or kind.fhir_type:
                    return bool(kind.get_ocl_type())
        except (JSONError, UnicodeDecodeError):
            pass
        finally:
            file.seek(0)
        return False

    def collect_seeding_line(self, builder, starts, ends, event, value):  # pylint: disable=too-many-arguments
        """Builds each resource of a seeding import whole, for preflight to read as the importers will."""
        if not self.isolated_version:
            return None
        if starts:
            builder = ijson.ObjectBuilder()
        if builder is None:
            return None
        builder.event(event, value)
        if not ends:
            return builder
        line = builder.value
        if ResourceKind.of(line) == 'Source Version':
            self.version_lines.append(line)
        elif ResourceKind.of(line) in ('Concept', 'Mapping'):
            self.content_targets.add(Source.get_import_target(line))
            self.content_lines.append({key: line.get(key) for key in IsolatedVersionCommit.CONTENT_LINE_KEYS})
        elif ResourceKind.of(line) in ('CodeSystem', 'ConceptMap'):
            self.fhir_resources.append((line.get('url'), line.get('id')))
        elif ResourceKind.of(line) == 'Source':  # with the package's owner, as its subtask writes it
            self.source_line_uris.update(Source.get_import_target_uris([
                {'owner_type': self.owner_type, 'owner': self.owner, **line}]))
        return None


class ImportRequest:
    path: str
    user: UserProfile

    def __init__(self, owner_type, owner, username, resource_type):
        self.path = f'/{owner_type}/{owner}/{resource_type}/'
        self.user = UserProfile.objects.filter(username=username).first()


class ResourceImporter:
    # the order they import in: a collection version holds the references before it
    resource_importers = [OrganizationImporter, SourceImporter, SourceVersionImporter, ConceptImporter, MappingImporter,
                          CollectionImporter, ReferenceImporter, CollectionVersionImporter]
    converters = [CodeSystemConverter]
    result_type = [CREATED, UPDATED, FAILED, DELETED, NOT_FOUND, PERMISSION_DENIED, UNCHANGED, EXISTS]

    def __init__(self, indexer=None, isolated=False, write_refusals=None, update_if_exists=True):
        self.indexer = indexer  # collects the concepts and mappings imported with _index=False
        self.isolated = isolated
        self.update_if_exists = update_if_exists
        self.write_refusals = write_refusals  # the write checks the rows of one file share (BatchWriteRefusals)
        self.importer = None

    @staticmethod
    def get_resource_types():
        resource_types = []
        for resource_importer in ResourceImporter.resource_importers:
            resource_types.append(resource_importer.get_resource_type())
        return resource_types

    def import_resource(self, resource, username, owner_type, owner):
        resource_type = resource.get('resourceType', None)
        if resource_type:
            # Handle fhir resources
            url = resource.get('url')
            if resource_type == 'CodeSystem':
                # TODO: use url registry
                return self.import_code_system(
                    owner, owner_type, resource, resource_type, url, username, self.update_if_exists)
            if resource_type == 'ValueSet':
                # TODO: use url registry
                return self.import_value_set(
                    owner, owner_type, resource, resource_type, url, username, self.update_if_exists)
            if resource_type == 'ConceptMap':
                # TODO: use url registry
                return self.import_concept_map(
                    owner, owner_type, resource, resource_type, url, username, self.update_if_exists)
        else:
            # Handle other resources
            for resource_importer in self.resource_importers:
                if resource_importer.can_handle(resource):
                    user_profile = UserProfile.objects.get(username=username)
                    is_content = resource_importer in (ConceptImporter, MappingImporter)
                    importer = resource_importer(
                        resource, user_profile, self.update_if_exists, write_refusals=self.write_refusals,
                        **({'isolated': self.isolated} if is_content else {}))
                    self.importer = importer
                    result = importer.run()
                    if self.indexer:
                        self.indexer.add(get(importer, 'instance'))
                    return result
        return None

    @staticmethod
    def get_owner(owner_type, owner):
        if owner_type and owner_type.lower() in ['orgs', 'organization']:
            return Organization.objects.filter(mnemonic=owner).first()
        return UserProfile.objects.filter(username=owner).first()

    @staticmethod
    def can_edit_owner(owner, user):
        """Staff, the owner user, or a member of the owner org."""
        if not owner or not user:
            return False
        if user.is_staff:
            return True
        return owner.is_member(user) if isinstance(owner, Organization) else owner.id == user.id

    # pylint: disable=too-many-arguments
    @staticmethod
    def save_fhir_resource(serializer_class, existing, owner, resource, request, update_if_exists=True):
        """
        Updates need edit access on the existing repo, and no refusal from the capability policy (the WriteRefused
        then is the resource's result, as it is when the policy refuses a write that makes a repository private),
        creates need edit access on the owner. Without update_if_exists an existing repo is left alone (None).
        """
        if existing:
            if not existing.has_edit_access(request.user):
                return PERMISSION_DENIED
            if not update_if_exists:
                return None
            # the update saves onto the HEAD, whichever row has the canonical URL
            refusal = get_write_refusal(request.user, get_write_target(existing.head), WRITE_ACTION_EDIT)
            if refusal is not None:
                return WriteRefused(refusal)
            serializer = serializer_class(
                existing, data=resource, context={'request': request, 'holds_import_claim': True})
            result = UPDATED
        else:
            if not ResourceImporter.can_edit_owner(owner, request.user):
                return PERMISSION_DENIED
            serializer = serializer_class(
                data=resource, context={'request': request, 'owner': owner, 'holds_import_claim': True})
            result = CREATED
        if serializer.is_valid():
            try:
                serializer.save()
            except WriteRefused as ex:  # the capability policy refused making a repository private
                return ex
        return serializer.errors if serializer.errors else result

    # pylint: disable=too-many-arguments
    @staticmethod
    def import_concept_map(owner, owner_type, resource, resource_type, url, username, update_if_exists=True):
        source = ResourceImporter.find_existing_source(owner, owner_type, url)
        return ResourceImporter.save_fhir_resource(
            ConceptMapDetailSerializer, source.first(), ResourceImporter.get_owner(owner_type, owner), resource,
            ImportRequest(owner_type, owner, username, resource_type), update_if_exists)

    @staticmethod
    def get_fhir_source_uris(owner_type, owner, resources):
        """
        The sources CodeSystems and ConceptMaps write to, of (url, id): the one their url names, as import_code_system
        finds it, else the one they make, named by their id.
        """
        uris = set()
        owner_kind = 'org' if str(owner_type or '').lower() in ['orgs', 'organization'] else 'user'
        for url, resource_id in resources:
            if url is not None and (not isinstance(url, str) or '\x00' in url):
                continue  # not a url Postgres can look up: it fails as it imports, on its own
            try:
                existing = ResourceImporter.find_existing_source(owner, owner_type, url).first() if url else None
            except ValidationError:  # no such owner: the resource fails as it imports
                continue
            if existing:
                uris.add(existing.head.uri)
            elif resource_id:
                uris.add(Source.get_import_target_uri((owner_kind, owner, str(resource_id))))
        return uris

    @staticmethod
    def find_existing_source(owner, owner_type, url):
        org, user = None, None
        owner_object = ResourceImporter.get_owner(owner_type, owner)
        if isinstance(owner_object, Organization):
            org = owner_object
        else:
            user = owner_object

        if not org and not user:
            raise ValidationError(f"Cannot find owner of type {owner_type} and id {owner}")

        if org:
            source = Source.objects.filter(canonical_url=url, organization=org)
        else:
            source = Source.objects.filter(canonical_url=url, user=user)
        if not source:
            url = IdentifierSerializer.convert_fhir_url_to_ocl_uri(url, 'sources')
            if org:
                source = Source.objects.filter(uri=url, organization=org)
            else:
                source = Source.objects.filter(uri=url, user=user)
        return source

    # pylint: disable=too-many-arguments
    @staticmethod
    def import_value_set(owner, owner_type, resource, resource_type, url, username, update_if_exists=True):
        org, user = None, None
        owner_object = ResourceImporter.get_owner(owner_type, owner)
        if isinstance(owner_object, Organization):
            org = owner_object
        else:
            user = owner_object

        if not org and not user:
            raise ValidationError(f"Cannot find owner of type {owner_type} and id {owner}")

        if org:
            collection = Collection.objects.filter(canonical_url=url, organization=org)
        else:
            collection = Collection.objects.filter(canonical_url=url, user=user)

        if not collection:
            url = IdentifierSerializer.convert_fhir_url_to_ocl_uri(url, 'collections')
            if org:
                collection = Collection.objects.filter(uri=url, organization=org)
            else:
                collection = Collection.objects.filter(uri=url, user=user)
        return ResourceImporter.save_fhir_resource(
            ValueSetDetailSerializer, collection.first(), owner_object, resource,
            ImportRequest(owner_type, owner, username, resource_type), update_if_exists)

    # pylint: disable=too-many-arguments
    @staticmethod
    def import_code_system(owner, owner_type, resource, resource_type, url, username, update_if_exists=True):
        source = ResourceImporter.find_existing_source(owner, owner_type, url)
        return ResourceImporter.save_fhir_resource(
            CodeSystemDetailSerializer, source.first(), ResourceImporter.get_owner(owner_type, owner), resource,
            ImportRequest(owner_type, owner, username, resource_type), update_if_exists)


class ImporterSubtask:
    path: str
    username: str
    owner_type: str
    owner: str
    resource_type: str
    files: bytes
    progress: int
    indexer: ImportIndexer

    # pylint: disable=too-many-arguments
    def __init__(
            self, path, username, owner_type, owner, resource_type, files, index=True, isolated=False,
            isolated_version=False, previous_subtask_ids=None, import_task_id=None, update_if_exists=True):
        super().__init__()
        self.path = path
        self.username = username
        self.owner_type = owner_type
        self.owner = owner
        self.resource_type = resource_type
        self.files = files
        self.indexer = ImportIndexer(index, import_task_id)
        self.isolated = isolated
        self.isolated_version = isolated_version
        self.update_if_exists = update_if_exists
        self.previous_subtask_ids = previous_subtask_ids or []
        self.import_task_id = import_task_id
        self.dropped = None
        self.seen = {'concepts': set(), 'mappings': set()}
        self.assigned_hierarchy = {}
        self.hierarchy_map = {}

    def run(self):  # pylint: disable=too-many-branches
        results = []

        try:
            with open(self.path, 'rb') if self.path.startswith('/') else tempfile.NamedTemporaryFile() as temp:
                if not self.path.startswith('/'):  # not local file
                    request_path = self.path
                    if self.path.startswith(Importer.IMPORT_CACHE):
                        request_path = get_export_service().url_for(self.path)
                    remote_file = requests.get(request_path, stream=True)
                    if not remote_file.ok:
                        raise ImportError(f"Failed to GET {request_path}, responded with {remote_file.status_code}")
                    ImporterUtils.fetch_to_file(remote_file, temp)

                is_zipped, is_tarred = ImporterUtils.is_zipped_or_tarred(temp)
                if self.isolated_version:
                    self.collect_hierarchy_map(temp, is_zipped, is_tarred)

                if is_zipped:
                    self.import_zip(temp, results)

                elif is_tarred:
                    self.import_tar(temp, results)
                elif self.files:
                    self.import_files(temp, results)
        except Exception as ex:
            results_count = 0
            for file in self.files:
                start_index = file.get('start_index', 0)
                end_index = file.get('end_index', None)
                logger.exception("Failed to process %s(%s:%s) due to %s", file.get('filepath', ''), start_index,
                                 end_index, ex)
                if end_index:
                    count = end_index - start_index
                else:
                    count = None
                results_count += count
            if len(results) < results_count:
                results.extend([str(ex)] * (results_count - len(results)))

        self.indexer.finish()
        if self.isolated and not self.isolated_version:
            results.append({'seen': {
                **{key: sorted(value) for key, value in self.seen.items()}, 'hierarchy': self.assigned_hierarchy,
                'superseded': self.indexer.deferred_superseded_ids}})
        if self.import_task_id:
            try:
                ImportTask.add_progress(self.import_task_id, results)
            except Exception as ex:  # pylint: disable=broad-except
                logger.exception('Failed to record the progress of import %s due to %s', self.import_task_id, ex)
        return results

    def collect_hierarchy_map(self, temp, is_zipped, is_tarred):
        def collect(json_file):
            for item in ijson.items(json_file, '', multiple_values=True, allow_comments=True, use_float=True):
                if isinstance(item, dict) and ResourceKind.of(item) == 'Concept':
                    self.hierarchy_map.update(Concept.get_import_hierarchy_map([item], include_parentless=True))

        temp.seek(0)
        if is_zipped:
            with ZipFile(temp) as package:
                for info in package.infolist():
                    if info.filename.endswith('.json') and info.file_size:
                        with package.open(info) as json_file:
                            collect(json_file)
        elif is_tarred:
            with tarfile.open(fileobj=temp, mode='r') as package:
                for member in package.getmembers():
                    if member.name.endswith('.json') and member.size:
                        with package.extractfile(member) as json_file:
                            collect(json_file)
        else:
            collect(temp)
        temp.seek(0)

    def commit_isolated_version(self, version_line):
        commit = IsolatedVersionCommit(
            version_line, UserProfile.objects.get(username=self.username), True, hierarchy_map=self.hierarchy_map,
            import_task_id=self.import_task_id)
        for results in self.iter_previous_results():
            commit.add_subtask_results(results)
        result = commit.run()
        self.dropped = commit.dropped
        return result

    def iter_previous_results(self):
        """Each earlier subtask's results in turn, so only one is held at a time."""
        for task_id in self.previous_subtask_ids:
            result = AsyncResult(task_id).result
            yield result if isinstance(result, list) else [result]

    def import_zip(self, temp, results):
        with ZipFile(temp) as package:
            for file in self.files:
                start_index = file.get("start_index", 0)
                end_index = file.get("end_index", None)
                if end_index:
                    count = end_index - start_index
                else:
                    count = 1

                try:
                    with package.open(file.get("filepath")) as json_file:
                        result = self.import_resource(json_file, file.get("filepath"),
                                                      start_index,
                                                      end_index)
                        results.extend(result)
                except Exception as ex:
                    self.add_exception_to_results(file, start_index, end_index, count, ex, results)

    def import_tar(self, temp, results):
        with tarfile.open(fileobj=temp, mode='r') as package:
            for file in self.files:
                start_index = file.get("start_index", 0)
                end_index = file.get("end_index", None)
                if end_index:
                    count = end_index - start_index
                else:
                    count = 1

                try:
                    with package.extractfile(file.get("filepath")) as json_file:
                        result = self.import_resource(json_file, file.get("filepath"),
                                                      file.get("start_index", 0),
                                                      file.get("end_index", None))
                        results.extend(result)
                except Exception as ex:
                    self.add_exception_to_results(file, start_index, end_index, count, ex, results)

    def import_files(self, temp, results):
        for file in self.files:
            start_index = file.get("start_index", 0)
            end_index = file.get("end_index", None)
            if end_index:
                count = end_index - start_index
            else:
                count = 1
            try:
                result = self.import_resource(temp, file.get('filepath', ''),
                                              file.get('start_index', 0),
                                              file.get('end_index', None))
                results.extend(result)
            except Exception as ex:
                self.add_exception_to_results(file, start_index, end_index, count, ex, results)

    def add_seen(self, importer, result):
        versioned_object_id = importer.get_seen_versioned_object_id(result) if importer else None
        if versioned_object_id:
            self.seen['concepts' if isinstance(importer, ConceptImporter) else 'mappings'].add(versioned_object_id)
        if isinstance(importer, ConceptImporter):
            self.assigned_hierarchy.update(importer.get_assigned_hierarchy(result))

    @staticmethod
    def add_exception_to_results(file, start_index, end_index, count, ex, results):
        error = f"Failed to process {file.get('filepath', '')}({start_index}:{end_index}) " \
                f"due to: {ex}"
        logger.exception(error)
        results.extend([error] * count)

    def import_resource(self, json_file, filepath, start_index, end_index):  # pylint: disable=too-many-branches
        parse = self.move_to_start_index(json_file, start_index)

        if end_index:
            count = end_index - start_index
        else:
            count = None

        results = []
        write_refusals = BatchWriteRefusals()
        for resource in ijson.items(parse, '', multiple_values=True, allow_comments=True, use_float=True):
            if ResourceKind.of(resource) == self.resource_type:

                error = f'Failed to import resource with id {resource.get("id", None)} from {self.path}/' \
                        f'{filepath} to {self.owner_type}/{self.owner} by {self.username}'
                try:
                    if self.resource_type.lower() in ['source', 'collection']:
                        if 'owner_type' not in resource:
                            resource['owner_type'] = self.owner_type
                        if 'owner' not in resource:
                            resource['owner'] = self.owner
                    if str(resource.get('__action')).lower() == 'delete':
                        resource_importer, result = None, IMPORT_TYPE_DELETE_LINE
                    elif not resource.get('resourceType') and not self.isolated:  # an OCL line: only a seed's
                        resource_importer, result = None, IMPORT_TYPE_OCL_LINES
                    elif self.isolated_version and self.resource_type == 'Source Version':
                        resource_importer = None
                        result = self.commit_isolated_version(resource)
                    else:
                        resource_importer = ResourceImporter(
                            self.indexer, self.isolated, write_refusals, self.update_if_exists)
                        result = resource_importer.import_resource(
                            resource, self.username, self.owner_type, self.owner)
                    if result is False:
                        results.append(f'{error} due to: {json.dumps(BaseResourceImporter.get_line_errors(resource))}')
                    elif result is None and not self.update_if_exists:  # it exists and was left alone
                        results.append(EXISTS)
                    elif isinstance(result, int):
                        results.append(result)
                        self.add_seen(get(resource_importer, 'importer'), result)
                        if self.dropped is not None:
                            results.append({'dropped': self.dropped})
                    elif isinstance(result, WriteRefused):  # a failure, so the summary lists the policy's body
                        results.append(f'{error} due to: {json.dumps(result.detail, default=str)}')
                    else:
                        results.append(f'{error} due to: {result}')
                except Exception as e:
                    logger.exception(error)
                    results.append(f'{error} due to: {str(e)}')
                if count is not None:
                    count -= 1
                    if count <= 0:
                        break
        return results

    def move_to_start_index(self, json_file, start_index):
        json_file.seek(0)  # position at the beginning of file
        if start_index != 0:
            index = 0
            parse_events = ijson.parse(json_file, multiple_values=True, allow_comments=True, use_float=True)
            kind = ResourceKind()
            for prefix, event, value in parse_events:
                if kind.read(prefix, event, value) and kind.value == self.resource_type:
                    index += 1
                    if index == start_index:  # the pointer is at the next json top-level object
                        return parse_events
            # We should end up here only if no resources of the specified type
            return parse_events

        return json_file
