import json
import time
import uuid
from collections import deque
from datetime import datetime, timedelta, timezone as dt_timezone

from celery.result import GroupResult
from celery.states import PENDING
from celery.utils.log import get_task_logger

from django.conf import settings
from django.contrib.postgres.fields import ArrayField
from django.core.cache import cache as django_cache
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import F, Q
from django.utils import timezone
from ocldev.oclfleximporter import OclFlexImporter
from pydash import compact, get

from core.capabilities.constants import WRITE_ACTION_EDIT
from core.capabilities.exceptions import WriteRefused
from core.capabilities.writes import BatchWriteRefusals, get_own_write_action, get_write_target
from core.celery import app
from core.collections.models import Collection
from core.common import ERRBIT_LOGGER
from core.common.constants import HEAD, ALL, INDEX_BATCH_SIZE, BULK_INDEXING_PRIORITY
from core.common.exceptions import Http400
from core.common.models import BatchIndexRun
from core.common.tasks import bulk_import_parts_inline, delete_organization, batch_index_resources, \
    post_import_update_resource_counts, index_concepts_mapped_codes, get_batch_index_relations, \
    run_deferred_import_indexing
from core.common.utils import drop_version, is_url_encoded_string, encode_string, decode_string, to_parent_uri, chunks
from core.concepts.models import Concept
from core.importers.constants import DEFERRED_INDEX_LOCK_KEY, DEFERRED_INDEX_LOCK_SECONDS, \
    DEFERRED_INDEX_MAX_ATTEMPTS, DEFERRED_INDEX_RETRY_SECONDS, DEFERRED_INDEX_FLAGS_SECONDS, \
    DEFERRED_INDEX_REJECTED_RETRY_SECONDS, DEFERRED_INDEX_RUN_SECONDS, DEFERRED_INDEX_BEAT_SECONDS, \
    CONCEPT_IMPORT_ID_MATCHES_MANY
from core.mappings.models import Mapping
from core.orgs.models import Organization
from core.sources.constants import ISOLATED_METADATA_FIELDS, ISOLATED_VERSION_CONTENT_FAILED, \
    ISOLATED_VERSION_LINE_INVALID, ISOLATED_VERSION_EXISTS, ISOLATED_VERSION_NO_EDIT_ACCESS, SEEDED_FROM_IMPORT, \
    ISOLATED_VERSION_LARGE_DROP, ALLOW_LARGE_DROP, ISOLATED_VERSION_META_INVALID, HIERARCHY_ROOT_CANNOT_BE_DROPPED, \
    ISOLATED_VERSION_DELETE_LINE, ISOLATED_VERSION_LIST_FIELD_INVALID, SEED_FROM_IMPORT_NEEDS_UPDATE
from core.sources.models import Source
from core.tasks.models import Task
from core.users.models import UserProfile

logger = get_task_logger(__name__)


class ImportResults:
    def __init__(self, importer):
        self.json = json.loads(importer.import_results.to_json())
        self.detailed_summary = importer.import_results.get_detailed_summary()
        self.report = importer.import_results.display_report()

    def to_dict(self):
        return {
            'json': self.json,
            'detailed_summary': self.detailed_summary,
            'report': self.report
        }


class BaseImporter:
    # the lists of a result's lines that the task's summary counts as the import runs
    COUNTED_RESULTS = (
        'created', 'updated', 'deleted', 'invalid', 'failed', 'exists', 'not_found', 'permission_denied', 'unchanged')

    def __init__(
            self, content, username, update_if_exists, user=None, parse_data=True, set_user=True
    ):  # pylint: disable=too-many-arguments
        self.task = None
        self.input_list = []
        self.user = None
        self.result = None
        self.importer = None
        self.content = content
        self.username = username
        self.update_if_exists = update_if_exists
        if parse_data:
            self.populate_input_list()

        if set_user:
            self.set_user()
        if user:
            self.user = user

    def get_import_target_uris(self):
        return Source.get_import_target_uris(self.input_list)

    def claim_import_targets(self):
        """
        Claims the sources this import writes to for its task (Task.claim_import_targets). Returns why it can't run
        when another import into one of them hasn't finished, else None.
        """
        uris = sorted(Source.get_claimable_uris(self.get_import_target_uris(), self.user))
        refusal = Task.claim_import_targets(get(self, 'self_task_id'), uris, self.user)
        if refusal:
            return refusal
        if self.task and get(self, 'self_task_id'):  # so a later save of the task keeps the claim
            self.task.import_targets = uris or None
        return None

    def populate_input_list(self):
        if isinstance(self.content, list):
            self.input_list = self.content
        else:
            for line in self.content.splitlines():
                self.input_list.append(line if isinstance(line, dict) else json.loads(line))

    @staticmethod
    def get_lines(content):
        """
        The lines an importer reads `content` as, more forgivingly than populate_input_list. One that isn't JSON is left
        out: it fails the import. One nested too deeply to read here is refused: the import might still read it, and
        nothing would have said whose content it writes.
        """
        if isinstance(content, str):
            content = content.splitlines()
        for line in content if isinstance(content, list) else []:
            if isinstance(line, str):
                try:
                    line = json.loads(line)
                except ValueError:
                    continue
                except RecursionError as ex:
                    raise Http400('A line is nested too deeply.') from ex
            if isinstance(line, dict):
                yield line

    @classmethod
    def get_owners(cls, user, content):
        """
        Whose content an import writes: each of `user`'s organizations its lines name, and `user` for any other line,
        be it their own content, a line they may not import or the content of an organization the import itself
        creates. An Organization line writes no content: it creates an organization, or deletes one, which no file size
        changes.
        """
        organizations = {organization.mnemonic: organization for organization in user.organizations.all()}
        owners = {}
        for line in cls.get_lines(content):
            line_type = str(line.get('type')).lower()
            if line_type != 'organization':
                importer = ReferenceImporter if line_type == 'reference' else BaseResourceImporter
                owners[organizations.get(importer.get_line_org(line), user)] = True
        return list(owners) or [user]

    def set_user(self):
        self.user = UserProfile.objects.get(username=self.username)

    def run(self):
        raise NotImplementedError()


class BulkImport(BaseImporter):
    def __init__(self, content, username, update_if_exists):
        super().__init__(content, username, update_if_exists)
        self.initialize_importer()

    def initialize_importer(self):
        self.importer = OclFlexImporter(
            input_list=self.input_list,
            api_url_root=settings.API_BASE_URL,
            api_token=self.user.get_token(),
            do_update_if_exists=self.update_if_exists
        )

    def run(self):
        self.importer.process()
        self.result = ImportResults(self.importer)

        return self.result.to_dict()


CREATED = 1
UPDATED = 2
FAILED = 3
DELETED = 4
NOT_FOUND = 5
PERMISSION_DENIED = 6
UNCHANGED = 7
EXISTS = 8  # a package's line for something that exists and was left alone (an inline import's None)


class BaseResourceImporter:
    mandatory_fields = set()
    allowed_fields = []

    def __init__(  # pylint: disable=too-many-arguments
            self, data, user, update_if_exists=False, cache=None, isolated=False, write_refusals=None
    ):
        self.user = user
        self.data = data
        self.update_if_exists = update_if_exists
        self.queryset = None
        self.index_resources = False
        self.cache = cache if cache is not None else {}
        self.isolated = isolated
        self.write_refusals = write_refusals  # the write checks a batch shares; made on first use otherwise

    def get_write_refusal(self, repository, action=WRITE_ACTION_EDIT):
        """
        For a write to an existing `repository` the user has edit access to: the WriteRefused the line fails with when
        the capability policy refuses it, carrying the policy's body, or None to go ahead.
        """
        if self.write_refusals is None:
            self.write_refusals = BatchWriteRefusals()
        refusal = self.write_refusals.get(self.user, get_write_target(repository), action)
        return None if refusal is None else WriteRefused(refusal)

    @classmethod
    def can_handle(cls, obj):
        return isinstance(obj, dict) and obj.get('type', '').lower() == cls.get_resource_type().lower()

    @classmethod
    def get_line_errors(cls, line):
        """Each field an invalid line lacks (is_valid), in the words of the API's own answer."""
        if line.get('type'):
            for importer in cls.__subclasses__():
                if importer.can_handle(line):
                    missing = importer.mandatory_fields.difference(line)
                    return {field: ['This field is required.'] for field in sorted(missing)}
            return {'type': [f'"{line["type"]}" can\'t be imported.']}
        return {'type': ['This field is required.']}

    @staticmethod
    def get_resource_type():
        raise NotImplementedError()

    @staticmethod
    def get_line_key(line):  # pylint: disable=unused-argument
        """
        What a line writes, for an import to keep lines that write the same resource in one part, run in their order.
        '' when that isn't known from the line alone.
        """
        return ''

    @staticmethod
    def normalize_code(code):
        """One form of a code for a line key, however it's written: `A B`, `A%20B` and `a+b` are the same."""
        code = '' if code is None else str(code)  # an id of 0 is one
        while (decoded := decode_string(code)) != code:
            code = decoded
        return code.lower()

    def get(self, attr, default_value=None):
        return self.data.get(attr, default_value)

    def get_cached_parent_source(self):
        cache = self.cache.setdefault('source_by_owner', {})
        key = (self.get_owner_type_filter(), self.get('owner'), self.get('source'))
        if key not in cache:
            cache[key] = Source.objects.filter(
                **self.get_owner_filter(), mnemonic=self.get('source'), version=HEAD
            ).first()
        return cache[key]

    def parse(self):
        self.data = self.get_filter_allowed_fields()
        self.data['created_by'] = self.data['updated_by'] = self.user

    def get_filter_allowed_fields(self):
        return {k: v for k, v in self.data.items() if k in self.allowed_fields}

    def is_valid(self):
        return self.mandatory_fields.issubset(self.data.keys())

    def get_owner_type(self):
        return (self.get('owner_type', '') or '').lower()

    def is_user_owner(self):
        return self.get_owner_type() == 'user'

    def is_org_owner(self):
        return self.get_owner_type() == 'organization'

    def get_owner_type_filter(self):
        if self.is_user_owner():
            return 'user__username'

        return 'organization__mnemonic'

    @classmethod
    def get_line_org(cls, line):
        """
        The mnemonic of the organization whose repository `line` writes to, as its importer finds that repository
        (get_owner_type_filter). None for a user's.
        """
        owner = line.get('owner')
        return None if owner is None or str(line.get('owner_type')).lower() == 'user' else str(owner)

    def get_owner_filter(self):
        """A line without an owner finds no repository: None would find one whose owner is of the other type."""
        owner = self.get('owner')
        return {self.get_owner_type_filter(): '' if owner is None else owner}

    def get_owner(self):
        owner = self.get('owner')

        if self.is_org_owner():
            return Organization.objects.filter(mnemonic=owner).first()

        return UserProfile.objects.filter(username=owner).first()

    def exists(self):
        return False

    def is_left_alone(self):
        """An existing resource an import told not to update: its line's result is None, already there."""
        return not self.update_if_exists and self.exists()

    def clean(self):
        if not self.is_valid():
            return False
        if self.exists():
            return None

        self.parse()
        return True

    def run(self):
        is_clean = self.clean()
        if not is_clean:
            return is_clean

        return self.process()

    def process(self):
        raise NotImplementedError()

    def track_result(self, result):
        """A code dropped from HEAD that any import updates, or sends unchanged, is back in HEAD."""
        if result in (UPDATED, UNCHANGED) and get(self, 'instance.versioned_object_id'):
            if not self.instance.versioned_object.is_active:
                self.instance.restore_to_head()
        return result

    def get_seen_versioned_object_id(self, result):
        if self.isolated and result in (CREATED, UPDATED, UNCHANGED, DELETED):
            return get(self, 'instance.versioned_object_id')
        return None

    def retire_resource(self, resource):
        """
        Retires a concept or mapping and keeps the version the retire saved as the instance, marked by that save with
        the versions it demoted, as process() keeps what it saves. All are left deferred (_index=False) when the latest
        version was. Like what process() saves, it's left for the count job (_counted=None). Returns the line's result.
        """
        if resource.versioned_object.retired:
            return UNCHANGED
        prev_latest = resource.get_latest_version()
        errors = resource.retire(
            self.user, self.data.get('update_comment') or self.data.get('comment'), self.data.get('retire_reason'),
            index=get(prev_latest, '_index', True), counted=None
        )
        self.instance = get(resource, 'last_retire_version') or resource.get_latest_version()
        return errors or self.track_result(DELETED)


class OrganizationImporter(BaseResourceImporter):
    mandatory_fields = {'id', 'name'}
    allowed_fields = ["id", "company", "extras", "location", "name", "public_access", "website"]

    @staticmethod
    def get_resource_type():
        return 'Organization'

    def exists(self):
        return self.get_queryset().exists()

    def get_queryset(self):
        return Organization.objects.filter(mnemonic=self.get('id'))

    def parse(self):
        super().parse()
        self.data['mnemonic'] = self.data.pop('id')

    def process(self):
        if not self.exists():
            if Organization.objects.filter(mnemonic__iexact=self.data['mnemonic']).exists():
                return FAILED  # org names are unique regardless of case
            org = Organization.objects.create(**self.data)
            org.members.add(org.created_by)
            if org:
                return CREATED
            return FAILED
        return None

    def delete(self):
        if self.exists():
            org = self.get_queryset().first()
            if org.has_admin_access(self.user):
                if not self.update_if_exists:
                    return None
                org.updated_by = self.user
                org.save(update_fields=['updated_by'])
                return FAILED if delete_organization(org.id) is False else DELETED
            return PERMISSION_DENIED
        return NOT_FOUND


class SourceImporter(BaseResourceImporter):
    mandatory_fields = {'id', 'name', 'owner_type', 'owner'}
    allowed_fields = [
        "id", "short_code", "name", "full_name", "description", "source_type", "custom_validation_schema",
        "public_access", "default_locale", "supported_locales", "website", "extras", "external_id",
        'canonical_url', 'identifier', 'contact', 'jurisdiction', 'publisher', 'purpose', 'copyright',
        'revision_date', 'text', 'content_type', 'supplements', 'supplement_type', 'supplement_global',
        'experimental', 'case_sensitive', 'collection_reference', 'hierarchy_meaning', 'compositional',
        'version_needed', 'meta', 'properties', 'filters'
    ]

    @staticmethod
    def get_resource_type():
        return 'Source'

    def exists(self):
        return self.get_queryset().exists()

    def get_queryset(self):
        return Source.objects.filter(
            **self.get_owner_filter(), mnemonic=self.get('id')
        )

    def parse(self):
        owner_type = self.get('owner_type').lower()
        owner = self.get_owner()

        super().parse()

        self.data['mnemonic'] = self.data.pop('id')
        self.data[owner_type] = owner
        self.data['version'] = HEAD

        supported_locales = self.get('supported_locales')
        if isinstance(supported_locales, str):
            self.data['supported_locales'] = supported_locales.split(',')

        self.data.pop('short_code', None)

    def process(self):
        source = Source(**self.data)
        if source.has_parent_edit_access(self.user):
            try:
                errors = Source.persist_new(source, self.user)
            except WriteRefused as ex:  # a new private repository the capability policy refused: the line's result
                return ex
            return errors or CREATED
        return PERMISSION_DENIED

    def delete(self):
        if self.exists():
            source = self.get_queryset().first()
            try:
                if source.has_parent_edit_access(self.user):
                    if not self.update_if_exists:
                        return None
                    # deleting the HEAD deletes the repository; deleting another version is an edit
                    refusal = self.get_write_refusal(source, get_own_write_action(source, 'DELETE', None))
                    if refusal is not None:
                        return refusal
                    source.delete()
                    return DELETED
                return PERMISSION_DENIED
            except Exception as ex:
                return {'errors': ex.args}

        return NOT_FOUND


class SourceVersionImporter(BaseResourceImporter):
    mandatory_fields = {"id"}
    allowed_fields = [
        "id", "released", "name", "default_locale", "supported_locales", "extras",
        *ISOLATED_METADATA_FIELDS
    ]

    @staticmethod
    def get_resource_type():
        return 'Source Version'

    def exists(self):
        return Source.objects.filter(
            **self.get_owner_filter(), mnemonic=self.get('source'), version=self.get('id')
        ).exists()

    def parse(self):
        owner_type = self.get('owner_type').lower()
        owner = self.get_owner()
        source = self.get('source')

        super().parse()

        self.data['version'] = self.data.pop('id')
        self.data['mnemonic'] = source
        self.data[owner_type] = owner
        supported_locales = self.data.get('supported_locales')
        if isinstance(supported_locales, str):
            self.data['supported_locales'] = supported_locales.split(',')

    def __init__(  # pylint: disable=too-many-arguments
            self, data, user, update_if_exists=False, cache=None, isolated_version=False, import_task_id=None,
            write_refusals=None):
        super().__init__(data, user, update_if_exists, cache=cache, write_refusals=write_refusals)
        self.isolated_version = isolated_version
        self.import_task_id = import_task_id

    def process(self):
        source = Source(**self.data)
        self.set_head_defaults(source)
        try:
            self.validate_metadata(self.data)
        except ValidationError as ex:
            return ex.message_dict
        if self.isolated_version:
            source.seeded_from = {'type': SEEDED_FROM_IMPORT, 'task': self.import_task_id}
        source._metadata_fields = list(self.data.keys())  # pylint: disable=protected-access
        if source.has_parent_edit_access(self.user):
            refusal = self.get_write_refusal(source)
            if refusal is not None:
                return refusal
            errors = Source.persist_new_version(source, self.user, holds_import_claim=True)
            return errors or CREATED
        return PERMISSION_DENIED


    @staticmethod
    def validate_metadata(line):
        """
        The checks a source's save runs, on the metadata a version line sets; persisting a version skips them. Values
        a version takes from HEAD aren't checked again.
        """
        for field in ('properties', 'filters', 'match_algorithms'):
            if line.get(field) is not None and not isinstance(line[field], list):
                raise ValidationError({field: [ISOLATED_VERSION_LIST_FIELD_INVALID.format(field=field)]})
        probe = Source(**{field: line[field] for field in ISOLATED_METADATA_FIELDS if field in line})
        probe.clean_properties()
        probe.clean_filters()
        if 'match_algorithms' in line:
            probe.clean_match_algorithms()
        if not SourceVersionImporter.is_valid_meta(probe.meta):
            raise ValidationError({'meta': [ISOLATED_VERSION_META_INVALID]})

    @staticmethod
    def is_valid_meta(meta):
        """meta is an object, and its display.concept_filter_order, which source responses read, a list of codes."""
        if meta is None:
            return True
        if not isinstance(meta, dict):
            return False
        display = meta.get('display')
        if display is None:
            return True
        if not isinstance(display, dict):
            return False
        filter_order = display.get('concept_filter_order')
        return filter_order is None or (
            isinstance(filter_order, list) and all(isinstance(code, str) for code in filter_order))

    def set_head_defaults(self, source):
        """What the line leaves out comes from HEAD, as for POST .../versions/."""
        head = source.head
        if not head:
            return
        for field in ('meta', 'properties', 'filters'):
            if field not in self.data:
                setattr(source, field, getattr(head, field))
        if 'match_algorithms' not in self.data:
            source.match_algorithms = head.get_match_algorithms_for_new_version()


class MappingIdentity:
    """
    Which saved mapping a line without an id is: its map type, then each end by the concept its URL resolves to, or
    by its code within the same source, which finds a mapping saved before that concept existed or resolved. A code
    or to_source_url the line names is required as well. MappingImporter queries with it (as_q) and MappingMatcher
    checks HEAD's rows with it (matches), so an import and a seed's preflight find the same mapping.
    """
    ENDS = ('from', 'to')

    def __init__(self, line, get_concept_id, get_source_id):
        """get_concept_id(versionless concept URL) and get_source_id(source URL): the ids they resolve to, or None."""
        self.map_type = line.get('map_type')
        self.ends = {}
        for end in self.ENDS:
            url = drop_version(line.get(f'{end}_concept_url') or '')
            code = line.get(f'{end}_concept_code')
            named_source_url = line.get('to_source_url') if end == 'to' else None
            source_url = named_source_url or (to_parent_uri(url) if url else None)
            self.ends[end] = {
                'concept_id': get_concept_id(url) if url else None,
                'codes': self.variations(code) if code else ({self.last_segment(url)} if url else set()),
                'requires_code': bool(code),
                'source_url': drop_version(source_url) if source_url else None,
                'source_id': get_source_id(source_url) if source_url else None,
                'requires_source': bool(named_source_url),
            }

    @staticmethod
    def variations(code):
        code = str(code)
        return {*Concept.get_encoded_str_variations(code), code.replace(' ', '+')}

    @staticmethod
    def last_segment(url):
        return compact(url.split('/'))[-1]

    @property
    def from_concept_id(self):
        return self.ends['from']['concept_id']

    @property
    def from_codes(self):
        return self.ends['from']['codes']

    @staticmethod
    def get_same_source_q(end, spec):
        """Unlinked and saved with the URL, or linked to the source the URL resolves to, as saving it would."""
        criteria = Q(**{f'{end}_source__isnull': True, f'{end}_source_url': spec['source_url']})
        return criteria | Q(**{f'{end}_source_id': spec['source_id']}) if spec['source_id'] else criteria

    @staticmethod
    def is_same_source(row, end, spec):
        if row[f'{end}_source_id']:
            return row[f'{end}_source_id'] == spec['source_id']
        return row[f'{end}_source_url'] == spec['source_url']

    def get_end_q(self, end):
        spec = self.ends[end]
        by_code = Q(**{f'{end}_concept_code__in': sorted(spec['codes'])}) if spec['codes'] else Q()
        if spec['source_url']:
            by_code &= self.get_same_source_q(end, spec)
        criteria = by_code
        if spec['concept_id']:
            criteria = Q(**{f'{end}_concept__versioned_object_id': spec['concept_id']}) | by_code
        if spec['requires_code']:
            criteria &= Q(**{f'{end}_concept_code__in': sorted(spec['codes'])})
        if spec['requires_source']:
            criteria &= self.get_same_source_q(end, spec)
        return criteria

    def as_q(self):
        criteria = Q(map_type=self.map_type)
        for end in self.ENDS:
            criteria &= self.get_end_q(end)
        return criteria

    def end_matches(self, row, end):
        spec = self.ends[end]
        by_code = (not spec['codes'] or row[f'{end}_concept_code'] in spec['codes']) and (
            not spec['source_url'] or self.is_same_source(row, end, spec))
        matched = by_code or bool(
            spec['concept_id'] and row[f'{end}_concept__versioned_object_id'] == spec['concept_id'])
        if spec['requires_code'] and row[f'{end}_concept_code'] not in spec['codes']:
            return False
        if spec['requires_source'] and not self.is_same_source(row, end, spec):
            return False
        return matched

    def matches(self, row):
        return row['map_type'] == self.map_type and all(self.end_matches(row, end) for end in self.ENDS)


class MappingMatcher:
    """
    Which of HEAD's mappings an import's lines would update, found as MappingImporter finds them: by id, else by map
    type, the from concept or its source and code, and the target concept, code or source the line names. Of several
    matches, the importer updates the first one not retired, else the newest, with the lines before it already applied.
    """
    FIELDS = ('id', 'mnemonic', 'retired', 'is_active', 'map_type', 'from_concept__versioned_object_id',
              'from_concept_code', 'from_source_id', 'from_source_url', 'to_concept__versioned_object_id',
              'to_concept_code', 'to_source_id', 'to_source_url')

    def __init__(self, head):
        self.rows, self.by_mnemonic, self.by_from_id, self.by_from_code = {}, {}, {}, {}
        for row in head.mappings_set.filter(id=F('versioned_object_id')).values(*self.FIELDS):
            self.rows[row['id']] = row
            self.by_mnemonic[row['mnemonic']] = row['id']
            from_key = (row['map_type'], row['from_concept__versioned_object_id'])
            self.by_from_id.setdefault(from_key, []).append(row['id'])
            self.by_from_code.setdefault((row['map_type'], row['from_concept_code']), []).append(row['id'])

    @property
    def active_ids(self):
        return {row_id for row_id, row in self.rows.items() if row['is_active']}

    def kept(self, lines):
        """The ids of HEAD's active mappings these lines would update."""
        unnamed = [line for line in lines if line.get('id') in (None, '')]
        concept_urls = {drop_version(line.get(key)) for line in unnamed
                        for key in ('from_concept_url', 'to_concept_url') if line.get(key)}
        resolved = {uri: concept_id for uri, (concept_id, _) in Concept.get_versioned_objects_by_uri(
            concept_urls).items()}
        source_ids = {}

        def get_source_id(url):
            if url not in source_ids:
                source_ids[url] = MappingImporter.get_source_id_by_url(url)
            return source_ids[url]

        kept = set()
        for line in lines:
            if line.get('id') not in (None, ''):
                row_id = self.by_mnemonic.get(str(line['id']))
            else:
                row_id = self.choose(self.get_candidates(MappingIdentity(line, resolved.get, get_source_id)))
            if row_id:
                # a seeding import leaves a field it doesn't send at its default, so the next line sees this
                self.rows[row_id]['retired'] = line.get('retired') in (True, 'true', 'True')
                if self.rows[row_id]['is_active']:
                    kept.add(row_id)
        return kept

    def get_candidates(self, identity):
        """The rows the identity matches, looked up by its from concept and from codes."""
        candidates = list(self.by_from_id.get((identity.map_type, identity.from_concept_id), [])) if \
            identity.from_concept_id else []
        for code in identity.from_codes:
            candidates += self.by_from_code.get((identity.map_type, code), [])
        return [row_id for row_id in dict.fromkeys(candidates) if identity.matches(self.rows[row_id])]

    def choose(self, candidates):
        if len(candidates) <= 1:
            return candidates[0] if candidates else None
        not_retired = [row_id for row_id in candidates if not self.rows[row_id]['retired']]
        return min(not_retired) if not_retired else max(candidates)


class IsolatedVersionRollback(Exception):
    def __init__(self, result):
        super().__init__(result)
        self.result = result


class IsolatedVersionCommit:
    """
    The last step of an import that seeds a version, shared by every import path. HEAD's hierarchy replacement, the drop
    of what the import didn't contain and the version share one transaction. preflight() runs the same checks before
    any content imports.
    """

    CONTENT_LINE_KEYS = (
        'type', 'id', '__action', 'owner', 'owner_type', 'source', 'map_type', 'from_concept_url', 'to_concept_url',
        'from_concept_code', 'to_concept_code', 'to_source_url')

    def __init__(  # pylint: disable=too-many-arguments
            self, version_line, user, update_if_exists=False, hierarchy_map=None, seen_concept_ids=None,
            seen_mapping_ids=None, content_failures=0, import_task_id=None):
        self.version_line = {key: value for key, value in version_line.items() if key != ALLOW_LARGE_DROP}
        self.allow_large_drop = version_line.get(ALLOW_LARGE_DROP) in (True, 'true')
        self.dropped = None
        self.import_task_id = import_task_id
        self.user = user
        self.update_if_exists = update_if_exists
        self.hierarchy_map = hierarchy_map or {}
        self.seen_concept_ids = set(seen_concept_ids or [])
        self.seen_mapping_ids = set(seen_mapping_ids or [])
        self.superseded_ids = {'concept': set(), 'mapping': set()}  # ImportIndexer.deferred_superseded_ids
        self.content_failures = content_failures

    def add_seen(self, seen):
        self.seen_concept_ids.update(get(seen, 'concepts') or [])
        self.seen_mapping_ids.update(get(seen, 'mappings') or [])
        self.hierarchy_map.update(get(seen, 'hierarchy') or {})
        for resource, ids in (get(seen, 'superseded') or {}).items():
            self.superseded_ids[resource].update(ids)

    def add_runner_result(self, result):
        """Folds in one BulkImportInline part's result, so the parts are read once and not kept."""
        self.add_seen(get(result, 'seen'))
        self.content_failures += sum(len(get(result, f'json.{key}') or []) for key in BulkImportInline.FAILURE_KEYS)

    def add_failed_part(self):
        self.content_failures += 1

    def add_subtask_results(self, results):
        """Folds in one archive subtask's results: a status per resource, and a dict of the ids it saw."""
        for result in results:
            if isinstance(result, dict):
                self.add_seen(get(result, 'seen'))
            elif result not in (CREATED, UPDATED, UNCHANGED, DELETED):
                self.content_failures += 1

    def get_head(self):
        owner_kind, owner, source = Source.get_import_target(self.version_line)
        owner_filter = 'user__username' if owner_kind == 'user' else 'organization__mnemonic'
        return Source.objects.filter(**{owner_filter: owner}, mnemonic=source, version=HEAD).first()

    def get_rejection(self, importer, needs_head=True):
        """
        (True, result) when this version would be rejected: a WriteRefused when the capability policy refuses an edit
        of HEAD, before anything changes it. A HEAD the import itself creates isn't there yet.
        """
        is_clean = importer.clean()
        if not is_clean:
            return True, is_clean
        head = self.get_head()
        if (needs_head and not head) or (head and not head.has_edit_access(self.user)):
            return True, PERMISSION_DENIED
        refusal = importer.get_write_refusal(head) if head else None
        if refusal is not None:
            return True, refusal
        return False, None

    def preflight(self, content_lines=()):
        """
        Runs before any content imports, so a version that would be rejected leaves HEAD untouched. content_lines are
        the import's Concept and Mapping lines, for what HEAD would lose.
        """
        if not self.update_if_exists:
            raise ValidationError({'__all__': [SEED_FROM_IMPORT_NEEDS_UPDATE]})
        importer = SourceVersionImporter({**self.version_line}, self.user, self.update_if_exists, isolated_version=True)
        rejected, result = self.get_rejection(importer, needs_head=False)
        if isinstance(result, WriteRefused):
            raise result
        if rejected:
            raise ValidationError(result if isinstance(result, dict) else {'__all__': [{
                False: ISOLATED_VERSION_LINE_INVALID, None: ISOLATED_VERSION_EXISTS,
                PERMISSION_DENIED: ISOLATED_VERSION_NO_EDIT_ACCESS}[result]]})
        SourceVersionImporter.validate_metadata(self.version_line)
        head = self.get_head()
        if head:
            self.check_planned_drop(head, content_lines)

    def check_planned_drop(self, head, content_lines):
        """
        Refuses, before any content imports, a file with a delete line, one that leaves out HEAD's hierarchy root, or
        one that leaves out at least SEED_FROM_IMPORT_LARGE_DROP_MIN of HEAD's codes and more than its percent of them,
        unless allow_large_drop. A mapping line without an id keeps the one HEAD mapping it would update.
        """
        if any((line.get('__action', '') or '').lower() == 'delete' for line in content_lines):
            raise ValidationError({'__all__': [ISOLATED_VERSION_DELETE_LINE]})
        concept_lines = [line for line in content_lines if (line.get('type', '') or '').lower() == 'concept']
        mapping_lines = [line for line in content_lines if (line.get('type', '') or '').lower() == 'mapping']
        concept_ids = set()
        for line in concept_lines:
            if line.get('id') not in (None, ''):
                line_id = str(line['id'])
                concept_ids.add(line_id if is_url_encoded_string(line_id) else encode_string(line_id, safe=''))
        head_concepts = set(head.concepts_set.filter(
            id=F('versioned_object_id'), is_active=True).values_list('mnemonic', flat=True))
        root_mnemonic = get(head, 'hierarchy_root.mnemonic')
        if root_mnemonic and root_mnemonic in head_concepts and root_mnemonic not in concept_ids:
            raise ValidationError({'hierarchy_root': [HIERARCHY_ROOT_CANNOT_BE_DROPPED]})
        matcher = MappingMatcher(head)
        head_mappings = matcher.active_ids
        dropped = {
            'concepts': len(head_concepts - concept_ids),
            'mappings': len(head_mappings - matcher.kept(mapping_lines))
        }
        total = dropped['concepts'] + dropped['mappings']
        if not self.allow_large_drop and total >= settings.SEED_FROM_IMPORT_LARGE_DROP_MIN and \
                total * 100 > settings.SEED_FROM_IMPORT_LARGE_DROP_PERCENT * (len(head_concepts) + len(head_mappings)):
            raise ValidationError({'__all__': [ISOLATED_VERSION_LARGE_DROP.format(**dropped)]})

    def run(self):
        if self.content_failures:
            return {'__all__': [ISOLATED_VERSION_CONTENT_FAILED]}
        importer = SourceVersionImporter(
            {**self.version_line}, self.user, self.update_if_exists, isolated_version=True,
            import_task_id=self.import_task_id)
        rejected, result = self.get_rejection(importer)
        if rejected:
            return result
        head = self.get_head()
        try:
            with transaction.atomic():
                Concept.reconcile_import_hierarchy(self.hierarchy_map, self.user, replace_head=True)
                self.dropped = head.drop_unseen_children(self.seen_concept_ids, self.seen_mapping_ids)
                result = importer.process()
                if result != CREATED:
                    raise IsolatedVersionRollback(result)
        except IsolatedVersionRollback as ex:
            self.dropped = None  # rolled back: HEAD kept everything
            return ex.result
        except ValidationError as ex:
            self.dropped = None
            return get(ex, 'message_dict') or {'__all__': ex.messages}
        # once the version is created: a rejected seed leaves them to the import's deferral, as their replacements
        transaction.on_commit(lambda: head.queue_reindex(
            self.superseded_ids['concept'], self.superseded_ids['mapping'], user=self.user))
        return CREATED


class CollectionImporter(BaseResourceImporter):
    mandatory_fields = {'id', 'name', 'owner_type', 'owner'}
    allowed_fields = [
        "id", "short_code", "name", "full_name", "description", "collection_type", "custom_validation_schema",
        "public_access", "default_locale", "supported_locales", "website", "extras", "external_id",
        'canonical_url', 'identifier', 'contact', 'jurisdiction', 'publisher', 'purpose', 'copyright',
        'revision_date', 'text', 'immutable', 'experimental', 'locked_date', 'meta',
    ]

    @staticmethod
    def get_resource_type():
        return 'Collection'

    def exists(self):
        return self.get_queryset().exists()

    def get_queryset(self):
        return Collection.objects.filter(
            **self.get_owner_filter(), mnemonic=self.get('id')
        )

    def parse(self):
        owner_type = self.get('owner_type').lower()
        owner = self.get_owner()

        super().parse()

        self.data['mnemonic'] = self.data.pop('id')
        self.data[owner_type] = owner
        self.data['version'] = HEAD

        supported_locales = self.get('supported_locales')
        if isinstance(supported_locales, str):
            self.data['supported_locales'] = supported_locales.split(',')

        self.data.pop('short_code', None)

    def process(self):
        coll = Collection(**self.data)
        if coll.has_parent_edit_access(self.user):
            try:
                errors = Collection.persist_new(coll, self.user)
            except WriteRefused as ex:  # a new private repository the capability policy refused: the line's result
                return ex
            return errors or CREATED
        return PERMISSION_DENIED

    def delete(self):
        if self.exists():
            collection = self.get_queryset().first()
            try:
                if collection.has_parent_edit_access(self.user):
                    if not self.update_if_exists:
                        return None
                    # deleting the HEAD deletes the repository; deleting another version is an edit
                    refusal = self.get_write_refusal(collection, get_own_write_action(collection, 'DELETE', None))
                    if refusal is not None:
                        return refusal
                    collection.delete()
                    return DELETED
                return PERMISSION_DENIED
            except Exception as ex:
                return {'errors': ex.args}

        return NOT_FOUND


class CollectionVersionImporter(BaseResourceImporter):
    mandatory_fields = {"id"}
    allowed_fields = ["id", "external_id", "description", "released"]

    @staticmethod
    def get_resource_type():
        return 'Collection Version'

    def exists(self):
        return Collection.objects.filter(
            **self.get_owner_filter(), mnemonic=self.get('collection'), version=self.get('id')
        ).exists()

    def parse(self):
        owner_type = self.get('owner_type').lower()
        owner = self.get_owner()
        collection = self.get('collection')

        super().parse()

        self.data['version'] = self.data.pop('id')
        self.data['mnemonic'] = collection
        self.data[owner_type] = owner

    def process(self):
        coll = Collection(**self.data)
        if coll.has_parent_edit_access(self.user):
            refusal = self.get_write_refusal(coll)
            if refusal is not None:
                return refusal
            errors = Collection.persist_new_version(obj=coll, user=self.user, sync=True)
            return errors or CREATED
        return PERMISSION_DENIED


class ConceptImporter(BaseResourceImporter):
    mandatory_fields = {"concept_class"}
    allowed_fields = [
        "id", "external_id", "concept_class", "datatype", "names", "descriptions", "retired", "extras",
        "parent_concept_urls", 'update_comment', 'comment', 'retire_reason', 'mappings'
    ]

    @staticmethod
    def get_resource_type():
        return 'Concept'

    @staticmethod
    def get_line_key(line):
        """Its id, whatever its case, type or encoding. '' without one: the concept it makes is a new one."""
        return BaseResourceImporter.normalize_code(get(line, 'id'))

    def __init__(  # pylint: disable=too-many-arguments
            self, data, user, update_if_exists, skip_hierarchy_tasks=False, cache=None, isolated=False,
            write_refusals=None
    ):
        super().__init__(
            data, user, update_if_exists, cache=cache, isolated=isolated, write_refusals=write_refusals)
        self.skip_hierarchy_tasks = skip_hierarchy_tasks
        self.version = False
        self.instance = None
        self.assigns_id = not get(data, 'id')
        self.line_parent_urls = get(data, 'parent_concept_urls') or []

    def get_assigned_hierarchy(self, result):
        """A new concept's parents when the import assigned its id, so the version commit can link it."""
        if self.isolated and self.assigns_id and result == CREATED and get(self, 'instance.uri'):
            return {drop_version(self.instance.uri): self.line_parent_urls}
        return {}

    def exists(self):
        return self.get_queryset().exists()

    def get_queryset(self):
        if self.queryset:
            return self.queryset

        parent_uri = f'/{"users" if self.is_user_owner() else "orgs"}/{self.get("owner")}/sources/{self.get("source")}/'
        mnemonic = self.get('id')
        if mnemonic and not is_url_encoded_string(mnemonic):
            mnemonic = encode_string(mnemonic, safe='')
        self.queryset = Concept.objects.filter(
            parent__uri=parent_uri, mnemonic=mnemonic, id=F('versioned_object_id')
        ).order_by(*Concept.RESOLVE_ORDER)  # the concept the hierarchy step resolves the id to
        return self.queryset

    def get_twins_error(self):
        """
        The line's failure when more than one live concept in its source has its id: it can't tell which to write. A
        retired or dropped duplicate leaves it to the live one (Concept.RESOLVE_ORDER), as the hierarchy step resolves
        it.
        """
        # iterated, not counted: the rows are already read, as get_queryset keeps them
        if sum(concept.is_active and not concept.retired for concept in self.get_queryset()) > 1:
            return {'__all__': [CONCEPT_IMPORT_ID_MATCHES_MANY.format(self.get('mnemonic', self.get('id')))]}
        return None

    def parse(self):
        source = self.get_cached_parent_source()
        super().parse()
        self.data['mappings_payload'] = self.data.pop('mappings', [])
        self.data['parent'] = source
        self.data['mnemonic'] = str(self.data.pop('id', ''))
        if not is_url_encoded_string(self.data['mnemonic']):
            self.data['mnemonic'] = encode_string(self.data['mnemonic'], safe='')
        for locale in [*(self.data.get('names', []) or []), *(self.data.get('descriptions', []) or [])]:
            locale.pop('checksum', None)

    def clean(self):
        if not self.is_valid():
            return False
        if self.exists() and self.update_if_exists:
            self.version = True

        self.parse()
        return True

    def process(self):  # pylint: disable=too-many-return-statements
        parent = self.data.get('parent')
        errors = {}
        if not parent:
            errors['source'] = 'Not Found'
            return errors
        if parent.has_edit_access(self.user):
            if self.is_left_alone():
                return None
            refusal = self.get_write_refusal(parent)
            if refusal is not None:
                return refusal
            if self.version:
                twins_error = self.get_twins_error()
                if twins_error:
                    return twins_error
                self.instance = self.get_queryset().first().clone()
                self.instance._counted = None  # pylint: disable=protected-access
                self.instance._index = False  # pylint: disable=protected-access
                errors = Concept.create_new_version_for(
                    instance=self.instance, data=self.data, user=self.user, create_parent_version=False,
                    add_prev_version_children=False, isolated=self.isolated
                )
                if errors and Concept.is_standard_checksum_error(errors):
                    return self.track_result(UNCHANGED)
                return errors or self.track_result(UPDATED)

            if 'update_comment' in self.data:
                self.data['comment'] = self.data['update_comment']
                self.data.pop('update_comment')
            persist_data = {**self.data, '_counted': None, '_index': False}
            if self.skip_hierarchy_tasks or self.isolated:  # a seeding import links them when it commits
                persist_data['_skip_hierarchy_tasks'] = True
            self.instance = Concept.persist_new(
                data=persist_data,
                user=self.user, create_parent_version=False)
            if self.instance.id:
                return self.track_result(CREATED)
            return self.instance.errors or errors or FAILED

        return PERMISSION_DENIED

    def delete(self):  # pylint: disable=too-many-return-statements
        is_clean = self.clean()
        if not is_clean:
            return is_clean
        if self.exists():
            parent = self.data.get('parent')
            try:
                if parent.has_edit_access(self.user):
                    if self.is_left_alone():
                        return None
                    refusal = self.get_write_refusal(parent)
                    if refusal is not None:
                        return refusal
                    return self.get_twins_error() or self.retire_resource(self.get_queryset().first())
                return PERMISSION_DENIED
            except Exception as ex:
                return {'errors': ex.args}

        return NOT_FOUND


class MappingImporter(BaseResourceImporter):
    mandatory_fields = {"map_type", "from_concept_url"}
    allowed_fields = [
        "id", "map_type", "from_concept_url", "to_source_url", "to_concept_url", "to_concept_code",
        "to_concept_name", "extras", "external_id", "retired", 'update_comment', 'comment', 'sort_weight',
        'retire_reason'
    ]

    @staticmethod
    def get_resource_type():
        return 'Mapping'

    @staticmethod
    def get_line_key(line):
        """Its id, or without one its map type and the codes of its two ends, as MappingIdentity matches them."""
        # an id of 0 is none to the importer, which then matches the mapping by its ends
        mapping_id = BaseResourceImporter.normalize_code(get(line, 'id')) if get(line, 'id') else ''
        if mapping_id:
            return f'id:{mapping_id}'
        ends = []
        for end in MappingIdentity.ENDS:
            url = drop_version(str(get(line, f'{end}_concept_url', '') or ''))
            code = get(line, f'{end}_concept_code') or (MappingIdentity.last_segment(url) if url.strip('/') else '')
            ends.append(BaseResourceImporter.normalize_code(code))
        if not any(ends):
            return ''
        return '|'.join(['identity', str(get(line, 'map_type', '') or '').lower(), *ends])

    def __init__(  # pylint: disable=too-many-arguments
            self, data, user, update_if_exists, cache=None, isolated=False, write_refusals=None
    ):
        super().__init__(
            data, user, update_if_exists, cache=cache, isolated=isolated, write_refusals=write_refusals)
        self.version = False
        self.instance = None

    def exists(self):
        return self.get_queryset().exists()

    def get_cached_versioned_concept_id_by_uri(self, uri):
        # Only versioned_object_id is ever read from the resolved concept here, so cache just that
        # (and fetch just that) instead of retaining full Concept instances for the chunk's lifetime.
        cache = self.cache.setdefault('concept_versioned_id_by_uri', {})
        if uri not in cache:
            cache[uri] = Concept.objects.filter(id=F('versioned_object_id'), uri=uri).order_by(
                *Concept.RESOLVE_ORDER).values_list('versioned_object_id', flat=True).first()
        return cache[uri]

    def get_queryset(self):
        if self.queryset:
            return self.queryset

        parent_uri = f'/{"users" if self.is_user_owner() else "orgs"}/{self.get("owner")}/sources/{self.get("source")}/'
        if self.get('id'):
            self.queryset = Mapping.objects.filter(
                parent__uri=parent_uri, id=F('versioned_object_id'), mnemonic=self.get('id'))
            return self.queryset

        identity = MappingIdentity(
            self.data, self.get_cached_versioned_concept_id_by_uri, self.get_cached_source_id_by_url)
        self.queryset = Mapping.objects.filter(
            identity.as_q(), parent__uri=parent_uri, id=F('versioned_object_id'))

        return self.queryset

    @staticmethod
    def get_source_id_by_url(url):
        """The source a mapping saved with this from source URL is linked to: the one it resolves to, as on save."""
        source, _ = Source.resolve_reference_expression(url, None, HEAD)
        return source.id if isinstance(source, Source) else None

    def get_cached_source_id_by_url(self, url):
        cache = self.cache.setdefault('source_id_by_url', {})
        if url not in cache:
            cache[url] = self.get_source_id_by_url(url)
        return cache[url]

    def parse(self):
        source = self.get_cached_parent_source()
        self.data = self.get_filter_allowed_fields()
        self.data['parent'] = source

        if self.get('id'):
            self.data['mnemonic'] = self.data.pop('id')

        from_concept_code = self.data.get('from_concept_code')
        to_concept_code = self.data.get('to_concept_code')
        if from_concept_code and not is_url_encoded_string(from_concept_code):
            self.data['from_concept_code'] = encode_string(from_concept_code, safe='')
        if to_concept_code and not is_url_encoded_string(to_concept_code):
            self.data['to_concept_code'] = encode_string(to_concept_code, safe='')

    def clean(self):
        if not self.is_valid():
            return False
        if self.exists() and self.update_if_exists:
            self.version = True

        self.parse()
        return True

    def process(self):  # pylint: disable=too-many-return-statements
        parent = self.data.get('parent')
        errors = {}
        if not parent:
            errors['source'] = 'Not Found'
            return errors
        if parent.has_edit_access(self.user):
            if self.is_left_alone():
                return None
            refusal = self.get_write_refusal(parent)
            if refusal is not None:
                return refusal
            if self.version:
                queryset = self.get_queryset()
                if queryset.count() > 1:
                    if queryset.filter(retired=False).exists():
                        queryset = queryset.filter(retired=False)
                    else:
                        queryset = queryset.order_by('-id')
                self.instance = queryset.first().clone()
                self.instance._counted = None  # pylint: disable=protected-access
                self.instance._index = False  # pylint: disable=protected-access
                previous_from_concept_id = self.instance.from_concept_id if (
                    self.instance.from_source_id == self.instance.parent_id) else None
                errors = Mapping.create_new_version_for(
                    self.instance, self.data, self.user, cache=self.cache, isolated=self.isolated)
                if previous_from_concept_id and previous_from_concept_id != self.instance.from_concept_id:
                    # the mapping moved to another from concept, whose mapped codes then need a refresh
                    self.instance.replaced_from_concept_id = previous_from_concept_id
                if errors and Mapping.is_standard_checksum_error(errors):
                    return self.track_result(UNCHANGED)
                return errors or self.track_result(UPDATED)
            if 'update_comment' in self.data:
                self.data['comment'] = self.data['update_comment']
                self.data.pop('update_comment')
            self.instance = Mapping.persist_new(
                {**self.data, '_counted': None, '_index': False}, self.user, cache=self.cache)
            if self.instance.id:
                return self.track_result(CREATED)
            return self.instance.errors or errors or FAILED

        return PERMISSION_DENIED

    def delete(self):  # pylint: disable=too-many-return-statements
        is_clean = self.clean()
        if not is_clean:
            return is_clean
        if self.exists():
            parent = self.data.get('parent')
            try:
                if parent.has_edit_access(self.user):
                    if self.is_left_alone():
                        return None
                    refusal = self.get_write_refusal(parent)
                    if refusal is not None:
                        return refusal
                    return self.retire_resource(self.get_queryset().first())
                return PERMISSION_DENIED
            except Exception as ex:
                return {'errors': ex.args}

        return NOT_FOUND


class ReferenceImporter(BaseResourceImporter):
    mandatory_fields = {"data"}
    allowed_fields = ["data", "collection", "owner", "owner_type", "__cascade", "collection_url", "__transform"]

    @staticmethod
    def get_resource_type():
        return 'Reference'

    def exists(self):
        return False

    def get_queryset(self):
        if self.queryset:
            return self.queryset

        if self.get('collection', None):
            self.queryset = Collection.objects.filter(
                **self.get_owner_filter(), mnemonic=self.get('collection'), version=HEAD
            )
        elif self.get('collection_url', None):
            self.queryset = Collection.objects.filter(uri=self.get('collection_url'))

        return self.queryset

    @classmethod
    def get_line_org(cls, line):
        """A line without `collection` finds its collection by `collection_url` (get_queryset)."""
        if not line.get('collection'):
            path = str(line.get('collection_url')).split('/')
            return path[2] if path[:2] == ['', 'orgs'] and len(path) > 2 else None
        return super().get_line_org(line)

    def process(self):
        queryset = self.get_queryset()
        collection = queryset.first() if queryset is not None else None

        if collection:
            if collection.has_edit_access(self.user):
                refusal = self.get_write_refusal(collection)
                if refusal is not None:
                    return refusal
                added_references, errors = collection.add_expressions(
                    self.get('data'), self.user, self.get('__cascade', False),
                    self.get('__transform', False)
                )
                # Stays off: the expansion already indexes the members these references add (Expansion.add_references)
                if self.index_resources and not get(settings, 'TEST_MODE', False):  # pragma: no cover
                    concept_ids = []
                    mapping_ids = []
                    for ref in added_references:
                        concept_ids += list(ref.concepts.values_list('id', flat=True))
                        mapping_ids += list(ref.mappings.values_list('id', flat=True))

                    if concept_ids:
                        batch_index_resources.apply_async(
                            ('concept', {'id__in': concept_ids}), queue='indexing', permanent=False)
                    if mapping_ids:
                        batch_index_resources.apply_async(
                            ('mapping', {'id__in': mapping_ids}), queue='indexing', permanent=False)
                if errors:
                    result = {
                        'errors': errors,
                        'added_references_expressions': [ref.expression for ref in
                                                         added_references] if added_references else []
                    }
                    if collection.added_pairs:  # `errors` holds one refusal per address: each side of a pair here
                        result['added_pairs'] = collection.get_added_pair_items()
                    return result
                return CREATED
            return PERMISSION_DENIED
        return NOT_FOUND

    def delete(self):  # pylint: disable=too-many-locals,too-many-branches,too-many-return-statements
        collection = self.get_queryset().first()
        if collection:  # pylint: disable=too-many-nested-blocks
            if collection.has_edit_access(self.user):
                refusal = self.get_write_refusal(collection)
                if refusal is not None:
                    return refusal
                expressions = self.get('references', None) or self.get(
                    'data', {}).get('expressions', [])
                if expressions == [ALL]:
                    expressions = ALL

                if expressions == ALL:
                    if not collection.references.exists():
                        return NOT_FOUND
                    if not self.update_if_exists:
                        return None
                    collection.delete_references(ALL)
                    return DELETED

                cascade = self.get('__cascade', False)
                transform = self.get('transform', False)
                to_delete = []
                if isinstance(expressions, list):
                    for expression in expressions:
                        references = collection.references.filter(expression=expression)
                        if cascade:
                            references = references.filter(cascade=cascade)
                        if transform:
                            references = references.filter(transform=transform)
                        to_delete += references

                if to_delete:
                    if not self.update_if_exists:
                        return None
                    collection.remove_references(collection.references.filter(id__in=[ref.id for ref in to_delete]))
                    return DELETED
                return NOT_FOUND
            return PERMISSION_DENIED
        return NOT_FOUND


def should_index_import(index, lines):
    """
    `index` as the request gave it; otherwise whether an import of this many lines is small enough to index as each
    part finishes. An import that doesn't index then leaves it to the off-peak job (DeferredImportIndex).
    """
    return lines <= settings.IMPORT_INDEX_MAX_LINES if index is None else index


class ImportIndexer:
    """
    Ends the indexing deferral for the concepts and mappings an import saved with _index=False: the versions it
    created or retired, their versioned objects and the versions they superseded. finish() resets their _index,
    whether or not they get indexed, so later saves index them again. If the import indexes, it then queues their batch
    indexing, without forcing a refresh per batch, and an update of the mapped codes in the documents of the concepts
    the imported mappings come from. If it doesn't, it records the same work for the off-peak job (DeferredImportIndex).

    deferred_superseded_ids: the versions an import that doesn't index superseded. When it seeds a version, the seed's
    commit indexes them once the version is created (IsolatedVersionCommit, Source.queue_reindex): their documents
    would still say they're HEAD's latest versions, and keep the names of versions that held them, so searches of HEAD,
    and of a later version of the same name, would find them next to the versions that replaced them
    (OpenConceptLab/ocl_online#744). The new version indexes those.
    """
    CHUNK_SIZE = 5000

    def __init__(self, index=True, task_id=None):
        self.index = index
        self.task_id = task_id  # the import task (or part) that saved the rows, for the deferred record
        self.ids = {'concept': set(), 'mapping': set()}
        self.superseded_ids = {'concept': set(), 'mapping': set()}  # the versions the import demoted, of self.ids
        self.mapped_concept_ids = set()

    def add(self, instance):
        resource = {Concept: 'concept', Mapping: 'mapping'}.get(type(instance))
        if not resource or not instance.id or instance.should_index:
            return  # nothing saved, or saved with _index=True, which indexes it
        superseded = compact([
            get(instance, 'prev_latest_version_id'), *(get(instance, 'stale_latest_version_ids') or [])])
        self.ids[resource].update(compact([
            instance.versioned_object_id,
            *superseded,
            get(instance, 'latest_version_id'),
            instance.id,
        ]))
        self.superseded_ids[resource].update(superseded)
        if resource == 'mapping' and instance.from_concept_id and instance.from_source_id == instance.parent_id:
            self.mapped_concept_ids.add(instance.from_concept_id)
        if resource == 'mapping' and get(instance, 'replaced_from_concept_id'):
            self.mapped_concept_ids.add(instance.replaced_from_concept_id)  # the mapping no longer starts there

    def finish(self):
        # every row first, so that a failure to queue can't leave any deferred
        for resource, model in (('concept', Concept), ('mapping', Mapping)):
            for chunk in chunks(sorted(self.ids[resource]), self.CHUNK_SIZE):
                with transaction.atomic():
                    # locked in id order first, as a version comparison's checksum repair does: they can't deadlock
                    ids = list(model.objects.select_for_update().filter(
                        id__in=chunk, _index=False).order_by('id').values_list('id', flat=True))
                    model.objects.filter(id__in=ids).update(_index=True)
        if not self.index:
            DeferredImportIndex.record(self)
            return
        for resource in ('concept', 'mapping'):
            for chunk in chunks(sorted(self.ids[resource]), self.CHUNK_SIZE):
                batch_index_resources.apply_async(
                    (resource, {'id__in': chunk}, True, False), queue='indexing', permanent=False,
                    priority=BULK_INDEXING_PRIORITY)
        for chunk in chunks(sorted(self.get_mapped_concept_ids() - self.ids['concept']), self.CHUNK_SIZE):
            index_concepts_mapped_codes.apply_async(
                (chunk,), queue='indexing', permanent=False, priority=BULK_INDEXING_PRIORITY)

    @property
    def deferred_superseded_ids(self):
        return {} if self.index else {resource: sorted(ids) for resource, ids in self.superseded_ids.items() if ids}

    def get_mapped_concept_ids(self):
        """
        The concepts the imported mappings come from, with their versioned objects and latest versions, and the older
        versions no release holds, which read HEAD's codes too. Older versions a release holds are left as they were
        indexed, as their releases were.
        """
        ids = set()
        for chunk in chunks(sorted(self.mapped_concept_ids), self.CHUNK_SIZE):
            # plain id lists, since an OR of subqueries can't use an index and reads the whole concepts table
            rows = list(Concept.objects.filter(id__in=chunk).values_list('id', 'versioned_object_id'))
            versioned_ids = {versioned_id for _, versioned_id in rows if versioned_id}
            ids.update(concept_id for concept_id, _ in rows)
            ids.update(versioned_ids)
            ids.update(Concept.objects.filter(
                versioned_object_id__in=versioned_ids, is_latest_version=True).values_list('id', flat=True))
            ids.update(Concept.get_unreleased_older_ids(versioned_ids))
        return ids


class DeferredImportIndex(models.Model):
    """
    Search indexing that an import left for later (OpenConceptLab/ocl_online#268): what one import part would have
    indexed as it finished, had it been within IMPORT_INDEX_MAX_LINES or sent with index=true. Each row is one stage of
    up to ImportIndexer.CHUNK_SIZE ids, deleted once done, so this table is exactly what's still waiting. run() works
    through it every few minutes:
    - INDEX: a full index of the versions the part created or retired, their versioned objects and latest versions;
    - MAPPED_CODES: the mapped codes in the documents of the concepts the part's mappings come from.
      These two run only while IMPORT_INDEX_WINDOW is open, oldest part first, INDEX_BATCH_SIZE ids at a time.
    - LATEST_FLAGS: the documents of the versions the part superseded, which still say they're the latest. A partial
      update that re-embeds nothing, so it runs whenever the job does, but only once a version's replacement has a
      document flagged latest: until then, the old document is the only one search finds. The others wait. A version
      with no document goes to an INDEX row instead, to be fully indexed in the window. An INDEX row hands over to
      this stage the versions that were superseded since, while their replacements aren't searchable.
    """
    class Meta:
        db_table = 'deferred_import_indexes'

    class Stage(models.IntegerChoices):
        INDEX = 1, 'index'
        MAPPED_CODES = 2, 'mapped codes'
        LATEST_FLAGS = 3, 'latest flags'

    DONE, WAITING, FAILED = 'done', 'waiting', 'failed'  # what process() did with a row

    group = models.UUIDField()  # one import part's rows
    created_at = models.DateTimeField()  # when the part finished; shared by its rows, so parts run in turn
    stage = models.PositiveSmallIntegerField(choices=Stage.choices)
    resource = models.CharField(max_length=16)  # 'concept' or 'mapping'
    ids = ArrayField(models.BigIntegerField())  # what's left to do
    task_id = models.CharField(max_length=255, null=True, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)  # failures, not counting Elasticsearch refusing writes
    last_error = models.TextField(null=True, blank=True)
    retry_at = models.DateTimeField(null=True, blank=True)  # after a failure, not tried again until then
    updated_at = models.DateTimeField(auto_now=True)

    @classmethod
    def record(cls, indexer):
        """Records what an ImportIndexer that doesn't index would have queued."""
        concept_ids = indexer.ids['concept'] - indexer.superseded_ids['concept']
        stages = [
            (cls.Stage.INDEX, 'concept', concept_ids),
            (cls.Stage.INDEX, 'mapping', indexer.ids['mapping'] - indexer.superseded_ids['mapping']),
            (cls.Stage.MAPPED_CODES, 'concept', indexer.get_mapped_concept_ids() - concept_ids),
            (cls.Stage.LATEST_FLAGS, 'concept', indexer.superseded_ids['concept']),
            (cls.Stage.LATEST_FLAGS, 'mapping', indexer.superseded_ids['mapping']),
        ]
        part = {'group': uuid.uuid4(), 'created_at': timezone.now(), 'task_id': indexer.task_id}
        rows = [
            cls(stage=stage, resource=resource, ids=chunk, **part)
            for stage, resource, ids in stages for chunk in chunks(sorted(ids), ImportIndexer.CHUNK_SIZE)
        ]
        cls.objects.bulk_create(rows)
        if rows:
            logger.info(
                'Import %s deferred the indexing of %s concepts and %s mappings to IMPORT_INDEX_WINDOW',
                indexer.task_id, len(indexer.ids['concept']), len(indexer.ids['mapping']))
        return rows

    @staticmethod
    def get_window():
        """
        IMPORT_INDEX_WINDOW's (start, end) times in UTC, or None when it's empty, not 'HH:MM-HH:MM', or shorter than the
        time between beat's runs, which might then never fall in it.
        """
        value = (settings.IMPORT_INDEX_WINDOW or '').strip()
        if not value:
            return None
        try:
            start, end = (datetime.strptime(part.strip(), '%H:%M').time() for part in value.split('-'))
        except ValueError:
            logger.error('IMPORT_INDEX_WINDOW %r is not HH:MM-HH:MM, so deferred import indexing is paused', value)
            return None
        minutes = (end.hour * 60 + end.minute - start.hour * 60 - start.minute) % (24 * 60)
        if minutes * 60 < DEFERRED_INDEX_BEAT_SECONDS:
            logger.error(
                'IMPORT_INDEX_WINDOW %r is shorter than the %s minutes between runs, so deferred import indexing is '
                'paused', value, DEFERRED_INDEX_BEAT_SECONDS // 60)
            return None
        return start, end

    @classmethod
    def is_window_open(cls, now=None):
        """Whether `now` (default: the current time) is in IMPORT_INDEX_WINDOW, which can span midnight."""
        window = cls.get_window()
        if not window:
            return False
        start, end = window
        current = (now or timezone.now()).astimezone(dt_timezone.utc).time()
        return start <= current < end if start <= end else (current >= start or current < end)

    @classmethod
    def get_pending(cls):
        """
        The rows to do now, oldest part first: not those waiting to be retried after a failure, nor those that failed
        DEFERRED_INDEX_MAX_ATTEMPTS times, which stay in the table with their errors until someone resets attempts.
        """
        return cls.objects.filter(attempts__lt=DEFERRED_INDEX_MAX_ATTEMPTS).filter(
            Q(retry_at__isnull=True) | Q(retry_at__lte=timezone.now())).order_by('created_at', 'group', 'stage', 'id')

    @classmethod
    def run(cls):
        """
        Updates the superseded versions whose replacements are searchable now. While the window is open, it also
        indexes the INDEX and MAPPED_CODES rows in order, updating the superseded versions again every
        DEFERRED_INDEX_FLAGS_SECONDS and at the end, all within about DEFERRED_INDEX_RUN_SECONDS: a third for the
        opening pass over the latest flags, a third for the indexing (or more, up to two thirds, when that pass was
        quick), and the rest for the closing pass. If indexing is left, it queues the next run behind the indexing
        tasks queued meanwhile, so they share the worker. Outside the window there's only the latest flags to do, and
        the pass goes through all of them. Returns how many rows it finished.

        One runner at a time: a run holds a lock it renews before each batch, and stops if the lock is no longer its
        own. The lock expires if its runner dies, so a later run picks up where it stopped.
        """
        if not cls.objects.exists():
            return 0
        token = uuid.uuid4().hex
        if not django_cache.add(DEFERRED_INDEX_LOCK_KEY, token, timeout=DEFERRED_INDEX_LOCK_SECONDS):
            return 0
        started_at = time.monotonic()
        third = DEFERRED_INDEX_RUN_SECONDS / 3
        deadline = None  # the indexing's

        def keep_going(indexing=True):
            """Whether to start another batch: the lock is still this run's, and for indexing, time is left."""
            if django_cache.get(DEFERRED_INDEX_LOCK_KEY) != token:
                return False
            django_cache.touch(DEFERRED_INDEX_LOCK_KEY, timeout=DEFERRED_INDEX_LOCK_SECONDS)
            return not indexing or (time.monotonic() < deadline and cls.is_window_open())

        resume = False
        try:
            done = cls.update_latest_flags(keep_going, started_at + third if cls.is_window_open() else None)
            if cls.is_window_open():  # again: the pass may have taken it into the window
                flagged_at = time.monotonic()
                deadline = max(started_at + 2 * third, flagged_at + third)
                for row in iter(lambda: cls.get_pending().exclude(stage=cls.Stage.LATEST_FLAGS).first(), None):
                    if row.process(keep_going) != cls.DONE:
                        break  # out of time, the window closed, the lock was lost, or the row failed
                    done += 1
                    if time.monotonic() - flagged_at >= DEFERRED_INDEX_FLAGS_SECONDS:
                        done += cls.update_latest_flags(keep_going, deadline)
                        flagged_at = time.monotonic()
                done += cls.update_latest_flags(keep_going, deadline + third)
                resume = time.monotonic() >= deadline and keep_going(indexing=False) and cls.is_window_open() and \
                    cls.get_pending().exclude(stage=cls.Stage.LATEST_FLAGS).exists()
        finally:
            if django_cache.get(DEFERRED_INDEX_LOCK_KEY) == token:
                django_cache.delete(DEFERRED_INDEX_LOCK_KEY)
        if resume:
            run_deferred_import_indexing.apply_async(queue='indexing', expires=DEFERRED_INDEX_BEAT_SECONDS - 60)
        logger.info('Deferred import indexing: %s row(s) done, %s waiting', done, cls.objects.count())
        return done

    @classmethod
    def update_latest_flags(cls, keep_going, until=None):
        """
        Processes the LATEST_FLAGS rows, the ones checked longest ago first, until `until` (a time.monotonic() value;
        None: no limit). Stops at a failure, or once keep_going says to. Returns how many rows it finished.
        """
        done = 0
        for row in cls.get_pending().filter(stage=cls.Stage.LATEST_FLAGS).order_by('updated_at', 'id'):
            if (until is not None and time.monotonic() >= until) or not keep_going(indexing=False):
                break
            result = row.process(keep_going)
            if result == cls.FAILED:
                break
            done += result == cls.DONE
        return done

    def get_model(self):
        return {'concept': Concept, 'mapping': Mapping}[self.resource]

    def process(self, keep_going):
        """
        Works on this row, starting each batch only if keep_going() says so: DONE (and deleted), WAITING (kept, with
        what's left) or FAILED. A failed row is held back, so the rows after it go on: for
        DEFERRED_INDEX_REJECTED_RETRY_SECONDS if Elasticsearch was only refusing writes for now, which doesn't count as
        an attempt; otherwise for DEFERRED_INDEX_RETRY_SECONDS, so an outage costs each row one attempt a night.
        """
        try:
            finished = self.update_flags() if self.stage == self.Stage.LATEST_FLAGS else self.index(keep_going)
        except Exception as ex:  # pylint: disable=broad-except
            delay = DEFERRED_INDEX_REJECTED_RETRY_SECONDS
            if not BatchIndexRun.is_rejected(ex):
                self.attempts += 1
                delay = DEFERRED_INDEX_RETRY_SECONDS
            self.retry_at = timezone.now() + timedelta(seconds=delay)
            self.last_error = BatchIndexRun.describe(ex)
            self.save(update_fields=['attempts', 'last_error', 'retry_at', 'updated_at'])
            logger.error('Deferred import indexing of row %s failed (attempt %s): %s', self.id, self.attempts,
                         self.last_error)
            return self.FAILED
        if finished:
            self.delete()
            return self.DONE
        return self.WAITING

    def index(self, keep_going):
        """
        Indexes the row's ids INDEX_BATCH_SIZE at a time while keep_going() says to, without forcing a refresh, as the
        import's own indexing does. Saves what's left after each batch. Whether it got through them all.
        """
        model = self.get_model()
        while self.ids:
            if not keep_going():
                return False
            batch = self.ids[:INDEX_BATCH_SIZE]
            if self.stage == self.Stage.INDEX:
                # superseded since, and rewriting them now would hide their concepts until their replacements are
                # searchable: they wait in a LATEST_FLAGS row, usually the superseding import's own
                waiting = model.get_ids_with_unsearchable_replacements(batch)
                self.hand_over(self.Stage.LATEST_FLAGS, waiting)
                if len(waiting) < len(batch):
                    model.batch_index(
                        model.objects.filter(id__in=[_id for _id in batch if _id not in waiting]),
                        model.get_search_document(), refresh=False, **get_batch_index_relations(model))
            else:
                model.index_mapped_codes(model.objects.filter(id__in=batch))
            self.ids = self.ids[INDEX_BATCH_SIZE:]
            self.save(update_fields=['ids', 'updated_at'])
        return True

    def update_flags(self):
        """
        Updates the documents of the row's superseded versions whose replacements are searchable, hands those with no
        document to an INDEX row, and keeps the others. Whether none are left.
        """
        model = self.get_model()
        waiting = model.get_ids_with_unsearchable_replacements(self.ids)
        ready = [_id for _id in self.ids if _id not in waiting]
        if ready:
            self.hand_over(self.Stage.INDEX, model.index_latest_flags(model.objects.filter(id__in=ready)))
        if waiting:  # saved even when nothing changed, as updated_at puts it behind the others in the next pass
            self.ids = sorted(waiting)
            self.save(update_fields=['ids', 'updated_at'])
        return not waiting

    def hand_over(self, stage, ids):
        """
        Leaves these ids to a row of this part at `stage`, unless a row of that stage that isn't parked already has
        them: an INDEX row indexes them a batch at a time in the window, a LATEST_FLAGS row once they can be updated.
        """
        if not ids:
            return
        others = self.__class__.objects.filter(
            stage=stage, resource=self.resource, ids__overlap=list(ids), attempts__lt=DEFERRED_INDEX_MAX_ATTEMPTS)
        ids = set(ids).difference(*others.values_list('ids', flat=True))
        if ids:
            self.__class__.objects.create(
                group=self.group, created_at=self.created_at, stage=stage, resource=self.resource, ids=sorted(ids),
                task_id=self.task_id)


class BulkImportInline(BaseImporter):
    PROGRESS_NOTIFY_INTERVAL_SECONDS = 2

    def __init__(  # pylint: disable=too-many-arguments
            self, content, username, update_if_exists=False, input_list=None, user=None, set_user=True,
            self_task_id=None, skip_hierarchy_tasks=False, index=None, isolated_version=False, isolated=False,
            prepare=True
    ):
        super().__init__(content, username, update_if_exists, user, not bool(input_list), set_user)
        self.self_task_id = self_task_id
        self.skip_hierarchy_tasks = skip_hierarchy_tasks
        self.isolated_version = isolated_version
        self.isolated = isolated or isolated_version
        self.seen_concept_ids = set()
        self.seen_mapping_ids = set()
        self.assigned_hierarchy = {}
        self.indexer = None  # the run's ImportIndexer
        # Lookup cache shared across this run's items (see ConceptImporter/MappingImporter).
        # It caches misses too (None/False), so it's only safe because a chunk is single-resource-type
        # in the production parallel path (BulkImportParallelRunner.make_parts splits concepts and
        # mappings into separate chunks) -- a mapping chunk never creates the concepts it resolves, and
        # a concept chunk's parent source already exists. If a future change interleaves resource types
        # within one BulkImportInline run (e.g. the deprecated BulkImportInlineView), a mapping could
        # cache a "not found" for a concept created earlier in the same run. Don't share this cache
        # across resource types unless that invariant is re-verified.
        self.cache = {}
        self.write_refusals = BatchWriteRefusals()  # every line's write check: one question per repository
        self.set_task()
        if input_list:
            self.input_list = input_list
        self.unknown = []
        self.invalid = []
        self.exists = []
        self.created = []
        self.updated = []
        self.deleted = []
        self.not_found = []
        self.failed = []
        self.exception = []
        self.permission_denied = []
        self.unchanged = []
        self.others = []
        self.dropped = None
        self.processed = 0
        self.total = len(self.input_list)
        self.start_time = time.time()
        self.last_progress_notified_at = 0
        self.elapsed_seconds = 0
        self.index = should_index_import(index, self.total)
        if prepare:
            self.prepare()

    def prepare(self):
        """What reads the sources before the lines run: after the claim (claim_import_targets), in an import task."""
        self.preflight_isolated_version(Source.get_import_version_line(self.input_list, self.isolated_version))

    def preflight_isolated_version(self, version_line):
        if version_line:
            try:
                IsolatedVersionCommit(version_line, self.user, self.update_if_exists).preflight(
                    Source.get_import_content_lines(self.input_list))
            except WriteRefused as ex:  # nothing imports: the version line is denied with the capability policy's body
                self.permission_denied.append({**version_line, 'errors': ex.detail})
                self.processed = 1  # of self.total, the lines submitted
                self.input_list = []

    def set_task(self):
        self.task = Task.objects.filter(id=self.self_task_id).first()

    FAILURE_KEYS = ('failed', 'exception', 'permission_denied', 'invalid', 'unknown', 'others')

    @property
    def content_failures_count(self):
        return sum(len(getattr(self, key)) for key in self.FAILURE_KEYS)

    def import_source_version(self, item):
        if not self.isolated_version:
            return SourceVersionImporter(
                item, self.user, self.update_if_exists, write_refusals=self.write_refusals).run()
        commit = IsolatedVersionCommit(
            item, self.user, self.update_if_exists,
            hierarchy_map={**Concept.get_import_hierarchy_map(self.input_list, include_parentless=True),
                           **self.assigned_hierarchy},
            seen_concept_ids=self.seen_concept_ids, seen_mapping_ids=self.seen_mapping_ids,
            content_failures=self.content_failures_count, import_task_id=self.self_task_id
        )
        commit.add_seen({'superseded': self.indexer.deferred_superseded_ids})
        result = commit.run()
        self.dropped = commit.dropped
        return result

    def handle_item_import_result(self, result, item):  # pylint: disable=too-many-return-statements
        if result is None:
            self.exists.append(item)
            return
        if result is False:
            item['errors'] = BaseResourceImporter.get_line_errors(item)
            self.invalid.append(item)
            return
        if result == FAILED:
            self.failed.append(item)
            return
        if isinstance(result, WriteRefused):  # reported as a permission failure, with the capability policy's body
            item['errors'] = result.detail
            self.permission_denied.append(item)
            return
        if result == DELETED:
            self.deleted.append(item)
            return
        if result == NOT_FOUND:
            self.not_found.append(item)
            return
        if isinstance(result, dict):
            item['errors'] = result
            self.failed.append(item)
            return
        if result == CREATED:
            self.created.append(item)
            return
        if result == UPDATED:
            self.updated.append(item)
            return
        if result == PERMISSION_DENIED:
            self.permission_denied.append(item)
            return
        if result == UNCHANGED:
            self.unchanged.append(item)
            return

        print("****Unexpected Result****", result)
        self.others.append(item)

    def notify_progress(self, force=False):
        if not self.task:
            return
        now = time.time()
        if not force and (now - self.last_progress_notified_at) < self.PROGRESS_NOTIFY_INTERVAL_SECONDS:
            return
        self.last_progress_notified_at = now
        self.task.summary = {  # pragma: no cover
            'total': self.total,
            'processed': self.processed,
            **{key: len(getattr(self, key)) for key in self.COUNTED_RESULTS}
        }
        self.task.save()

    def run(self):  # pylint: disable=too-many-branches,too-many-statements,too-many-locals
        if self.self_task_id:  # pragma: no cover
            print("****STARTED SUBPROCESS****")
            print(f"TASK ID: {self.self_task_id}")
            print("***************")
        indexer = self.indexer = ImportIndexer(self.index, self.self_task_id)
        try:
            for original_item in self.input_list:
                self.processed += 1
                logger.info('Processing %s of %s', str(self.processed), str(self.total))
                self.notify_progress()
                item = original_item.copy()
                item_type = item.pop('type', '').lower()
                action = item.pop('__action', '').lower()
                if not item_type:
                    self.unknown.append(original_item)
                if item_type == 'organization':
                    org_importer = OrganizationImporter(item, self.user, self.update_if_exists)
                    self.handle_item_import_result(
                        org_importer.delete() if action == 'delete' else org_importer.run(), original_item
                    )
                    continue
                if item_type == 'source':
                    source_importer = SourceImporter(
                        item, self.user, self.update_if_exists, write_refusals=self.write_refusals)
                    self.handle_item_import_result(
                        source_importer.delete() if action == 'delete' else source_importer.run(), original_item
                    )
                    continue
                if item_type == 'source version':
                    self.handle_item_import_result(self.import_source_version(item), original_item)
                    continue
                if item_type == 'collection':
                    collection_importer = CollectionImporter(
                        item, self.user, self.update_if_exists, write_refusals=self.write_refusals)
                    self.handle_item_import_result(
                        collection_importer.delete() if action == 'delete' else collection_importer.run(), original_item
                    )
                    continue
                if item_type == 'collection version':
                    self.handle_item_import_result(
                        CollectionVersionImporter(
                            item, self.user, self.update_if_exists, write_refusals=self.write_refusals).run(),
                        original_item
                    )
                    continue
                if item_type == 'concept':
                    try:
                        concept_importer = ConceptImporter(
                            item, self.user, self.update_if_exists,
                            skip_hierarchy_tasks=self.skip_hierarchy_tasks and bool(item.get('id')),
                            cache=self.cache, isolated=self.isolated, write_refusals=self.write_refusals
                        )
                        _result = concept_importer.delete() if action == 'delete' else concept_importer.run()
                        indexer.add(concept_importer.instance)
                        self.seen_concept_ids.update(compact([concept_importer.get_seen_versioned_object_id(_result)]))
                        self.assigned_hierarchy.update(concept_importer.get_assigned_hierarchy(_result))
                    except Exception as ex:
                        ERRBIT_LOGGER.log(ex)
                        _result = {'__all__': str(ex)}
                    self.handle_item_import_result(_result, original_item)
                    continue
                if item_type == 'mapping':
                    try:
                        mapping_importer = MappingImporter(
                            item, self.user, self.update_if_exists, cache=self.cache, isolated=self.isolated,
                            write_refusals=self.write_refusals
                        )
                        _result = mapping_importer.delete() if action == 'delete' else mapping_importer.run()
                        indexer.add(mapping_importer.instance)
                        self.seen_mapping_ids.update(compact([mapping_importer.get_seen_versioned_object_id(_result)]))
                    except Exception as ex:
                        ERRBIT_LOGGER.log(ex)
                        _result = {'__all__': str(ex)}
                    self.handle_item_import_result(_result, original_item)
                    continue
                if item_type == 'reference':
                    reference_importer = ReferenceImporter(
                        item, self.user, self.update_if_exists, write_refusals=self.write_refusals)
                    self.handle_item_import_result(
                        reference_importer.delete() if action == 'delete' else reference_importer.run(), original_item
                    )
                    continue
                if item_type:
                    self.handle_item_import_result(False, original_item)

            self.notify_progress(force=True)
        finally:
            indexer.finish()
        self.elapsed_seconds = round(time.time() - self.start_time, 4)

        self.make_result()

        return self.result

    @property
    def detailed_summary(self):
        return f"Processed: {self.processed}/{self.total} | Created: {len(self.created)} | " \
            f"Updated: {len(self.updated)} | DELETED: {len(self.deleted)} | Existing: {len(self.exists)} | " \
            f"Permission Denied: {len(self.permission_denied)} | Invalid: {len(self.invalid)} | " \
            f"Failed: {len(self.failed)} | " \
            f"Unchanged (standard checksum): {len(self.unchanged)} | " \
            f"Time: {self.elapsed_seconds}secs"

    @property
    def json_result(self):
        return {
            'total': self.total,
            'processed': self.processed,
            'created': self.created,
            'updated': self.updated,
            'invalid': self.invalid,
            'exists': self.exists,
            'failed': self.failed,
            'deleted': self.deleted,
            'not_found': self.not_found,
            'exception': self.exception,
            'permission_denied': self.permission_denied,
            'unchanged': self.unchanged,
            'others': self.others,
            'unknown': self.unknown,
            'elapsed_seconds': self.elapsed_seconds,
            **({'dropped': self.dropped} if self.dropped is not None else {})
        }

    @property
    def report(self):
        return {
            k: len(v) if isinstance(v, list) else v for k, v in self.json_result.items()
        }

    def make_result(self):
        self.result = {
            'json': self.json_result,
            'detailed_summary': self.detailed_summary,
            'report': self.report
        }
        if self.isolated and not self.isolated_version:
            self.result['seen'] = {
                'concepts': sorted(self.seen_concept_ids), 'mappings': sorted(self.seen_mapping_ids),
                'hierarchy': self.assigned_hierarchy, 'superseded': self.indexer.deferred_superseded_ids}


class BulkImportParallelRunner(BaseImporter):  # pragma: no cover
    def __init__(
            self, content, username, update_if_exists, parallel=None, self_task_id=None, index=None,
            isolated_version=False, prepare=True
    ):  # pylint: disable=too-many-arguments
        super().__init__(content, username, update_if_exists, None, False)
        self.isolated_version = isolated_version
        self.isolated_version_results = {}
        self.dropped = None
        self.start_time = time.time()
        self.self_task_id = self_task_id
        self.set_task()
        self.username = username
        self.total = 0
        self.resource_distribution = {}
        self.parallel = int(parallel) if parallel else 5
        self.tasks = []
        self.groups = []
        self.results = []
        self.elapsed_seconds = 0
        self.resource_wise_time = {}
        self.parts = deque([])
        self.result = None
        self._json_result = None
        self.concept_hierarchy_map = {}  # child_uri -> [parent_uris], built before input_list is cleared
        self.hierarchy_reconciliation_done = False
        if self.content:
            self.populate_input_list()
            self.total = len(self.input_list)
        self.index = should_index_import(index, self.total)
        self.import_target_uris = Source.get_import_target_uris(self.input_list)
        if prepare:
            self.prepare()

    def prepare(self):
        """What reads the sources before the parts run: after the claim (claim_import_targets), in an import task."""
        version_line = Source.get_import_version_line(self.input_list, self.isolated_version)
        if version_line:
            try:
                IsolatedVersionCommit(version_line, self.user, self.update_if_exists).preflight(
                    Source.get_import_content_lines(self.input_list))
            except WriteRefused as ex:  # nothing imports: the version line is denied with the capability policy's body
                self.isolated_version_results['permission_denied'] = [{**version_line, 'errors': ex.detail}]
                self.input_list = []
        self.make_resource_distribution()
        self.make_parts()
        self.collect_concept_hierarchy_map()
        self.content = None  # memory optimization
        self.input_list = []  # memory optimization

    def set_task(self):
        self.task = Task.objects.filter(id=self.self_task_id).first()

    def get_import_target_uris(self):
        return self.import_target_uris

    def make_resource_distribution(self):
        for line in self.input_list:
            data_type = line.get('type', None)
            if not data_type or data_type.lower() not in ['organization', 'source', 'collection']:
                continue
            if data_type not in self.resource_distribution:
                self.resource_distribution[data_type] = []
            self.resource_distribution[data_type].append(line)

    def make_parts(self):
        prev_line = None
        orgs = self.resource_distribution.pop('Organization', None)
        sources = self.resource_distribution.pop('Source', None)
        collections = self.resource_distribution.pop('Collection', None)
        if orgs:
            self.parts = deque([orgs])
        if sources:
            self.parts.append(sources)
        if collections:
            self.parts.append(collections)

        self.parts.append([])

        for line in self.input_list:
            data_type = line.get('type', '').lower()
            if not data_type:
                raise ValidationError('"type" should be present in each line')
            if data_type not in ['organization', 'source', 'collection']:
                if prev_line:
                    prev_type = prev_line.get('type').lower()
                    children_data_types = ['concept', 'mapping', 'reference']
                    if prev_type == data_type or (
                            data_type not in children_data_types and prev_type not in children_data_types
                    ):
                        self.parts[-1].append(line)
                    else:
                        self.parts.append([line])
                else:
                    self.parts[-1].append(line)
                prev_line = line

    def collect_concept_hierarchy_map(self):
        """Without update_if_exists, the concepts that exist are left alone, so only new ones get the file's links."""
        hierarchy_map = Concept.get_import_hierarchy_map(self.input_list, include_parentless=self.isolated_version)
        if not self.update_if_exists and hierarchy_map:
            existing = Concept.get_versioned_objects_by_uri(hierarchy_map.keys())
            hierarchy_map = {uri: parents for uri, parents in hierarchy_map.items() if uri not in existing}
        self.concept_hierarchy_map = hierarchy_map

    LINE_KEYS = {'concept': ConceptImporter.get_line_key, 'mapping': MappingImporter.get_line_key}

    @staticmethod
    def get_resource_id(resource):
        """Normalized (lowercased string) "id" of an input line, '' when absent/blank/null.

        Input lines are user supplied, so "id" can be missing, null or a non-string (e.g. a number coming from a
        CSV/JSON conversion). A missing "id" is legitimate -- the mnemonic is then assigned by Concept.persist_new,
        exactly like for mappings -- so chunking must pass those lines through instead of failing the whole import.
        """
        return ConceptImporter.get_line_key(resource)

    @staticmethod
    def chunker_list(seq, size, is_child):  # pylint: disable=too-many-locals
        """
            1. returns n number of sequential chunks from l.
            2. keeps the lines that write one concept or mapping (get_line_key) in a single list, in their order
        """
        sorted_seq = seq
        get_key = None
        if is_child:
            get_key = BulkImportParallelRunner.LINE_KEYS.get(get(seq, '0.type', '').lower())
            if get_key:  # each key's lines move up to its first line: others keep their order in the file
                first, positions = {}, []
                for index, line in enumerate(seq):
                    key = get_key(line)
                    positions.append(first.setdefault(key, index) if key else index)
                sorted_seq = [seq[index] for index in sorted(range(len(seq)), key=lambda i: (positions[i], i))]
        is_source_child = bool(get_key)
        quotient, remainder = divmod(len(sorted_seq), size)
        result = []
        for i in range(size):
            si = (quotient+1)*(i if i < remainder else remainder) + quotient*(0 if i < remainder else i - remainder)
            current = list(sorted_seq[si:si + (quotient + 1 if i < remainder else quotient)])
            if not is_source_child or not get(result, '-1', None):
                if current:
                    result.append(current)
                continue
            prev = get(result, '-1', None)
            prev_last_id = get_key(get(prev, '-1', None))
            current_first_id = get_key(get(current, '0', None))
            shift = 0
            # id-less lines are not versions of one another, so they must not be pulled into a single chunk
            if prev_last_id and prev_last_id == current_first_id:
                for resource in current:
                    if get_key(resource) == prev_last_id:
                        shift += 1
                        result[-1].append(resource)
                    else:
                        break
            if shift:
                current = current[shift:]
            if current:
                result.append(current)
        return result

    def is_any_process_alive(self):
        if not self.groups:
            return False

        result = False

        try:
            for grp in self.groups:
                if result:
                    return result
                if grp.ready():  # all tasks in that group are done
                    result = False
                else:
                    workers = list(set(compact([task.worker for task in self.tasks if task.status == 'STARTED'])))
                    workers_status = app.control.ping(destination=workers)  # check if workers are up
                    result = len(workers_status) != 0
        except:  # pylint: disable=bare-except
            result = True

        return result

    def get_sub_tasks(self):
        if self.tasks:
            return Task.objects.filter(id__in=[task.task_id for task in self.tasks])
        return Task.objects.none()

    def get_overall_tasks_progress(self):
        return sum(compact(self.get_sub_tasks().values_list('summary__processed', flat=True)))

    def get_result_counts(self):
        summaries = compact(self.get_sub_tasks().values_list('summary', flat=True))
        return {
            key: sum(summary.get(key) or 0 for summary in summaries) + len(self.isolated_version_results.get(key, []))
            for key in self.COUNTED_RESULTS
        }

    def has_hierarchy_reconciliation_step(self):
        return bool(self.concept_hierarchy_map)

    def get_created_lines(self):
        """The lines the parts' tasks report as created."""
        lines = []
        for task in self.tasks:
            result = task.result if isinstance(task.result, dict) else None
            lines += get(result, 'json.created') or []
        return lines

    def get_twin_refused_lines(self):
        """The lines the parts' tasks refused as naming more than one live concept (get_twins_error)."""
        lines = []
        for task in self.tasks:
            result = task.result if isinstance(task.result, dict) else None
            lines += [line for line in get(result, 'json.failed') or [] if any(
                str(error).startswith(CONCEPT_IMPORT_ID_MATCHES_MANY.split('{', maxsplit=1)[0])
                for error in get(line, 'errors.__all__') or [])]
        return lines

    def reconcile_hierarchy(self):
        # an import-seeded version's hierarchy is rebuilt only by its commit, inside the version's transaction
        if self.isolated_version or self.hierarchy_reconciliation_done or not self.concept_hierarchy_map:
            return
        hierarchy_map = self.concept_hierarchy_map
        if not self.update_if_exists:  # only a row that created its concept gives it links, not a skipped duplicate
            hierarchy_map = Concept.get_import_hierarchy_map(self.get_created_lines())
        else:  # a line refused for its twins writes nothing, its links included
            refused = Concept.get_import_hierarchy_map(self.get_twin_refused_lines())
            hierarchy_map = {uri: parents for uri, parents in hierarchy_map.items() if uri not in refused}
        if hierarchy_map:
            user = UserProfile.objects.filter(username=self.username).first()
            Concept.reconcile_import_hierarchy(hierarchy_map, user)
        self.hierarchy_reconciliation_done = True
        self.notify_progress()

    def get_source_version_index(self, part_list):
        if not self.isolated_version:
            return None
        return next((index for index, line in enumerate(part_list or [])
                     if (line.get('type', '') or '').lower() == 'source version'), None)

    def commit_isolated_version(self, version_line):
        commit = IsolatedVersionCommit(
            version_line, UserProfile.objects.filter(username=self.username).first(), self.update_if_exists,
            hierarchy_map=self.concept_hierarchy_map, import_task_id=self.self_task_id)
        for task in self.tasks:
            try:
                task_result = task.result if task.successful() else None
            except:  # pylint: disable=bare-except
                task_result = None
            # a failed, lost or expired part saw nothing, so committing would drop its codes
            if isinstance(task_result, dict):
                commit.add_runner_result(task_result)
            else:
                commit.add_failed_part()
        result = commit.run()
        self.dropped = commit.dropped
        # the commit owns the hierarchy, so a rejected version leaves it untouched
        self.hierarchy_reconciliation_done = True
        errors = result if isinstance(result, dict) else None
        if isinstance(result, WriteRefused):
            errors = result.detail
        elif result is False:
            errors = BaseResourceImporter.get_line_errors(version_line)
        self.isolated_version_results.setdefault(self.get_result_key(result), []).append(
            version_line if errors is None else {**version_line, 'errors': errors})
        self.notify_progress()

    @staticmethod
    def get_result_key(result):
        if isinstance(result, WriteRefused):  # as BulkImportInline reports it, with the capability policy's body
            return 'permission_denied'
        if isinstance(result, dict):
            return 'failed'
        return {None: 'exists', False: 'invalid', CREATED: 'created', PERMISSION_DENIED: 'permission_denied'}.get(
            result, 'others')

    def get_total_progress_target(self):
        return self.total + int(self.has_hierarchy_reconciliation_step())

    def get_completed_progress(self):
        # the seeding version line is processed here, never in a part
        return self.get_overall_tasks_progress() + sum(map(len, self.isolated_version_results.values())) + int(
            self.has_hierarchy_reconciliation_step() and self.hierarchy_reconciliation_done
        )

    def get_details_to_notify(self):
        summary = f"Started: {self.start_time_formatted} | " \
            f"Processed: {self.get_completed_progress()}/{self.get_total_progress_target()} | " \
            f"Time: {self.elapsed_seconds}secs"

        return {'summary': summary}

    def notify_progress(self):
        if self.task:
            self.task.summary = {
                'processed': self.get_completed_progress(), 'total': self.get_total_progress_target(),
                **self.get_result_counts()
            }
            self.task.save()

    def wait_till_tasks_alive(self):
        while self.is_any_process_alive():
            time.sleep(5)
            self.update_elapsed_seconds()
            self.notify_progress()

    def run(self):
        if self.self_task_id:
            print("****STARTED MAIN****")
            print(f"TASK ID: {self.self_task_id}")
            print("***************")
        while len(self.parts) > 0:
            part_list = self.parts.popleft()
            version_index = self.get_source_version_index(part_list)
            if version_index:  # lines grouped before the Source Version run first, then it commits
                self.parts.appendleft(part_list[version_index:])
                part_list = part_list[:version_index]
            elif version_index == 0:
                self.commit_isolated_version(part_list[0])
                part_list = part_list[1:]
            if part_list:
                part_type = get(part_list, '0.type', '').lower()
                if part_type:
                    is_child = part_type in ['concept', 'mapping', 'reference']
                    start_time = time.time()
                    self.queue_tasks(part_list, is_child)
                    self.wait_till_tasks_alive()
                    if is_child:
                        if part_type not in self.resource_wise_time:
                            self.resource_wise_time[part_type] = 0
                        self.resource_wise_time[part_type] += round(time.time() - start_time, 4)

        self.notify_progress()
        self.reconcile_hierarchy()

        post_import_update_resource_counts.apply_async(queue='default', permanent=False)

        self.update_elapsed_seconds()

        self.make_result()

        return self.result

    def update_elapsed_seconds(self):
        self.elapsed_seconds = round(time.time() - self.start_time, 4)

    @property
    def detailed_summary(self):
        result = self.json_result
        message = f"Started: {self.start_time_formatted} | Processed: {result.get('processed')}/{result.get('total')}"
        if len(result.get('created')):
            message += f" | Created: {len(result.get('created'))}"
        if len(result.get('updated')):
            message += f" | Updated: {len(result.get('updated'))}"
        if len(result.get('deleted')):
            message += f" | Deleted: {len(result.get('deleted'))}"
        if len(result.get('exists')):
            message += f" | Existing: {len(result.get('exists'))}"
        if len(result.get('permission_denied')):
            message += f" | Permission Denied: {len(result.get('permission_denied'))}"
        if len(result.get('invalid')):
            message += f" | Invalid: {len(result.get('invalid'))}"
        if len(result.get('failed')):
            message += f" | Failed: {len(result.get('failed'))}"
        if len(result.get('unchanged')):
            message += f" | Unchanged: {len(result.get('unchanged'))}"
        message += f" | Time: {self.elapsed_seconds}secs"

        return message

    @property
    def start_time_formatted(self):
        return datetime.fromtimestamp(self.start_time)

    @property
    def json_result(self):
        if self._json_result:
            return self._json_result

        total_result = {
            'total': 0,
            'processed': 0,
            'created': [],
            'updated': [],
            'invalid': [],
            'exists': [],
            'failed': [],
            'exception': [],
            'deleted': [],
            'not_found': [],
            'others': [],
            'unknown': [],
            'permission_denied': [],
            'unchanged': [],
            'elapsed_seconds': self.elapsed_seconds
        }
        for task in self.tasks:
            if task.result:
                try:
                    result = task.result.get('json')
                    for key in total_result:
                        if result:
                            total_result[key] += result.get(key)
                except:  # pylint: disable=bare-except
                    pass

        for key, items in self.isolated_version_results.items():
            total_result[key] += items
            total_result['processed'] += len(items)
        if self.isolated_version_results:  # the lines submitted: the parts hold all but the version line, or none
            total_result['total'] = max(total_result['total'], self.total)
        total_result['start_time'] = self.start_time_formatted
        total_result['elapsed_seconds'] = self.elapsed_seconds
        total_result['child_resource_time_distribution'] = self.resource_wise_time
        if self.dropped is not None:
            total_result['dropped'] = self.dropped
        self._json_result = total_result
        return self._json_result

    @property
    def report(self):
        data = {
            k: len(v) if isinstance(v, list) else v for k, v in self.json_result.items()
        }

        data['child_resource_time_distribution'] = self.resource_wise_time

        return data

    def make_result(self):
        self.result = {
            'json': self.json_result,
            'detailed_summary': self.detailed_summary,
            'report': self.report
        }

    def queue_tasks(self, part_list, is_child):
        has_delete_action = not is_child and any(line.get('__action') == 'DELETE' for line in part_list)
        chunked_lists = [part_list] if has_delete_action else compact(
            self.chunker_list(part_list, self.parallel, is_child))
        part_ids = [str(uuid.uuid4()) for _ in chunked_lists]
        # recorded before they're sent: while they wait, the import still has them to finish (children_still_playing)
        self.record_parts(part_ids)
        results = []
        try:
            for _list, part_id in zip(chunked_lists, part_ids):  # one at a time, to know which were sent
                results.append(bulk_import_parts_inline.s(
                    _list, self.username, self.update_if_exists, self.index, self.isolated_version
                ).set(task_id=part_id).apply_async(queue='concurrent'))
        except Exception:
            # Those sent keep the import's claim while they run, and so does the one whose send raised: the broker
            # may have taken it. If it didn't, its row holds the claim until the import is cancelled.
            self.forget_parts(part_ids[len(results) + 1:])
            raise
        group_result = GroupResult(str(uuid.uuid4()), results)
        self.groups.append(group_result)
        self.tasks += group_result.results

    PART_TASK_NAME = 'core.common.tasks.bulk_import_parts_inline'

    def record_parts(self, part_ids):
        Task.objects.bulk_create([
            # internal, as a part's row was before: not the importer's to list or cancel
            Task(id=part_id, name=self.PART_TASK_NAME, state=PENDING, queue='concurrent') for part_id in part_ids
        ])
        self.task.children = list(set((self.task.children or []) + part_ids))
        self.task.save()

    def forget_parts(self, part_ids):
        Task.objects.filter(id__in=part_ids).delete()
        self.task.children = [child for child in self.task.children if child not in part_ids]
        self.task.save()
