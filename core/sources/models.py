import logging
import uuid
from collections import OrderedDict
from datetime import timedelta

from celery.states import FAILURE, UNREADY_STATES
from celery_once import AlreadyQueued
from dirtyfields import DirtyFieldsMixin
from django.conf import settings
from django.contrib.postgres.fields import ArrayField
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import UniqueConstraint, F, Max, Count, Q, OuterRef, Subquery, Exists, Case, When, Func, Value, \
    ExpressionWrapper, BooleanField
from django.db.models.functions import Cast
from django.utils import timezone
from pydash import get, compact

from core.collections.constants import HEALTH_RELEVANT_VERSION_FIELDS
from core.common.checksums import VersionCompareMixin
from core.common.constants import HEAD, LATEST, VERSION_UNCOPYABLE_EXTRAS, BULK_INDEXING_PRIORITY
from core.common.fields import URIField
from core.common.models import ConceptContainerModel, on_commit_reaching_write
from core.common.tasks import update_mappings_source, index_source_concepts, index_source_mappings, \
    sync_source_concept_vectors, index_source_public_access, index_dropped_source_children, update_active_count, \
    populate_indexes, rebuild_indexes
from core.common.utils import split_canonical, to_camel_case, chunks
from core.common.utils import version_order_key
from core.common.validators import validate_non_negative
from core.concepts.models import ConceptName, Concept, HierarchicalConcepts
from core.orgs.constants import ORG_OBJECT_TYPE
from core.services.storages.postgres import PostgresQL
from core.sources.constants import SOURCE_TYPE, SOURCE_VERSION_TYPE, HIERARCHY_ROOT_MUST_BELONG_TO_SAME_SOURCE, \
    HIERARCHY_MEANINGS, AUTO_ID_CHOICES, AUTO_ID_SEQUENTIAL, AUTO_ID_UUID, LOCALE_EXTERNAL_AUTO_ID_CHOICES, \
    SEEDED_FROM_REPO_VERSION, SEEDED_FROM_IMPORT, ISOLATED_METADATA_FIELDS, ISOLATED_REQUIRED_METADATA_FIELDS, \
    HIERARCHY_ROOT_CANNOT_BE_DROPPED, ISOLATED_VERSION_NEEDS_ONE_SOURCE_VERSION, DROPPED_CHILDREN_CHUNK_SIZE, \
    ISOLATED_VERSION_TARGET_MISMATCH, CONTENT_TYPE_SUPPLEMENT, SUPPLEMENTS_REQUIRED, SUPPLEMENTS_FORMAT, \
    SEED_MEMBERS_WRITTEN, SEED_RELEASE_INDEXED, SEED_STAGE, SEED_HEAD_COPIED
from core.tasks.models import Task
from core.users.constants import USER_OBJECT_TYPE

logger = logging.getLogger('oclapi')


class CloneLimitExceeded(Exception):
    """A $clone would create more concepts + mappings than the caller's remaining per-call budget; nothing written."""
    def __init__(self, budget, requested):
        super().__init__(f'Clone would create {requested} resources, over the budget of {budget}.')
        self.budget = budget
        self.requested = requested


class CloneError(Exception):
    def __init__(self, errors):
        super().__init__('Clone failed.')
        self.errors = errors


def supplements_base():
    """The canonical URL of the code system a source's `supplements` names, without its |version: what a base's
    supplements are found by (core.sources.supplements), as the source_supplements_base index holds it"""
    return Func(F('supplements'), Value('|'), Value(1), function='split_part', output_field=models.TextField())


class Source(DirtyFieldsMixin, VersionCompareMixin, ConceptContainerModel):
    DEFAULT_AUTO_ID_START_FROM = 1
    TOKEN_MATCH_ALGORITHM = 'es'
    SEMANTIC_MATCH_ALGORITHM = 'llm'
    MATCH_ALGORITHMS = [TOKEN_MATCH_ALGORITHM, SEMANTIC_MATCH_ALGORITHM]

    es_fields = {
        'source_type': {'sortable': True, 'filterable': True, 'facet': True, 'exact': True},
        'mnemonic': {'sortable': False, 'filterable': True, 'exact': True},
        '_mnemonic': {'sortable': True, 'filterable': False, 'exact': False},
        'name': {'sortable': False, 'filterable': True, 'exact': True},
        '_name': {'sortable': True, 'filterable': False, 'exact': False},
        'last_update': {'sortable': True, 'filterable': False, 'default': 'desc'},
        'updated_by': {'sortable': False, 'filterable': False, 'facet': True},
        'locale': {'sortable': False, 'filterable': True, 'facet': True},
        'property_codes': {'sortable': False, 'filterable': True, 'facet': True},
        'filter_codes': {'sortable': False, 'filterable': True, 'facet': True},
        'owner': {'sortable': True, 'filterable': True, 'facet': True, 'exact': True},
        'owner_type': {'sortable': False, 'filterable': True, 'facet': True},
        'custom_validation_schema': {'sortable': False, 'filterable': True, 'facet': True},
        'canonical_url': {'sortable': False, 'filterable': True, 'exact': True},
        'experimental': {'sortable': False, 'filterable': False, 'facet': False},
        'hierarchy_meaning': {'sortable': False, 'filterable': True, 'facet': True},
        'external_id': {'sortable': False, 'filterable': True, 'facet': False, 'exact': True},
        'match_algorithm': {'sortable': False, 'filterable': True, 'facet': True, 'exact': False},
        'retired': {'sortable': False, 'filterable': True, 'facet': True},
        'verified': {'sortable': False, 'filterable': True, 'facet': True},
    }

    class Meta:
        db_table = 'sources'
        constraints = [
            UniqueConstraint(
                fields=['mnemonic', 'version', 'organization'],
                name="org_source_unique",
                condition=models.Q(user=None),
            ),
            UniqueConstraint(
                fields=['mnemonic', 'version', 'user'],
                name="user_source_unique",
                condition=models.Q(organization=None),
            )
        ]
        indexes = [
                      models.Index(fields=['uri']), models.Index(fields=['public_access']),
                      models.Index(
                          name='source_org_released',
                          fields=['mnemonic', 'organization', '-created_at'],
                          condition=(models.Q(user__isnull=True, is_active=True, released=True))
                      ),
                      models.Index(
                          name='source_user_released',
                          fields=['mnemonic', 'user', '-created_at'],
                          condition=(models.Q(organization__isnull=True, is_active=True, released=True))
                      ),
                      # a supplement found by the code system it supplements (supplements_base)
                      models.Index(
                          supplements_base(), name='source_supplements_base',
                          condition=Q(content_type=CONTENT_TYPE_SUPPLEMENT)
                      ),
                  ] + ConceptContainerModel.Meta.indexes
        # + index on UPPER(mnemonic) in custom migration 0022

    source_type = models.TextField(blank=True, null=True)
    content_type = models.TextField(blank=True, null=True, choices=[('not-present', 'not-present'),
                                                                    ('example', 'example'), ('fragment', 'fragment'),
                                                                    ('complete', 'complete'),
                                                                    ('supplement', 'supplement')])
    # A supplement's code system: its canonical URL, optionally |version. The type and global flag are the publisher's
    # FHIR codesystem-supplement-type and codesystem-supplement-global extensions, kept as they're given.
    supplements = URIField(null=True, blank=True, max_length=300)
    supplement_type = models.CharField(null=True, blank=True, max_length=50)
    supplement_global = models.BooleanField(null=True, blank=True, default=None)
    # the code spaces it reserves for its users to define codes in, as [{pattern, display}]: FHIR's
    # codesystem-reservedCodeSpace extension (core.sources.reserved_codes). Read only under FHIR's rules. Nothing but
    # the FHIR workspace's loader writes it yet; not in the API's serializers
    reserved_code_spaces = ArrayField(models.JSONField(), default=list, null=True, blank=True)
    collection_reference = models.CharField(null=True, blank=True, max_length=100)
    hierarchy_meaning = models.CharField(null=True, blank=True, max_length=50, choices=HIERARCHY_MEANINGS)
    case_sensitive = models.BooleanField(null=True, blank=True, default=None)
    compositional = models.BooleanField(null=True, blank=True, default=None)
    version_needed = models.BooleanField(null=True, blank=True, default=None)
    # the version algorithm that ranks its versions (version_order_key: semver, integer, date, alpha, natural);
    # empty: by when they were created. Read only by an expansion evaluation under FHIR's rules. Nothing writes it
    # yet: the FHIR CodeSystem write will (from a code system's versionAlgorithm), then an API field, and each checks it
    # is one of those codes. Until then a value that isn't one ranks as no algorithm a version fits does (order_key)
    version_algorithm = models.TextField(null=True, blank=True)
    hierarchy_root = models.ForeignKey('concepts.Concept', null=True, blank=True, on_delete=models.SET_NULL)
    # what a version was seeded from, recorded once at creation; on HEAD, what an import last re-seeded it from
    seeded_from = models.JSONField(null=True, blank=True)
    # auto-id
    autoid_concept_mnemonic = models.CharField(null=True, blank=True, choices=AUTO_ID_CHOICES, max_length=10)
    autoid_concept_external_id = models.CharField(null=True, blank=True, choices=AUTO_ID_CHOICES, max_length=10)
    autoid_mapping_mnemonic = models.CharField(
        null=True, blank=True, choices=AUTO_ID_CHOICES, max_length=10, default=AUTO_ID_SEQUENTIAL)
    autoid_mapping_external_id = models.CharField(null=True, blank=True, choices=AUTO_ID_CHOICES, max_length=10)
    autoid_concept_mnemonic_start_from = models.IntegerField(
        default=DEFAULT_AUTO_ID_START_FROM, validators=[validate_non_negative])
    autoid_concept_external_id_start_from = models.IntegerField(
        default=DEFAULT_AUTO_ID_START_FROM, validators=[validate_non_negative])
    autoid_mapping_mnemonic_start_from = models.IntegerField(
        default=DEFAULT_AUTO_ID_START_FROM, validators=[validate_non_negative])
    autoid_mapping_external_id_start_from = models.IntegerField(
        default=DEFAULT_AUTO_ID_START_FROM, validators=[validate_non_negative])
    autoid_concept_name_external_id = models.CharField(
        null=True, blank=True, choices=LOCALE_EXTERNAL_AUTO_ID_CHOICES, max_length=10)
    autoid_concept_description_external_id = models.CharField(
        null=True, blank=True, choices=LOCALE_EXTERNAL_AUTO_ID_CHOICES, max_length=10)

    properties = ArrayField(models.JSONField(), default=list, null=True, blank=True)
    filters = ArrayField(models.JSONField(), default=list, null=True, blank=True)
    match_algorithms = ArrayField(
        models.CharField(max_length=50), default=list, null=True, blank=True)

    OBJECT_TYPE = SOURCE_TYPE
    OBJECT_VERSION_TYPE = SOURCE_VERSION_TYPE

    @property
    def has_semantic_match_algorithm(self):
        return self.match_algorithms and self.SEMANTIC_MATCH_ALGORITHM in self.match_algorithms

    @property
    def is_sequential_concept_mnemonic(self):
        return self.autoid_concept_mnemonic == AUTO_ID_SEQUENTIAL

    @property
    def is_sequential_concept_external_id(self):
        return self.autoid_concept_external_id == AUTO_ID_SEQUENTIAL

    @property
    def is_sequential_mapping_mnemonic(self):
        return self.autoid_mapping_mnemonic == AUTO_ID_SEQUENTIAL

    @property
    def is_sequential_mapping_external_id(self):
        return self.autoid_mapping_external_id == AUTO_ID_SEQUENTIAL

    @property
    def concept_mnemonic_next(self):
        return self.get_resource_next_attr_id(self.autoid_concept_mnemonic, self.concepts_mnemonic_seq_name)

    @property
    def concept_external_id_next(self):
        return self.get_resource_next_attr_id(self.autoid_concept_external_id, self.concepts_external_id_seq_name)

    @property
    def concept_name_external_id_next(self):
        return self.get_resource_next_attr_id(self.autoid_concept_name_external_id, None)

    @property
    def concept_description_external_id_next(self):
        return self.get_resource_next_attr_id(self.autoid_concept_description_external_id, None)

    @property
    def mapping_mnemonic_next(self):
        try:
            return self.get_resource_next_attr_id(self.autoid_mapping_mnemonic, self.mappings_mnemonic_seq_name)
        except:  # pylint: disable=bare-except
            return None

    @property
    def mapping_external_id_next(self):
        return self.get_resource_next_attr_id(self.autoid_mapping_external_id, self.mappings_external_id_seq_name)

    @staticmethod
    def get_resource_next_attr_id(attr_type, seq):
        if attr_type == AUTO_ID_UUID:
            return uuid.uuid4()
        if attr_type == AUTO_ID_SEQUENTIAL:
            return str(PostgresQL.next_value(seq))
        return None

    @staticmethod
    def get_search_document():
        from core.sources.documents import SourceDocument
        return SourceDocument

    @classmethod
    def get_base_queryset(cls, params):
        source = params.pop('source', None)
        queryset = super().get_base_queryset(params)
        if source:
            queryset = queryset.filter(cls.get_exact_or_criteria('mnemonic', source))

        return queryset

    @staticmethod
    def get_resource_url_kwarg():
        return 'source'

    @classmethod
    def get_url_versions(cls, mnemonic, version, owner_filters, user):  # pylint: disable=too-many-arguments
        """
        The versions a URL under a source answers `user` from: the source's HEAD, and the version the URL names or, for
        `latest`, the newest released version they can view as well as any version named `latest` (a source with no
        such release has only its HEAD). None when the source, or the version the URL names, doesn't exist.
        """
        head = cls.get_version(mnemonic, HEAD, owner_filters)
        if not head:
            return None
        versions = [head]
        if version == LATEST:
            versions += compact([
                cls.find_latest_release_for({**owner_filters, 'mnemonic': mnemonic}, user),
                cls.get_version(mnemonic, LATEST, owner_filters)])
        elif version and version != HEAD:
            named_version = cls.get_version(mnemonic, version, owner_filters)
            if not named_version:
                return None
            versions.append(named_version)
        return versions

    @classmethod
    def get_latest_release_scopes_for(cls, user):
        """
        The sources whose latest-release search `user` must see only part of, as (mnemonic, organization mnemonic,
        username, latest release) of each: sources with a public HEAD and a released version that isn't public (active
        ones only), owned by someone else. The latest release is the newest released version that isn't retired, as
        get_latest_released_version picks it, and is None unless it's public, as then nothing of the source shows.
        A search keeps to that exact release, because the index marks a release's members as latest only some time
        after it becomes the latest. A private HEAD's content is already private itself, and staff can view every
        version.
        """
        if get(user, 'is_staff'):
            return []
        # A version shares its mnemonic and owner with its HEAD. One of organization_id and user_id is NULL, and
        # NULL never equals, so the OR matches on the owner that is set.
        same_repo = Q(mnemonic=OuterRef('mnemonic')) & (
            Q(organization_id=OuterRef('organization_id')) | Q(user_id=OuterRef('user_id')))
        latest_release = cls.objects.filter(
            same_repo, is_active=True, released=True, retired=False).order_by('-created_at')
        public_head = cls.objects.filter(
            same_repo, is_active=True, version=HEAD, public_access__in=cls.PUBLIC_ACCESS_VALUES)
        releases = cls.objects.filter(is_active=True, released=True).exclude(version=HEAD).exclude(
            public_access__in=cls.PUBLIC_ACCESS_VALUES).filter(Exists(public_head)).annotate(
            latest_version=Subquery(latest_release.values('version')[:1]),
            latest_access=Subquery(latest_release.values('public_access')[:1]))
        if get(user, 'is_authenticated'):
            releases = releases.exclude(user_id=user.id).exclude(organization_id__in=user.organizations.values('id'))
        rows = releases.values_list(
            'mnemonic', 'organization__mnemonic', 'user__username', 'latest_version', 'latest_access').distinct()
        return [(mnemonic, org, username, latest_version if access in cls.PUBLIC_ACCESS_VALUES else None)
                for mnemonic, org, username, latest_version, access in rows]

    @classmethod
    def get_version_names_by_access(cls, names, user, in_collection):
        """
        Of these version `names`, those a source version `user` can view has, and by name, the sources whose version of
        that name they can't view, by owner as the versions' URLs name them, as the index does:
        {name: {(owner type, owner): sources}}. Outside a collection, a search matches nothing of a source whose HEAD
        they can't view, so its versions are left out. None when `user` can view every version.
        """
        viewable = cls.get_viewable_versions_criteria(user)
        if viewable is None:
            return None
        versions = cls.objects.filter(version__in=names)
        if not in_collection:
            hidden_heads = cls.objects.filter(version=HEAD, is_active=True).exclude(viewable)
            for owner in ('organization_id', 'user_id'):
                versions = versions.exclude(Exists(hidden_heads.filter(
                    mnemonic=OuterRef('mnemonic'), **{owner: OuterRef(owner)})))
        return cls.split_version_names_by_access(versions, viewable)

    @staticmethod
    def split_version_names_by_access(versions, viewable):
        """
        Of these source versions' names, those a version `viewable` admits has, and by name, the sources whose version
        of that name it doesn't admit, by owner: {name: {(owner type, owner): sources}}.
        """
        shown, hidden = set(), {}
        for is_viewable, name, uri in versions.annotate(
                _viewable=ExpressionWrapper(viewable, output_field=BooleanField())
        ).values_list('_viewable', 'version', 'uri'):
            if is_viewable:
                shown.add(name)
            elif uri:
                _, owner_kind, owner, _, source, *_ = uri.split('/')
                owner_type = ORG_OBJECT_TYPE if owner_kind == 'orgs' else USER_OBJECT_TYPE
                hidden.setdefault(name, {}).setdefault((owner_type, owner), set()).add(source)
        return shown, hidden

    @property
    def source(self):
        return self.mnemonic

    @classmethod
    def get_first_or_head(cls, url):
        queryset = cls.objects.filter(models.Q(uri=url) | models.Q(canonical_url=url))
        if queryset.count() > 1:
            return queryset.filter(version=HEAD).first() or queryset.first()
        return queryset.first()

    def update_version_data(self, head):
        super().update_version_data(head)
        self.source_type = head.source_type
        self.content_type = head.content_type
        self.supplements = head.supplements
        self.supplement_type = head.supplement_type
        self.supplement_global = head.supplement_global
        self.reserved_code_spaces = list(head.reserved_code_spaces or [])
        self.collection_reference = head.collection_reference
        self.hierarchy_meaning = head.hierarchy_meaning
        self.hierarchy_root_id = head.hierarchy_root_id
        self.case_sensitive = head.case_sensitive
        self.compositional = head.compositional
        self.version_needed = head.version_needed
        self.version_algorithm = head.version_algorithm

    @property
    def is_seeded_from_import(self):
        return get(self, 'seeded_from.type') == SEEDED_FROM_IMPORT

    def get_version_url(self, version):
        return f'{self.uri}{version}/'

    def apply_version_metadata_to_head(self, head):
        if not self.is_seeded_from_import:
            self.seeded_from = {'type': SEEDED_FROM_REPO_VERSION, 'url': head.get_version_url(HEAD)}
            return
        head.seeded_from = {'type': SEEDED_FROM_REPO_VERSION, 'url': head.get_version_url(self.version)}
        # HEAD keeps its own match algorithms, as after POST .../versions/: the line sets them on the version only
        fields = [field for field in get(self, '_metadata_fields') or [] if field in ISOLATED_METADATA_FIELDS and
                  field != 'match_algorithms']
        for field in fields:
            setattr(head, field, getattr(self, field))
        for field in ISOLATED_REQUIRED_METADATA_FIELDS:
            if field in (get(self, '_metadata_fields') or []) and getattr(self, field):
                setattr(head, field, getattr(self, field))
        if 'extras' in (get(self, '_metadata_fields') or []):
            head.extras = {
                **{key: value for key, value in (head.extras or {}).items() if key in VERSION_UNCOPYABLE_EXTRAS},
                **(self.extras or {})
            }
        head.save()

    def queue_index_dropped_children(self, concept_ids, mapping_ids):
        """
        Queues the repair of dropped codes in chunks, each a retried Task with its arguments saved so it can be rerun.
        The first chunk also recounts HEAD. A chunk that can't be queued is left as a failed Task.
        """
        if get(settings, 'TEST_MODE'):
            self.index_dropped_children(concept_ids, mapping_ids)
            return []
        concept_chunks = list(chunks(concept_ids, DROPPED_CHILDREN_CHUNK_SIZE))
        mapping_chunks = list(chunks(mapping_ids, DROPPED_CHILDREN_CHUNK_SIZE))
        tasks = []
        for index in range(max(len(concept_chunks), len(mapping_chunks), 1)):
            args = [
                self.id, concept_chunks[index] if index < len(concept_chunks) else [],
                mapping_chunks[index] if index < len(mapping_chunks) else [], index == 0
            ]
            task = Task.new(queue='indexing', user=self.updated_by, name=index_dropped_source_children.name,
                            args=args)
            try:
                index_dropped_source_children.apply_async(
                    args, task_id=task.id, queue='indexing', persist_args=True, priority=BULK_INDEXING_PRIORITY)
            except Exception as ex:  # pylint: disable=broad-except
                task.state = FAILURE
                task.finished_at = timezone.now()
                task.record_exception(ex)
            tasks.append(task)
        return tasks

    def index_dropped_children(self, concept_ids, mapping_ids, recount=True):
        from core.concepts.documents import ConceptDocument
        from core.mappings.documents import MappingDocument
        from core.mappings.models import Mapping
        for model, document, ids in ((Concept, ConceptDocument, concept_ids), (Mapping, MappingDocument, mapping_ids)):
            for chunk in chunks(ids, DROPPED_CHILDREN_CHUNK_SIZE):
                self.batch_index(model.objects.filter(id__in=chunk), document)
        for chunk in chunks(mapping_ids, DROPPED_CHILDREN_CHUNK_SIZE):
            # the rows that read HEAD's codes no longer map to the dropped; older releases' rows keep their codes
            from_concept_ids = Mapping.objects.filter(id__in=chunk).values('from_concept__versioned_object_id')
            Concept.index_mapped_codes(Concept.objects.filter(
                Q(id__in=from_concept_ids) | Q(versioned_object_id__in=from_concept_ids, is_latest_version=True)))
            if older_ids := Concept.get_unreleased_older_ids(from_concept_ids):
                Concept.index_mapped_codes(Concept.objects.filter(id__in=older_ids))
        if recount:  # with the count tasks' lock, as the post-import count takes it, so neither saves an older total
            for field in ('active_concepts', 'active_mappings'):
                update_active_count(self.__class__, self.id, field)

    def drop_unseen_children(self, seen_concept_ids, seen_mapping_ids):
        from core.collections.models import Expansion
        from core.mappings.models import Mapping
        to_index = {Concept: [], Mapping: []}
        with transaction.atomic():
            Source.objects.select_for_update().get(id=self.id)
            concept_ids = set(self.concepts_set.filter(
                id=F('versioned_object_id'), is_active=True).values_list('id', flat=True)) - set(seen_concept_ids)
            mapping_ids = set(self.mappings_set.filter(
                id=F('versioned_object_id'), is_active=True).values_list('id', flat=True)) - set(seen_mapping_ids)
            if self.hierarchy_root_id and Concept.objects.filter(
                    id=self.hierarchy_root_id, versioned_object_id__in=concept_ids).exists():
                raise ValidationError({'hierarchy_root': [HIERARCHY_ROOT_CANNOT_BE_DROPPED]})
            for model, ids in ((Concept, concept_ids), (Mapping, mapping_ids)):
                for chunk in chunks(sorted(ids), 5000):
                    latest_ids = list(model.objects.filter(
                        versioned_object_id__in=chunk, is_latest_version=True).values_list('id', flat=True))
                    # a new updated_at, so HEAD's exports and comparisons see the change
                    model.objects.filter(id__in=chunk).update(is_active=False, updated_at=timezone.now())
                    model.sources.through.objects.filter(
                        source_id=self.id, **{f'{model.__name__.lower()}_id__in': [*chunk, *latest_ids]}).delete()
                    if model is Concept:
                        HierarchicalConcepts.objects.filter(child_id__in=chunk).delete()
                    # they left HEAD, which changes their class in the expansions that hold them
                    Expansion.mark_health_out_of_date_for_members(
                        f'{model.__name__.lower()}s', [*chunk, *latest_ids])
                    to_index[model] += [*chunk, *latest_ids]

        if to_index[Concept] or to_index[Mapping]:
            # registered robustly so a failure to queue can't stop the version's seeding
            transaction.on_commit(
                lambda: self.queue_index_dropped_children(to_index[Concept], to_index[Mapping]), robust=True)
        return {'concepts': len(concept_ids), 'mappings': len(mapping_ids)}

    @staticmethod
    def get_import_version_line(input_list, seed_from_import):
        """Checks the whole import before anything runs. A seed_from_import import gets its one version line back."""
        if not seed_from_import:
            return None
        types = [(line.get('type', '') or '').lower() for line in input_list]
        version_indexes = [index for index, _type in enumerate(types) if _type == 'source version']
        content_indexes = [index for index, _type in enumerate(types) if _type in ('concept', 'mapping')]
        if len(version_indexes) != 1 or (content_indexes and content_indexes[-1] > version_indexes[0]):
            raise ValidationError(ISOLATED_VERSION_NEEDS_ONE_SOURCE_VERSION)
        version_line = input_list[version_indexes[0]]
        Source.validate_import_targets(
            version_line, {Source.get_import_target(input_list[index]) for index in content_indexes})
        return version_line

    @staticmethod
    def get_import_content_lines(input_list):
        return [line for line in input_list if (line.get('type', '') or '').lower() in ('concept', 'mapping')]

    @staticmethod
    def get_import_target(line):
        """The source an import line names: (owner kind, owner, source mnemonic), read as the importers read it."""
        owner_type = str(line.get('owner_type') or '').lower()  # a malformed one fails its line, not the import
        return 'user' if owner_type == 'user' else 'org', line.get('owner'), line.get('source')

    @staticmethod
    def get_import_target_uri(target):
        """The URL of an import target (get_import_target), as the importers look its source up."""
        owner_kind, owner, source = target
        return f'/{"users" if owner_kind == "user" else "orgs"}/{owner}/sources/{source}/'

    @staticmethod
    def get_import_target_uris(lines):
        """
        The sources an import's lines write to: those its concept, mapping and version lines name, and the sources its
        Source lines make, update or delete, by their id.
        """
        uris = set()
        for line in lines:
            kind = str(line.get('type', '')).lower() if isinstance(line, dict) else None
            if kind in ('concept', 'mapping', 'source version'):
                uris.add(Source.get_import_target_uri(Source.get_import_target(line)))
            elif kind == 'source' and line.get('id') not in (None, ''):  # an id of 0 names source '0'
                uris.add(Source.get_import_target_uri(Source.get_import_target({**line, 'source': line['id']})))
        return uris

    @classmethod
    def get_claimable_uris(cls, uris, user):
        """Of these sources' URLs, those an import by `user` may claim: sources it can edit, and ones not made yet."""
        uris = set(uris)
        if not user:
            return uris
        return uris - {
            source.uri for source in cls.objects.filter(uri__in=uris, version=HEAD) if not source.has_edit_access(user)}

    @staticmethod
    def validate_import_targets(version_line, targets):
        """A seeding import's content must all be in the version's source, or the commit would empty that HEAD."""
        if any(target != Source.get_import_target(version_line) for target in targets):
            raise ValidationError(ISOLATED_VERSION_TARGET_MISMATCH)

    def get_concept_name_locales(self):
        return ConceptName.objects.filter(concept__in=self.get_active_concepts())

    def is_validation_necessary(self):
        origin_source = self.get_latest_version()

        if origin_source and origin_source.custom_validation_schema == self.custom_validation_schema:
            return False

        return self.custom_validation_schema is not None and self.active_concepts

    def get_mapping_link_uris(self):
        """The URLs a stored mapping names this source by to be linked to it: its own, and its canonical URL only while
        that resolves to this source, as on a mapping's save, so a new source can't take over another's mappings."""
        uris = [self.uri]
        if self.canonical_url:
            resolved, _ = Source.resolve_reference_expression(self.canonical_url, None, HEAD)
            if resolved.id and resolved.versioned_object_url == self.versioned_object_url:
                uris.append(self.canonical_url)
        return uris

    def update_mappings(self):
        # Updates mappings where mapping.to_source_url or mapping.from_source_url matches source url or canonical url
        from core.mappings.models import Mapping
        from core.mappings.documents import MappingDocument

        # only mappings whose last saver can view this repo; others keep the external URL, as on save
        uris = self.get_mapping_link_uris()
        can_view = self.get_view_access_criteria('updated_by')

        to_queryset = Mapping.objects.filter(to_source_url__in=uris)
        from_queryset = Mapping.objects.filter(from_source_url__in=uris)

        to_queryset.filter(can_view, to_source_id__isnull=True).update(to_source=self)
        from_queryset.filter(can_view, from_source_id__isnull=True).update(from_source=self)

        Mapping.batch_index(to_queryset.filter(to_source=self), MappingDocument)
        Mapping.batch_index(from_queryset.filter(from_source=self), MappingDocument)

    def is_hierarchy_root_belonging_to_self(self):
        hierarchy_root = self.hierarchy_root
        if self.is_head:
            return hierarchy_root.parent_id == self.id
        return hierarchy_root.parent_id == self.head.id

    @property
    def is_supplement(self):
        return self.content_type == CONTENT_TYPE_SUPPLEMENT

    @property
    def declared_version_algorithm(self):
        head = self.head
        return (head.version_algorithm if head else self.version_algorithm) or None

    def clean(self):
        self.hierarchy_meaning = self.hierarchy_meaning or None

        self.clean_supplements()
        self.clean_properties()
        self.clean_filters()
        self.clean_match_algorithms()

        super().clean()
        if self.hierarchy_root_id and not self.is_hierarchy_root_belonging_to_self():
            raise ValidationError({'hierarchy_root': [HIERARCHY_ROOT_MUST_BELONG_TO_SAME_SOURCE]})

    def clean_supplements(self):
        """
        A supplement must name what it supplements (FHIR csd-4); any source may. The row this saves over decides: a
        supplement stored without one before the rule stays editable, and anything else must name one. The URL itself is
        checked as a URI (clean_fields); here, at most one |version, which isn't empty.
        """
        self.supplements = self.supplements or None
        if not self.supplements:
            if self.is_supplement and not self.is_stored_supplement_without_supplements():
                raise ValidationError({'supplements': [SUPPLEMENTS_REQUIRED]})
            return
        _, version = split_canonical(self.supplements)
        if version is not None and (not version or '|' in version):
            raise ValidationError({'supplements': [SUPPLEMENTS_FORMAT]})

    def is_stored_supplement_without_supplements(self):
        """
        Whether the stored row with this id is a supplement without supplements. That's the row itself, not where this
        object was loaded from: a FHIR CodeSystem PUT loads the latest release and saves it over HEAD.
        """
        return bool(self.id) and Source.objects.filter(
            id=self.id, content_type=CONTENT_TYPE_SUPPLEMENT, supplements__isnull=True).exists()

    def clean_match_algorithms(self):
        self.match_algorithms = self.match_algorithms or []

        if not self.match_algorithms:
            self.match_algorithms = [self.TOKEN_MATCH_ALGORITHM]
            return

        self.match_algorithms = compact(set(self.match_algorithms))

        if any(algorithm not in self.MATCH_ALGORITHMS for algorithm in self.match_algorithms):
            raise ValidationError({'match_algorithms': [f'Match algorithms must be among {self.MATCH_ALGORITHMS}']})

    @property
    def concept_summary_properties(self):
        return get(self.meta, 'display.concept_summary_properties') or []

    @property
    def property_types(self):
        return {
            prop['code']: prop.get('type') for prop in (self.properties or []) if prop.get('code')
        }

    @property
    def concept_filter_order(self):
        return get(self.meta, 'display.concept_filter_order') or []

    @property
    def concept_filter_default(self):
        return get(self.meta, 'display.default_filter') or None

    @property
    def filters_ordered(self):
        if not self.filters:
            return []

        ordered = []
        ordered_code = [
            *(self.concept_filter_order or []),
            *sorted([
                f['code'] for f in self.filters if f.get('code', None) and f['code'] not in self.concept_filter_order
            ], key=str.lower)
        ]
        for code in ordered_code:
            filter_obj = next((f for f in self.filters if f.get('code') == code), None)
            if filter_obj:
                ordered.append(filter_obj)
        return ordered

    def clean_properties(self):
        if not self.properties:
            self.properties = []
            return
        fields = {'code', 'uri', 'description', 'type', 'display'}
        allowed_types = {'code', 'Coding', 'string', 'integer', 'boolean', 'dateTime', 'decimal'}
        cleaned_properties = []
        # code: required string
        # uri: optional URI
        # description: optional string
        # display: optional string
        # "type": required string code | Coding | string | integer | boolean | dateTime | decimal, defaults string

        for idx, prop in enumerate(self.properties or []):
            if not isinstance(prop, dict):
                raise ValidationError({'properties': [f'Property at index {idx} must be a dictionary']})
            extra_keys = set(prop.keys()) - fields
            if extra_keys:
                raise ValidationError({'properties': [f'Invalid keys in property at index {idx}: {extra_keys}']})
            if not prop.get('code') or not isinstance(prop['code'], str):
                raise ValidationError({'properties': [f"'code' is required and must be a string at index {idx}"]})
            if 'uri' in prop and prop['uri'] is not None and not isinstance(prop['uri'], str):
                raise ValidationError({'properties': [f"'uri' must be a string if provided at index {idx}"]})
            if 'description' in prop and prop['description'] is not None and not isinstance(prop['description'], str):
                raise ValidationError({'properties': [f"'description' must be a string if provided at index {idx}"]})
            if 'display' in prop and prop['display'] is not None and not isinstance(prop['display'], str):
                raise ValidationError({'properties': [f"'display' must be a string if provided at index {idx}"]})
            prop_type = prop.get('type', 'string')
            if not isinstance(prop_type, str) or prop_type not in allowed_types:
                raise ValidationError({'properties': [f"'type' must be one of {allowed_types} at index {idx}"]})
            prop['type'] = prop_type
            cleaned_properties.append(prop)

        self.properties = cleaned_properties

    def clean_filters(self):
        if not self.filters:
            self.filters = []
            return

        fields = {'code', 'description', 'operator', 'value'}
        allowed_operators = {'=', 'is-a', 'descendent-of', 'is-not-a', 'regex', 'in', 'not-in', 'generalizes',
                             'child-of', 'descendent-leaf', 'exists'}
        cleaned_filters = []

        # code: required string
        # description: optional string
        # value: #required string
        # operator: required list = | is-a | descendent-of | is-not-a | regex | in | not-in | generalizes
        #                           | child-of | descendent-leaf | exists

        for idx, _filter in enumerate(self.filters or []):
            if not isinstance(_filter, dict):
                raise ValidationError({'filters': [f'Filter at index {idx} must be a dictionary']})
            extra_keys = set(_filter.keys()) - fields
            if extra_keys:
                raise ValidationError({'filters': [f'Invalid keys in filter at index {idx}: {extra_keys}']})
            if not _filter.get('code') or not isinstance(_filter['code'], str):
                raise ValidationError({'filters': [f"'code' is required and must be a string at index {idx}"]})
            if 'description' in _filter and _filter['description'] is not None and not isinstance(
                    _filter['description'], str):
                raise ValidationError({'filters': [f"'description' must be a string if provided at index {idx}"]})
            operators = _filter.get('operator')
            if not operators or not isinstance(operators, list) or not all(isinstance(op, str) for op in operators):
                raise ValidationError({'filters': [f"'operator' must be a list of strings at index {idx}"]})
            invalid_ops = set(operators) - allowed_operators
            if invalid_ops:
                raise ValidationError({'filters': [f"Invalid operators at index {idx}: {invalid_ops}"]})
            if 'value' not in _filter or not isinstance(_filter['value'], str) or not _filter['value']:
                raise ValidationError(
                    {'filters': [f"'value' is required and must be a non-empty string at index {idx}"]})
            cleaned_filters.append(_filter)

        self.filters = cleaned_filters

    def get_parentless_concepts(self):
        return self.concepts.filter(parent_concepts__isnull=True, id=F('versioned_object_id'))

    def hierarchy(self, offset=0, limit=100, user=None):
        """The parentless concepts, each with its children's URLs in repos `user` (None for the public) can view."""
        from core.concepts.serializers import ConceptHierarchySerializer
        hierarchy_root = None
        if offset == 0:
            hierarchy_root = self.hierarchy_root

        context = {'user': user}
        parent_less_children = self.get_parentless_concepts()
        if hierarchy_root:
            parent_less_children = parent_less_children.exclude(mnemonic=hierarchy_root.mnemonic)

        total_count = parent_less_children.count()
        adjusted_limit = limit
        if hierarchy_root:
            adjusted_limit -= 1
        parent_less_children = parent_less_children.order_by('mnemonic')[offset:adjusted_limit+offset]

        children = []
        if parent_less_children.exists():
            children = ConceptHierarchySerializer(parent_less_children, many=True, context=context).data

        if hierarchy_root:
            children.append({**ConceptHierarchySerializer(hierarchy_root, context=context).data, 'root': True})

        return {
            'id': self.mnemonic,
            'children': children,
            'count': total_count + (1 if hierarchy_root else 0),
            'offset': offset,
            'limit': limit
        }

    def set_active_concepts(self):
        queryset = self.concepts
        if self.is_head:
            queryset = self.concepts_set.filter(id=F('versioned_object_id'))
        self.active_concepts = queryset.filter(retired=False, is_active=True).count()

    def set_active_mappings(self):
        queryset = self.mappings
        if self.is_head:
            queryset = self.mappings_set.filter(id=F('versioned_object_id'))
        self.active_mappings = queryset.filter(retired=False, is_active=True).count()

    def index_resources_for_self_as_latest_released(self, only_update=False):
        """
        1. Assumes self is the latest released version
        2. indexes prev released version's (if exists) concepts and mappings
        3. indexes this new released version's concepts and mappings
        """
        if self.is_latest_released:
            user = self.created_by
            versions_to_unflag = self.get_released_versions_to_unflag()
            # Before the writes, which can read it as soon as they're queued
            self.record_seed_stage(SEED_RELEASE_INDEXED)

            for version in versions_to_unflag:
                # Members shared with this release keep their True: the False request leaves them out
                version.index_children_async(
                    user, {'is_in_latest_source_version': False}, exclude_members_of=self.id)

            if only_update:
                self.index_children_async(user, {'is_in_latest_source_version': True})
            else:
                self.index_children_async(
                    user, {'_append_source_version': self.version, 'is_in_latest_source_version': True}
                )
            return True
        return False

    def index_resources_for_self_as_unreleased(self):
        """
        1. Assumes self moved from released to unreleased
        2. indexes this unreleased version's concepts and mappings
        3. indexes latest released version's (if exists) concepts and mappings
        """
        if not self.released:
            user = self.updated_by
            latest_released = self.get_latest_released_version()
            # Members shared with the latest release keep their True: the False request leaves them out
            self.index_children_async(
                user, {'is_in_latest_source_version': False},
                exclude_members_of=latest_released.id if latest_released else None)

            if latest_released:
                latest_released.index_children_async(user, {'is_in_latest_source_version': True})

    @staticmethod
    def get_latest_ids(queryset):
        """
        The latest row of each versioned object: the newest, where a race left more than one flagged latest, as
        get_latest_version picks it.
        """
        return list(queryset.filter(is_latest_version=True).order_by(
            'versioned_object_id', *Concept.LATEST_ROW_ORDER
        ).distinct('versioned_object_id').values_list('id', flat=True))

    def index_concepts_verified(self, was_verified, user=None):
        """
        The latest release's concepts carry its verified flag in search (ocl_issues#3027): setting or clearing its
        record rewrites it, with their release flag (with_verified). Another release's record changes nothing there
        until it becomes the latest.
        """
        if bool(self.verification) != was_verified and not self.is_head and self.is_latest_released:
            self.index_concepts_async(user or self.updated_by, {'is_in_latest_source_version': True})

    def with_verified(self, partial_doc):
        """
        A write of the release flag to concepts with their verified flag beside it: in the latest release, and that
        release has a record. Read as the write runs, so one queued before a later edit can't bring an older record
        back (ocl_issues#3027).
        """
        flag = get(partial_doc, 'is_in_latest_source_version')
        return partial_doc if flag is None else {**partial_doc, 'verified': bool(flag and self.verification)}

    def seed_concepts(self, index=True):
        head = self.head
        if head:
            through_model = Concept.sources.through
            through_model.objects.filter(source_id=self.id).delete()
            concept_ids = self.get_latest_ids(head.concepts)
            through_objects = [through_model(source_id=self.id, concept_id=cid) for cid in concept_ids]
            through_model.objects.bulk_create(through_objects, batch_size=5000)
            if index:
                from core.concepts.documents import ConceptDocument
                self.batch_index(self.concepts, ConceptDocument)

    def seed_mappings(self, index=True):
        from core.mappings.models import Mapping
        head = self.head
        if head:
            through_model = Mapping.sources.through
            through_model.objects.filter(source_id=self.id).delete()
            mapping_ids = self.get_latest_ids(head.mappings)
            through_objects = [through_model(source_id=self.id, mapping_id=mid) for mid in mapping_ids]
            through_model.objects.bulk_create(through_objects, batch_size=5000)
            if index:
                from core.mappings.documents import MappingDocument
                self.batch_index(self.mappings, MappingDocument)

    def index_children(self, sync=True, user=None):
        if sync:
            from core.concepts.documents import ConceptDocument
            from core.mappings.documents import MappingDocument

            self.batch_index(self.concepts, ConceptDocument)
            self.batch_index(self.mappings, MappingDocument)
        else:
            self.index_children_async(user, {'_append_source_version': self.version})

    def index_children_async(self, user=None, partial_doc=None, exclude_members_of=None):
        user = user or self.updated_by

        self.index_concepts_async(user, partial_doc, exclude_members_of=exclude_members_of)
        self.index_mappings_async(user, partial_doc, exclude_members_of=exclude_members_of)

    def index_mappings_async(self, user, partial_doc=None, exclude_members_of=None):
        user = user or self.updated_by

        task = Task.new(queue='indexing', user=user, name=index_source_mappings.__name__)
        narrowing = {'exclude_members_of': exclude_members_of} if exclude_members_of else {}
        celery_args = [(self.id, partial_doc)]
        if narrowing:
            celery_args.append(narrowing)
        try:
            index_source_mappings.apply_async(
                *celery_args, queue='indexing', persist_args=True, task_id=task.id
            )
        except AlreadyQueued:
            pass

    def index_concepts_async(  # pylint: disable=too-many-arguments
            self, user, partial_doc=None, locales=None, exclude_locale=None, exclude_members_of=None):
        user = user or self.updated_by

        task = Task.new(queue='indexing', user=user, name=index_source_concepts.__name__)
        narrowing = {key: value for key, value in {
            'locales': locales, 'exclude_locale': exclude_locale, 'exclude_members_of': exclude_members_of
        }.items() if value}
        celery_args = [(self.id, partial_doc)]
        if narrowing:
            celery_args.append(narrowing)
        try:
            index_source_concepts.apply_async(
                *celery_args, queue='indexing', persist_args=True, task_id=task.id
            )
        except AlreadyQueued:
            pass

    def index_release_rows_mapped_codes_async(self):
        """
        After this release's public_access changed, rebuilds the mapped codes of the rows only releases hold: their own
        fields take the public releases' codes (MappedCodes, OpenConceptLab/ocl_online#703).
        """
        from core.common.tasks import index_concepts_mapped_codes
        concept_ids = sorted(self.concepts.exclude(id=F('versioned_object_id')).exclude(
            is_latest_version=True).values_list('id', flat=True))

        def queue():  # once the access change is committed, which the tasks read
            for chunk in chunks(concept_ids, DROPPED_CHILDREN_CHUNK_SIZE):
                index_concepts_mapped_codes.apply_async((chunk,), queue='indexing', permanent=False)
        transaction.on_commit(queue)

    def index_names_in_mappings(self):
        """
        Updates the docs of the mappings, in any source, that look up the name of one of this source's concepts: a doc
        holds such a name only while anyone can view the concept. One pass per end, as a query on both would walk the
        whole table for a small source; each is attempted, a page of ids at a time.
        """
        from core.mappings.models import Mapping

        def looks_up(end):
            return Q(**{f'{end}_concept__parent_id': self.id}) & (
                Q(**{f'{end}_concept_name__isnull': True}) | Q(**{f'{end}_concept_name': ''}))

        try:
            Mapping.batch_index_linked_names(Mapping.objects.filter(looks_up('from')))
        finally:
            Mapping.batch_index_linked_names(Mapping.objects.filter(looks_up('to')).exclude(looks_up('from')))

    def index_public_access_async(self, user=None):
        """
        Queues the public_can_view re-index of this source's docs once the change is committed, marking the source
        processing before the response goes out, and returns its Task. In TEST_MODE it runs inline: returns None. If
        it can't be queued, a REST edit gets the error; in another transaction (a FHIR update) it's only logged, as
        the source's own index enqueue is.
        """
        if get(settings, 'TEST_MODE', False):
            index_source_public_access(self.id)  # pylint: disable=no-value-for-parameter
            return None
        task = Task.new(queue='indexing', user=user or self.updated_by, name=index_source_public_access.__name__)
        self.add_processing(task.id)
        def send():
            index_source_public_access.apply_async((self.id, ), queue='indexing', persist_args=True, task_id=task.id)
        # robust in a transaction, so the release's mapped-codes rebuild queued after it still goes
        on_commit_reaching_write(self, lambda: self.send_processing_task(task, send))
        return task

    def flag_write_is_current(self, partial_doc=None, exclude_members_of=None):
        """
        Replay guard for the release-flag writes. A True write is current only while this version is the
        latest release. A False write for a superseded release is current only while the release that
        excluded its shared members (exclude_members_of) is still the latest release. Without that
        exclusion, a False write is current only while this version is not released. Other partial docs
        are always current.
        """
        flag = get(partial_doc, 'is_in_latest_source_version')
        if flag is None:
            return True
        if flag:
            return bool(self.is_latest_released)
        if exclude_members_of:
            excluding = Source.objects.filter(id=exclude_members_of).first()
            return bool(excluding and excluding.is_latest_released)
        return not self.released

    def current_release_write(self, partial_doc=None, exclude_members_of=None):
        """
        What a queued write should do now, as (partial_doc, exclude_members_of). A False write whose release has been
        superseded leaves out the latest release's members instead, or, while those aren't written yet, is left to the
        latest release to repeat. A superseded release with no seed task can't be reopened for that, so the write runs
        as queued. Any other release flag that's out of date goes, and the rest of the doc still applies.
        """
        if self.flag_write_is_current(partial_doc, exclude_members_of):
            return partial_doc, exclude_members_of
        latest = self.get_latest_released_version()
        is_unflag = exclude_members_of and partial_doc['is_in_latest_source_version'] is False
        if is_unflag and latest and latest.id != self.id:
            if not latest.is_awaiting_members:
                return partial_doc, latest.id
            superseded = Source.objects.filter(id=exclude_members_of).first()
            seed_task = superseded.get_seed_new_version_task() if superseded else None
            if not seed_task:
                # The latest release's walk stops at it: its True write, queued once seeded, restores shared members
                return partial_doc, exclude_members_of
            if get(seed_task, f'summary.{SEED_STAGE}') == SEED_RELEASE_INDEXED:
                superseded.record_seed_stage(SEED_MEMBERS_WRITTEN)
        return {key: value for key, value in partial_doc.items() if key != 'is_in_latest_source_version'}, None

    def sync_concept_vectors_async(self, user=None, recheck=True, countdown=None):
        """
        Queues this version's vector sync (sync_source_concept_vectors) on the indexing queue, with its arguments
        persisted, so that a rerun of the task is still a sync, and returns its Task. In TEST_MODE it runs inline, and
        there's no Task: returns None.
        """
        if get(settings, 'TEST_MODE', False):
            sync_source_concept_vectors(self.id, recheck)
            return None
        task = Task.new(queue='indexing', user=user or self.updated_by, name=sync_source_concept_vectors.__name__)
        sync_source_concept_vectors.apply_async(
            (self.id, recheck), queue='indexing', persist_args=True, task_id=task.id, countdown=countdown)
        return task

    def get_concepts_reindex_filters(self, original):
        """
        What a locale change to this repo version needs reindexed: None for nothing, {} for every concept doc, or the
        narrowing to pass to index_concepts_async. A semantic flag change syncs the version's vectors instead
        (persist_changes, sync_concept_vectors_async).
        """
        old_supported, new_supported = original.supported_locales, self.supported_locales
        default_changed = self.default_locale != original.default_locale
        nullness_changed = (old_supported is None) != (new_supported is None)
        entered_or_left = set(old_supported or []) ^ set(new_supported or [])

        if not default_changed and not nullness_changed and not entered_or_left:
            return None

        filters = {}
        if default_changed:
            if not nullness_changed:
                filters['locales'] = sorted(
                    entered_or_left | set(compact([original.default_locale, self.default_locale])))
        else:
            if not nullness_changed:
                filters['locales'] = sorted(entered_or_left)
            if self.default_locale:
                filters['exclude_locale'] = self.default_locale

        return filters

    def get_match_algorithms_for_new_version(self):
        """
        The match algorithms a new version of this repo (HEAD) is created with unless the request sets them: HEAD's,
        and only HEAD's (decision V1, OpenConceptLab/ocl_online#247). A semantic release doesn't make the next one
        semantic: the create request opts a version in or out, and so can a later edit.
        """
        return list(self.match_algorithms or [self.TOKEN_MATCH_ALGORITHM])  # as clean_match_algorithms

    @staticmethod
    def get_export_task_function():
        from core.common.tasks import export_source
        return export_source

    def get_export_task(self):
        return Task.find(name__iendswith='export_source', args__contains=[self.id])

    def get_index_concepts_task(self):
        return Task.find(name__iendswith='index_source_concepts', args__contains=[self.id])

    def get_index_mappings_task(self):
        return Task.find(name__iendswith='index_source_mappings', args__contains=[self.id])

    def get_seed_new_version_task(self):
        return Task.find(name__iendswith='seed_children_to_new_version', args__contains=['source', self.id])

    @property
    def is_awaiting_members(self):
        """Whether this version's members are yet to be written. A failed or revoked seed task hasn't written them."""
        seed_task = self.get_seed_new_version_task()
        return bool(seed_task and not seed_task.is_success and not get(seed_task.summary, SEED_STAGE))

    @property
    def has_copied_head(self):
        """Whether its seed task copied HEAD's members to it, and kept them: a failed one's are copied again"""
        seed_task = self.get_seed_new_version_task()
        return bool(seed_task and (get(seed_task.summary, SEED_STAGE) or get(seed_task.summary, SEED_HEAD_COPIED)))

    def record_head_copied(self):
        """Kept on the seed task with the copy, before its stage, which a release request reads (is_awaiting_members)"""
        seed_task = self.get_seed_new_version_task()
        if seed_task:
            Task.update_summary(seed_task.id, **{SEED_HEAD_COPIED: True})

    def record_seed_stage(self, stage):
        """Kept on the seed task, which requests saving a copy of this version loaded earlier can't overwrite."""
        seed_task = self.get_seed_new_version_task()
        if seed_task:
            Task.update_summary(seed_task.id, **{SEED_STAGE: stage})  # keeps SEED_HEAD_COPIED

    def get_released_versions_to_unflag(self):
        """
        The previous release, and those before it for as long as a release didn't get to unflag its own previous
        release: one superseded while it was seeding leaves that to the release that superseded it.
        """
        versions = []
        # Not .iterator(): a server-side cursor doesn't survive PgBouncer's transaction pooling
        for version in self.released_versions.exclude(id=self.id).order_by('-created_at'):
            versions.append(version)
            seed_task = version.get_seed_new_version_task()
            if not seed_task:
                break
            stage = get(seed_task.summary, SEED_STAGE)
            # A seed that succeeded with no stage predates seed stages, and indexed its own release
            if stage == SEED_RELEASE_INDEXED or (not stage and seed_task.is_success):
                break
        return versions

    def get_changelog_task(self):
        return self.get_changelog_task_by_name('source_version_compare')

    def __get_resource_db_sequence_prefix(self):
        return self.uri.replace('/', '_').replace('-', '_').replace('.', '_').replace('@', '_')

    @property
    def concepts_mnemonic_seq_name(self):
        prefix = self.__get_resource_db_sequence_prefix()
        return f"{prefix}_concepts_mnemonic_seq"

    @property
    def concepts_external_id_seq_name(self):
        prefix = self.__get_resource_db_sequence_prefix()
        return f"{prefix}_concepts_external_id_seq"

    @property
    def is_sequential_concepts_mnemonic(self):
        return self.autoid_concept_mnemonic == AUTO_ID_SEQUENTIAL

    @property
    def is_sequential_mappings_mnemonic(self):
        return self.autoid_mapping_mnemonic == AUTO_ID_SEQUENTIAL

    @property
    def mappings_mnemonic_seq_name(self):
        prefix = self.__get_resource_db_sequence_prefix()
        return f"{prefix}_mappings_mnemonic_seq"

    @property
    def mappings_external_id_seq_name(self):
        prefix = self.__get_resource_db_sequence_prefix()
        return f"{prefix}_mappings_external_id_seq"

    def save(
        self, *args, force_insert=False, force_update=False, using=None, update_fields=None
    ):
        is_new = not self.id
        dirty_fields = self.get_dirty_fields()

        super().save(*args, force_insert=force_insert, force_update=force_update, using=using,
                     update_fields=update_fields)

        if self.id and self.is_head:
            if is_new:
                self.__create_sequences()
            else:
                self.__update_sequences(dirty_fields)

        if self.id and 'canonical_url' in dirty_fields:
            self.resolve_url_registry_entries_later()
        if self.id and not is_new and HEALTH_RELEVANT_VERSION_FIELDS & set(dirty_fields):
            from core.collections.models import Expansion
            Expansion.mark_health_not_current_for_repository(self)

    def __update_sequences(self, dirty_fields=[]):  # pylint: disable=dangerous-default-value
        def should_update(is_seq, field):
            start_from = get(self, field)
            return field in dirty_fields and is_seq and start_from and start_from > 0

        def should_create(is_seq, field):
            return field in dirty_fields and dirty_fields.get(field) != AUTO_ID_SEQUENTIAL and is_seq

        def to_seq(start_from):
            return int(start_from) - 1

        if should_create(self.is_sequential_concept_mnemonic, 'autoid_concept_mnemonic'):
            PostgresQL.create_seq(
                self.concepts_mnemonic_seq_name, 'sources.uri', 0, self.autoid_concept_mnemonic_start_from)
        elif should_update(self.is_sequential_concept_mnemonic, 'autoid_concept_mnemonic_start_from'):
            PostgresQL.update_seq(self.concepts_mnemonic_seq_name, to_seq(self.autoid_concept_mnemonic_start_from))

        if should_create(self.is_sequential_mapping_mnemonic, 'autoid_mapping_mnemonic'):
            PostgresQL.create_seq(
                self.mappings_mnemonic_seq_name, 'sources.uri', 0, self.autoid_mapping_mnemonic_start_from
            )
        elif should_update(self.is_sequential_mapping_mnemonic, 'autoid_mapping_mnemonic_start_from'):
            PostgresQL.update_seq(self.mappings_mnemonic_seq_name, to_seq(self.autoid_mapping_mnemonic_start_from))

        if should_create(self.is_sequential_mapping_external_id, 'autoid_mapping_external_id'):
            PostgresQL.create_seq(
                self.mappings_external_id_seq_name, 'sources.uri', 0, self.autoid_mapping_external_id_start_from
            )
        elif should_update(self.is_sequential_mapping_external_id, 'autoid_mapping_external_id_start_from'):
            PostgresQL.update_seq(
                self.mappings_external_id_seq_name, to_seq(self.autoid_mapping_external_id_start_from))

        if should_create(self.is_sequential_concept_external_id, 'autoid_concept_external_id'):
            PostgresQL.create_seq(
                self.concepts_external_id_seq_name, 'sources.uri', 0, self.autoid_concept_external_id_start_from
            )
        elif should_update(self.is_sequential_concept_external_id, 'autoid_concept_external_id_start_from'):
            PostgresQL.update_seq(
                self.concepts_external_id_seq_name, to_seq(self.autoid_concept_external_id_start_from))

    def __create_sequences(self):
        if self.is_sequential_concept_mnemonic:
            PostgresQL.create_seq(
                self.concepts_mnemonic_seq_name, 'sources.uri', 0, self.autoid_concept_mnemonic_start_from
            )
        if self.is_sequential_mapping_mnemonic:
            PostgresQL.create_seq(
                self.mappings_mnemonic_seq_name, 'sources.uri', 0, self.autoid_mapping_mnemonic_start_from
            )
        if self.is_sequential_concept_external_id:
            PostgresQL.create_seq(
                self.concepts_external_id_seq_name, 'sources.uri', 0, self.autoid_concept_external_id_start_from
            )
        if self.is_sequential_mapping_external_id:
            PostgresQL.create_seq(
                self.mappings_external_id_seq_name, 'sources.uri', 0, self.autoid_mapping_external_id_start_from
            )

    def delete(self, using=None, keep_parents=False, force=False, sync=False):
        """
        A version's concepts and mappings keep its name in their search documents until they're indexed again, so a
        later version of the same name would find them (OpenConceptLab/ocl_online#744). Once the delete commits, they
        are indexed again, and if it was the latest release, the new latest release's members are flagged as such.
        """
        if self.is_head:
            super().delete(using=using, keep_parents=keep_parents, force=force, sync=sync)
            return
        head = self.head
        was_latest_released = self.is_latest_released
        concept_ids = list(self.concepts.values_list('id', flat=True))
        mapping_ids = list(self.mappings.values_list('id', flat=True))
        try:
            super().delete(using=using, keep_parents=keep_parents, force=force, sync=sync)
        finally:  # the rows may be gone even if a later step (export cleanup) failed; a rollback drops this
            transaction.on_commit(
                lambda: head.queue_reindex(concept_ids, mapping_ids, was_latest_released), robust=True)

    def queue_reindex(self, concept_ids, mapping_ids, was_latest_released=False, user=None):
        """
        Indexes again these concepts and mappings of this repository (its HEAD), from what they belong to now: the rows
        of a deleted version, whose links are gone, or the ones a seed superseded (queue_children_reindex).
        was_latest_released: a deleted version was the latest release, so the new one's members are flagged.
        user: who the Tasks belong to (and can cancel them), by default HEAD's last editor.
        """
        user = user or self.updated_by
        self.queue_children_reindex(concept_ids, mapping_ids, user)
        latest_released = self.get_latest_released_version() if was_latest_released else None
        if latest_released:
            latest_released.index_children_async(user, {'is_in_latest_source_version': True})

    def post_delete_actions(self):
        if self.is_head:
            PostgresQL.drop_seq(self.concepts_mnemonic_seq_name)
            PostgresQL.drop_seq(self.concepts_external_id_seq_name)
            PostgresQL.drop_seq(self.mappings_mnemonic_seq_name)
            PostgresQL.drop_seq(self.mappings_external_id_seq_name)

        super().post_delete_actions()

    def post_create_actions(self):
        if get(settings, 'TEST_MODE', False):
            update_mappings_source(self.id)
        else:
            update_mappings_source.apply_async((self.id,), queue='default', permanent=False)

    def get_max_concept_attribute(self, attribute):
        return get(self.get_concepts_queryset().aggregate(max_val=Max(attribute)), 'max_val', None)

    def get_max_mapping_attribute(self, attribute):
        return get(self.get_mappings_queryset().aggregate(max_val=Max(attribute)), 'max_val', None)

    def get_max_concept_mnemonic(self):
        # over every concept HEAD has had, so a dropped one's id isn't given out again
        queryset = self.concepts_set.filter(
            id=F('versioned_object_id')) if self.is_head else self.get_concepts_queryset()
        return self.get_max_mnemonic_for_resource(queryset)

    def get_max_mapping_mnemonic(self):
        queryset = self.mappings_set.filter(
            id=F('versioned_object_id')) if self.is_head else self.get_mappings_queryset()
        return self.get_max_mnemonic_for_resource(queryset)

    @staticmethod
    def get_max_mnemonic_for_resource(queryset):
        return get(
            queryset.filter(
                mnemonic__regex=r'^\d{1,18}$'  # fits a bigint, so one oversized id can't fail the whole query
            ).annotate(
                mnemonic_int=Cast('mnemonic', models.BigIntegerField())
            ).aggregate(
                max_val=Max('mnemonic_int')), 'max_val', None
        )

    @property
    def last_concept_update(self):
        if self.is_head:
            return Concept.objects.filter(
                parent_id=self.id, id=F('versioned_object_id')
            ).order_by('-updated_at').values_list('updated_at', flat=True).first()
        return self.get_max_concept_attribute('updated_at')

    @property
    def last_mapping_update(self):
        if self.is_head:
            from core.mappings.models import Mapping
            return Mapping.objects.filter(
                parent_id=self.id, id=F('versioned_object_id')
            ).order_by('-updated_at').values_list('updated_at', flat=True).first()
        return self.get_max_mapping_attribute('updated_at')

    def get_mapped_source_ids(self):
        return self.get_mappings_queryset().values_list('to_source_id', flat=True).distinct()

    def get_mapped_sources(self, exclude_self=True):
        # The ids take a pass over all the repository's mappings: read them once, not for a list's count and its page
        queryset = Source.objects.filter(id__in=list(self.get_mapped_source_ids()), is_active=True)
        if exclude_self:
            # mappings point at HEAD, so on a version leave out every version of this source
            queryset = queryset.exclude(
                mnemonic=self.mnemonic, organization_id=self.organization_id, user_id=self.user_id)
        return queryset

    def clone_resources(self, user, concepts, mappings, **kwargs):  # pylint: disable=too-many-locals,too-many-branches
        from core.mappings.models import Mapping
        with transaction.atomic():
            added_concepts, added_mappings = [], []
            concept_errors, mapping_errors = [], []
            equivalency_map_types = compact((kwargs.get('equivalency_map_types') or '').split(','))
            _concepts_to_add_mappings_for = []
            for concept in concepts.select_related('parent'):
                if self.get_equivalent_concept(concept, equivalency_map_types):
                    continue

                cloned_concept = concept.versioned_object.clone()
                self.clone_concepts([cloned_concept], user, False)
                if cloned_concept.id:
                    added_concepts.append(cloned_concept)
                else:
                    concept_errors.append(self.get_clone_concept_error(cloned_concept, concept))
                    continue

                if equivalency_map_types:
                    equivalency_mapping = Mapping.build(
                        map_type=equivalency_map_types[0], from_concept=cloned_concept, to_concept=concept,
                        parent=self
                    )
                    self.clone_mappings([equivalency_mapping], user, False)
                    if equivalency_mapping.id:
                        added_mappings.append(equivalency_mapping)
                    else:
                        mapping_errors.append(self.get_clone_mapping_error(equivalency_mapping))
                _concepts_to_add_mappings_for.append([concept, cloned_concept])

            for concept_pair in _concepts_to_add_mappings_for:
                concept, cloned_concept = concept_pair
                for mapping in mappings.filter(
                        from_concept__versioned_object_id=concept.versioned_object_id
                ).select_related('from_concept', 'to_concept'):
                    # only targets in the source being cloned from move to their equivalent; other code systems stay
                    existing_to_concept = self.get_equivalent_concept(
                        mapping.to_concept, equivalency_map_types
                    ) if get(mapping, 'to_concept.parent_id') == concept.parent_id else None
                    cloned_mapping = mapping.clone(user, cloned_concept, existing_to_concept)
                    self.clone_mappings([cloned_mapping], user, False)
                    if cloned_mapping.id:
                        added_mappings.append(cloned_mapping)
                    else:
                        mapping_errors.append(self.get_clone_mapping_error(cloned_mapping, mapping))

            errors = {}
            if concept_errors:
                errors['concepts'] = concept_errors
            if mapping_errors:
                errors['mappings'] = mapping_errors
            if errors:
                raise CloneError(errors)

            if added_concepts or added_mappings:
                self.update_children_counts()

            return added_concepts, added_mappings

    @staticmethod
    def get_clone_concept_error(cloned_concept, original_concept=None):
        source_concept = original_concept or cloned_concept
        return {
            'mnemonic': get(source_concept, 'mnemonic'),
            'source_url': get(source_concept, 'uri'),
            'errors': get(cloned_concept, 'errors') or {'__all__': ['Failed to clone concept.']}
        }

    @staticmethod
    def get_clone_mapping_error(cloned_mapping, original_mapping=None):
        source_mapping = original_mapping or cloned_mapping
        return {
            'map_type': get(source_mapping, 'map_type'),
            'from_concept_code': (
                get(source_mapping, 'from_concept_code') or get(source_mapping, 'from_concept.mnemonic')
            ),
            'to_concept_code': get(source_mapping, 'to_concept_code') or get(source_mapping, 'to_concept.mnemonic'),
            'from_source_url': get(source_mapping, 'from_source_url') or get(source_mapping, 'from_source.uri'),
            'to_source_url': get(source_mapping, 'to_source_url') or get(source_mapping, 'to_source.uri'),
            'errors': get(cloned_mapping, 'errors') or {'__all__': ['Failed to clone mapping.']}
        }

    def get_equivalent_concept(self, concept, equivalency_map_type):
        equivalent_mapping = self.get_equivalent_mapping(concept, equivalency_map_type)
        return get(equivalent_mapping, 'from_concept')

    def get_equivalent_mapping(self, concept, equivalency_map_type):
        return self.mappings_set.filter(
            map_type__in=equivalency_map_type, to_concept__versioned_object_id=concept.versioned_object_id,
            from_concept__parent_id=self.id, retired=False, id=F('versioned_object_id')
        ).select_related('from_concept__parent').first() if equivalency_map_type and concept else None

    def clone_with_cascade(self, concept_to_clone, user, resource_budget=None, **kwargs):
        """
        `resource_budget`: most concepts + mappings this clone may create (None = unlimited). The cascade stops
        as soon as it passes the budget, and CloneLimitExceeded is raised before anything is written.
        Unlimited callers get the whole cascade: no silent 1,000 cut-off.
        """
        from core.mappings.models import Mapping
        mappings = Mapping.objects.none()
        concepts = Concept.objects.filter(id=concept_to_clone.id)
        stopped = False
        if kwargs:
            kwargs.pop('view', None)
            kwargs['repo_version'] = kwargs.get('repo_version') or concept_to_clone.parent
            result = concept_to_clone.cascade(
                **kwargs, omit_if_exists_in=self.uri, include_self=False,
                max_results=None if resource_budget is None else resource_budget + 1,
                max_results_strict=resource_budget is not None,
            )
            # one row of each concept: a version can hold two rows of one, and each is cloned from its HEAD. The
            # root's own row first, so its equivalency mapping points at the row asked for
            concepts = Concept.objects.filter(id__in=result['concepts'].order_by(
                'versioned_object_id', Case(When(id=concept_to_clone.id, then=0), default=1), 'id'
            ).distinct('versioned_object_id').values('id'))
            mappings = result['mappings']
            stopped = result.get('truncated', False)  # the walk's early returns don't say
        if resource_budget is not None:
            concepts_count = concepts.count()
            requested = concepts_count + mappings.count()
            if compact((kwargs.get('equivalency_map_types') or '').split(',')):
                requested += concepts_count  # clone_resources adds one equivalency mapping per cloned concept
            if requested > resource_budget or stopped:  # a stopped walk is never cloned in part
                raise CloneLimitExceeded(resource_budget, max(requested, resource_budget + 1))
        return self.clone_resources(user, concepts, mappings, **kwargs)

    def clone_mappings(self, cloned_mappings, user, update_count=True):
        _update_count = False
        added = []
        for mapping in cloned_mappings:
            to_concept = get(mapping, 'to_concept')
            from_concept = get(mapping, 'from_concept')
            mapping.from_concept_code = get(from_concept, 'mnemonic') or mapping.from_concept_code
            mapping.to_concept_code = get(to_concept, 'mnemonic') or mapping.to_concept_code
            mapping.set_from_source_from_concept(from_concept)
            mapping.set_to_source_from_concept(to_concept)
            self._clone_resource(mapping, user)
            if mapping.id:
                added.append(mapping)
                if update_count:
                    _update_count = True
        if _update_count:
            self.update_mappings_count()
        return added

    def clone_concepts(self, cloned_concepts, user, update_count=True):
        _update_count = False
        added = []
        for concept in cloned_concepts:
            concept._parent_concepts = None  # pylint: disable=protected-access
            self._clone_resource(concept, user)
            if concept.id:
                added.append(concept)
                if update_count:
                    _update_count = True
        if _update_count:
            self.update_concepts_count()
        return added

    def _clone_resource(self, resource, user):
        resource.parent = self
        resource.parent_id = self.id
        resource.uri = None
        resource.created_by = user
        resource.updated_by = user
        resource.save_cloned()

    def find_concept_by_mnemonic(self, mnemonic):
        queryset = self.concepts_set if self.is_head else self.concepts
        queryset = queryset.filter(mnemonic=mnemonic).order_by('-created_at')
        return (
                queryset.filter(
                    id=F('versioned_object_id')
                ) or queryset.filter(is_latest_version=True) or queryset.filter(retired=False) or queryset
        ).first()

    def _get_map_type_distribution(self, filters, concept_field):
        _result = {'total': 0, 'retired': 0, 'active': 0, 'concepts': 0}
        result = {**_result, 'map_types': []}

        queryset = self.get_mappings_queryset().filter(**filters)
        queryset = queryset.values(
            'map_type').annotate(
            total=Count('id')).annotate(
            retired=Count('id', filter=models.Q(retired=True))).annotate(
            concepts=Count(concept_field, distinct=True))
        for info in queryset.values('map_type', 'total', 'retired', 'concepts').order_by('-total'):
            active = info['total'] - info['retired']
            result['total'] += info['total']
            result['retired'] += info['retired']
            result['active'] += active
            result['concepts'] += info['concepts']
            result['map_types'].append({
                'map_type': info['map_type'],
                'concepts': info['concepts'],
                'total': info['total'],
                'retired': info['retired'],
                'active': active
            })
        return result

    def get_from_source_map_type_distribution(self, from_source):
        return self._get_map_type_distribution({'from_source_id': from_source.id}, 'to_concept__versioned_object_id')

    def get_to_source_map_type_distribution(self, to_source):
        return self._get_map_type_distribution({'to_source_id': to_source.id}, 'from_concept__versioned_object_id')

    @property
    def from_sources(self):
        return Source.objects.filter(id__in=self.referenced_from_sources().values_list('id', flat=True))

    @property
    def to_sources(self):
        return Source.objects.filter(id__in=self.referenced_to_sources().values_list('id', flat=True))

    def get_to_sources_map_type_distribution(self, source_names=None):
        sources = self.to_sources
        if source_names:
            sources = sources.filter(mnemonic__in=source_names)
        return self._get_sources_map_type_distribution(sources, 'toConceptSource')

    def get_from_sources_map_type_distribution(self, source_names=None):
        sources = self.from_sources
        if source_names:
            sources = sources.filter(mnemonic__in=source_names)
        return self._get_sources_map_type_distribution(sources, 'fromConceptSource')

    @staticmethod
    def __to_distribution(map_types, is_retired, result, total, active, retired):  # pylint: disable=too-many-arguments
        for map_type in map_types:
            if map_type[0] not in result:
                result[map_type[0]] = {
                    'total': 0,
                    'active': 0,
                    'retired': 0,
                    'map_type': map_type[0]
                }
            result[map_type[0]]['total'] += map_type[1]
            if is_retired:
                result[map_type[0]]['retired'] += map_type[1]
                retired += map_type[1]
            else:
                result[map_type[0]]['active'] += map_type[1]
                active += map_type[1]
            total += map_type[1]

        return result, total, active, retired

    def _get_sources_map_type_distribution(self, sources, facet_source_key):
        from core.sources.serializers import SourceVersionMinimalSerializer
        distribution = []
        for source in sources:
            active_mapping_facets = self.get_mapping_facets({facet_source_key: source.mnemonic})
            retired_mapping_facets = self.get_mapping_facets({facet_source_key: source.mnemonic, 'retired': True})

            result, total, active, retired = {}, 0, 0, 0

            result, total, active, retired = self.__to_distribution(
                active_mapping_facets.mapType, False, result, total, active, retired)
            result, total, active, retired = self.__to_distribution(
                retired_mapping_facets.mapType, True, result, total, active, retired)

            distribution.append(
                {
                    'distribution': {
                        'active': active,
                        'retired': retired,
                        'total': total,
                        'map_types': list(result.values())
                    },
                    **SourceVersionMinimalSerializer(source).data
                }
            )
        return sorted(distribution, key=lambda dist: dist['distribution']['total'], reverse=True)

    def referenced_from_sources(self):
        return Source.objects.filter(id__in=self.get_mappings_queryset().values_list('from_source_id', flat=True))

    def referenced_to_sources(self):
        return Source.objects.filter(id__in=self.get_mappings_queryset().values_list('to_source_id', flat=True))

    def get_concepts_queryset(self):
        if self.is_head:  # what an import seeding a version dropped isn't HEAD's
            return self.concepts_set.filter(id=F('versioned_object_id'), is_active=True)

        return Concept.objects.filter(
            id__in=Concept.sources.through.objects.filter(source_id=self.id).values_list('concept_id', flat=True)
        )

    def get_mappings_queryset(self):
        if self.is_head:
            return self.mappings_set.filter(id=F('versioned_object_id'), is_active=True)

        from core.mappings.models import Mapping
        return Mapping.objects.filter(
            id__in=Mapping.sources.through.objects.filter(source_id=self.id).values_list('mapping_id', flat=True)
        )

    MAPPING_BREAKDOWN_FACETS = ('mapType', 'toConceptSource', 'fromConceptSource', 'updatedBy')
    ABANDONED_TASK_AGE = timedelta(days=1)
    INDEX_REFILL_TASKS = (populate_indexes.name, rebuild_indexes.name)

    @property
    def concepts_distribution(self):
        return {'active': self.active_concepts, **self.get_cached_breakdown('concepts')}

    @property
    def mappings_distribution(self):
        return {'active': self.active_mappings, **self.get_cached_breakdown('mappings')}

    def get_mappings_breakdown(self):
        facets = self.get_mapping_facets(only=self.MAPPING_BREAKDOWN_FACETS)
        return {
            'retired': self.retired_mappings_count,
            'map_type': self._to_clean_facets(facets.mapType or []),
            'to_concept_source': self._to_clean_facets(facets.toConceptSource or []),
            'from_concept_source': self._to_clean_facets(facets.fromConceptSource or []),
            'contributors': self._to_clean_facets(facets.updatedBy or [])
        }

    @property
    def is_breakdown_cacheable(self):
        return bool(self.released and not self.is_head)

    def get_breakdown_cache(self, resources):
        from core.repos.models import RepoCache
        # the version's list cache key, so whatever clears its lists drops this too
        return RepoCache(getattr(self, f'get_{resources}_cache_keys')()[0])

    def get_cached_breakdown(self, resources):
        """A release's breakdown is the same for every viewer until its members are recounted or indexed again."""
        if not self.is_breakdown_cacheable:
            return self.compute_breakdown(resources)
        repo_cache = self.get_breakdown_cache(resources)
        key = repo_cache.get_key()  # before anything it's computed from
        cached = repo_cache.get(key) or {}
        if cached and cached['active'] == getattr(self, f'active_{resources}'):
            return cached['breakdown']
        if self.is_index_changing(resources):  # read first: indexing can end while this is computed
            return self.compute_breakdown(resources)
        return self.compute_and_cache_breakdown(resources, key)

    def compute_breakdown(self, resources):
        return getattr(self, f'get_{resources}_breakdown')()

    def compute_and_cache_breakdown(self, resources, key):
        """Saves the breakdown, at a key read before it was computed, unless part of the index didn't answer"""
        self.has_partial_facets = False
        breakdown = self.compute_breakdown(resources)
        if not self.has_partial_facets:
            self.get_breakdown_cache(resources).save(
                key, {'active': getattr(self, f'active_{resources}'), 'breakdown': breakdown})
        return breakdown

    def is_index_changing(self, resources):
        """Whether the version, the index of these members or a whole index is still being written"""
        if self.is_processing:
            return True
        task = getattr(self, f'get_index_{resources}_task')()
        if task and task.state in UNREADY_STATES and task.created_at > timezone.now() - self.ABANDONED_TASK_AGE:
            return True
        return self.is_any_index_refilling()

    @classmethod
    def is_any_index_refilling(cls):
        return Task.objects.filter(
            name__in=cls.INDEX_REFILL_TASKS, state__in=UNREADY_STATES,
            created_at__gt=timezone.now() - cls.ABANDONED_TASK_AGE).exists()

    def warm_breakdown(self, resources):
        """Caches a release's breakdown once its members are indexed, so its first viewer doesn't wait for it."""
        try:
            key = self.get_breakdown_cache(resources).get_key()
            self.refresh_from_db(fields=['released', f'active_{resources}'])
            if key and self.is_breakdown_cacheable and not self.is_any_index_refilling():
                self.compute_and_cache_breakdown(resources, key)
        except Exception:  # pylint: disable=broad-except
            logger.exception('Could not cache the %s summary of source %s', resources, self.id)

    @classmethod
    def forget_breakdown(cls, resources, source_ids):
        for source in cls.objects.filter(id__in=source_ids):
            source.get_breakdown_cache(resources).forget()

    def _get_resource_facet_filters(self, filters=None):
        _filters = {
            'source': self.mnemonic,
            'ownerType': self.parent.resource_type,
            'owner': self.parent.mnemonic,
            'retired': False
        }
        _filters['source_version'] = self.version
        if self.is_head:  # HEAD holds each member's versioned object and latest version
            _filters['is_latest_version'] = True

        return {**_filters, **(filters or {})}

    def get_brief_serializer(self):
        from core.sources.serializers import SourceVersionMinimalSerializer, SourceMinimalSerializer
        return SourceMinimalSerializer if self.is_head else SourceVersionMinimalSerializer

    def get_ordered_concept_facets_by_filter_order(self, facets):
        sorted_facets = OrderedDict()
        filter_order = self.concept_filter_order or []

        traversed_keys = set()
        for key in filter_order:
            property_key = f'properties__{key}'
            if property_key in facets:
                sorted_facets[property_key] = facets[property_key]
                traversed_keys.update({property_key, key, to_camel_case(key)})

        properties_facets = {}
        other_facets = {}
        for k, v in facets.items():
            if k in traversed_keys:
                continue
            if k.startswith("properties__"):
                properties_facets[k] = v
            else:
                other_facets[k] = v

        for k in sorted(properties_facets.keys()):
            sorted_facets[k] = properties_facets[k]

        for k in sorted(other_facets.keys()):
            sorted_facets[k] = other_facets[k]

        return sorted_facets

    @classmethod
    def newest_first(cls, versions):
        """Versions of one source, newest first: by its declared version algorithm, else the most recently created;
        HEAD, the working copy, first"""
        heads = [version for version in versions if version.version == HEAD]
        releases = [version for version in versions if version.version != HEAD]
        algorithm = releases[0].declared_version_algorithm if releases else None
        if algorithm:
            key = version_order_key([version.version for version in releases], algorithm)
            releases.sort(key=lambda version: (key(version.version), version.created_at, version.id), reverse=True)
        else:
            releases.sort(key=lambda version: (version.created_at, version.id), reverse=True)
        return heads + releases

    @classmethod
    def rank_versions(cls, versions):
        """{version id: its place, newest first (0)} among the versions given of its own source (newest_first)"""
        by_source = {}
        for version in versions:
            by_source.setdefault(version.repository_key, []).append(version)
        return {version.id: index for of_source in by_source.values()
                for index, version in enumerate(cls.newest_first(of_source))}
