import logging
import time
import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.db import models, IntegrityError
from django.db.models import Q, F, Max
from pydash import get

from core.common.constants import NAMESPACE_REGEX, LATEST, HEAD
from core.common.mixins import SourceChildMixin
from core.common.models import VersionedModel
from core.common.tasks import batch_index_resources
from core.common.utils import separate_version, to_parent_uri, generate_temp_version, \
    encode_string, is_url_encoded_string, decode_string, map_type_key
from core.concept_maps.constants import MAP_TYPES_URI, MAP_TYPE_RELATIONSHIPS, MAP_TYPE_RELATIONSHIPS_TIMEOUT, \
    RELATIONSHIP_SYSTEM, RELATIONSHIPS
from core.mappings.constants import MAPPING_TYPE, MAPPING_IS_ALREADY_RETIRED, MAPPING_WAS_RETIRED, \
    MAPPING_IS_ALREADY_NOT_RETIRED, MAPPING_WAS_UNRETIRED, ALREADY_EXISTS
from core.mappings.mixins import MappingValidationMixin
from core.services.storages.postgres import PostgresQL

logger = logging.getLogger('oclapi')


class Mapping(MappingValidationMixin, SourceChildMixin, VersionedModel):
    LIST_PREFETCHES = (
        'from_concept__parent', 'to_concept__parent', 'from_source__organization', 'from_source__user',
        'to_source__organization', 'to_source__user', 'created_by', 'updated_by', 'from_concept__names',
        'to_concept__names'
    )
    # this process's map_type_relationships: (when they expire, by time.monotonic(), the relationships), or None
    _map_type_relationships = None

    class Meta:
        db_table = 'mappings'
        unique_together = ('mnemonic', 'version', 'parent')
        indexes = [
                      models.Index(name='mappings_up_pub_latest',
                                   fields=['-updated_at', 'public_access', 'is_latest_version'],
                                   condition=(Q(is_active=True) & Q(retired=False))),
                      models.Index(name='mappings_head_up_pub', fields=['-updated_at', 'public_access'],
                                   condition=(Q(is_active=True) & Q(retired=False) & Q(id=F('versioned_object_id')))),
                      models.Index(name='mappings_up_latest', fields=['-updated_at', 'is_latest_version'],
                                   condition=(Q(is_active=True) & Q(retired=False))),
                      models.Index(name='mappings_pub_latest', fields=['public_access', 'is_latest_version'],
                                   condition=(Q(is_active=True) & Q(retired=False))),
                      models.Index(name='mappings_head_pub', fields=['public_access'],
                                   condition=(Q(is_active=True) & Q(retired=False) & Q(id=F('versioned_object_id')))),
                      models.Index(name='mappings_parent_pub_latest',
                                   fields=['parent_id', 'public_access', 'is_latest_version'],
                                   condition=(Q(is_active=True) & Q(retired=False))),
                      models.Index(name='mappings_head_parent_pub', fields=['parent_id', 'public_access'],
                                   condition=(Q(is_active=True) & Q(retired=False) & Q(id=F('versioned_object_id')))),
                      models.Index(name='mappings_latest_parent', fields=['is_latest_version', 'parent_id'],
                                   condition=(Q(is_active=True) & Q(retired=False))),
                      models.Index(name="mappings_map_type_like", fields=["map_type"], opclasses=["text_pattern_ops"]),
                      models.Index(fields=['uri']),
                      models.Index(
                          name='mappings_sort_weight_next',
                          fields=['from_concept_id', 'sort_weight', 'parent_id', 'map_type'],
                          condition=Q(sort_weight__isnull=False, id=F('versioned_object_id'), retired=False)
                      ),
                      models.Index(
                          name='mappings_latest',
                          fields=['versioned_object_id', '-created_at'],
                          condition=(Q(is_active=True, is_latest_version=True) & ~Q(id=F('versioned_object_id')))
                      ),
                      models.Index(
                          name='direct_mappings',
                          fields=['from_concept', 'parent_id'],
                          condition=(Q(id=F('versioned_object_id')))
                      ),
                      models.Index(
                          name='repo_version_mappings',
                          fields=['id', '-updated_at'],
                          condition=Q(is_active=True, retired=False)
                      ),
                  ] + VersionedModel.Meta.indexes
    parent = models.ForeignKey('sources.Source', related_name='mappings_set', on_delete=models.CASCADE)
    map_type = models.TextField()
    sort_weight = models.FloatField(db_index=True, null=True, blank=True)
    sources = models.ManyToManyField('sources.Source', related_name='mappings')
    mnemonic = models.CharField(
        max_length=255, validators=[RegexValidator(regex=NAMESPACE_REGEX)], default=uuid.uuid4,
    )
    from_concept = models.ForeignKey(
        'concepts.Concept', null=True, blank=True, related_name='mappings_from', on_delete=models.SET_NULL
    )
    to_concept = models.ForeignKey(
        'concepts.Concept', null=True, blank=True, related_name='mappings_to', on_delete=models.SET_NULL
    )
    to_source = models.ForeignKey(
        'sources.Source', null=True, blank=True, related_name='mappings_to', on_delete=models.SET_NULL
    )
    from_source = models.ForeignKey(
        'sources.Source', null=True, blank=True, related_name='mappings_from', on_delete=models.SET_NULL
    )

    # new schema -- https://github.com/OpenConceptLab/ocl_issues/issues/408
    from_concept_code = models.TextField(null=True, blank=True, db_index=True)
    from_concept_name = models.TextField(null=True, blank=True)
    from_source_url = models.TextField(null=True, blank=True, db_index=True)
    from_source_version = models.TextField(null=True, blank=True)

    to_concept_code = models.TextField(null=True, blank=True, db_index=True)
    to_concept_name = models.TextField(null=True, blank=True)
    to_source_url = models.TextField(null=True, blank=True, db_index=True)
    to_source_version = models.TextField(null=True, blank=True)

    logo_path = None
    name = None
    full_name = None
    default_locale = None
    supported_locales = None
    website = None
    description = None

    OBJECT_TYPE = MAPPING_TYPE
    ALREADY_RETIRED = MAPPING_IS_ALREADY_RETIRED
    ALREADY_NOT_RETIRED = MAPPING_IS_ALREADY_NOT_RETIRED
    WAS_RETIRED = MAPPING_WAS_RETIRED
    WAS_UNRETIRED = MAPPING_WAS_UNRETIRED

    CHECKSUM_INCLUSIONS = [
        'extras', 'map_type',
        'from_concept_code', 'from_concept_name',
        'to_concept_code', 'to_concept_name'
    ]

    es_fields = {
        'id': {'sortable': False, 'filterable': True, 'exact': True},
        'id_lowercase': {'sortable': True, 'filterable': False, 'exact': False},
        'last_update': {'sortable': True, 'filterable': False, 'facet': False, 'default': 'desc'},
        'updated_by': {'sortable': False, 'filterable': False, 'facet': True},
        'from_concept': {
            'sortable': False, 'filterable': True, 'facet': True, 'exact': True, 'filter_field': 'from_concept_code'
        },
        'to_concept': {
            'sortable': False, 'filterable': True, 'facet': True, 'exact': True, 'filter_field': 'to_concept_code'
        },
        'retired': {'sortable': False, 'filterable': True, 'facet': True},
        'map_type': {'sortable': True, 'filterable': True, 'facet': True, 'exact': False},
        'source': {'sortable': True, 'filterable': True, 'facet': True, 'exact': False},
        'collection': {'sortable': False, 'filterable': True, 'facet': True},
        'collection_url': {'sortable': False, 'filterable': True, 'facet': True},
        'collection_owner_url': {'sortable': False, 'filterable': False, 'facet': True},
        'owner': {'sortable': True, 'filterable': True, 'facet': True, 'exact': False},
        'owner_type': {'sortable': False, 'filterable': True, 'facet': True},
        'concept_source': {'sortable': False, 'filterable': True, 'facet': True, 'exact': False},
        'from_concept_source': {'sortable': False, 'filterable': True, 'facet': True, 'exact': False},
        'to_concept_source': {'sortable': False, 'filterable': True, 'facet': True, 'exact': False},
        'concept_owner': {'sortable': False, 'filterable': True, 'facet': True, 'exact': False},
        'from_concept_owner': {'sortable': False, 'filterable': True, 'facet': True, 'exact': False},
        'to_concept_owner': {'sortable': False, 'filterable': True, 'facet': True, 'exact': False},
        'concept_owner_type': {'sortable': False, 'filterable': True, 'facet': True},
        'from_concept_owner_type': {'sortable': False, 'filterable': True, 'facet': True},
        'to_concept_owner_type': {'sortable': False, 'filterable': True, 'facet': True},
        'external_id': {'sortable': False, 'filterable': True, 'facet': False, 'exact': True},
    }

    @staticmethod
    def get_search_document():
        from core.mappings.documents import MappingDocument
        return MappingDocument

    @property
    def mapping(self):  # for url kwargs
        return self.mnemonic

    @property
    def source(self):
        return get(self, 'parent.mnemonic')

    @property
    def parent_source(self):
        return self.parent

    @property
    def from_source_owner(self):
        return str(get(self.get_from_source(), 'parent', ''))

    @property
    def from_source_owner_mnemonic(self):
        return get(self.get_from_source(), 'parent.mnemonic')

    @property
    def from_source_owner_type(self):
        return get(self.get_from_source(), 'parent.resource_type')

    @property
    def from_source_name(self):
        return get(self.get_from_source(), 'mnemonic')

    @property
    def from_source_shorthand(self):
        return f"{self.from_source_owner_mnemonic}:{self.from_source_name}"

    @property
    def from_concept_url(self):
        return get(self, 'from_concept.url', '')

    @property
    def from_concept_shorthand(self):
        return f"{self.from_source_shorthand}:{self.from_concept_code}"

    def get_to_source(self):
        if self.to_source_id:
            return get(self, 'to_source')
        if self.to_concept_id:
            return get(self, 'to_concept.parent')

        return None

    def get_from_source(self):
        if self.from_source_id:
            return get(self, 'from_source')
        if self.from_concept_id:
            return get(self, 'from_concept.parent')

        return None

    @property
    def to_source_name(self):
        """
        Return the name of the source that this mapping is associated with.

        If the mapping has an associated source, then the mnemonic of that source is returned.
        If the mapping has a to_source_url, but no associated source, then the parent uri of that url is returned.
        If the mapping has no associated source or to_source_url, then None is returned.
        """
        source = self.get_to_source()
        if source:
            return source.mnemonic
        if self.to_source_url:
            parent_uri = to_parent_uri(self.to_source_url)
            if parent_uri:
                return parent_uri.rstrip('/').split('/')[-1]
        return None

    @property
    def to_source_owner(self):
        return str(get(self.get_to_source(), 'parent', ''))

    @property
    def to_source_owner_mnemonic(self):
        return get(self.get_to_source(), 'parent.mnemonic')

    @property
    def to_source_owner_type(self):
        return get(self.get_to_source(), 'parent.resource_type')

    @property
    def to_source_shorthand(self):
        return self.get_to_source() and f"{self.to_source_owner_mnemonic}:{self.to_source_name}"

    def get_from_concept_name(self):
        return self.from_concept_name or self.get_public_concept_name('from_concept')

    def get_to_concept_name(self):
        return self.to_concept_name or self.get_public_concept_name('to_concept')

    def get_public_concept_name(self, link):
        """The current name of the concept at `link` (from_concept or to_concept), None unless anyone can view it."""
        concept = getattr(self, link)
        return concept.display_name if concept and concept.parent.is_publicly_viewable else None

    @classmethod
    def load_list_fields(cls, instances, fields, collection=None, user=None):
        super().load_list_fields(instances, fields, collection, user)
        cls.load_viewable_links(instances, user)

    @classmethod
    def load_viewable_links(cls, instances, user):
        """
        Sets each row's _viewable_source_ids: those `user` can view of the sources it links, in one query for all. They
        are that user's only (has_viewable_links_for).
        """
        source_ids = {source_id for instance in instances for source_id in (
            instance.from_source_id, instance.to_source_id,
            get(instance, 'from_concept.parent_id'), get(instance, 'to_concept.parent_id')) if source_id}
        source_model = cls._meta.get_field('parent').related_model
        viewable = set(source_model.get_viewable(
            source_model.objects.filter(id__in=source_ids), user).values_list('id', flat=True)) if source_ids else set()
        for instance in instances:
            instance._viewable_source_ids = viewable  # pylint: disable=protected-access
            instance._links_loaded_for = get(user, 'id')  # pylint: disable=protected-access
            instance._exported_names = {}  # pylint: disable=protected-access

    def has_viewable_links_for(self, user):
        """Whether load_viewable_links ran for this user: signed out, or none, is the same as anonymous."""
        return hasattr(self, '_links_loaded_for') and self._links_loaded_for == get(user, 'id')

    @classmethod
    def load_export_links(cls, instances, exported_names):
        """
        load_viewable_links for an export, one file for all its readers: they can view public concepts. Of others it
        looks up only a name it has written itself: `exported_names` is {row id: hash of the name it was written with}.
        """
        cls.load_viewable_links(instances, None)
        private_ids = {
            getattr(instance, link).id for instance in instances for link in ('from_concept', 'to_concept')
            if getattr(instance, link) and not instance.is_link_viewable(link)} if exported_names else set()
        names = cls.get_exported_names(private_ids, exported_names) if private_ids else {}
        for instance in instances:
            instance._exported_names = names  # pylint: disable=protected-access

    @classmethod
    def get_exported_names(cls, concept_ids, exported_names):
        """
        {concept id: the name an export holds for it}: its own row's if that's exported, else its exported versions'
        if they all agree. None for a row renamed since it was written, as the name it was written with is gone.
        """
        concept_model = cls._meta.get_field('to_concept').related_model
        held = {concept_id: {concept_id} for concept_id in concept_ids if concept_id in exported_names}
        for row_id, concept_id in concept_model.objects.filter(
                versioned_object_id__in=concept_ids - held.keys()).values_list('id', 'versioned_object_id'):
            if row_id in exported_names:
                held.setdefault(concept_id, set()).add(row_id)
        names = {}
        for row in concept_model.objects.filter(
                id__in=set().union(*held.values())).select_related('parent').prefetch_related('names'):
            name = row.display_name
            names[row.id] = name if hash(name) == exported_names[row.id] else None
        found = {concept_id: {names.get(row_id) for row_id in row_ids} for concept_id, row_ids in held.items()}
        return {concept_id: values.pop() for concept_id, values in found.items() if len(values) == 1}

    def is_link_viewable(self, link):
        """
        Whether the requester can view what `link` (from_concept, to_concept, from_source or to_source) names: a concept
        as its source. False for no link, and before load_viewable_links.
        """
        viewable_ids = getattr(self, '_viewable_source_ids', ())
        if link.endswith('_source'):
            return getattr(self, f'{link}_id') in viewable_ids
        concept = getattr(self, link)
        return bool(concept) and concept.parent_id in viewable_ids

    def get_looked_up_name(self, link):
        """
        The current name of the concept at `link`. For a requester who can't view it (is_link_viewable) None, or in an
        export the name that holds for it (load_export_links).
        """
        concept = getattr(self, link)
        if self.is_link_viewable(link):
            return concept.display_name
        return getattr(self, '_exported_names', {}).get(get(concept, 'id'))

    @classmethod
    def batch_index_linked_names(cls, queryset):
        """Updates only the names in these mappings' docs (from_concept, to_concept)."""
        document = cls.get_search_document()

        def get_actions(ids):
            for mapping in cls.objects.filter(id__in=ids).select_related(
                    'from_concept__parent', 'to_concept__parent'
            ).prefetch_related('from_concept__names', 'to_concept__names'):
                yield {
                    '_op_type': 'update',
                    '_index': document._index._name,  # pylint: disable=protected-access
                    '_id': mapping.id,
                    'doc': {
                        'from_concept': document.prepare_from_concept(mapping),
                        'to_concept': document.prepare_to_concept(mapping),
                    },
                }

        return cls.batch_index_partial_by_ids(queryset, document, get_actions)

    def get_to_concept_code(self):
        return self.to_concept_code or get(self, 'to_concept.mnemonic')

    @property
    def to_concept_url(self):
        return get(self, 'to_concept.url')

    @property
    def to_concept_shorthand(self):
        return f"{self.to_source_shorthand}:{self.get_to_concept_code()}"

    @staticmethod
    def get_resource_url_kwarg():
        return 'mapping'

    @staticmethod
    def get_version_url_kwarg():
        return 'mapping_version'

    def clone(self, user=None, from_concept=None, to_concept=None):
        mapping = Mapping(
            version=generate_temp_version(),
            mnemonic=self.mnemonic,
            parent_id=self.parent_id,
            map_type=self.map_type,
            retired=self.retired,
            retire_reason=self.retire_reason,
            released=self.released,
            is_latest_version=self.is_latest_version,
            extras=self.extras,
            public_access=self.public_access,
            external_id=self.external_id,
            versioned_object_id=self.versioned_object_id,
            to_concept_id=get(to_concept, 'id') or self.to_concept_id,
            to_concept_code=self.to_concept_code,
            to_concept_name=self.to_concept_name,
            to_source_id=self.to_source_id,
            to_source_url=self.to_source_url,
            to_source_version=self.to_source_version,
            from_concept_id=get(from_concept, 'id') or self.from_concept_id,
            from_concept_code=self.from_concept_code,
            from_concept_name=self.from_concept_name,
            from_source_id=self.from_source_id,
            from_source_url=self.from_source_url,
            from_source_version=self.from_source_version,
            sort_weight=self.sort_weight
        )
        if to_concept:
            mapping.to_concept = to_concept
            mapping.set_to_source_from_concept(
                to_concept, get(to_concept, 'parent_id') != get(self, 'to_concept.parent_id'))
        if from_concept:
            mapping.from_concept = from_concept
            mapping.set_from_source_from_concept(
                from_concept, get(from_concept, 'parent_id') != get(self, 'from_concept.parent_id'))
        if user:
            mapping.created_by = mapping.updated_by = user

        return mapping

    def set_from_source_from_concept(self, concept, source_changed=False):
        self.from_source_id, self.from_source_url, self.from_source_version = self.get_source_fields_from_concept(
            concept, (self.from_source_id, self.from_source_url, self.from_source_version), source_changed)

    def set_to_source_from_concept(self, concept, source_changed=False):
        self.to_source_id, self.to_source_url, self.to_source_version = self.get_source_fields_from_concept(
            concept, (self.to_source_id, self.to_source_url, self.to_source_version), source_changed)

    @staticmethod
    def get_source_fields_from_concept(concept, source_fields, source_changed=False):
        """(source id, URL, version) for concept's source. Unless the source changed, a recorded URL and version
        are kept."""
        source_id, url, version = source_fields
        if not get(concept, 'parent_id'):
            return source_id, url, version
        if source_changed or not url:
            url = concept.parent.uri
        if source_changed:
            version = None
        return concept.parent_id, url, version

    @classmethod
    def build(cls, map_type, from_concept, to_concept, **kwargs):
        return cls(
            map_type=map_type, from_concept=from_concept, to_concept=to_concept,
            to_concept_code=to_concept.mnemonic, from_concept_code=from_concept.mnemonic, **kwargs
        )

    @classmethod
    def create_initial_version(cls, mapping, **kwargs):
        initial_version = mapping.clone()
        initial_version._index = mapping._index  # pylint: disable=protected-access
        initial_version.created_by = initial_version.updated_by = mapping.created_by
        initial_version.comment = mapping.comment
        initial_version.save(**kwargs)
        initial_version.version = initial_version.id
        initial_version.released = False
        initial_version.is_latest_version = True
        initial_version.save()
        initial_version.keep_source_access_on_commit()
        return initial_version

    def populate_fields_from_relations(  # pylint: disable=too-many-locals,too-many-statements
            self, data, cache=None, user=None):
        """Concepts and repos the user can't view are not linked; they are kept as external codes/URLs."""
        from core.concepts.models import Concept
        from core.sources.models import Source

        to_concept_code = data.get('to_concept_code')
        from_concept_code = data.get('from_concept_code')
        from_concept_url = data.get('from_concept_url', '')
        to_concept_url = data.get('to_concept_url', '')
        from_source_url = data.get('from_source_url', None) or to_parent_uri(from_concept_url)
        to_source_url = data.get('to_source_url', None) or to_parent_uri(to_concept_url)

        concept_cache = None if cache is None else cache.setdefault('concept_by_expr', {})
        source_cache = None if cache is None else cache.setdefault('source_resolve_ref', {})
        # caches are per import run (one user): view access is cached per source, this mapping's links are not
        can_view_cache = {} if cache is None else cache.setdefault('can_view_source', {})
        linked_concept_ids = {get(self, 'from_concept_id'), get(self, 'to_concept_id')} - {None}
        linked_source_ids = {get(self, 'from_source_id'), get(self, 'to_source_id')} - {None}

        def can_view(source):
            if source.id not in can_view_cache:
                can_view_cache[source.id] = source.has_view_access(user)
            return can_view_cache[source.id]

        def get_concept(expr):
            if expr and not expr.endswith('/'):
                expr = expr + '/'
            if concept_cache is not None and expr in concept_cache:
                concept = concept_cache[expr]
            else:
                concepts = Concept.objects.order_by(*Concept.RESOLVE_ORDER)  # as an import's concept line does
                concept = concepts.filter(uri=expr).first() or concepts.filter(
                    uri=encode_string(expr, safe='/')).first()
                if concept_cache is not None:
                    concept_cache[expr] = concept
            if concept and (concept.id in linked_concept_ids or can_view(concept.parent)):
                return concept
            return {'mnemonic': expr.replace(to_parent_uri(expr), '').replace('concepts/', '').split('/')[0]}

        def get_source(url):
            if source_cache is not None and url in source_cache:
                source = source_cache[url]
            else:
                source, _ = Source.resolve_reference_expression(url, None, HEAD)
                if source_cache is not None:
                    source_cache[url] = source
            if not source.id:
                return None, source.resolution_url or url
            if source.id in linked_source_ids or can_view(source):
                return source, source.versioned_object_url or source.resolution_url or url
            return None, url

        previous_from_source_url, previous_to_source_url = self.from_source_url, self.to_source_url
        previous_from_concept_code, previous_to_concept_code = self.from_concept_code, self.to_concept_code
        self.from_source, self.from_source_url = get_source(from_source_url)
        self.to_source, self.to_source_url = get_source(to_source_url)

        def with_last_slash(url):  # an OCL path that no repo has is kept as it was sent
            return f'{url}/' if url.startswith('/') and not url.endswith('/') else url

        def has_moved(requested_url, previous_url, resolved_url):
            """Whether the data points this end of the mapping to another repo than it already had."""
            if not (requested_url and previous_url):
                return False
            resolved_url, previous_url = with_last_slash(resolved_url), with_last_slash(previous_url)
            resolved_url = separate_version(resolved_url)[1]
            if resolved_url == previous_url:
                return False
            # a repo is named by its versionless URL once resolved, so only a differently spelled one is looked up
            return resolved_url != separate_version(get_source(previous_url)[1])[1]

        from_moved = has_moved(from_source_url, previous_from_source_url, self.from_source_url)
        to_moved = has_moved(to_source_url, previous_to_source_url, self.to_source_url)

        if to_concept_code and not is_url_encoded_string(to_concept_code):
            to_concept_code = encode_string(to_concept_code)
        if from_concept_code and not is_url_encoded_string(from_concept_code):
            from_concept_code = encode_string(from_concept_code)

        def keep_linked_concept(concept, moved, requested_code, previous_code):
            """The linked concept stays, unless the data moves that end of the mapping to another repo or code."""
            return None if moved or (requested_code and requested_code != previous_code) else concept

        linked_from_concept = keep_linked_concept(
            get(self, 'from_concept'), from_moved, from_concept_code, previous_from_concept_code)
        linked_to_concept = keep_linked_concept(
            get(self, 'to_concept'), to_moved, to_concept_code, previous_to_concept_code)

        if not to_concept_url and not linked_to_concept and self.to_source_url and (
                to_concept_code or self.to_concept_code):
            to_concept_code = to_concept_code or self.to_concept_code
            to_concept_url = self.to_source_url + 'concepts/' + to_concept_code + '/'

        if not from_concept_url and not linked_from_concept and self.from_source_url and (
                from_concept_code or self.from_concept_code):
            from_concept_code = from_concept_code or self.from_concept_code
            from_concept_url = self.from_source_url + 'concepts/' + from_concept_code + '/'

        from_concept = get_concept(from_concept_url) if from_concept_url else linked_from_concept
        to_concept = get_concept(to_concept_url) if to_concept_url else linked_to_concept

        def keep_name(name, previous, current):
            """
            The name saved for a concept stays, unless the update makes that end of the mapping another concept's. An
            end is its (concept, source URL, code): a linked concept's own source and code count, else the mapping's.
            """
            if not name or not self.versioned_object_id:  # none to keep, or a new mapping
                return name
            previous_id, concept_id = (get(concept, 'versioned_object_id') for concept, _, _ in (previous, current))
            if previous_id and concept_id:
                return name if previous_id == concept_id else None
            (previous_url, previous_code), (url, code) = (
                (concept.parent.uri, concept.mnemonic) if get(concept, 'parent_id') else (url, code)
                for concept, url, code in (previous, current))
            is_another_code = previous_code and code and all(  # a plus is one, or an older mapping's space
                decode_string(previous_code, plus) != decode_string(code, plus) for plus in (False, True))
            return None if is_another_code or has_moved(url, previous_url, url) else name

        previous_from_concept, previous_to_concept = self.from_concept, self.to_concept

        self.from_concept_id = get(from_concept, 'id')
        self.to_concept_id = get(to_concept, 'id')
        self.from_source = self.from_source or get(from_concept, 'parent')
        self.to_source = self.to_source or get(to_concept, 'parent')
        self.to_source_url = self.to_source_url or get(to_concept, 'parent.uri')
        self.from_source_url = self.from_source_url or get(from_concept, 'parent.uri')
        self.from_concept_code = data.get(
            'from_concept_code', None) or get(from_concept, 'mnemonic') or self.from_concept_code
        self.from_concept_name = data.get('from_concept_name', None) or keep_name(
            self.from_concept_name, (previous_from_concept, previous_from_source_url, previous_from_concept_code),
            (from_concept, self.from_source_url, self.from_concept_code))
        self.to_concept_code = data.get(
            'to_concept_code', None) or get(to_concept, 'mnemonic') or self.to_concept_code
        self.to_concept_name = data.get('to_concept_name', None) or keep_name(
            self.to_concept_name, (previous_to_concept, previous_to_source_url, previous_to_concept_code),
            (to_concept, self.to_source_url, self.to_concept_code))
        if self.to_source_url:
            to_source_version, to_source_url = separate_version(self.to_source_url)
            if to_moved:
                self.to_source_version = None  # a version carried over from the previous repo doesn't apply
            self.to_source_version = self.to_source_version or to_source_version
            self.to_source_url = to_source_url
        if self.from_source_url:
            from_source_version, from_source_url = separate_version(self.from_source_url)
            if from_moved:
                self.from_source_version = None  # a version carried over from the previous repo doesn't apply
            self.from_source_version = self.from_source_version or from_source_version
            self.from_source_url = from_source_url

    def is_existing_in_parent(self):
        return self.parent.mappings_set.filter(mnemonic__exact=self.mnemonic).exists()

    @classmethod
    def create_new_version_for(cls, instance, data, user, cache=None, isolated=False):  # pylint: disable=too-many-arguments
        instance.populate_fields_from_relations(data, cache=cache, user=user)
        instance.mnemonic = data.get('mnemonic', instance.mnemonic)
        instance.map_type = data.get('map_type', instance.map_type)
        instance.comment = data.get('update_comment') or data.get('comment')
        instance.set_version_fields(
            data, ('extras', 'external_id', 'sort_weight', 'retire_reason', 'retired'), isolated)

        return instance.save_as_new_version(user)

    def save_cloned(self):
        try:
            parent = self.parent
            self.is_latest_version = False
            self.public_access = parent.public_access
            self.mnemonic = self.version = generate_temp_version()
            self.errors = {}
            self.full_clean()
            self.save()
            if self.id:
                next_valid_seq = parent.mapping_mnemonic_next  # returns str of int or None
                if parent.is_sequential_mappings_mnemonic:
                    try:
                        available_next = int(parent.get_max_mapping_mnemonic())
                        if available_next and available_next >= int(next_valid_seq):
                            PostgresQL.update_seq(parent.mappings_mnemonic_seq_name, available_next)
                            next_valid_seq = parent.mapping_mnemonic_next
                    except:  # pylint: disable=bare-except
                        pass
                self.mnemonic = next_valid_seq or str(self.id)
                self.versioned_object_id = self.id
                self.version = str(self.id)
                self.external_id = parent.mapping_external_id_next
                self.save()
                self.keep_source_access_on_commit()
                initial_version = Mapping.create_initial_version(self)
                initial_version.sources.set([parent])
                self.sources.set([parent])
                self.set_checksums()
                if self.from_concept_id:
                    self.index_from_concept()
        except ValidationError as ex:
            self.errors.update(get(ex, 'message_dict', {}) or get(ex, 'error_dict', {}))
        except IntegrityError as ex:
            self.errors.update({'__all__': ex.args})
        except Exception as ex:  # pylint: disable=broad-except
            self.errors.update({'__all__': str(ex)})

    def index_from_concept(self):
        if self.from_concept_id:
            batch_index_resources(  # pylint: disable=expression-not-assigned
                'concepts', {'versioned_object_id': self.from_concept.versioned_object_id}
            ) if get(settings, 'TEST_MODE', False) else batch_index_resources.apply_async(
                ('concepts', {'versioned_object_id': self.from_concept.versioned_object_id}),
                queue='indexing', permanent=False
            )

    def get_next_sort_weight(self):
        if not self.sort_weight and self.from_concept_id and self.map_type:
            max_sort_weight = self.from_concept.get_unidirectional_mappings().filter(
                map_type=self.map_type, retired=False
            ).aggregate(
                max_sort_weight=Max('sort_weight')
            )['max_sort_weight']
            if max_sort_weight is not None:
                max_sort_weight += 1
            return max_sort_weight
        return None

    @classmethod
    def persist_new(cls, data, user, cache=None):  # pylint: disable=too-many-statements
        related_fields = ['from_concept_url', 'to_concept_url', 'to_source_url', 'from_source_url']
        # the database gives a new row its id, so a failure below deletes only the row made here
        field_data = {k: v for k, v in data.items() if k not in [*related_fields, 'id', 'pk']}
        url_params = {k: v for k, v in data.items() if k in related_fields}

        mapping = Mapping(**field_data, created_by=user, updated_by=user)

        temp_version = generate_temp_version()
        mapping.mnemonic = data.get('mnemonic', temp_version)
        mapping.version = temp_version
        mapping.errors = {}
        if mapping.is_existing_in_parent():
            mapping.errors = {'__all__': [ALREADY_EXISTS]}
            return mapping
        mapping.populate_fields_from_relations(url_params, cache=cache, user=user)

        try:
            mapping.full_clean()
            mapping.save()
            mapping.versioned_object_id = mapping.id
            mapping.version = str(mapping.id)
            mapping.is_latest_version = False
            parent = mapping.parent
            if mapping.mnemonic == temp_version:
                next_valid_seq = parent.mapping_mnemonic_next  # returns str of int or None
                if parent.is_sequential_mappings_mnemonic:
                    try:
                        available_next = int(parent.get_max_mapping_mnemonic())
                        if available_next and available_next >= int(next_valid_seq):
                            PostgresQL.update_seq(parent.mappings_mnemonic_seq_name, available_next)
                            next_valid_seq = parent.mapping_mnemonic_next
                    except:  # pylint: disable=bare-except
                        pass
                mapping.mnemonic = next_valid_seq or str(mapping.id)
            if not mapping.external_id:
                mapping.external_id = parent.mapping_external_id_next
            mapping.public_access = parent.public_access
            mapping.save()
            mapping.keep_source_access_on_commit()
            initial_version = cls.create_initial_version(mapping)
            if initial_version.id and not mapping._index:
                mapping.latest_version_id = initial_version.id
            initial_version.sources.set([parent])
            mapping.sources.set([parent])
            mapping.set_checksums()
            if mapping._counted is True:
                parent.update_mappings_count()
                mapping.index_from_concept()
        except ValidationError as ex:
            if mapping.id:
                mapping.delete()
            mapping.errors.update(get(ex, 'message_dict', {}) or get(ex, 'error_dict', {}))
        except (IntegrityError, ValueError) as ex:
            if mapping.id:
                mapping.delete()
            mapping.errors.update({'__all__': ex.args})

        return mapping

    @classmethod
    def map_type_relationships(cls):
        """
        The FHIR relationship OCL/MapTypes gives each map type, keyed by map_type_key: the live SAME-AS mappings of its
        HEAD (while the source is live) from a map type's concept there (a code, when no concept is linked) to a code of
        R5's concept-map-relationship (by its canonical URL, whether OCL holds that code system or not). The first made
        wins when one has several. Read once per MAP_TYPE_RELATIONSHIPS_TIMEOUT in each process, so a change to them
        shows within that time, for every $translate and ConceptMap read on the server: one that differs from
        MAP_TYPE_RELATIONSHIPS is logged as a warning when read.
        """
        expires, relationships = cls._map_type_relationships or (0, None)
        if expires > time.monotonic():
            return relationships
        rows = cls.objects.filter(
            Q(to_source_url=RELATIONSHIP_SYSTEM) | Q(to_source__canonical_url=RELATIONSHIP_SYSTEM),
            Q(from_concept__isnull=True) | Q(
                from_concept__parent__uri=MAP_TYPES_URI, from_concept__versioned_object__is_active=True),
            parent__uri=MAP_TYPES_URI, parent__is_active=True, parent__retired=False, from_source_url=MAP_TYPES_URI,
            id=F('versioned_object_id'), is_active=True, retired=False, to_concept_code__in=RELATIONSHIPS,
        ).order_by('-id').values_list('map_type', 'from_concept_code', 'to_concept_code')
        relationships = {
            map_type_key(decode_string(code)): found for map_type, code, found in rows
            if map_type_key(map_type) == 'SAME-AS'}
        for key, found in relationships.items():
            if MAP_TYPE_RELATIONSHIPS.get(key, found) != found:  # it changes an answer server-wide: say so
                logger.warning('OCL/MapTypes gives %s the FHIR relationship %s, not %s', key, found,
                               MAP_TYPE_RELATIONSHIPS[key])
        cls.reset_map_type_relationships(relationships)
        return relationships

    @classmethod
    def reset_map_type_relationships(cls, relationships=None):
        """Has this process read map_type_relationships again when next asked, or take `relationships` as read now."""
        cls._map_type_relationships = None if relationships is None else (
            time.monotonic() + MAP_TYPE_RELATIONSHIPS_TIMEOUT, relationships)

    def update_versioned_object(self):
        mapping = self.versioned_object
        mapping.extras = self.extras
        mapping.map_type = self.map_type
        mapping.retired = self.retired
        mapping.external_id = self.external_id or mapping.external_id
        mapping.sort_weight = self.sort_weight

        mapping.from_concept_id = self.from_concept_id
        mapping.to_concept_id = self.to_concept_id
        mapping.to_source_id = self.to_source_id
        mapping.from_source_id = self.from_source_id

        mapping.to_concept_code = self.to_concept_code
        mapping.to_concept_name = self.to_concept_name
        mapping.to_source_url = self.to_source_url
        mapping.to_source_version = self.to_source_version
        mapping.from_concept_code = self.from_concept_code
        mapping.from_concept_name = self.from_concept_name
        mapping.from_source_url = self.from_source_url
        mapping.from_source_version = self.from_source_version
        mapping.updated_by_id = self.updated_by_id
        mapping.save()
        mapping.set_checksums()

    def post_version_create(self, parent, _):
        if self.id:
            self.version = str(self.id)
            self.save()
            self.update_versioned_object()
            self.sources.set([parent])

    def _index_on_new_version_creation(self, prev_latest, stale_latest_versions=None):
        if self._index:
            super()._index_on_new_version_creation(prev_latest, stale_latest_versions)
            self.index_from_concept()

    @classmethod
    def get_base_queryset(  # pylint: disable=too-many-branches,too-many-locals,too-many-statements
            cls, params, collection_versions=None, requester=None):
        """
        The active mappings that `params` (a URL's kwargs, with the query string's over them) name.
        `collection_versions`, when given, keeps a collection's members to those of these versions. `latest` names a
        repository's newest release, of those `requester` (a request's user) can view when it's given.
        """
        queryset = cls.objects.filter(is_active=True)
        user = params.get('user', None)
        org = params.get('org', None)
        collection = params.get('collection', None)
        source = params.get('source', None)
        container_version = params.get('version', None)
        mapping = params.get('mapping', None)
        mapping_version = params.get('mapping_version', None)
        latest_released_version = None
        is_latest_released = container_version == LATEST
        if is_latest_released:
            latest_released_version = cls.find_container_latest_release(
                {'user__username': user, 'organization__mnemonic': org}, source, collection, requester)
            if not latest_released_version:
                return cls.objects.none()

        if collection:
            criterion = cls.get_filter_by_container_criterion(
                'expansion_set__collection_version', collection, org, user, container_version,
                is_latest_released, latest_released_version,
            )
            if collection_versions is not None:  # in the same filter, so the same expansion matches both
                criterion &= Q(expansion_set__collection_version__in=collection_versions)
            queryset = queryset.filter(criterion)
        if source:
            queryset = queryset.filter(
                cls.get_filter_by_container_criterion(
                    'sources', source, org, user, container_version,
                    is_latest_released, latest_released_version, 'parent'
                )
            )

        if mapping:
            queryset = queryset.filter(mnemonic__exact=mapping)
        if mapping_version:
            queryset = queryset.filter(version=mapping_version)

        return cls.apply_attribute_based_filters(queryset, params)

    @staticmethod
    def get_serializer_class(verbose=False, version=False, brief=False, reverse=False):
        if brief:
            from core.mappings.serializers import MappingMinimalSerializer, MappingReverseMinimalSerializer
            return MappingReverseMinimalSerializer if reverse else MappingMinimalSerializer
        if version:
            from core.mappings.serializers import MappingVersionDetailSerializer, MappingVersionListSerializer
            return MappingVersionDetailSerializer if verbose else MappingVersionListSerializer

        from core.mappings.serializers import MappingDetailSerializer, MappingListSerializer
        return MappingDetailSerializer if verbose else MappingListSerializer

    @staticmethod
    def get_brief_serializer():
        return Mapping.get_serializer_class(brief=True)
