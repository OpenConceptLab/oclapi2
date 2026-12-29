from functools import reduce
from operator import or_

from django.conf import settings
from django.contrib.postgres.indexes import HashIndex
from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.db import models, IntegrityError, transaction
from django.db.models import F, Q, Exists, OuterRef, Subquery
from django.db.models.functions import MD5, Upper
from pydash import get, compact, has

from core.capabilities.constants import WRITE_ACTION_EDIT
from core.capabilities.policy import get_capability_policy
from core.capabilities.writes import get_write_refusal, get_write_target
from core.common.checksums import ChecksumModel
from core.common.constants import ISO_639_1, LATEST, HEAD, ALL
from core.common.db_functions import ImmutableUnaccent
from core.common.mixins import SourceChildMixin
from core.common.models import VersionedModel, ConceptContainerModel
from core.common.tasks import process_hierarchy_for_new_concept, process_hierarchy_for_concept_version, \
    process_hierarchy_for_new_parent_concept_version, update_mappings_concept
from core.common.utils import generate_temp_version, drop_version, \
    startswith_temp_version, decode_string, chunks, is_url_encoded_string, encode_string
from core.concepts.constants import CONCEPT_TYPE, LOCALES_FULLY_SPECIFIED, LOCALES_SHORT, LOCALES_SEARCH_INDEX_TERM, \
    CONCEPT_WAS_RETIRED, CONCEPT_IS_ALREADY_RETIRED, CONCEPT_IS_ALREADY_NOT_RETIRED, CONCEPT_WAS_UNRETIRED, \
    ALREADY_EXISTS, CONCEPT_REGEX, MAX_LOCALES_LIMIT, \
    MAX_NAMES_LIMIT, MAX_DESCRIPTIONS_LIMIT, NESTED_MAPPING_FIELDS
from core.concepts.mixins import ConceptValidationMixin
from core.services.storages.postgres import PostgresQL


class AbstractLocalizedText(ChecksumModel):
    class Meta:
        abstract = True

    id = models.BigAutoField(primary_key=True)
    external_id = models.TextField(null=True, blank=True)
    name = models.TextField()
    type = models.TextField(null=True, blank=True)
    locale = models.TextField()
    locale_preferred = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    retired = models.BooleanField(default=False)
    retire_reason = models.TextField(null=True, blank=True)

    SMART_CHECKSUM_KEY = None
    TRUE_VALUES = {'t', 'T', 'true', 'True', 'TRUE', '1', True, 'on', 'On', 'ON', 'y', 'Y', 'yes', 'Yes', 'YES'}

    def to_dict(self):
        return {
            'external_id': self.external_id,
            'name': self.name,
            'type': self.type,
            'locale': self.locale,
            'locale_preferred': self.locale_preferred,
            'retired': self.retired,
        }

    def clone(self):
        return self.__class__(
            external_id=self.external_id,
            name=self.name,
            type=self.type,
            locale=self.locale,
            locale_preferred=self.locale_preferred,
            retired=self.retired,
            retire_reason=self.retire_reason,
        )

    @staticmethod
    def _build(_):
        pass

    @classmethod
    def normalize_locale_preferred(cls, params):
        """Match the concepts API's boolean parsing for imported locale payloads."""
        if 'locale_preferred' not in params:
            return params
        return {
            **params,
            'locale_preferred': cls.to_boolean_value(params['locale_preferred'])
        }

    @classmethod
    def to_boolean_value(cls, value):
        """Return True for API-compatible truthy strings; everything else is false."""
        return value in cls.TRUE_VALUES

    @classmethod
    def build(cls, params):
        if not params:
            return []
        if isinstance(params, list):
            return [cls._build(param) for param in params]
        return cls._build(params)

    @property
    def is_fully_specified(self):
        return self.is_fully_specified_type(self.type)

    @staticmethod
    def is_fully_specified_type(_type):
        return _type in LOCALES_FULLY_SPECIFIED or AbstractLocalizedText.is_fully_specified_type_after_clean(_type)

    @property
    def is_fully_specified_after_clean(self):  # needed for OpenMRS schema content created from TermBrowser
        return self.is_fully_specified_type_after_clean(self.type)

    @staticmethod
    def is_fully_specified_type_after_clean(_type):
        if not _type:
            return False
        _type = _type.replace(' ', '').replace('-', '').replace('_', '').lower()
        return _type == 'fullyspecified'

    @property
    def is_short(self):
        return self.type in LOCALES_SHORT

    @property
    def is_search_index_term(self):
        return self.type in LOCALES_SEARCH_INDEX_TERM


def in_order(locales):
    """
    A concept's names or descriptions as written, by id. Read without an order they come in the table's, which changes
    when one is written again. From those a list prefetched, if it did.
    """
    return sorted(locales.all(), key=lambda locale: locale.id)


class ConceptDescription(AbstractLocalizedText):
    concept = models.ForeignKey('concepts.Concept', on_delete=models.CASCADE, related_name='descriptions')

    class Meta:
        db_table = 'concept_descriptions'
        indexes = [
                      HashIndex(fields=['name']),
                      models.Index(fields=['locale']),
                      models.Index(fields=['created_at']),
                      models.Index(fields=['type']),
                      models.Index(fields=['retired']),
                  ]

    @property
    def description_type(self):
        return self.type

    @property
    def description(self):
        return self.name

    @staticmethod
    def _build(params):
        params = ConceptDescription.normalize_locale_preferred(params)
        _type = params.get('type', None)
        description_type = params.get('description_type', None)
        if not description_type or description_type == 'ConceptDescription':
            description_type = _type

        description_name = params.get('description', None) or params.get('name', None)
        return ConceptDescription(
            **{
                **{k: v for k, v in params.items() if k in [
                    'external_id', 'locale', 'locale_preferred', 'retired', 'retire_reason',
                ]},
                'type': description_type,
                'name': description_name,
            }
        )


class ConceptName(AbstractLocalizedText):
    concept = models.ForeignKey(
        'concepts.Concept', on_delete=models.CASCADE, related_name='names')

    class Meta:
        db_table = 'concept_names'
        indexes = [
                      HashIndex(fields=['name']),
                      models.Index(fields=['locale']),
                      models.Index(fields=['created_at']),
                      models.Index(fields=['type']),
                      models.Index(fields=['retired']),
                      models.Index(
                          name='active_locale',
                          fields=['locale'], condition=models.Q(retired=False)),
                      models.Index(
                          name='last_created_locale',
                          fields=['-created_at'], condition=models.Q(retired=False)),
                      models.Index(
                          name='last_preferred_locale',
                          fields=['-created_at'], condition=models.Q(locale_preferred=True, retired=False)
                      ),
                      models.Index(
                          name='preferred_locale',
                          fields=['concept', 'locale_preferred', 'locale', '-created_at'],
                          condition=Q(locale_preferred=True, retired=False)
                      ),
                      models.Index(
                          MD5(Upper(ImmutableUnaccent('name'))), 'locale',
                          name='concept_nam_md5_unacc_loc_idx',
                          condition=Q(retired=False)
                      ),
                  ]

    @property
    def name_type(self):
        return self.type

    @staticmethod
    def _build(params):
        params = ConceptName.normalize_locale_preferred(params)
        _type = params.get('type', None)
        name_type = params.get('name_type', None)
        if not name_type or name_type == 'ConceptName':
            name_type = _type

        return ConceptName(
            **{
                **{k: v for k, v in params.items() if k in [
                    'external_id', 'name', 'locale', 'locale_preferred', 'retired', 'retire_reason'
                ]},
                'type': name_type
            }
        )


class HierarchicalConcepts(models.Model):
    child = models.ForeignKey('concepts.Concept', related_name='child_parent', on_delete=models.CASCADE)
    parent = models.ForeignKey('concepts.Concept', related_name='parent_child', on_delete=models.CASCADE)


class Concept(ConceptValidationMixin, SourceChildMixin, VersionedModel):  # pylint: disable=too-many-public-methods
    LIST_PREFETCHES = ('parent', 'created_by', 'updated_by', 'names')
    FIELD_PREFETCHES = ('descriptions', )
    LATEST_SOURCE_VERSION_FIELDS = ('latest_source_version', 'property')  # property: get_parent_source_version
    # of the concepts an id or URL in a source names, the one it resolves to: the live one, else the lowest id
    RESOLVE_ORDER = ('-is_active', 'retired', 'id')
    CASCADE_BATCH_SIZE = 5000  # rows a cascade reads or steps from in one query
    # past this many concepts, one query for their children scans every hierarchy link, so a walk that keeps every
    # child reads the links by id instead (children_by_id)
    CHILDREN_IN_ONE_QUERY_LIMIT = 100

    class Meta:
        db_table = 'concepts'
        unique_together = ('mnemonic', 'version', 'parent')
        indexes = [
                      models.Index(name='concepts_up_pub_latest',
                                   fields=['-updated_at', 'public_access', 'is_latest_version'],
                                   condition=(Q(is_active=True) & Q(retired=False))),
                      models.Index(name='concepts_head_up_pub_latest', fields=['-updated_at', 'public_access',
                                                                               'is_latest_version'],
                                   condition=(Q(is_active=True) & Q(retired=False) & Q(id=F('versioned_object_id')))),
                      models.Index(name='concepts_pub_latest', fields=['public_access', 'is_latest_version'],
                                   condition=(Q(is_active=True) & Q(retired=False))),
                      models.Index(name='concepts_head_pub_latest', fields=['public_access', 'is_latest_version'],
                                   condition=(Q(is_active=True) & Q(retired=False) & Q(id=F('versioned_object_id')))),
                      models.Index(name='concepts_latest_parent_pub',
                                   fields=['is_latest_version', 'parent_id', 'public_access'],
                                   condition=(Q(is_active=True) & Q(retired=False))),
                      models.Index(name='concepts_up_latest', fields=['-updated_at', 'is_latest_version'],
                                   condition=(Q(is_active=True) & Q(retired=False))),
                      models.Index(name='concepts_head_parent_pub', fields=['parent_id', 'public_access'],
                                   condition=(Q(is_active=True) & Q(retired=False) & Q(id=F('versioned_object_id')))),
                      models.Index(name='concepts_parent_active', fields=['parent_id', 'id', 'retired'],
                                   condition=(Q(retired=False, id=F('versioned_object_id')))),
                      models.Index(
                          name='concepts_latest',
                          fields=['versioned_object_id', '-created_at'],
                          condition=(Q(is_active=True, is_latest_version=True) & ~Q(id=F('versioned_object_id')))
                      ),
                      models.Index(fields=['uri']),
                      models.Index(fields=['version']),
                      models.Index(
                          name='repo_version_concepts',
                          fields=['id', '-updated_at'],
                          condition=Q(is_active=True, retired=False)
                      ),
                      models.Index(
                          name='concepts_prev_version',
                          fields=['versioned_object_id', '-created_at'],
                          condition=Q(is_active=True),
                      ),
                      models.Index(
                          name='concepts_prev_ver_non_latest',
                          fields=['versioned_object_id', '-created_at'],
                          condition=Q(is_active=True, is_latest_version=False),
                      ),
                  ] + VersionedModel.Meta.indexes

    concept_class = models.TextField()
    datatype = models.TextField()
    parent = models.ForeignKey('sources.Source', related_name='concepts_set', on_delete=models.CASCADE)
    sources = models.ManyToManyField('sources.Source', related_name='concepts')
    parent_concepts = models.ManyToManyField(
        'self', through='HierarchicalConcepts', symmetrical=False, related_name='child_concepts'
    )
    mnemonic = models.CharField(
        max_length=255, validators=[RegexValidator(regex=CONCEPT_REGEX)],
    )
    logo_path = None
    name = None
    full_name = None
    default_locale = None
    supported_locales = None
    website = None
    description = None

    OBJECT_TYPE = CONCEPT_TYPE
    ALREADY_RETIRED = CONCEPT_IS_ALREADY_RETIRED
    ALREADY_NOT_RETIRED = CONCEPT_IS_ALREADY_NOT_RETIRED
    WAS_RETIRED = CONCEPT_WAS_RETIRED
    WAS_UNRETIRED = CONCEPT_WAS_UNRETIRED

    @staticmethod
    def get_validation_errors(error):
        """Preserve field and list-style validation errors for importer responses."""
        return get(error, 'message_dict', {}) or get(error, 'error_dict', {}) or {'__all__': error.messages}

    CHECKSUM_INCLUSIONS = [
        'extras', 'concept_class', 'datatype', 'retired'
    ]
    ISOLATED_VERSION_DEFAULTS = {**SourceChildMixin.ISOLATED_VERSION_DEFAULTS, 'datatype': 'None'}

    # $cascade as hierarchy attributes
    cascaded_entries = None
    cascade_truncated = False
    terminal = None
    _requested_locale = None

    es_fields = {
        'id': {'sortable': False, 'filterable': True, 'exact': True},
        'id_lowercase': {'sortable': True, 'filterable': False, 'exact': False},
        'numeric_id': {'sortable': True, 'filterable': False, 'exact': False},
        'name': {'sortable': False, 'filterable': True, 'exact': True},
        '_name': {'sortable': True, 'filterable': False, 'exact': False},
        'last_update': {'sortable': True, 'filterable': False, 'default': 'desc'},
        'updated_by': {'sortable': False, 'filterable': False, 'facet': True},
        'is_latest_version': {'sortable': False, 'filterable': True},
        'is_in_latest_source_version': {'sortable': False, 'filterable': True},
        'verified': {'sortable': False, 'filterable': True, 'facet': True},
        'concept_class': {
            'sortable': True, 'filterable': True, 'facet': True, 'exact': False,
            'facet_field': 'concept_class_text.keyword'
        },
        'datatype': {
            'sortable': True, 'filterable': True, 'facet': True, 'exact': False, 'facet_field': 'datatype_text.keyword'
        },
        'locale': {'sortable': False, 'filterable': True, 'facet': True, 'exact': False},
        'synonyms': {'sortable': False, 'filterable': True, 'facet': False, 'exact': True},
        'description': {'sortable': False, 'filterable': True, 'facet': False, 'exact': False},
        'retired': {'sortable': False, 'filterable': True, 'facet': True},
        'source': {
            'sortable': True, 'filterable': True, 'facet': True, 'exact': False, 'facet_field': 'source_text.keyword'
        },
        'collection': {'sortable': False, 'filterable': True, 'facet': True},
        'collection_url': {'sortable': False, 'filterable': True, 'facet': True},
        'collection_owner_url': {'sortable': False, 'filterable': False, 'facet': True},
        'owner': {
            'sortable': True, 'filterable': True, 'facet': True, 'exact': False, 'facet_field': 'owner_text.keyword'
        },
        'owner_type': {'sortable': False, 'filterable': True, 'facet': True, 'exact': False},
        'external_id': {'sortable': False, 'filterable': True, 'facet': False, 'exact': True},
        'name_types': {'sortable': False, 'filterable': True, 'facet': True},
        'description_types': {'sortable': False, 'filterable': True, 'facet': True},
        'same_as_map_codes': {'sortable': False, 'filterable': True, 'facet': False, 'exact': True},
        'other_map_codes': {'sortable': False, 'filterable': True, 'facet': False, 'exact': True},
        'properties': {'sortable': False, 'filterable': True, 'facet': True, 'exact': True},
        'target_repo': {'sortable': False, 'filterable': True, 'facet': True, 'exact': True},
        'target_repo_map_type': {'sortable': False, 'filterable': True, 'facet': True, 'exact': True},
    }

    @staticmethod
    def get_search_document():
        from core.concepts.documents import ConceptDocument
        return ConceptDocument

    @property
    def concept(self):  # for url kwargs
        return self.mnemonic

    @staticmethod
    def get_resource_url_kwarg():
        return 'concept'

    @staticmethod
    def get_version_url_kwarg():
        return 'concept_version'

    @property
    def display_name(self):
        return get(self.preferred_locale, 'name')

    @property
    def display_locale(self):
        return get(self.preferred_locale, 'locale')

    def preferred_name_in(self, locale):
        """Its preferred name in `locale` that isn't retired, else None: from its names, which a list can prefetch."""
        return next((name for name in in_order(self.names)
                     if name.locale_preferred and not name.retired and name.locale == locale), None)

    @property
    def preferred_locale(self):
        try:
            return self.__get_parent_default_locale_name() or self.__get_parent_supported_locale_name() or \
                   self.__get_system_default_locale() or self.__get_preferred_locale() or \
                   self.__get_last_created_locale()
        except:  # pylint: disable=bare-except
            pass

        return None

    def __get_system_default_locale(self):
        system_default_locale = settings.DEFAULT_LOCALE

        return get(
            self.__names_qs({'locale': system_default_locale, 'locale_preferred': True, 'retired': False},
                            'created_at', 'desc'), '0'
        ) or get(
            self.__names_qs({'locale': system_default_locale, 'retired': False}, 'created_at', 'desc'), '0'
        )

    def __get_parent_default_locale_name(self):
        parent_default_locale = self._requested_locale or self.parent.default_locale
        return get(
            self.__names_qs({'locale': parent_default_locale, 'locale_preferred': True, 'retired': False},
                            'created_at', 'desc'), '0'
        ) or get(
            self.__names_qs({'locale': parent_default_locale, 'retired': False}, 'created_at', 'desc'), '0'
        )

    def __get_parent_supported_locale_name(self):
        parent_supported_locales = self.parent.supported_locales
        return get(
            self.__names_qs(
                {'locale__in': parent_supported_locales, 'locale_preferred': True, 'retired': False},
                'created_at', 'desc'
            ), '0'
        ) or get(
            self.__names_qs({'locale__in': parent_supported_locales, 'retired': False}, 'created_at', 'desc'), '0'
        )

    def __get_last_created_locale(self):
        return get(self.__names_qs({'retired': False}, 'created_at', 'desc'), '0')

    def __get_preferred_locale(self):
        return get(self.__names_qs({'locale_preferred': True, 'retired': False}, 'created_at', 'desc'), '0')

    def __names_qs(self, filters, order_by=None, order='desc'):
        if getattr(self, '_prefetched_objects_cache', None) and \
           'names' in self._prefetched_objects_cache:  # pragma: no cover
            return self.__names_from_prefetched_object_cache(filters, order_by, order)

        return self.__names_from_db(filters, order_by, order)

    def __names_from_db(self, filters, order_by=None, order='desc'):
        names = self.names.filter(
            **filters
        )
        if order_by:
            if order:
                order_by = '-' + order_by if order.lower() == 'desc' else order_by

            names = names.order_by(order_by)

        return names

    def __names_from_prefetched_object_cache(self, filters, order_by=None, order='desc'):
        def is_eligible(name):
            for key, value in filters.items():
                if key.endswith('__in'):
                    if get(name, key[:-len('__in')]) not in value:
                        return False
                elif get(name, key) != value:
                    return False
            return True

        names = list(filter(is_eligible, self.names.all()))
        if order_by:
            names = sorted(names, key=lambda name: get(name, order_by), reverse=order.lower() == 'desc')
        return names

    @property
    def default_name_locales(self):
        return self.get_default_locales(self.names)

    @property
    def default_description_locales(self):
        return self.get_default_locales(self.descriptions)

    @staticmethod
    def get_default_locales(locales):
        return locales.filter(locale=settings.DEFAULT_LOCALE, retired=False)

    @property
    def names_for_default_locale(self):
        return list(self.default_name_locales.values_list('name', flat=True))

    @property
    def descriptions_for_default_locale(self):
        return list(self.default_description_locales.values_list('name', flat=True))

    @property
    def iso_639_1_locale(self):
        return get(self.__names_qs({'type': ISO_639_1, 'retired': False}), '0.name')

    @property
    def custom_validation_schema(self):
        return get(self, 'parent.custom_validation_schema')

    @property
    def active_names(self):
        return self.names.filter(retired=False)

    @property
    def active_descriptions(self):
        return self.descriptions.filter(retired=False)

    @property
    def retired_names(self):
        return self.names.filter(retired=True)

    @property
    def retired_descriptions(self):
        return self.descriptions.filter(retired=True)

    @property
    def saved_unsaved_descriptions(self):
        unsaved_descriptions = get(self, 'cloned_descriptions', [])
        if self.id:
            return compact([
                *list(self.active_descriptions.all()),
                *[locale for locale in unsaved_descriptions if not locale.retired]
            ])
        return unsaved_descriptions

    @property
    def saved_unsaved_names(self):
        unsaved_names = get(self, 'cloned_names', [])

        if self.id:
            # Keep persisted names in a deterministic order, keeps tests from being flaky.
            return compact([
                *list(self.active_names.order_by('id')),
                *[locale for locale in unsaved_names if not locale.retired]
            ])

        return unsaved_names

    @classmethod
    def get_base_queryset(  # pylint: disable=too-many-branches,too-many-locals,too-many-statements
            cls, params, collection_versions=None, requester=None):
        """
        The active concepts that `params` (a URL's kwargs, with the query string's over them) name.
        `collection_versions`, when given, keeps a collection's members to those of these versions. `latest` names a
        repository's newest release, of those `requester` (a request's user) can view when it's given.
        """
        queryset = cls.objects.filter(is_active=True)
        user = params.get('user', None)
        org = params.get('org', None)
        collection = params.get('collection', None)
        source = params.get('source', None)
        container_version = params.get('version', None)
        concept = params.get('concept', None)
        concept_version = params.get('concept_version', None)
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

        if concept:
            queryset = queryset.filter(mnemonic__in=cls.get_encoded_str_variations(concept))
        if concept_version:
            queryset = queryset.filter(version=concept_version)

        return cls.apply_attribute_based_filters(queryset, params)

    def clone(self):
        concept_version = Concept(
            mnemonic=self.mnemonic,
            version=generate_temp_version(),
            public_access=self.public_access,
            external_id=self.external_id,
            concept_class=self.concept_class,
            datatype=self.datatype,
            retired=self.retired,
            retire_reason=self.retire_reason,
            released=self.released,
            extras=self.extras or {},
            parent=self.parent,
            is_latest_version=self.is_latest_version,
            parent_id=self.parent_id,
            versioned_object_id=self.versioned_object_id,
        )
        concept_version.cloned_names = self.clone_name_locales()
        concept_version.cloned_descriptions = self.clone_description_locales()
        concept_version._parent_concepts = self.parent_concepts.all()  # pylint: disable=protected-access

        return concept_version

    @classmethod
    def version_for_concept(cls, concept, version_label, parent_version=None):
        version = concept.clone()
        version.version = version_label
        version.created_by_id = concept.created_by_id
        version.updated_by_id = concept.updated_by_id
        if parent_version:
            version.parent = parent_version
        version.released = False

        return version

    @classmethod
    def create_initial_version(cls, concept, **kwargs):
        initial_version = cls.version_for_concept(concept, generate_temp_version())
        initial_version._index = concept._index  # pylint: disable=protected-access
        initial_version.comment = concept.comment
        initial_version.save(**kwargs)
        initial_version.version = initial_version.id
        initial_version.released = True
        initial_version.is_latest_version = True
        initial_version.save()
        initial_version.keep_source_access_on_commit()
        return initial_version

    @classmethod
    def create_new_version_for(
            cls, instance, data, user, create_parent_version=True, add_prev_version_children=True,
            _hierarchy_processing=False, is_patch=False, isolated=False
    ):  # pylint: disable=too-many-arguments,too-many-locals
        mappings_payload = data.pop('mappings_payload', None)
        if not all(isinstance(mapping, dict) for mapping in mappings_payload or []):
            return {'mappings': ['Each mapping must be an object.']}
        prev_latest = Concept.objects.filter(  # by its versioned object: a twin has its mnemonic too
            versioned_object_id=instance.versioned_object_id, is_latest_version=True
        ).order_by(*cls.LATEST_ROW_ORDER).first()
        instance.id = None  # Clear id so it is persisted as a new object
        instance.version = data.get('version', None)
        instance.concept_class = data.get('concept_class', instance.concept_class)
        instance.comment = data.get('update_comment') or data.get('comment')
        instance.set_version_fields(
            data, ('datatype', 'extras', 'external_id', 'retire_reason', 'retired'), isolated)
        instance._isolated = isolated  # pylint: disable=protected-access
        if is_patch:
            prev = instance.versions.exclude(id=instance.id).filter(is_latest_version=True).first()
            new_names = ConceptName.build(data.get('names', [])) if 'names' in data else (
                prev.clone_name_locales())
            new_descriptions = ConceptDescription.build(data.get('descriptions', [])) if 'descriptions' in data else (
                prev.clone_description_locales())
        else:
            new_names = ConceptName.build(data.get('names', []))
            new_descriptions = ConceptDescription.build(data.get('descriptions', []))

        has_parent_concept_uris_attr = 'parent_concept_urls' in data
        parent_concept_uris = data.pop('parent_concept_urls', None)

        instance.cloned_names = compact(new_names)
        instance.cloned_descriptions = compact(new_descriptions)

        prev_parent_uris = list(prev_latest.parent_concept_urls) if prev_latest else []
        if isolated or has_parent_concept_uris_attr:
            parent_concept_uris = cls.get_viewable_parent_uris(
                parent_concept_uris or [], user, lambda: prev_parent_uris)
        else:
            parent_concept_uris = prev_parent_uris
        has_parent_change = isolated and {drop_version(uri) for uri in parent_concept_uris} != set(prev_parent_uris)

        errors = instance.save_as_new_version(
            user=user,
            create_parent_version=create_parent_version,
            parent_concept_uris=parent_concept_uris,
            add_prev_version_children=add_prev_version_children,
            _hierarchy_processing=_hierarchy_processing,
            skip_duplicate_version_check=bool(mappings_payload) or has_parent_change
        )

        if errors or mappings_payload is None:
            return errors
        mappings_result, has_mapping_errors = instance.upsert_or_delete_mappings(
            mappings_payload, user
        )
        if has_mapping_errors:
            instance.take_back()
            saved_mappings = [
                mapping for result in mappings_result if not result['errors']
                for mapping in compact([result['instance'], result['new_version']])]
            if saved_mappings:  # the count and the index may have seen them before they were taken back
                instance.parent.update_mappings_count()
                for mapping in {mapping.from_concept_id: mapping for mapping in saved_mappings}.values():
                    mapping.index_from_concept()
            errors['mappings'] = instance._get_errors_from_mappings(mappings_result)  # pylint: disable=protected-access

        return errors

    @staticmethod
    def get_viewable_parent_uris(uris, user, linked_uris=None):
        """Only parents in repos the user can view can be linked. Parents already linked are kept,
        and so are not-yet-existing ones pointing into a repo the user can view (linked later by the hierarchy task).
        `linked_uris` is a callable returning those, called only when some parent isn't viewable."""
        from core.common.utils import to_parent_uri
        from core.sources.models import Source
        viewable_uris = set()
        can_view_source = {}
        existing_uris = set()
        for concept in Concept.objects.filter(uri__in=uris).select_related('parent'):
            existing_uris.add(concept.uri)
            if concept.parent_id not in can_view_source:
                can_view_source[concept.parent_id] = concept.parent.has_view_access(user)
            if can_view_source[concept.parent_id]:
                viewable_uris.add(concept.uri)
        repo_view_by_uri = {}
        for uri in uris:
            if uri in existing_uris:
                continue
            repo_uri = to_parent_uri(uri)
            if repo_uri not in repo_view_by_uri:
                repo = Source.objects.filter(uri=repo_uri).first() if repo_uri else None
                repo_view_by_uri[repo_uri] = bool(repo and repo.has_view_access(user))
            if repo_view_by_uri[repo_uri]:
                viewable_uris.add(uri)
        if linked_uris and any(uri not in viewable_uris for uri in uris):
            viewable_uris |= set(linked_uris())
        return [uri for uri in uris if uri in viewable_uris]

    def can_write_hierarchy_of(self, concept, policy):
        """
        Whether this concept's hierarchy change may save a new version of `concept`: `created_by` has edit access to its
        repository and, when that's another repository, the capability policy doesn't refuse the edit. Linking a
        parent's new version to the children it already has isn't asked about: the system keeps those links current.
        """
        repository = concept.parent
        if not repository.has_edit_access(self.created_by):
            return False
        return repository.id == self.parent_id or get_write_refusal(
            self.created_by, get_write_target(repository), WRITE_ACTION_EDIT, policy) is None

    def set_parent_concepts_from_uris(self, create_parent_version=True):
        parent_concepts = get(self, '_parent_concepts', [])
        if create_parent_version:
            policy = get_capability_policy()
            for parent in parent_concepts:
                if not self.can_write_hierarchy_of(parent, policy):
                    continue
                current_latest_version = parent.get_latest_version()
                if self.is_child_of(current_latest_version):  # a retried task already versioned it
                    continue
                parent_clone = parent.clone()
                Concept.create_new_version_for(
                    parent_clone,
                    {
                        'names': [name.to_dict() for name in parent.names.all()],
                        'descriptions': [desc.to_dict() for desc in parent.descriptions.all()],
                        'parent_concept_urls': parent.parent_concept_urls
                    },
                    self.created_by,
                    create_parent_version=False,
                    _hierarchy_processing=True
                )
                parent.get_latest_version().add_children(current_latest_version.child_concept_urls)

        if parent_concepts:
            self.parent_concepts.set([parent.get_latest_version() for parent in parent_concepts])
            self._parent_concepts = None

    def lock_if_latest(self):
        """Locks this version's concept, and returns whether this is still its latest version."""
        Concept.objects.select_for_update(no_key=True).filter(id=self.versioned_object_id).values_list('id').first()
        return Concept.objects.filter(id=self.id, is_latest_version=True).exists()

    def add_children(self, uris):
        """Links the latest version of each of these concepts to this row, as its children."""
        concept_ids = [concept_id for concept_id, _ in Concept.get_versioned_objects_by_uri(uris).values()]
        ImportHierarchy.add_links({
            (child_id, self.id)
            for child_id in Concept.get_latest_version_ids_by_versioned_object_id(concept_ids).values()})

    def is_child_of(self, parent_version):
        """
        Whether this row, or this concept's latest version, is linked to `parent_version` as its child: a sibling's
        task links the latest versions of the children a parent already has. Only a parent version saved after this
        row counts: the save links the parents' versions it found, which a task still versions.
        """
        return bool(parent_version) and parent_version.id > self.id and HierarchicalConcepts.objects.filter(
            Q(child_id=self.id) | Q(
                child__versioned_object_id=self.versioned_object_id, child__is_latest_version=True),
            parent_id=parent_version.id).exists()

    def has_left(self, parent_version):
        """
        Whether `parent_version` was saved after this row, without this concept among its children. That version's
        children may still be waiting to be copied to it (process_hierarchy_for_new_parent_concept_version), and the
        copy can link this concept again: without this check, the parent's new version lost its other children instead.
        """
        return bool(parent_version) and parent_version.id > self.id and \
            drop_version(self.uri) not in parent_version.child_concept_urls

    def create_new_versions_for_removed_parents(self, uris):
        if uris:
            concepts = Concept.get_hierarchy_concepts(uris).select_related('parent')
            child_versioned_object_uri = drop_version(self.uri)
            policy = get_capability_policy()
            for concept in concepts:
                if not self.can_write_hierarchy_of(concept, policy):
                    continue
                current_latest_version = concept.get_latest_version()
                if self.has_left(current_latest_version):  # a retried task already versioned it
                    continue
                Concept.create_new_version_for(
                    concept.clone(),
                    {
                        'names': [name.to_dict() for name in concept.names.all()],
                        'descriptions': [desc.to_dict() for desc in concept.descriptions.all()],
                        'parent_concept_urls': concept.parent_concept_urls
                    },
                    self.created_by,
                    create_parent_version=False,
                    add_prev_version_children=False,
                    _hierarchy_processing=True
                )
                concept.get_latest_version().add_children(
                    set(current_latest_version.child_concept_urls) - {child_versioned_object_uri})

    def create_mappings(self, mappings):
        from core.mappings.serializers import MappingDetailSerializer
        results = []
        any_with_errors = False
        if mappings and self.id:
            user = self.created_by
            for mapping_data in mappings:
                errors = {}
                try:
                    created = self._create_mapping_from_self(mapping_data.copy(), user)
                except Exception as ex:
                    error_dict = get(ex, 'message_dict') or get(ex, 'error_dict')
                    if error_dict:
                        errors = error_dict
                    else:
                        errors['__all__'] = [str(ex)]
                    any_with_errors = True
                    created = False
                serializer = None
                if created:
                    serializer = MappingDetailSerializer(created)
                    errors = created.errors
                    if not errors and not created.id:
                        errors['__all__'] = ['Something bad happened while creating the mapping.']
                    if errors:
                        serializer._errors = errors  # pylint: disable=protected-access
                        any_with_errors = True

                results.append({
                    'mapping': mapping_data,
                    'instance': created,
                    'serializer': serializer,
                    'errors': errors
                })

        return results, any_with_errors

    def _get_new_mapping_data(self, mapping_data):
        data = {key: value for key, value in mapping_data.items() if key in NESTED_MAPPING_FIELDS}
        data['from_concept_url'] = drop_version(self.uri)
        if data.get('to_concept') == '__parent_concept':
            data['to_concept_url'] = self.uri
            data.pop('to_concept')
        data['parent_id'] = self.parent_id
        return data

    def _create_mapping_from_self(self, mapping_data, user):
        from core.mappings.models import Mapping
        return Mapping.persist_new(self._get_new_mapping_data(mapping_data), user)

    def _validate_mapping_create_from_self(self, mapping_data, user):
        from core.mappings.models import Mapping
        data = self._get_new_mapping_data(mapping_data)
        related_fields = ['from_concept_url', 'to_concept_url', 'to_source_url', 'from_source_url']
        field_data = {k: v for k, v in data.items() if k not in related_fields}
        url_params = {k: v for k, v in data.items() if k in related_fields}
        candidate = Mapping(**field_data, created_by=user, updated_by=user)
        candidate.populate_fields_from_relations(url_params, user=user)
        candidate.full_clean()

    @staticmethod
    def _rollback_mapping_operations(saved_mappings):
        """`saved_mappings` are the mappings a failed update has created, and the versions it has made of others."""
        from core.mappings.models import Mapping
        for mapping in reversed(saved_mappings):
            if mapping.is_versioned_object:
                Mapping.objects.filter(versioned_object_id=mapping.id).delete()
            else:
                mapping.take_back()

    def find_direct_mapping(self, mapping_id):
        return self.get_unidirectional_mappings().filter(mnemonic=str(mapping_id)).first() if mapping_id else None

    def upsert_or_delete_mappings(self, mappings_payload, user):  # pylint: disable=too-many-locals,too-many-branches,too-many-statements
        from core.mappings.models import Mapping
        results = []
        any_with_errors = False
        saved_mappings = []

        for mapping_data in mappings_payload or []:
            mapping_data = mapping_data.copy()
            mapping_id = mapping_data.get('id')
            action = mapping_data.get('action')
            errors = {}
            serializer = None
            created = None
            new_version = None

            try:
                if action == '__delete' and not mapping_id:
                    raise ValidationError({'id': ['Mapping id is required when action is __delete.']})

                if mapping_id:
                    mapping = self.find_direct_mapping(mapping_id)
                    if not mapping:
                        raise ValidationError({'id': [f"Mapping '{mapping_id}' not found for this concept."]})

                    if action == '__delete':
                        errors = mapping.retire(
                            user, mapping_data.get('update_comment') or mapping_data.get('comment')
                        )
                        if not errors:
                            saved_mappings.append(mapping.last_retire_version)
                        created = mapping
                    else:
                        updates = {
                            k: v for k, v in mapping_data.items() if k not in ['id', 'uuid', 'action', 'checksums']}
                        if updates.get('to_concept') == '__parent_concept':
                            updates['to_concept_url'] = self.uri
                            updates.pop('to_concept')
                        new_version = mapping.clone(user=user)
                        errors = Mapping.create_new_version_for(new_version, updates, user)
                        if not errors:
                            saved_mappings.append(new_version)
                        created = mapping
                else:
                    created = self._create_mapping_from_self(mapping_data, user)
                    errors = created.errors
                    if not errors and not created.id:
                        errors['__all__'] = ['Something bad happened while creating the mapping.']
                    if not errors and created.id:
                        saved_mappings.append(created)
            except Exception as ex:  # pylint: disable=broad-except
                error_dict = get(ex, 'message_dict') or get(ex, 'error_dict')
                if error_dict:
                    errors = error_dict
                else:
                    errors['__all__'] = [str(ex)]
                any_with_errors = True

            if errors:
                any_with_errors = True

            results.append({
                'mapping': mapping_data,
                'instance': created,
                'new_version': new_version,
                'serializer': serializer,
                'errors': errors
            })

        if any_with_errors:
            self._rollback_mapping_operations(saved_mappings)

        return results, any_with_errors

    @staticmethod
    def _remove_mappings_just_created(mappings_results):
        for mapping in mappings_results:
            if get(mapping, 'instance.id', None):
                try:
                    mapping['instance'].delete()
                except IntegrityError:
                    pass

    @staticmethod
    def _get_errors_from_mappings(mappings_result):
        return [
            {
                **mapping['mapping'],
                'errors': get(mapping, 'serializer.errors') or mapping.get('errors')
            } for mapping in mappings_result if mapping.get('errors')
        ]

    def set_locales(self, locales, locale_klass):
        if not self.id:
            return  # pragma: no cover
        is_name = locale_klass == ConceptName
        for locale in locales:
            new_locale = locale.clone() if isinstance(locale, locale_klass) else locale_klass.build(locale)
            new_locale.concept_id = self.id
            if not new_locale.external_id:
                new_locale.external_id = self.parent.concept_name_external_id_next if is_name \
                    else self.parent.concept_description_external_id_next
            new_locale.save()
            new_locale.set_checksums()

    def remove_locales(self):
        self.names.all().delete()
        self.descriptions.all().delete()

    def clone_name_locales(self):
        return self.__clone_locales(self.names)

    def clone_description_locales(self):
        return self.__clone_locales(self.descriptions)

    @staticmethod
    def __clone_locales(locales):
        return [locale.clone() for locale in locales.all()]

    def is_existing_in_parent(self):
        return self.parent.concepts_set.filter(mnemonic__exact=self.mnemonic).exists()

    def get_source_version_before_creation(self):
        if hasattr(self, '_latest_source_version') and not self._latest_source_version:
            return None  # load_list_fields found no released version holding this row
        return self.sources.exclude(version=HEAD).filter(
            created_at__lte=self.created_at).order_by('-created_at').first()

    @property
    def properties(self):
        parent = self.get_parent_source_version()

        return self.__get_properties_from_extras_and_definitions(
            get(parent, 'properties') or [],
            summary=get(parent, 'concept_summary_properties'),
            return_all=True
        )

    @property
    def summary_properties(self):
        parent = self.get_parent_source_version()

        return self.__get_properties_from_extras_and_definitions(
            get(parent, 'properties') or [],
            summary=get(parent, 'concept_summary_properties') or [],
            return_all=False
        )

    @property
    def filters(self):
        return get(self.get_parent_source_version(), 'filters') or []

    @property
    def filters_ordered(self):
        parent = self.get_parent_source_version()
        definitions = get(parent, 'filters') or []
        filter_order = get(parent, 'concept_filter_order') or []
        if filter_order and definitions:
            filters_ordered = []
            for code in filter_order:
                _filter = next((_filter for _filter in definitions if _filter['code'] == code), None)
                if _filter:
                    filters_ordered.append(_filter)
            return filters_ordered
        return definitions

    def get_parent_source_version(self):
        if self.is_versioned_object:
            return self.parent

        return self.latest_source_version or self.get_source_version_before_creation() or self.parent

    def get_property_value(self, code, missing=None):
        """
        The concept's value of a property its source defines: its extra of that code (a dict's 'value'), else for a
        concept class or datatype property its own concept class or datatype; `missing` when it has neither.
        """
        extras = self.extras or {}
        if has(extras, code):
            extra = get(extras, code)
            return extra['value'] if isinstance(extra, dict) and 'value' in extra else extra
        if code.lower() in {"concept_class", "class", "conceptclass", "datatype"}:
            return self.datatype if code.lower() == "datatype" else self.concept_class
        return missing

    def __get_properties_from_extras_and_definitions(self, definitions, summary=False, return_all=True):
        result = []
        summary_codes = summary or []
        NOT_EXISTING_VALUE = '____FAlse____'

        def build_property(prop):
            if not prop:
                return False
            value = self.get_property_value(prop["code"], NOT_EXISTING_VALUE)
            if value == NOT_EXISTING_VALUE:
                return False
            value_key = f"value{(prop.get('type') or '').title()}"
            return {"code": prop["code"], value_key: value, 'display': prop.get('display', None) or prop['code']}

        for prop_code in summary_codes:
            _prop = next((definition for definition in definitions if definition['code'] == prop_code), None)
            if built := build_property(_prop):
                result.append(built)

        if return_all:
            rest = sorted([
                _prop['code'] for _prop in definitions if _prop.get('code') and _prop.get('code') not in summary_codes])
            for prop_code in rest:
                _prop = next((definition for definition in definitions if definition['code'] == prop_code), None)
                if built := build_property(_prop):
                    result.append(built)

        return result

    def save_cloned(self):
        try:
            names = self.cloned_names
            descriptions = self.cloned_descriptions
            parent = self.parent
            self.name = self.mnemonic = self.version = generate_temp_version()
            self.is_latest_version = False
            self.public_access = parent.public_access
            self.errors = {}
            self.save()
            if self.id:
                next_valid_seq = parent.concept_mnemonic_next  # returns str of int or None
                if parent.is_sequential_concepts_mnemonic:
                    try:
                        available_next = int(parent.get_max_concept_mnemonic())
                        if available_next and available_next >= int(next_valid_seq):
                            PostgresQL.update_seq(parent.concepts_mnemonic_seq_name, available_next)
                            next_valid_seq = parent.concept_mnemonic_next
                    except:  # pylint: disable=bare-except
                        pass

                self.name = self.mnemonic = next_valid_seq or str(self.id)
                self.external_id = parent.concept_external_id_next
                self.versioned_object_id = self.id
                self.version = str(self.id)
                self.save()
                self.keep_source_access_on_commit()
                self.full_clean()
                self.set_locales(names, ConceptName)
                self.set_locales(descriptions, ConceptDescription)
                initial_version = Concept.create_initial_version(self)
                initial_version.set_locales(names, ConceptName)
                initial_version.set_locales(descriptions, ConceptDescription)
                initial_version.sources.set([parent])
                self.sources.set([parent])
                self.set_checksums()
        except ValidationError as ex:
            if self.id:
                self.delete()
            self.errors.update(Concept.get_validation_errors(ex))
        except IntegrityError as ex:
            if self.id:
                self.delete()
            self.errors.update({'__all__': ex.args})

    @classmethod
    def persist_new(cls, data, user=None, create_initial_version=True, create_parent_version=True, sync_checksum=True):  # pylint: disable=too-many-statements,too-many-branches,too-many-arguments,too-many-locals
        names = data.pop('names', []) or []
        descriptions = data.pop('descriptions', []) or []
        parent_concept_uris = data.pop('parent_concept_urls', None)
        if parent_concept_uris:
            parent_concept_uris = cls.get_viewable_parent_uris(parent_concept_uris, user)
        skip_hierarchy_tasks = data.pop('_skip_hierarchy_tasks', False)
        mappings_payload = data.pop('mappings_payload', None) or data.pop('mappings', None) or []
        mappings_result = []
        has_mapping_errors = False
        initial_version = None
        # the database gives a new row its id, so a failure below deletes only the row made here
        concept = Concept(**{key: value for key, value in data.items() if key not in ('id', 'pk')})
        temp_version = generate_temp_version()
        concept.version = temp_version
        if user:
            concept.created_by = concept.updated_by = user
        concept.errors = {}
        concept.mnemonic = concept.mnemonic or concept.version
        if concept.is_existing_in_parent():
            concept.errors = {'__all__': [ALREADY_EXISTS]}
            return concept

        try:
            concept.validate_locales_limit(names, descriptions)
            concept.save()
            concept.versioned_object_id = concept.id
            concept.version = str(concept.id)
            concept.set_locales(names, ConceptName)
            concept.set_locales(descriptions, ConceptDescription)

            parent = concept.parent
            if startswith_temp_version(concept.mnemonic):
                next_valid_seq = parent.concept_mnemonic_next  # returns str of int or None
                if parent.is_sequential_concepts_mnemonic:
                    try:
                        available_next = int(parent.get_max_concept_mnemonic())
                        if available_next and available_next >= int(next_valid_seq):
                            PostgresQL.update_seq(parent.concepts_mnemonic_seq_name, available_next)
                            next_valid_seq = parent.concept_mnemonic_next
                    except:  # pylint: disable=bare-except
                        pass
                concept.name = concept.mnemonic = next_valid_seq or str(concept.id)
            if not concept.external_id:
                concept.external_id = parent.concept_external_id_next
            concept.is_latest_version = not create_initial_version
            concept.public_access = parent.public_access
            concept.save()
            concept.keep_source_access_on_commit()
            concept.full_clean()

            initial_version = None
            if create_initial_version:
                initial_version = cls.create_initial_version(concept)
                if initial_version.id:
                    if not concept._index:
                        concept.latest_version_id = initial_version.id
                    initial_version.set_locales(names, ConceptName)
                    initial_version.set_locales(descriptions, ConceptDescription)
                    initial_version.sources.set([parent])

            concept.sources.set([parent])

            if mappings_payload:
                mappings_result, has_mapping_errors = concept.create_mappings(mappings_payload)
                if has_mapping_errors:
                    raise ValidationError('Error(s) occurred while creating mappings.')

            if get(settings, 'TEST_MODE', False):
                update_mappings_concept(concept.id)
            else:
                update_mappings_concept.apply_async((concept.id,), queue='default', permanent=False)

            if parent_concept_uris and not skip_hierarchy_tasks:
                if get(settings, 'TEST_MODE', False):
                    process_hierarchy_for_new_concept(
                        concept.id, get(initial_version, 'id'), parent_concept_uris, create_parent_version)
                else:
                    args = (concept.id, get(initial_version, 'id'), parent_concept_uris, create_parent_version)
                    transaction.on_commit(lambda: process_hierarchy_for_new_concept.apply_async(
                        args, queue='concurrent', permanent=False), robust=True)
            if create_initial_version and concept._counted is True:
                parent.update_concepts_count()
            concept.set_checksums(sync=sync_checksum)
        except ValidationError as ex:
            if mappings_result:
                concept._remove_mappings_just_created(mappings_result)
            if get(initial_version, 'id'):
                initial_version.delete()
            if concept.id:
                concept.delete()
            if not has_mapping_errors:
                concept.errors.update(Concept.get_validation_errors(ex))
            if has_mapping_errors:
                concept.errors['mappings'] = concept._get_errors_from_mappings(mappings_result)
        except (IntegrityError, ValueError) as ex:
            if mappings_result:
                concept._remove_mappings_just_created(mappings_result)
            if get(initial_version, 'id'):
                initial_version.delete()
            if concept.id:
                concept.delete()
            concept.errors.update({'__all__': ex.args})
            if has_mapping_errors:
                concept.errors['mappings'] = concept._get_errors_from_mappings(mappings_result)

        return concept

    def update_versioned_object(self):
        concept = self.versioned_object
        concept.extras = self.extras
        concept.remove_locales()
        concept.set_locales(self.names.all(), ConceptName)
        concept.set_locales(self.descriptions.all(), ConceptDescription)
        if not get(self, '_isolated'):  # a seeding import sets HEAD's parents when it commits the version
            concept.parent_concepts.set(self.parent_concepts.all())
        concept.concept_class = self.concept_class
        concept.datatype = self.datatype
        concept.retired = self.retired
        concept.retire_reason = self.retire_reason
        concept.external_id = self.external_id or concept.external_id
        concept.updated_by_id = self.updated_by_id
        concept.save()
        concept.set_checksums()

    def post_version_create(self, parent, parent_concept_uris):
        if self.id:
            self.version = str(self.id)
            self.save()
            self.set_locales(self.cloned_names, ConceptName)
            self.set_locales(self.cloned_descriptions, ConceptDescription)
            self.cloned_names = []
            self.cloned_descriptions = []
            self.clean()  # clean here to validate locales that can only be saved after obj is saved
            self.update_versioned_object()
            self.sources.set([parent])
            self._unsaved_parent_concept_uris = parent_concept_uris

    def _process_prev_latest_version_hierarchy(self, prev_latest, add_prev_version_children=True):
        if add_prev_version_children:
            task = process_hierarchy_for_new_parent_concept_version
            if get(settings, 'TEST_MODE', False):
                task(prev_latest.id, self.id)
            else:  # once this version is committed, so the task finds it
                args = (prev_latest.id, self.id)
                transaction.on_commit(lambda: task.apply_async(args, queue='concurrent', permanent=False), robust=True)

    def _process_latest_version_hierarchy(self, prev_latest, parent_concept_uris=None, create_parent_version=True):
        if get(self, '_isolated'):  # a seeding import links the hierarchy when it commits the version
            return
        if parent_concept_uris is not None:  # linked now, so an edit saved before the task runs inherits them
            self.parent_concepts.set(compact(
                parent.get_latest_version() for parent in Concept.get_hierarchy_concepts(parent_concept_uris)))
        task = process_hierarchy_for_concept_version
        args = (self.id, get(prev_latest, 'id'), parent_concept_uris, create_parent_version)
        if get(settings, 'TEST_MODE', False):
            task(*args)
        else:  # once this version is committed, so the task finds it
            transaction.on_commit(lambda: task.apply_async(args, queue='concurrent', permanent=False), robust=True)

    @staticmethod
    def validate_locales_limit(names, descriptions):
        if len(names) > MAX_LOCALES_LIMIT:
            raise ValidationError({'names': [MAX_NAMES_LIMIT]})
        if len(descriptions) > MAX_LOCALES_LIMIT:
            raise ValidationError({'descriptions': [MAX_DESCRIPTIONS_LIMIT]})

    def get_unidirectional_mappings_for_collection(self, collection_url, collection_version=HEAD):
        from core.mappings.models import Mapping
        return Mapping.objects.filter(
            from_concept__uri__startswith=drop_version(self.uri),
            expansion_set__collection_version__uri__startswith=collection_url,
            expansion_set__collection_version__version=collection_version
        )

    def get_indirect_mappings_for_collection(self, collection_url, collection_version=HEAD):
        from core.mappings.models import Mapping
        return Mapping.objects.filter(
            to_concept__uri__startswith=drop_version(self.uri),
            expansion_set__collection_version__uri__startswith=collection_url,
            expansion_set__collection_version__version=collection_version
        )

    def get_unidirectional_mappings(self):
        return self.__get_mappings_from_relation('mappings_from')

    def get_indirect_mappings(self):
        return self.__get_mappings_from_relation('mappings_to')

    def __get_mappings_from_relation(self, relation_manager, is_latest=False):
        key = 'from_concept_id__in' if relation_manager == 'mappings_from' else 'to_concept_id__in'
        filters = {key: list(set(compact([self.id, self.versioned_object_id, get(self.get_latest_version(), 'id')])))}

        from core.mappings.models import Mapping
        mappings = Mapping.objects.filter(parent_id=self.parent_id, **filters)

        mappings = mappings.filter(is_latest_version=True) if is_latest else mappings.filter(
            id=F('versioned_object_id'))
        if self.is_versioned_object or self.is_latest_version:  # HEAD's: not those dropped from it
            mappings = mappings.filter(is_active=True)
        return mappings

    def get_version_mappings(self, repo_version, include_indirect=False):
        """The mappings of repo_version from this concept, and with include_indirect those to it."""
        criteria = Q(from_concept__versioned_object_id=self.versioned_object_id)
        if include_indirect:
            criteria |= Q(to_concept__versioned_object_id=self.versioned_object_id)
        return repo_version.mappings.filter(criteria, is_active=True)

    def get_bidirectional_mappings(self):
        return self.get_unidirectional_mappings() | self.get_indirect_mappings()

    def get_bidirectional_mappings_for_collection(self, collection_url, collection_version=HEAD):
        queryset = self.get_unidirectional_mappings_for_collection(
            collection_url, collection_version
        ) | self.get_indirect_mappings_for_collection(
            collection_url, collection_version
        )

        return queryset.distinct()

    @staticmethod
    def get_latest_versions_for_queryset(concepts_qs):
        """Takes any concepts queryset and returns queryset of latest_version of each of those concepts"""

        if concepts_qs is None or not concepts_qs.exists():
            return Concept.objects.none()

        criteria_fields = list(concepts_qs.values('parent_id', 'mnemonic'))
        criterion = [models.Q(**attrs, is_latest_version=True) for attrs in criteria_fields]
        query = criterion.pop()
        for criteria in criterion:
            query |= criteria

        return Concept.objects.filter(query)

    def update_mappings(self):
        # Updates mappings where mapping.to_concept or mapping.from_concepts matches concept's mnemonic and parent
        # only mappings whose last saver can view this concept's repo; others keep the external code, as on save
        from core.mappings.models import Mapping
        parent_uris = self.parent.get_mapping_link_uris()
        can_view = self.parent.get_view_access_criteria('updated_by')

        Mapping.objects.filter(
            can_view, to_concept_code=self.mnemonic, to_source_url__in=parent_uris, to_concept__isnull=True
        ).update(to_concept=self)

        Mapping.objects.filter(
            can_view, from_concept_code=self.mnemonic, from_source_url__in=parent_uris, from_concept__isnull=True
        ).update(from_concept=self)

    @classmethod
    def get_mapped_codes_actions(cls, ids):
        """Partial updates of these concepts' mapped codes, the fields their documents build from their mappings."""
        from core.concepts.documents import ConceptDocument, MappedCodes
        index_name = ConceptDocument()._index._name  # pylint: disable=protected-access
        concepts = list(cls.objects.filter(id__in=ids))
        mapped_codes = MappedCodes(concepts)
        for concept in concepts:
            yield {
                '_op_type': 'update', '_index': index_name, '_id': concept.id, 'retry_on_conflict': 3,
                'doc': mapped_codes.get_fields(concept),
            }

    @staticmethod
    def get_latest_flags_fields(instances):
        """
        The mapped codes prepare() gives these rows now, by row id (MappedCodes), release_map_codes included: once a row
        isn't the latest, its own codes come from its public releases rather than HEAD, and so do the releases listed.
        """
        from core.concepts.documents import MappedCodes
        mapped_codes = MappedCodes(instances)
        return {instance.id: mapped_codes.get_fields(instance) for instance in instances}

    @classmethod
    def get_unreleased_older_ids(cls, versioned_object_ids):
        """
        The ids of these concepts' older rows (not the versioned object or the latest version) that no source release
        holds, such as a version only a collection holds. Their docs read HEAD's codes (MappedCodes), so a change to
        HEAD's mappings refreshes them as it does HEAD's rows (OpenConceptLab/ocl_online#703).
        """
        older_ids = set(cls.objects.filter(
            versioned_object_id__in=versioned_object_ids, is_latest_version=False
        ).exclude(id=F('versioned_object_id')).values_list('id', flat=True))
        return older_ids - set(cls.sources.through.objects.filter(
            concept_id__in=older_ids).exclude(source__version=HEAD).values_list('concept_id', flat=True))

    @classmethod
    def index_mapped_codes(cls, queryset):
        """
        Updates just the mapped codes in these concepts' documents after their mappings changed, instead of
        reindexing (and re-embedding) the whole documents. Documents not in the index yet are fully indexed.
        """
        from core.concepts.documents import ConceptDocument
        return cls.batch_index_partial_by_ids(queryset, ConceptDocument, cls.get_mapped_codes_actions, refresh=False)

    def get_viewable_hierarchy_concept_urls(self, relation, user, repo_version=None):
        """
        parent_concept_urls or child_concept_urls (`relation`), of concepts in repos `user` can view; with
        repo_version, those in that version.
        """
        if repo_version:
            queryset = self.get_version_hierarchy_queryset(relation, repo_version)
            return list(self.get_viewable(queryset, user).values_list('versioned_object__uri', flat=True))
        return list(self.get_viewable(
            self.get_hierarchy_related_queryset(relation), user).values_list('uri', flat=True))

    @property
    def parent_concept_urls(self):
        return self.get_hierarchy_concept_urls('parent_concepts')

    @property
    def child_concept_urls(self):
        return self.get_hierarchy_concept_urls('child_concepts')

    def get_hierarchy_concept_urls(self, relation):
        return list(self.get_hierarchy_related_queryset(relation).values_list('uri', flat=True))

    def get_hierarchy_queryset(self, relation, repo_version, filters):
        """$cascade's hierarchy step from this concept: get_level_hierarchy_queryset for a level of one"""
        return Concept.get_level_hierarchy_queryset([self], relation, repo_version, filters)

    @staticmethod
    def get_level_hierarchy_queryset(concepts, relation, repo_version, filters, children_by_id=False):
        """
        $cascade's hierarchy step from a whole level of concepts at once, among the repo version's concepts
        (`filters`): HEAD rows at a source's HEAD, otherwise matched by concept (get_version_hierarchy_queryset). It
        answers with what each concept's own step would, together, in one query, unless children_by_id
        (get_level_version_hierarchy_queryset).
        """
        is_collection = repo_version.is_collection
        if repo_version.is_head and not is_collection:
            return Concept.get_level_hierarchy_related_queryset(concepts, relation).filter(**filters)
        return Concept.get_level_version_hierarchy_queryset(  # deleted rows are no part of a version's hierarchy here
            concepts, relation, Concept.objects.filter(**filters, is_active=True), as_at_head=is_collection,
            children_by_id=children_by_id)

    @staticmethod
    def get_level_hierarchy_ids(concepts):
        """The rows whose hierarchy links count as the concepts' own: each one, its HEAD and its latest version."""
        ids = {concept.id for concept in concepts}
        ids.update(concept.versioned_object_id for concept in concepts if concept.is_latest_version)
        heads = [concept for concept in concepts if concept.is_versioned_object]
        # a query can annotate a HEAD row's latest version as hierarchy_latest_version_id (newest_latest_version_id)
        ids.update(concept.hierarchy_latest_version_id for concept in heads
                   if concept.__dict__.get('hierarchy_latest_version_id'))
        heads = [concept.id for concept in heads if 'hierarchy_latest_version_id' not in concept.__dict__]
        if heads:  # each one's get_latest_version: its newest active latest version, never itself
            ids.update(Concept.objects.filter(
                versioned_object_id__in=heads, is_latest_version=True, is_active=True
            ).exclude(id=F('versioned_object_id')).order_by('versioned_object_id', '-created_at').distinct(
                'versioned_object_id').values_list('id', flat=True))
        return ids

    def get_same_content_ids(self):
        """This concept's rows with its content: itself, and for HEAD or the latest version, both of them."""
        return Concept.get_level_hierarchy_ids([self])

    def get_collection_versions_holding(  # pylint: disable=too-many-arguments
            self, user, owner_filters=None, released=None, any_version=False, annotate=True):
        """
        The collection versions `user` can view whose default expansion holds this concept's content
        (get_same_content_ids), or with any_version any row of it. An expansion a version no longer uses isn't its
        content. owner_filters narrows them to an owner (None: every owner); released keeps released versions, or
        unreleased ones and HEAD. With annotate, each carries concept_version_url, the uri of the row it holds (one
        with this content if it holds several, else the newest).
        """
        from core.collections.models import Collection, Expansion
        same_ids = self.get_same_content_ids()
        held_ids = same_ids
        if any_version:  # this content's rows, and the other rows still active: a deleted version can't be opened
            held_ids = list(same_ids | set(Concept.objects.filter(
                versioned_object_id=self.versioned_object_id, is_active=True).values_list('id', flat=True)))
        held_rows = Expansion.concepts.through.objects.filter(concept_id__in=held_ids)
        # from the rows held to their expansions: a join on the expansion's version and uri together is misestimated
        default_expansion = Expansion.objects.filter(
            collection_version_id=OuterRef('id'), uri=OuterRef('expansion_uri'),
            id__in=held_rows.values('expansion_id'))
        held = held_rows.filter(
            expansion__collection_version_id=OuterRef('id'), expansion__uri=OuterRef('expansion_uri')
        ).order_by(
            models.Case(models.When(concept_id__in=same_ids, then=0), default=1), '-concept_id'
        ).values('concept__uri')[:1]
        queryset = Collection.objects.filter(Exists(default_expansion), **(owner_filters or {}))
        if annotate:  # a CSV export writes values(), which can't carry annotations
            queryset = queryset.select_related('organization', 'user').annotate(concept_version_url=Subquery(held))
        if released is not None:
            is_released = Q(released=True) & ~Q(version=HEAD)
            queryset = queryset.filter(is_released if released else ~is_released)
        return Collection.get_viewable(queryset, user)

    def get_hierarchy_related_queryset(self, relation):
        """
        The HEADs of the concepts linked through relation, in one query. Read from HEAD, concepts dropped from HEAD
        are left out.
        """
        return Concept.get_level_hierarchy_related_queryset([self], relation)

    @staticmethod
    def get_level_hierarchy_related_queryset(concepts, relation):
        """get_hierarchy_related_queryset of each concept, together: of a HEAD row, only the active ones"""
        own, other = {'child_concepts': ('parent', 'child'), 'parent_concepts': ('child', 'parent')}[relation]
        parts = []
        for is_head in (True, False):
            rows = [concept for concept in concepts if concept.is_versioned_object == is_head]
            if rows:
                links = HierarchicalConcepts.objects.filter(**{f'{own}_id__in': Concept.get_level_hierarchy_ids(rows)})
                queryset = Concept.objects.filter(id__in=links.values(f'{other}__versioned_object_id'))
                parts.append(queryset.filter(is_active=True) if is_head else queryset)
        if len(parts) == 1:
            return parts[0]
        if not parts:
            return Concept.objects.none()
        return Concept.objects.filter(id__in=parts[0].values('id').union(parts[1].values('id'), all=True))

    @staticmethod
    def annotate_has_children(queryset, repo_version=None):
        """
        has_children for each row as part of the list query, by the same rules as the has_children property; with
        repo_version, whether the row has children in that version.
        """
        if repo_version:
            return queryset.annotate(has_children_annotated=Exists(repo_version.concepts.filter(
                parent_concepts__versioned_object_id=OuterRef('versioned_object_id'))))
        own = HierarchicalConcepts.objects.filter(parent_id=OuterRef('id'))
        of_head = HierarchicalConcepts.objects.filter(parent_id=OuterRef('versioned_object_id'))
        of_latest = HierarchicalConcepts.objects.filter(
            parent_id=Subquery(Concept.newest_latest_version_id(OuterRef('id'))))
        return queryset.annotate(
            has_children_annotated=Exists(own) | (Q(is_latest_version=True) & Exists(of_head)) |
            (Q(id=F('versioned_object_id')) & Exists(of_latest)))

    @staticmethod
    def get_import_hierarchy_map(input_list, include_parentless=False):
        hierarchy_map = {}
        for line in input_list:
            if (line.get('type', '') or '').lower() != 'concept':
                continue
            parent_urls = line.get('parent_concept_urls') or []
            concept_id = line.get('id')
            owner = line.get('owner')
            source = line.get('source')
            if (parent_urls or include_parentless) and concept_id and owner and source:
                owner_type = (line.get('owner_type', '') or '').lower()
                owner_prefix = 'users' if owner_type == 'user' else 'orgs'  # as the concept importer reads it
                if not is_url_encoded_string(concept_id):
                    concept_id = encode_string(concept_id, safe='')
                hierarchy_map[f'/{owner_prefix}/{owner}/sources/{source}/concepts/{concept_id}/'] = parent_urls
        return hierarchy_map

    @classmethod
    def reconcile_import_hierarchy(cls, hierarchy_map, user, replace_head=False):
        ImportHierarchy.from_uri_map(hierarchy_map, user, seed=replace_head).apply(replace_head)

    @classmethod
    def get_hierarchy_concepts(cls, uris):
        """
        The active concepts these URLs name, to link or version as parents, as ImportHierarchy resolves them: a
        version's URL names that version's concept, and a concept's URL the one it resolves to (RESOLVE_ORDER).
        """
        ids = {concept_id for concept_id, _ in ImportHierarchy.resolve_parents(set(uris or [])).values()}
        return cls.objects.filter(id__in=ids, is_active=True).order_by('id')  # one lock order for tasks

    @classmethod
    def lock_hierarchy_concepts(cls, uris):
        """Holds the rows of the concepts these URLs name until the transaction ends, taken in one order."""
        list(cls.get_hierarchy_concepts(uris).select_for_update(no_key=True).values_list('id', flat=True))

    @classmethod
    def get_versioned_objects_by_uri(cls, uris, active_only=False):
        """
        uri -> (versioned object id, source id). A URL more than one versioned object has resolves as RESOLVE_ORDER
        says, to the row the importers write to, so an import's hierarchy links the concepts it wrote. active_only:
        not to a concept a seed dropped, which the importers would write to again.
        """
        resolved = {}
        active = {'is_active': True} if active_only else {}
        for batch in chunks(sorted(uris), 5000):
            for uri, concept_id, source_id in cls.objects.filter(
                    uri__in=batch, id=F('versioned_object_id'), **active
            ).order_by(*cls.RESOLVE_ORDER).values_list('uri', 'id', 'parent_id'):
                resolved.setdefault(uri, (concept_id, source_id))
        return resolved

    @classmethod
    def get_latest_version_ids_by_versioned_object_id(cls, versioned_object_ids):
        latest = {}
        for batch in chunks(sorted(compact(versioned_object_ids)), 5000):
            for versioned_object_id, concept_id in cls.objects.filter(
                    versioned_object_id__in=batch, is_latest_version=True, is_active=True
            ).exclude(id=F('versioned_object_id')).order_by('created_at', 'id').values_list(
                    'versioned_object_id', 'id'):
                latest[versioned_object_id] = concept_id
        return latest

    def get_version_hierarchy_queryset(self, relation, repo_version, members=None, as_at_head=False):
        """
        The concepts one step up ('parent_concepts') or down ('child_concepts') from this one in a repo version,
        matched by concept: a link names one row of a concept, and the step answers with the version's rows of it,
        whichever row the link names. Children: the version's rows that link to any row of this concept. Parents:
        those the version's rows of this concept link to; in the version views (no `members`, a source version's
        concepts), those its first row links to. `members`: the concepts the cascade walks. With as_at_head (a
        collection's expansion, which can hold HEAD rows), each member's links are those get_level_hierarchy_ids reads
        for it: a latest version also has its HEAD's, and a HEAD its latest version's; a reverse cascade also reads
        this concept's own row, which can come from another expansion. Each set of rows is a union, not an OR, so each
        part is read through its index.
        """
        if members is None:
            members = repo_version.concepts.all()
            if relation == 'parent_concepts':
                member = members.filter(versioned_object_id=self.versioned_object_id).first()
                if not member:
                    return Concept.objects.none()
                return members.filter(versioned_object_id__in=member.parent_concepts.values('versioned_object_id'))
        return Concept.get_level_version_hierarchy_queryset([self], relation, members, as_at_head)

    @staticmethod
    def get_level_version_hierarchy_queryset(concepts, relation, members, as_at_head=False, children_by_id=False):
        """
        get_version_hierarchy_queryset among `members` from a whole level of concepts at once: what each one's own
        step answers, together. children_by_id reads a large level's child links here, all of them, whatever limits
        the queryset later: only for a walk that keeps every child.
        """
        versioned_object_ids = {concept.versioned_object_id for concept in concepts}
        if relation == 'parent_concepts':
            own_rows = members.filter(versioned_object_id__in=versioned_object_ids)
            linking_rows = own_rows.values('id')
            if as_at_head:  # each row's links as get_level_hierarchy_ids reads them, each concept's own row's too
                parts = []
                own = Concept.objects.filter(id__in={concept.id for concept in concepts}, is_active=True)
                for rows in (own_rows, own):
                    parts += [rows.values('id'), rows.filter(is_latest_version=True).values('versioned_object_id'),
                              rows.filter(id=F('versioned_object_id')).annotate(latest_id=Subquery(
                                  Concept.newest_latest_version_id('versioned_object_id'))).values('latest_id')]
                linking_rows = parts[0].union(*parts[1:], all=True)
            return members.filter(versioned_object_id__in=HierarchicalConcepts.objects.filter(
                child_id__in=linking_rows).values('parent__versioned_object_id'))
        if not children_by_id or len(versioned_object_ids) <= Concept.CHILDREN_IN_ONE_QUERY_LIMIT:
            return members.filter(id__in=Concept.get_linking_child_ids(
                HierarchicalConcepts.objects.filter(parent__versioned_object_id__in=versioned_object_ids), as_at_head))
        parent_ids = list(Concept.objects.filter(
            versioned_object_id__in=versioned_object_ids).values_list('id', flat=True))
        child_ids = set()
        for batch in chunks(parent_ids, Concept.CASCADE_BATCH_SIZE):
            child_ids.update(Concept.get_linking_child_ids(
                HierarchicalConcepts.objects.filter(parent_id__in=batch), as_at_head))
        return members.filter(id__in=child_ids)

    @staticmethod
    def get_linking_child_ids(links, as_at_head=False):
        """The ids of the rows whose own links these are: each link's child row, or with as_at_head, the rows
        get_level_hierarchy_ids reads the link for"""
        child_ids = links.values_list('child_id', flat=True)
        if not as_at_head:
            return child_ids
        # a HEAD row's are its newest active latest version's: a link whose child row is an active latest version
        # with no newer one (two with one created_at both count). A join and NOT EXISTS, which reads the latest
        # versions only, not a subquery per link: a wide LOINC parent has links from every row of each child.
        newer_latest = Concept.objects.filter(
            versioned_object_id=OuterRef('child__versioned_object_id'), is_latest_version=True, is_active=True,
            created_at__gt=OuterRef('child__created_at'))
        return child_ids.union(
            Concept.objects.filter(is_latest_version=True, versioned_object_id__in=links.filter(
                child_id=F('child__versioned_object_id')).values('child_id')).values_list('id', flat=True),
            links.filter(child__is_latest_version=True, child__is_active=True).filter(
                ~Exists(newer_latest)).values_list('child__versioned_object_id', flat=True),
            all=True)

    @staticmethod
    def newest_latest_version_id(versioned_object_id):
        """The newest active latest version of the versioned object an outer query's field names, as
        get_latest_version finds it."""
        return Concept.objects.filter(
            versioned_object_id=OuterRef(versioned_object_id), is_latest_version=True, is_active=True
        ).order_by('-created_at').values('id')[:1]

    def child_concept_queryset(self):
        return self.get_hierarchy_related_queryset('child_concepts')

    @property
    def children_concepts_count(self):
        return self.child_concept_queryset().count()

    @property
    def has_children(self):
        if 'has_children_annotated' in self.__dict__:
            return self.has_children_annotated
        result = self.child_concepts.exists()

        if not result and self.is_latest_version:
            result = self.versioned_object.child_concepts.exists()
        elif not result and self.is_versioned_object:
            result = self.get_latest_version().child_concepts.exists()

        return result

    @property
    def parent_concepts_count(self):
        return self.parent_concept_queryset().count()

    def parent_concept_queryset(self):
        return self.get_hierarchy_related_queryset('parent_concepts')

    def get_hierarchy_path(self, user=None):
        """The URLs from the top of the hierarchy down to this concept's parent, through parents in repos `user`
        (None for the public) can view."""
        result = []
        parent_concept = self.get_viewable(self.parent_concepts.all(), user).first()
        while parent_concept is not None:
            result.append(drop_version(parent_concept.uri))
            parent_concept = self.get_viewable(parent_concept.parent_concepts.all(), user).first()

        result.reverse()
        return result

    @staticmethod
    def __get_omit_from_version(omit_if_exists_in):
        if omit_if_exists_in:
            omit_from_version, _ = ConceptContainerModel.resolve_expression_to_version(omit_if_exists_in)
            if omit_from_version.id:
                return omit_from_version

        return None

    @staticmethod
    def __get_omit_from_version_criteria(omit_if_exists_in, equivalency_map_types_criteria=None):
        repo_version = Concept.__get_omit_from_version(omit_if_exists_in)
        concepts_criteria = Q()
        mappings_criteria = Q()
        if repo_version:
            if repo_version.is_collection:
                repo_version = get(repo_version, 'expansion')
            if repo_version:
                concepts_qs = repo_version.concepts.values_list('versioned_object_id', flat=True)
                mappings_qs = repo_version.mappings.values_list('versioned_object_id', flat=True)
                concepts_criteria = Q(versioned_object_id__in=concepts_qs)
                mappings_criteria = Q(versioned_object_id__in=mappings_qs)
                if equivalency_map_types_criteria:
                    concepts_criteria |= Q(
                        versioned_object_id__in=repo_version.mappings.filter(
                            equivalency_map_types_criteria
                        ).filter(to_concept_id__isnull=False).values_list('to_concept__versioned_object_id', flat=True))

        return concepts_criteria, mappings_criteria

    @staticmethod
    def _get_cascade_mappings_criteria(map_types, exclude_map_types):
        criteria = Q()
        if map_types:
            criteria &= Q(map_type__in=compact(map_types.split(',')))
        if exclude_map_types:
            criteria &= ~Q(map_type__in=compact(exclude_map_types.split(',')))
        return criteria

    @staticmethod
    def _get_return_map_types_criteria(return_map_types, default_criteria):
        if return_map_types in ['False', 'false', False, '0', 0]:  # no mappings to be returned
            criteria = False
        elif return_map_types:
            criteria = Q() if return_map_types == ALL else Q(
                map_type__in=compact(return_map_types.split(',')))
        else:
            criteria = default_criteria

        return criteria

    @staticmethod
    def _get_equivalency_map_types_criteria(equivalency_map_types):
        criteria = Q()
        if equivalency_map_types:
            criteria = Q(map_type__in=compact(equivalency_map_types.split(',')))
        return criteria

    def cascade(  # pylint: disable=too-many-arguments,too-many-locals
            self, repo_version=None, source_mappings=True, source_to_concepts=True,
            map_types=None, exclude_map_types=None, return_map_types=ALL, equivalency_map_types=None,
            cascade_mappings=True, cascade_hierarchy=True, cascade_levels=ALL,
            include_retired=False, reverse=False, omit_if_exists_in=None,
            include_self=True, max_results=1000, max_results_strict=False, expansion=None,
    ):
        """
        Walks one level at a time, each level in one step (get_level_cascaded_resources), so a walk's queries grow
        with its depth, not its size. In a collection version, `expansion` is the expansion it walks; by default the
        version's default one. `max_results` is checked between levels, so one wide level can return far more. With
        `max_results_strict` the walk stops as soon as the running total reaches `max_results`, even mid-level: it
        keeps the nearest entries (every level before, then the cut level's mappings and concepts by id, mappings
        first) and says it was truncated ($clone uses it to know it is over its budget).
        """
        from core.mappings.models import Mapping
        only_self = {
            'concepts': Concept.objects.filter(id=self.id) if include_self else Concept.objects.none(),
            'mappings': Mapping.objects.none()
        }
        if cascade_levels == 0 or not repo_version:
            return only_self

        if isinstance(repo_version, str):  # assumes its cascaded under source version, usage via collection-reference
            source_versions = self.sources.filter(version=decode_string(repo_version))
            if source_versions.count() != 1:
                return only_self
            repo_version = source_versions.first()

        walk = Concept.walk_cascade(
            [self.id], repo_version, map_types=map_types, exclude_map_types=exclude_map_types,
            return_map_types=return_map_types, equivalency_map_types=equivalency_map_types,
            cascade_levels=cascade_levels, omit_if_exists_in=omit_if_exists_in, max_results=max_results,
            max_results_strict=max_results_strict, source_mappings=source_mappings,
            source_to_concepts=source_to_concepts, cascade_mappings=cascade_mappings,
            cascade_hierarchy=cascade_hierarchy, include_retired=include_retired, reverse=reverse, expansion=expansion)
        if not walk['started']:
            return only_self
        return {
            'concepts': Concept.objects.filter(id__in=walk['concept_ids']),
            'mappings': Mapping.objects.filter(id__in=walk['mapping_ids']).order_by('map_type', 'sort_weight'),
            'truncated': walk['truncated']
        }

    @staticmethod
    def cascade_from_each(concept_ids, repo_version, cascade_levels=ALL, max_results=1000, **kwargs):
        """
        (concept ids, mapping ids): what `cascade` from each of these rows, one per concept, answers, together. One
        walk from all of them where that can't change the answer: for one level, which max_results never cuts, or with
        no max_results. Otherwise a walk from each, as max_results caps each walk on its own.
        """
        concept_ids = list(concept_ids)
        if len(concept_ids) > 1 and (cascade_levels in (0, 1) or max_results is None):
            walk = Concept.walk_cascade(
                concept_ids, repo_version, cascade_levels=cascade_levels, max_results=None, **kwargs)
            if walk:
                return walk['concept_ids'], walk['mapping_ids']

        reached_concept_ids, reached_mapping_ids = set(), set()
        for concept in Concept.get_cascade_rows(concept_ids):
            result = concept.cascade(
                repo_version=repo_version, cascade_levels=cascade_levels, max_results=max_results, **kwargs)
            reached_concept_ids.update(result['concepts'].values_list('id', flat=True))
            reached_mapping_ids.update(result['mappings'].values_list('id', flat=True))
        return reached_concept_ids, reached_mapping_ids

    @staticmethod
    def walk_cascade(  # pylint: disable=too-many-arguments,too-many-locals
            start_ids, repo_version, map_types=None, exclude_map_types=None, return_map_types=ALL,
            equivalency_map_types=None, cascade_levels=ALL, omit_if_exists_in=None, max_results=None,
            max_results_strict=False, **step_options
    ):
        """
        The walk of `cascade`, from one row or from several at once: {'concept_ids', 'mapping_ids', 'truncated',
        'started': whether any start is walked}. A start the omit repo holds isn't, and adds only itself. Each concept
        is walked once, at its shortest distance from any start, so several starts reach what their own walks reach
        together. None when that may not hold: they reach a second row of a concept (may_walks_differ).
        `max_results` caps the whole walk.
        """
        from core.collections.models import Collection
        mappings_criteria = Concept._get_cascade_mappings_criteria(map_types, exclude_map_types)
        omit_concepts_criteria, omit_mappings_criteria = Concept.__get_omit_from_version_criteria(
            omit_if_exists_in, Concept._get_equivalency_map_types_criteria(equivalency_map_types))
        is_strict = max_results_strict and max_results is not None
        step_options = {
            **step_options, 'children_by_id': len(start_ids) > 1 and not is_strict,
            'repo_version': repo_version, 'is_collection': repo_version.__class__ == Collection,
            'mappings_criteria': mappings_criteria,
            'return_map_types_criteria': Concept._get_return_map_types_criteria(return_map_types, mappings_criteria)
        }
        concept_ids, mapping_ids = set(start_ids), set()
        new_ids = set(start_ids)
        if omit_concepts_criteria:
            for batch in chunks(sorted(start_ids), Concept.CASCADE_BATCH_SIZE):
                new_ids.difference_update(
                    Concept.objects.filter(omit_concepts_criteria).filter(id__in=batch).values_list('id', flat=True))
        started, truncated = bool(new_ids), False
        starts = {}  # versioned object id: the row it started from
        walked = set()  # the versioned objects walked

        level = cascade_levels
        while new_ids and (level == ALL or level > 0):
            if walked and max_results is not None and len(concept_ids) + len(mapping_ids) >= max_results:
                break  # not strict: the levels walked so far, however far past max_results the last took them
            rows = list(Concept.get_cascade_rows(new_ids))
            if len(start_ids) > 1 and Concept.may_walks_differ(rows, walked, starts):
                return None
            frontier = [row for row in rows if row.versioned_object_id not in walked]
            if not frontier:
                break
            starts = starts or {row.versioned_object_id: row for row in frontier}
            walked.update(row.versioned_object_id for row in frontier)
            new_ids = set()
            # a strict walk is cut by id across the whole level, so it's never read in batches
            for batch in chunks(frontier, len(frontier) if is_strict else Concept.CASCADE_BATCH_SIZE):
                step = Concept.get_level_cascaded_resources(batch, **step_options)
                mappings = step['mappings'].exclude(omit_mappings_criteria)
                if is_strict:
                    # this level's new entries, mappings first, as in the hierarchy view; no more than there's room for
                    room = max(max_results - len(concept_ids) - len(mapping_ids), 0)
                    new_mapping_ids = list(mappings.exclude(
                        id__in=mapping_ids).order_by('id').values_list('id', flat=True)[:room])
                    new_ids.update(Concept.get_reached_ids(
                        step, omit_concepts_criteria, concept_ids, room - len(new_mapping_ids)))
                    mapping_ids.update(new_mapping_ids)
                    truncated = len(new_mapping_ids) + len(new_ids) >= room  # a wider level, or one more, is left out
                else:
                    new_ids.update(Concept.get_reached_ids(step, omit_concepts_criteria))
                    mapping_ids.update(mappings.values_list('id', flat=True))
            new_ids -= concept_ids
            concept_ids |= new_ids
            if truncated:
                break
            level = level if level == ALL else level - 1

        return {'concept_ids': concept_ids, 'mapping_ids': mapping_ids, 'truncated': truncated, 'started': started}

    @staticmethod
    def get_cascade_rows(concept_ids):
        """These rows, in batches, with only the fields a cascade reads"""
        for batch in chunks(sorted(concept_ids), Concept.CASCADE_BATCH_SIZE):
            yield from Concept.objects.filter(id__in=batch).only('id', 'versioned_object_id', 'is_latest_version')

    @staticmethod
    def may_walks_differ(rows, walked, starts):
        """
        Whether, once a walk from several starts reaches these rows, a walk from each may answer otherwise. Each walks
        the first row of a concept it reaches, so two may walk different rows of one. That's no different for the HEAD
        row of a concept started from at another row, if its step reads no links or mappings the start's doesn't.
        """
        frontier = [row for row in rows if row.versioned_object_id not in walked]
        if len({row.versioned_object_id for row in frontier}) < len(frontier):
            return True
        repeated = [row for row in rows if row.versioned_object_id in walked]
        if any(not row.is_versioned_object or row.versioned_object_id not in starts for row in repeated):
            return True
        return any(
            not Concept.get_level_hierarchy_ids(batch) <= Concept.get_level_hierarchy_ids(
                [starts[row.versioned_object_id] for row in batch])
            for batch in chunks(repeated, Concept.CASCADE_BATCH_SIZE))

    def cascade_as_hierarchy(  # pylint: disable=too-many-arguments,too-many-locals,unused-argument,too-many-statements,too-many-branches
            self, repo_version=None, source_mappings=True, source_to_concepts=True,
            map_types=None, exclude_map_types=None, return_map_types=ALL, equivalency_map_types=None,
            cascade_mappings=True, cascade_hierarchy=True, cascade_levels=ALL,
            include_retired=False, reverse=False, omit_if_exists_in=None,
            include_self=True, max_results=1000, max_results_strict=False, expansion=None
    ):
        """
        Walks one level at a time, each concept's entries under it. With `max_results_strict` the walk stops once
        `max_results` entries are collected, trimming the last concept's entries to fit (mappings first, then its
        concepts by id, reading no more than fit); concepts left unvisited keep `terminal=None`.
        """
        from core.mappings.models import Mapping
        self.cascaded_entries = {'concepts': Concept.objects.none(), 'mappings': Mapping.objects.none()}

        if cascade_levels == 0 or not repo_version:
            return self

        mappings_criteria = self._get_cascade_mappings_criteria(map_types, exclude_map_types)
        return_map_types_criteria = self._get_return_map_types_criteria(return_map_types, mappings_criteria)
        equivalency_map_types_criteria = self._get_equivalency_map_types_criteria(equivalency_map_types)
        omit_concepts_criteria, omit_mappings_criteria = self.__get_omit_from_version_criteria(
            omit_if_exists_in, equivalency_map_types_criteria)

        if omit_concepts_criteria and Concept.objects.filter(omit_concepts_criteria).filter(
                versioned_object_id=self.versioned_object_id).exists():
            return self

        if isinstance(repo_version, str):  # assumes its cascaded under source version, may never happen
            source_versions = self.sources.filter(version=decode_string(repo_version))
            if source_versions.count() != 1:
                return self
            repo_version = source_versions.first()
            is_collection = False
        else:
            from core.collections.models import Collection
            is_collection = repo_version.__class__ == Collection

        self.current_level = 0
        levels = {self.current_level: [self]}

        def has_entries(entries):
            return entries is not None and (bool(len(entries['concepts'])) or entries['mappings'].exists())

        cascaded = {}
        stopped = []
        collected = [1]  # the root

        def fit_to_budget(entries, mappings):
            # mappings first: clients list them as the concept's associations, and each one names its target
            room = max(max_results - collected[0], 0)
            mappings_count = mappings.count()
            concept_ids = Concept.get_reached_ids(entries, omit_concepts_criteria, limit=room + 1)  # enough to tell
            total = len(concept_ids) + mappings_count
            collected[0] += min(total, room)
            if total > room:
                stopped.append(True)
                mappings = mappings.filter(id__in=list(mappings.values_list('id', flat=True)[:room]))
                concept_ids = concept_ids[:room - min(mappings_count, room)]
            return concept_ids, mappings

        level = cascade_levels
        while level == ALL or level > 0:
            new_level = self.current_level + 1
            levels[new_level] = levels.get(new_level, [])
            for concept in levels[self.current_level]:
                if stopped:
                    break
                if concept.id in cascaded:
                    concept.terminal = not cascaded[concept.id]
                    continue
                cascaded_entries = concept.get_cascaded_resources(
                    repo_version=repo_version,
                    source_mappings=source_mappings, source_to_concepts=source_to_concepts,
                    mappings_criteria=mappings_criteria, cascade_mappings=cascade_mappings,
                    cascade_hierarchy=cascade_hierarchy,
                    include_retired=include_retired, include_self=False,
                    reverse=reverse, is_collection=is_collection,
                    return_map_types_criteria=return_map_types_criteria, expansion=expansion
                )
                mappings = cascaded_entries['mappings'].exclude(omit_mappings_criteria)
                if max_results_strict and max_results is not None:
                    concept_ids, mappings = fit_to_budget(cascaded_entries, mappings)
                else:  # only the concepts the response keeps count
                    concept_ids = Concept.get_reached_ids(cascaded_entries, omit_concepts_criteria)
                cascaded_entries['concepts'] = Concept.objects.filter(
                    id__in=concept_ids).exclude(omit_concepts_criteria)
                cascaded_entries['mappings'] = mappings

                concept.cascaded_entries = cascaded_entries
                concept_has_entries = has_entries(cascaded_entries) or bool(stopped)  # trimmed, not empty
                cascaded[concept.id] = concept_has_entries
                concept.terminal = not concept_has_entries
                if level == 1 and cascade_levels != ALL:  # last level, when cascadeLevels are finite
                    for _concept in cascaded_entries['concepts']:
                        if _concept.id in cascaded:
                            _concept.terminal = not cascaded[_concept.id]

                levels[new_level] += cascaded_entries['concepts']
            if stopped or not levels[new_level]:
                break
            self.current_level += 1
            level = level if level == ALL else level - 1

        self.cascade_truncated = bool(stopped)

        return self

    def get_cascaded_resources(self, **kwargs):
        """$cascade's step from this concept: get_level_cascaded_resources for a level of one"""
        return Concept.get_level_cascaded_resources([self], **kwargs)

    @staticmethod
    def get_level_cascaded_resources(  # pylint: disable=too-many-arguments,too-many-locals,too-many-branches
            concepts, repo_version, is_collection=False, reverse=False, expansion=None, source_mappings=True,
            source_to_concepts=True, mappings_criteria=None, cascade_mappings=True, cascade_hierarchy=True,
            include_retired=False, include_self=True, return_map_types_criteria=None, children_by_id=False
    ):
        """
        $cascade's step from a whole level of concepts at once, in one query per kind: what each concept's own step
        answers, together. {'concepts': the concepts its mappings reach (and the level's own, with include_self),
        'mappings', 'parts': all it reaches, part by part (get_reached_ids)}. Forward: the mappings from them and their
        children; reverse: the mappings to them and their parents. In a source version, a mapping reaches the
        version's rows of a concept in the source it starts from; in a collection version, the members of `expansion`
        (by default its default one). children_by_id: see get_level_version_hierarchy_queryset.
        """
        from core.mappings.models import Mapping
        ids = {concept.id for concept in concepts}
        result = {
            'concepts': Concept.objects.filter(id__in=ids) if include_self else Concept.objects.none(),
            'mappings': Mapping.objects.none()
        }
        result['parts'] = [result['concepts']]  # what it reaches, each part a plain queryset (get_reached_ids)
        mappings_criteria = mappings_criteria or Q()  # cascade mappings criteria
        return_map_types_criteria = return_map_types_criteria if return_map_types_criteria is False else (
                return_map_types_criteria or Q()
        )
        if is_collection:
            expansion = expansion or repo_version.expansion
            if not expansion:
                return result
        members = expansion if is_collection else repo_version
        own_end, other_end = ('to_concept', 'from_concept') if reverse else ('from_concept', 'to_concept')
        is_head = not is_collection and repo_version.is_head
        mappings = Mapping.objects.none()
        if cascade_mappings and (source_mappings or source_to_concepts):
            mappings = members.mappings.filter(**{
                f'{own_end}_id__in': ids | {concept.versioned_object_id for concept in concepts}}).order_by('map_type')
            if is_head:
                mappings = mappings.filter(id=F('versioned_object_id'))
            if not include_retired:
                mappings = mappings.filter(retired=False)
            if return_map_types_criteria is not False:
                result['mappings'] = mappings.filter(return_map_types_criteria).order_by('map_type', 'sort_weight')
        if source_to_concepts:
            if cascade_hierarchy:
                hierarchy_queryset = Concept.get_level_hierarchy_queryset(
                    concepts, 'parent_concepts' if reverse else 'child_concepts', repo_version,
                    {'expansion_set': expansion} if is_collection else {'sources': repo_version},
                    children_by_id=children_by_id)
                if not include_retired:
                    hierarchy_queryset = hierarchy_queryset.filter(retired=False)
                result['parts'].append(hierarchy_queryset)
            to_cascade_mappings = mappings.filter(mappings_criteria)
            if to_cascade_mappings.exists():
                if not is_collection:  # a concept of the source the mapping starts from
                    to_cascade_mappings = to_cascade_mappings.filter(
                        **{f'{other_end}__parent_id': F(f'{own_end}__parent_id')})
                # forward, the rows of the concepts the mappings reach; reverse, those whose HEAD a mapping starts from
                queryset = members.concepts.filter(versioned_object_id__in=to_cascade_mappings.values_list(
                    f'{other_end}_id' if reverse else f'{other_end}__versioned_object_id', flat=True))
                if is_head:
                    queryset = queryset.filter(id=F('versioned_object_id'))
                if not include_retired:
                    queryset = queryset.filter(retired=False)
                result['concepts'] = result['concepts'].union(queryset)
                result['parts'].append(queryset)
        return result

    @staticmethod
    def get_reached_ids(step, exclude=None, exclude_ids=None, limit=None):
        """
        The ids of the concepts a $cascade step reaches (its concepts and its hierarchy), in id order, leaving
        out those `exclude` (a Q) or `exclude_ids` names; at most `limit` (None: all). Each part is read on its own,
        through its own indexes, never wrapped in one query over all concepts.
        """
        found = set()
        for part in step['parts']:
            if exclude:
                part = part.exclude(exclude)
            if exclude_ids:
                part = part.exclude(id__in=exclude_ids)
            part = part.order_by('id').values_list('id', flat=True)
            found.update(part if limit is None else part[:limit])
        return sorted(found)[:limit]

    @staticmethod
    def get_serializer_class(verbose=False, version=False, brief=False, cascade=False):
        if brief:
            from core.concepts.serializers import ConceptMinimalSerializer, ConceptCascadeMinimalSerializer
            return ConceptCascadeMinimalSerializer if cascade else ConceptMinimalSerializer
        if version:
            from core.concepts.serializers import ConceptVersionDetailSerializer, ConceptVersionListSerializer
            if cascade:
                from core.concepts.serializers import ConceptVersionCascadeSerializer
                return ConceptVersionCascadeSerializer
            return ConceptVersionDetailSerializer if verbose else ConceptVersionListSerializer

        from core.concepts.serializers import ConceptDetailSerializer, ConceptListSerializer
        return ConceptDetailSerializer if verbose else ConceptListSerializer

    @staticmethod
    def get_brief_serializer():
        return Concept.get_serializer_class(brief=True)

    @classmethod
    def ids_in(cls, *querysets):
        """The concepts whose id one of these querysets gives (each one column of ids): one IN over their UNION ALL,
        which PostgreSQL answers by the primary key. An OR of IN subqueries it can only answer by reading every
        concept."""
        first, *rest = [queryset.order_by() for queryset in querysets]
        return cls.objects.filter(id__in=first.union(*rest, all=True) if rest else first)

    @classmethod
    def versioned_object_q(cls, querysets, field='versioned_object_id'):
        """Whether a concept is one of those the querysets select, by concept (its versioned object)"""
        return reduce(or_, (Q(**{f'{field}__in': queryset.values('versioned_object_id')}) for queryset in querysets),
                      Q(pk__in=[]))


class ImportHierarchy:
    """
    An import's parent links, resolved once into versioned object ids. apply() links each child's versioned object
    and latest version to its parents' latest versions, add-only, or replaces the versioned objects' links.
    """
    CHUNK_SIZE = 5000

    def __init__(self, links):
        self.links = links  # child versioned object id -> parent versioned object ids
        self.latest = Concept.get_latest_version_ids_by_versioned_object_id(
            {*links, *(parent_id for parent_ids in links.values() for parent_id in parent_ids)})

    @classmethod
    def from_uri_map(cls, hierarchy_map, user=None, seed=False):  # pylint: disable=too-many-locals
        """
        hierarchy_map: child uri -> parent uris. With a user, only children it can edit, in sources the capability
        policy doesn't refuse it edits to (the only sources it's asked about), and parents it can view. seed: a
        seeding import's hierarchy (resolve_parents).
        """
        from core.sources.models import Source
        # children's URLs are versionless, so one lookup resolves them with their parents
        resolved = cls.resolve_parents(
            {*hierarchy_map, *(uri for uris in hierarchy_map.values() for uri in uris)},
            set(hierarchy_map) if seed else None)
        editable = viewable = None
        if user:
            sources = Source.objects.filter(id__in={source_id for _, source_id in resolved.values()})
            child_source_ids = {resolved[uri][1] for uri in hierarchy_map if uri in resolved}
            policy = get_capability_policy()
            editable = {
                source.id for source in sources if source.id in child_source_ids and source.has_edit_access(user) and
                get_write_refusal(user, get_write_target(source), WRITE_ACTION_EDIT, policy) is None}
            viewable = {source.id for source in sources if source.has_view_access(user)}
        links = {}
        for child_uri, parent_uris in hierarchy_map.items():
            child_id, child_source_id = resolved.get(child_uri, (None, None))
            if not child_id or (editable is not None and child_source_id not in editable):
                continue
            links.setdefault(child_id, set()).update(
                resolved[uri][0] for uri in parent_uris
                if uri in resolved and (viewable is None or resolved[uri][1] in viewable))
        return cls(links)

    @classmethod
    def resolve_parents(cls, uris, seeded_uris=None):
        """
        uri -> (concept id, source id) of each parent URL: the concept a URL names, or the concept of the exact version
        it names. seeded_uris: a seed's concept URLs. A version of one of them that several concepts share a URL with
        resolves to the one get_versioned_objects_by_uri resolves the URL to: the one the seed writes, which keeps the
        code. A version that doesn't exist resolves to nothing, and a concept's URL to an active concept only: a dropped
        one is linked again once a line writes it back.
        """
        versioned_uris = {uri for uri in uris if drop_version(uri) != uri}
        versionless_uris = set(uris) - versioned_uris
        resolved = Concept.get_versioned_objects_by_uri(versionless_uris, True) if versionless_uris else {}
        named_versions = {}
        for batch in chunks(sorted(versioned_uris), cls.CHUNK_SIZE):
            for uri, versioned_object_id, source_id in Concept.objects.filter(uri__in=batch).values_list(
                    'uri', 'versioned_object_id', 'parent_id'):
                named_versions[uri] = (versioned_object_id, source_id)
        seeded = {drop_version(uri) for uri in named_versions} & (seeded_uris or set())
        heads = Concept.get_versioned_objects_by_uri(seeded, True) if seeded else {}
        for uri, row in named_versions.items():
            resolved[uri] = heads.get(drop_version(uri), row)
        return resolved

    @classmethod
    def link_child_versions(cls, version_child_map):
        """version_child_map: child version uri -> parent uris. Links each named row and its latest version."""
        if not version_child_map:
            return
        rows = {}
        for batch in chunks(sorted(version_child_map), cls.CHUNK_SIZE):
            for row_id, versioned_object_id, uri in Concept.objects.filter(uri__in=batch).values_list(
                    'id', 'versioned_object_id', 'uri'):
                rows[uri] = (row_id, versioned_object_id)
        parents = {uri: concept_id for uri, (concept_id, _) in cls.resolve_parents(
            {uri for uris in version_child_map.values() for uri in uris}).items()}
        latest = Concept.get_latest_version_ids_by_versioned_object_id(
            {*parents.values(), *(versioned_object_id for _, versioned_object_id in rows.values())})
        pairs = set()
        for child_uri, uris in version_child_map.items():
            if child_uri not in rows:
                continue
            row_id, versioned_object_id = rows[child_uri]
            for parent_uri in uris:
                parent_id = latest.get(parents.get(parent_uri))
                if parent_id:
                    pairs.add((row_id, parent_id))
                    if versioned_object_id in latest:
                        pairs.add((latest[versioned_object_id], parent_id))
        cls.add_links(pairs)

    def apply(self, replace_head=False):
        for batch in chunks(sorted(self.links), self.CHUNK_SIZE):
            parents = {
                child_id: {self.latest[parent_id] for parent_id in self.links[child_id] if parent_id in self.latest}
                for child_id in batch
            }
            pairs = {
                (self.latest[child_id], parent_id) for child_id, parent_ids in parents.items()
                if child_id in self.latest for parent_id in parent_ids}
            if replace_head:
                self.replace_links(parents)
            else:
                pairs.update(
                    (child_id, parent_id) for child_id, parent_ids in parents.items() for parent_id in parent_ids)
            self.add_links(pairs)

    @staticmethod
    def add_links(pairs):
        if not pairs:
            return
        existing = set(HierarchicalConcepts.objects.filter(
            child_id__in={child_id for child_id, _ in pairs}, parent_id__in={parent_id for _, parent_id in pairs}
        ).values_list('child_id', 'parent_id'))
        HierarchicalConcepts.objects.bulk_create(
            [HierarchicalConcepts(child_id=child_id, parent_id=parent_id) for child_id, parent_id in pairs - existing],
            batch_size=5000)

    @staticmethod
    def replace_links(parents):
        """parents: child versioned object id -> the parent ids it should have, and no others."""
        existing = {}
        for child_id, parent_id in HierarchicalConcepts.objects.filter(
                child_id__in=parents).values_list('child_id', 'parent_id'):
            existing.setdefault(child_id, set()).add(parent_id)
        changed = [child_id for child_id, parent_ids in parents.items() if existing.get(child_id, set()) != parent_ids]
        if changed:
            HierarchicalConcepts.objects.filter(child_id__in=changed).delete()
            HierarchicalConcepts.objects.bulk_create(
                [HierarchicalConcepts(child_id=child_id, parent_id=parent_id)
                 for child_id in changed for parent_id in parents[child_id]],
                batch_size=5000)
