from django.db.models import F
from django.db.models.manager import BaseManager
from drf_yasg.utils import swagger_serializer_method
from pydash import get, compact
from rest_framework.fields import CharField, DateTimeField, BooleanField, URLField, JSONField, SerializerMethodField, \
    ListField, IntegerField, ReadOnlyField, DictField
from rest_framework.exceptions import ValidationError
from rest_framework.serializers import ModelSerializer, ListSerializer

from core.common.constants import INCLUDE_INVERSE_MAPPINGS_PARAM, INCLUDE_MAPPINGS_PARAM, INCLUDE_EXTRAS_PARAM, \
    INCLUDE_PARENT_CONCEPTS, INCLUDE_CHILD_CONCEPTS, INCLUDE_SOURCE_VERSIONS, INCLUDE_COLLECTION_VERSIONS, \
    CREATE_PARENT_VERSION_QUERY_PARAM, INCLUDE_HIERARCHY_PATH, INCLUDE_PARENT_CONCEPT_URLS, \
    INCLUDE_CHILD_CONCEPT_URLS, HEAD, INCLUDE_SUMMARY, INCLUDE_VERBOSE_REFERENCES, VERBOSE_PARAM, \
    INCLUDE_RETIRED_PARAM, ACCESS_TYPE_NONE
from core.common.fields import EncodedDecodedCharField
from core.common.serializers import AbstractResourceSerializer, SourceChildPageSerializer, \
    SourceVersionFieldMixin, CollectionVersionsMixin, get_collection_in_scope, get_requester_context
from core.common.utils import to_parent_uri_from_kwargs, get_truthy_values, chunks
from core.concepts.constants import ANY_LANGUAGE, ALLOWS_ANY_LANGUAGE
from core.concepts.models import Concept, ConceptName, HierarchicalConcepts


TRUTHY = get_truthy_values()


def get_collection_uri_from_view(view, request):
    """The URI of the collection in the view's URL, with /user/ resolved to the requester."""
    kwargs = get(view, 'kwargs') or {}
    if get(view, 'user_is_self'):
        kwargs = {**kwargs, 'user': get(request, 'user.username')}
    return to_parent_uri_from_kwargs(kwargs)


def get_viewable_concepts(queryset, request):
    """Concepts from repos the requester can view."""
    return Concept.get_viewable(queryset, get(request, 'user'))


class ViewableHierarchyUrlsField(ListField):
    """
    A concept's parent or child concept URLs (`relation`), of concepts in repos the requester can view: the context's
    `user`, else its request's user. With a `repo_version` in the context, those in that version.
    """
    def __init__(self, relation, **kwargs):
        self.relation = relation
        super().__init__(**kwargs)

    def get_attribute(self, instance):
        user = self.context['user'] if 'user' in self.context else get(self.context, 'request.user')
        return instance.get_viewable_hierarchy_concept_urls(self.relation, user, self.context.get('repo_version'))


class LocalesInCreationOrderSerializer(ListSerializer):  # pylint: disable=abstract-method
    """Names or descriptions in creation order: the table has no ordering, so a prefetch and .all() can differ."""
    def to_representation(self, data):
        locales = data.all() if isinstance(data, BaseManager) else data
        return super().to_representation(sorted(locales, key=lambda locale: (locale.id is None, locale.id or 0)))


class AnyLanguageMixin:
    """
    A name or description's locale may be none (ANY_LANGUAGE: valid in any language) only when its root serializer's
    context allows it (ALLOWS_ANY_LANGUAGE), as a code system supplement's FHIR write does; otherwise blank is refused
    as it always has been.
    """
    def validate_locale(self, value):
        if value == ANY_LANGUAGE and not self.context.get(ALLOWS_ANY_LANGUAGE):
            raise ValidationError(self.fields['locale'].error_messages['blank'], code='blank')
        return value


class LocalizedNameSerializer(AnyLanguageMixin, ModelSerializer):
    uuid = CharField(read_only=True, source='id')
    name_type = CharField(source='type', required=False, allow_null=True, allow_blank=True)
    type = CharField(source='name_type', required=False, allow_null=True, allow_blank=True)
    locale = CharField(allow_blank=True)

    class Meta:
        model = ConceptName
        fields = (
            'uuid', 'name', 'external_id', 'type', 'locale', 'locale_preferred', 'name_type', 'checksum',
            'retired', 'retire_reason'
        )
        list_serializer_class = LocalesInCreationOrderSerializer

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        ret.update({"type": "ConceptName"})
        return ret


class LocalizedDescriptionSerializer(AnyLanguageMixin, ModelSerializer):
    uuid = CharField(read_only=True, source='id')
    description = CharField(source='name')
    locale = CharField(allow_blank=True)
    description_type = CharField(source='type', required=False, allow_null=True, allow_blank=True)
    type = CharField(source='description_type', required=False, allow_null=True, allow_blank=True)

    class Meta:
        model = ConceptName
        fields = (
            'uuid', 'description', 'external_id', 'type', 'locale', 'locale_preferred', 'description_type', 'checksum',
            'retired', 'retire_reason'
        )
        list_serializer_class = LocalesInCreationOrderSerializer

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        ret.update({"type": "ConceptDescription"})
        return ret


class ConceptLocaleSerializer(ModelSerializer):
    uuid = CharField(read_only=True, source='id')
    external_id = CharField(required=False)
    locale = CharField(required=True)
    locale_preferred = BooleanField(required=False, default=False)

    class Meta:
        model = ConceptName
        fields = (
            'uuid', 'external_id', 'type', 'locale', 'locale_preferred', 'retired', 'retire_reason'
        )

    @staticmethod
    def get_locale_type(validated_data, locale):
        """Resolve the persisted locale type from wrapper and alias fields."""
        locale_type = validated_data.get('type', None)
        if locale_type in ['ConceptName', 'ConceptDescription']:
            locale_type = None
        return validated_data.get('name_type', validated_data.get('description_type', locale_type or locale.type))

    def create(self, validated_data, instance=None):  # pylint: disable=arguments-differ
        """Create or update a localized concept label."""
        locale = instance if instance else ConceptName()
        locale.name = validated_data.get('name', locale.name)
        locale.locale = validated_data.get('locale', locale.locale)
        locale.locale_preferred = validated_data.get('locale_preferred', locale.locale_preferred)
        locale.retired = validated_data.get('retired', locale.retired)
        if 'retire_reason' in validated_data:
            locale.retire_reason = validated_data.get('retire_reason')
        locale.type = self.get_locale_type(validated_data, locale)
        locale.external_id = validated_data.get('external_id', locale.external_id)
        locale.save()
        return locale

    def update(self, instance, validated_data):
        """Update a localized concept label using the same alias handling as create."""
        return self.create(validated_data, instance=instance)


class ConceptNameSerializer(ConceptLocaleSerializer):
    name = CharField(required=True)
    name_type = CharField(required=False)

    class Meta:
        model = ConceptName
        fields = (*ConceptLocaleSerializer.Meta.fields, 'name', 'name_type')

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        ret.update({"type": "ConceptName"})
        return ret


class ConceptDescriptionSerializer(ConceptLocaleSerializer):
    description = CharField(required=True, source='name')
    description_type = CharField(required=False)

    class Meta:
        model = ConceptName
        fields = (
            *ConceptLocaleSerializer.Meta.fields, 'description', 'description_type'
        )

    def to_representation(self, instance):  # used to be to_native
        ret = super().to_representation(instance)
        ret.update({"type": "ConceptDescription"})
        return ret


class ConceptAbstractSerializer(SourceVersionFieldMixin, AbstractResourceSerializer):
    uuid = CharField(source='id', read_only=True)
    mappings = SerializerMethodField()
    mappings_payload = ListField(child=JSONField(), write_only=True, required=False, allow_empty=True)
    parent_concepts = SerializerMethodField()
    child_concepts = SerializerMethodField()
    hierarchy_path = SerializerMethodField()
    parent_concept_urls = ViewableHierarchyUrlsField(
        'parent_concepts', allow_null=True, required=False, allow_empty=True)
    child_concept_urls = ViewableHierarchyUrlsField('child_concepts', read_only=True)
    summary = SerializerMethodField()
    references = SerializerMethodField()
    checksums = SerializerMethodField()

    class Meta:
        model = Concept
        abstract = True
        fields = AbstractResourceSerializer.Meta.fields + (
            'uuid', 'parent_concept_urls', 'child_concept_urls', 'parent_concepts', 'child_concepts', 'hierarchy_path',
            'mappings', 'extras', 'summary', 'references', 'has_children', 'checksums', 'mappings_payload'
        )

    def __init__(self, *args, **kwargs):  # pylint: disable=too-many-branches
        request = get(kwargs, 'context.request')
        params = get(request, 'query_params')
        self.view_kwargs = get(kwargs, 'context.view.kwargs', {})
        self.is_patch = kwargs.pop('is_patch', None)

        self.query_params = params.dict() if params else {}
        self.include_indirect_mappings = self.query_params.get(INCLUDE_INVERSE_MAPPINGS_PARAM) in TRUTHY
        self.include_direct_mappings = self.query_params.get(INCLUDE_MAPPINGS_PARAM) in TRUTHY
        self.include_parent_concept_urls = self.query_params.get(INCLUDE_PARENT_CONCEPT_URLS) in TRUTHY
        self.include_child_concept_urls = self.query_params.get(INCLUDE_CHILD_CONCEPT_URLS) in TRUTHY
        self.include_parent_concepts = self.query_params.get(INCLUDE_PARENT_CONCEPTS) in TRUTHY
        self.include_child_concepts = self.query_params.get(INCLUDE_CHILD_CONCEPTS) in TRUTHY
        self.include_hierarchy_path = self.query_params.get(INCLUDE_HIERARCHY_PATH) in TRUTHY
        self.include_extras = self.query_params.get(INCLUDE_EXTRAS_PARAM) in TRUTHY
        self.include_summary = self.query_params.get(INCLUDE_SUMMARY) in TRUTHY
        self.include_verbose_references = self.query_params.get(INCLUDE_VERBOSE_REFERENCES) in TRUTHY
        if CREATE_PARENT_VERSION_QUERY_PARAM in self.query_params:
            self.create_parent_version = self.query_params.get(CREATE_PARENT_VERSION_QUERY_PARAM) in TRUTHY
        else:
            self.create_parent_version = True

        is_verbose = self.__class__ == ConceptDetailSerializer

        try:
            if not self.include_parent_concepts:
                self.fields.pop('parent_concepts', None)
            if not self.include_child_concepts:
                self.fields.pop('child_concepts', None)
            if not self.include_child_concept_urls:
                self.fields.pop('child_concept_urls')
            if not self.include_parent_concept_urls:
                if get(request, 'method') in ('POST', 'PUT', 'PATCH'):
                    self.fields['parent_concept_urls'].write_only = True
                else:
                    self.fields.pop('parent_concept_urls')
            if not self.include_hierarchy_path:
                self.fields.pop('hierarchy_path', None)
            if not self.include_extras and not is_verbose:
                self.fields.pop('extras', None)
            if not self.include_direct_mappings and not self.include_indirect_mappings:
                self.fields.pop('mappings', None)
            if not self.include_summary:
                self.fields.pop('summary', None)
            if not get(request, 'instance'):
                self.fields.pop('references', None)
            if get(params, 'onlyParentLess') not in TRUTHY and get(params, 'onlyHierarchyRoot') not in TRUTHY:
                self.fields.pop('has_children', None)
            if 'collection' in self.view_kwargs and not get_collection_in_scope(get(kwargs, 'context')):
                self.fields.pop('latest_source_version', None)
        except:  # pylint: disable=bare-except
            pass

        super().__init__(*args, **kwargs)

    @staticmethod
    @swagger_serializer_method(serializer_or_field=DictField(child=CharField()))
    def get_checksums(obj):
        return obj.get_checksums()

    def get_references(self, obj):
        collection = get(self, 'context.request.instance')
        if collection:
            if self.include_verbose_references:
                from core.collections.serializers import CollectionReferenceSerializer
                return CollectionReferenceSerializer(
                    obj.collection_references(collection), many=True, context=self.context).data
            return obj.collection_references_uris(collection)
        return None

    def mapping_serializer_class(self):
        from core.mappings.serializers import MappingDetailSerializer, MappingMinimalSerializer, \
            EmbeddedMappingMinimalSerializer
        request = get(self, 'context.request')
        if request.query_params.get('mappingBrief', None) not in TRUTHY:
            return MappingDetailSerializer
        return EmbeddedMappingMinimalSerializer if get(self, 'context.repo_version') else MappingMinimalSerializer

    def preloads_direct_mappings(self):
        return 'mappings' in self.fields and self.include_direct_mappings and not (
            self.include_indirect_mappings or 'collection' in self.view_kwargs)

    def preload_page(self, instances):
        """Loads the direct mappings of a whole page of concepts in one go, instead of per concept."""
        request = get(self, 'context.request')
        if not (instances and request and self.preloads_direct_mappings()):
            return
        from core.mappings.models import Mapping
        params = request.query_params
        repo_version = get(self, 'context.repo_version')
        if repo_version:  # a source version's own mappings
            versioned_object_ids = {concept.versioned_object_id for concept in instances}
            mappings = repo_version.mappings.filter(
                is_active=True, from_concept__versioned_object_id__in=versioned_object_ids
            ).annotate(from_versioned_object_id=F('from_concept__versioned_object_id'))
        else:
            concept_ids = {
                concept.id: set(compact([
                    concept.id, concept.versioned_object_id, get(concept.get_latest_version(), 'id')]))
                for concept in instances
            }
            mappings = Mapping.objects.filter(
                parent_id__in={concept.parent_id for concept in instances},
                from_concept_id__in=set().union(*concept_ids.values()), id=F('versioned_object_id'))
        if map_types := compact((params.get('mapTypes', '') or '').split(',')):
            mappings = mappings.filter(map_type__in=map_types)
        if target_repo_urls := compact((params.get('targetRepoUrls', '') or '').split(',')):
            mappings = mappings.filter(to_source_url__in=target_repo_urls)
        if params.get(INCLUDE_RETIRED_PARAM, None) not in TRUTHY:
            mappings = mappings.filter(retired=False)
        mappings = list(mappings.order_by('id'))
        Mapping.load_list_fields(mappings, self.mapping_serializer_class()().fields.keys(), None, request.user)
        for concept in instances:
            if repo_version:
                concept._preloaded_mappings = [  # pylint: disable=protected-access
                    mapping for mapping in mappings if mapping.from_versioned_object_id == concept.versioned_object_id]
                continue
            is_heads = concept.is_versioned_object or concept.is_latest_version  # HEAD's leave out what it dropped
            concept._preloaded_mappings = [  # pylint: disable=protected-access
                mapping for mapping in mappings
                if mapping.parent_id == concept.parent_id and mapping.from_concept_id in concept_ids[concept.id]
                and (mapping.is_active or not is_heads)]

    def get_mappings(self, obj):  # pylint: disable=too-many-locals
        context = get(self, 'context')
        request = get(context, 'request')
        preloaded = getattr(obj, '_preloaded_mappings', None)
        if preloaded is not None and self.preloads_direct_mappings():
            child = self.mapping_serializer_class()(context=get_requester_context(self.context))
            return [child.to_representation(mapping) for mapping in preloaded]
        map_types = compact((request.query_params.get('mapTypes', '') or '').split(','))
        target_repo_urls = compact((request.query_params.get('targetRepoUrls', '') or '').split(','))
        include_retired = request.query_params.get(INCLUDE_RETIRED_PARAM, None) in TRUTHY
        serializer_class = self.mapping_serializer_class()
        is_collection = 'collection' in self.view_kwargs
        collection_version = self.view_kwargs.get('version', HEAD) if is_collection else None
        parent_uri = get_collection_uri_from_view(get(context, 'view'), request) if is_collection else None
        repo_version = None if is_collection else get(context, 'repo_version')  # a source version's own mappings
        if self.include_indirect_mappings:
            if repo_version:
                mappings = obj.get_version_mappings(repo_version, include_indirect=True)
            else:
                mappings = obj.get_bidirectional_mappings_for_collection(
                    parent_uri, collection_version
                ) if is_collection else obj.get_bidirectional_mappings()
            if not include_retired:
                mappings = mappings.filter(retired=False)
            return serializer_class(
                mappings.order_by('id'), many=True, context=get_requester_context(self.context)).data
        if self.include_direct_mappings:
            if repo_version:
                mappings = obj.get_version_mappings(repo_version)
            else:
                mappings = obj.get_unidirectional_mappings_for_collection(
                    parent_uri, collection_version) if is_collection else obj.get_unidirectional_mappings()
            if map_types:
                mappings = mappings.filter(map_type__in=map_types)
            if target_repo_urls:
                mappings = mappings.filter(to_source_url__in=target_repo_urls)
            if not include_retired:
                mappings = mappings.filter(retired=False)
            return serializer_class(
                mappings.order_by('id'), many=True, context=get_requester_context(self.context)).data

        return []

    def get_child_concepts(self, obj):
        if self.include_child_concepts:
            return ConceptDetailSerializer(get_viewable_concepts(
                self.get_related_concepts(obj, 'child_concepts'), get(self, 'context.request')), many=True,
                context=get_requester_context(self.context)).data
        return None

    def get_parent_concepts(self, obj):
        if self.include_parent_concepts:
            return ConceptDetailSerializer(get_viewable_concepts(
                self.get_related_concepts(obj, 'parent_concepts'), get(self, 'context.request')), many=True,
                context=get_requester_context(self.context)).data
        return None

    def get_related_concepts(self, obj, relation):
        """The concept's own links, or with a source version in the context, those in that version."""
        repo_version = get(self, 'context.repo_version')
        if repo_version:
            return obj.get_version_hierarchy_queryset(relation, repo_version)
        return getattr(obj, relation).all()

    def get_hierarchy_path(self, obj):
        if self.include_hierarchy_path:
            return obj.get_hierarchy_path(get(self, 'context.request.user'))
        return None

    def get_summary(self, obj):
        if self.include_summary:
            return ConceptSummarySerializer(obj, context=self.context).data
        return None


class ConceptLookupListSerializer(ModelSerializer):
    uuid = CharField(source='id')
    id = EncodedDecodedCharField(source='mnemonic')
    url = CharField(read_only=True, source='uri')
    locale = CharField(source='iso_639_1_locale', read_only=True)

    class Meta:
        model = Concept
        fields = ('uuid', 'id', 'display_name', 'url', 'locale')

    def __init__(self, *args, **kwargs):  # pylint: disable=too-many-branches
        request = get(kwargs, 'context.request')
        params = get(request, 'query_params')
        self.query_params = params.dict() if params else {}
        self.is_verbose = self.query_params.get(VERBOSE_PARAM) in TRUTHY
        try:
            if not self.is_verbose:
                self.fields.pop('display_name', None)
                self.fields.pop('locale', None)
        except:  # pylint: disable=bare-except
            pass

        super().__init__(*args, **kwargs)


class ConceptListSerializer(ConceptAbstractSerializer):
    type = CharField(source='resource_type', read_only=True)
    id = EncodedDecodedCharField(source='mnemonic')
    source = CharField(source='parent_resource')
    owner = CharField(source='owner_name')
    update_comment = CharField(source='comment', required=False, allow_null=True, allow_blank=True)
    locale = CharField(source='iso_639_1_locale', read_only=True)
    url = CharField(required=False, source='versioned_object_url')
    version_created_on = DateTimeField(source='created_at', read_only=True)
    version_created_by = DateTimeField(source='created_by.username', read_only=True)
    version_updated_on = DateTimeField(source='updated_at', read_only=True)
    version_updated_by = DateTimeField(source='updated_by.username', read_only=True)
    latest_source_version = SerializerMethodField()
    property = JSONField(source='summary_properties', read_only=True)
    # in its source's latest release, which has a verification record: the search index's verified (ocl_issues#3027)
    verified = BooleanField(source='is_verified_in_list', read_only=True)
    verified_source_version = SerializerMethodField()

    class Meta:
        model = Concept
        list_serializer_class = SourceChildPageSerializer
        fields = ConceptAbstractSerializer.Meta.fields + (
            'uuid', 'id', 'external_id', 'concept_class', 'datatype', 'url', 'retired', 'source',
            'owner', 'owner_type', 'owner_url', 'display_name', 'display_locale', 'version', 'update_comment',
            'locale', 'version_created_by', 'version_created_on', 'mappings', 'is_latest_version', 'versions_url',
            'version_url', 'extras', 'type', 'versioned_object_id', 'version_updated_on', 'version_updated_by',
            'latest_source_version', 'property', 'retire_reason', 'verified', 'verified_source_version'
        )

    def get_verified_source_version(self, obj):
        return obj.get_verified_source_version(self.get_requester())


class ConceptVersionListSerializer(CollectionVersionsMixin, ConceptListSerializer):
    previous_version_url = CharField(read_only=True, source='prev_version_uri')
    source_versions = SerializerMethodField()
    collection_versions = SerializerMethodField()

    class Meta:
        model = Concept
        list_serializer_class = SourceChildPageSerializer
        fields = ConceptListSerializer.Meta.fields + (
            'previous_version_url', 'source_versions', 'collection_versions'
        )

    def __init__(self, *args, **kwargs):
        params = get(kwargs, 'context.request.query_params')
        self.query_params = params.dict() if params else {}
        self.include_source_versions = self.query_params.get(INCLUDE_SOURCE_VERSIONS) in TRUTHY
        self.include_collection_versions = self.query_params.get(INCLUDE_COLLECTION_VERSIONS) in TRUTHY
        self.view_kwargs = get(kwargs, 'context.view.kwargs', {})

        try:
            if not self.include_source_versions:
                self.fields.pop('source_versions', None)
            if not self.include_collection_versions:
                self.fields.pop('collection_versions', None)
            if 'collection' in self.view_kwargs and not get_collection_in_scope(get(kwargs, 'context')):
                self.fields.pop('latest_source_version', None)
        except:  # pylint: disable=bare-except
            pass

        super().__init__(*args, **kwargs)


class ConceptVersionCascadeSerializer(ConceptVersionListSerializer):
    class Meta:
        model = Concept
        fields = tuple(field for field in ConceptVersionListSerializer.Meta.fields if field not in ('uuid', ))


class ConceptSummarySerializer(ModelSerializer):
    uuid = CharField(source='id', read_only=True)
    id = EncodedDecodedCharField(source='mnemonic', read_only=True)
    names = SerializerMethodField()
    descriptions = SerializerMethodField()
    versions = SerializerMethodField()
    parents = SerializerMethodField()
    children = SerializerMethodField()

    class Meta:
        model = Concept
        fields = ('children', 'parents', 'names', 'descriptions', 'versions', 'id', 'uuid', 'versioned_object_id')

    def get_parents(self, obj):
        """Only parents in repos the requester can view, as the lists show."""
        return Concept.get_viewable(obj.parent_concept_queryset(), get(self, 'context.request.user')).count()

    def get_children(self, obj):
        return Concept.get_viewable(obj.child_concept_queryset(), get(self, 'context.request.user')).count()

    @staticmethod
    def get_names(obj):
        return obj.names.count()

    @staticmethod
    def get_descriptions(obj):
        return obj.descriptions.count()

    @staticmethod
    def get_versions(obj):
        return obj.versions.count()


class ConceptMinimalSerializer(ConceptAbstractSerializer):
    id = EncodedDecodedCharField(source='mnemonic', read_only=True)
    type = CharField(source='resource_type', read_only=True)
    url = CharField(source='versioned_object_url', read_only=True)

    class Meta:
        model = Concept
        fields = ConceptAbstractSerializer.Meta.fields + ('id', 'type', 'url', 'version_url', 'retired', 'display_name')


class ConceptChecksumSerializer(AbstractResourceSerializer):
    id = EncodedDecodedCharField(source='mnemonic', read_only=True)
    type = CharField(source='resource_type', read_only=True)
    url = CharField(source='uri', read_only=True)

    class Meta:
        model = Concept
        fields = AbstractResourceSerializer.Meta.fields + ('id', 'type', 'url', 'checksums')


class ConceptCascadeMinimalSerializer(ConceptMinimalSerializer):
    class Meta:
        model = Concept
        fields = tuple(field for field in ConceptMinimalSerializer.Meta.fields if field not in ('uuid', ))


class ConceptMinimalSerializerRecursive(ConceptAbstractSerializer):
    id = EncodedDecodedCharField(source='mnemonic', read_only=True)
    type = CharField(source='resource_type', read_only=True)
    url = CharField(source='uri', read_only=True)
    entries = SerializerMethodField()

    class Meta:
        model = Concept
        fields = ConceptAbstractSerializer.Meta.fields + (
            'id', 'type', 'url', 'version_url', 'terminal', 'entries', 'display_name', 'retired',
            'concept_class', 'datatype')

    def __init__(self, *args, **kwargs):
        if 'mappings' in self.fields:
            self.fields.pop('mappings', None)
        if 'uuid' in self.fields:
            self.fields.pop('uuid', None)
        super().__init__(*args, **kwargs)

    def get_entries(self, obj):
        result = []
        if obj.cascaded_entries:
            result += ConceptMinimalSerializerRecursive(
                obj.cascaded_entries['concepts'], many=True, context=self.context).data

            from core.mappings.serializers import MappingMinimalSerializer, MappingReverseMinimalSerializer
            is_reverse = get(self, 'context.request.query_params.reverse') in TRUTHY
            result += (MappingReverseMinimalSerializer if is_reverse else MappingMinimalSerializer)(
                obj.cascaded_entries['mappings'], many=True, context=get_requester_context(self.context)).data

        return result


class ConceptDetailSerializer(ConceptAbstractSerializer):
    version = CharField(read_only=True)
    type = CharField(source='versioned_resource_type', read_only=True)
    id = EncodedDecodedCharField(source='mnemonic', required=False)
    source = CharField(source='parent_resource', read_only=True)
    parent_id = IntegerField(write_only=True, required=False)
    owner = CharField(source='owner_name', read_only=True)
    created_on = DateTimeField(source='created_at', read_only=True)
    updated_on = DateTimeField(source='updated_at', read_only=True)
    names = LocalizedNameSerializer(many=True)
    descriptions = LocalizedDescriptionSerializer(many=True, allow_null=True, required=False)
    external_id = CharField(required=False, allow_blank=True)
    concept_class = CharField(required=True)
    datatype = CharField(required=True)
    display_name = CharField(read_only=True)
    display_locale = CharField(read_only=True)
    retired = BooleanField(required=False)
    owner_type = CharField(read_only=True)
    owner_url = URLField(read_only=True)
    extras = JSONField(required=False, allow_null=True)
    update_comment = CharField(required=False, source='comment', allow_null=True, allow_blank=True)
    url = CharField(required=False, source='versioned_object_url')
    updated_by = DateTimeField(source='updated_by.username', read_only=True)
    created_by = DateTimeField(source='created_by.username', read_only=True)
    latest_source_version = SerializerMethodField()
    property = JSONField(source='properties', read_only=True)

    class Meta:
        model = Concept
        list_serializer_class = SourceChildPageSerializer
        fields = ConceptAbstractSerializer.Meta.fields + (
            'id', 'external_id', 'concept_class', 'datatype', 'url', 'retired', 'source',
            'owner', 'owner_type', 'owner_url', 'display_name', 'display_locale', 'names', 'descriptions',
            'created_on', 'updated_on', 'versions_url', 'version', 'extras', 'parent_id', 'type',
            'update_comment', 'version_url', 'updated_by', 'created_by',
            'public_can_view', 'versioned_object_id', 'latest_source_version', 'property', 'retire_reason'
        )

    def create(self, validated_data):
        concept = Concept.persist_new(
            data=validated_data, user=self.context.get('request').user,
            create_parent_version=self.create_parent_version
        )
        if concept.errors:
            self._errors.update(concept.errors)
        return concept

    def update(self, instance, validated_data):
        errors = Concept.create_new_version_for(
            instance=instance, data=validated_data, user=self.context.get('request').user,
            create_parent_version=self.create_parent_version, is_patch=self.is_patch
        )
        if errors:
            self._errors.update(errors)
        return instance


class ConceptVersionExportSerializer(ModelSerializer):
    type = CharField(source='resource_type')
    uuid = CharField(source='id')
    id = EncodedDecodedCharField(source='mnemonic')
    names = LocalizedNameSerializer(many=True)
    descriptions = LocalizedDescriptionSerializer(many=True, required=False, allow_null=True)
    source = CharField(source='parent_resource')
    source_url = URLField(source='parent_url')
    owner = CharField(source='owner_name')
    created_on = DateTimeField(source='created_at', read_only=True)
    updated_on = DateTimeField(source='updated_at', read_only=True)
    version_created_on = DateTimeField(source='created_at')
    version_created_by = CharField(source='created_by')
    version_updated_on = DateTimeField(source='updated_at')
    version_updated_by = CharField(source='updated_by')
    locale = CharField(source='iso_639_1_locale')
    url = CharField(source='versioned_object_url', read_only=True)
    update_comment = CharField(source='comment', required=False, allow_null=True, allow_blank=True)
    previous_version_url = SerializerMethodField()
    parent_concept_urls = SerializerMethodField()
    child_concept_urls = SerializerMethodField()
    checksums = SerializerMethodField()

    class Meta:
        model = Concept
        fields = (
            'type', 'uuid', 'id', 'external_id', 'concept_class', 'datatype', 'display_name', 'display_locale',
            'names', 'descriptions', 'extras', 'retired', 'source', 'source_url', 'owner', 'owner_name', 'owner_url',
            'version', 'created_on', 'updated_on', 'version_created_on', 'version_created_by', 'update_comment',
            'is_latest_version', 'locale', 'url', 'owner_type', 'version_url', 'previous_version_url',
            'parent_concept_urls', 'child_concept_urls', 'version_updated_on', 'version_updated_by', 'checksums',
            'retire_reason'
        )

    @staticmethod
    @swagger_serializer_method(serializer_or_field=DictField(child=CharField()))
    def get_checksums(obj):
        return obj.get_checksums()

    def get_previous_version_url(self, obj):
        prev_uris = self.context.get('prev_version_uris')
        if prev_uris is not None:
            return prev_uris.get(obj.versioned_object_id)
        return obj.prev_version_uri

    @staticmethod
    def get_version_hierarchy(version, concepts):
        """
        A source version's hierarchy among the rows its export holds (its active rows), for these rows of it, by the
        rules of Concept.get_version_hierarchy_queryset: each row's own parent links (prefetched) as the version's rows
        of those concepts, and the version's rows that link to any row of each of these concepts.
        Returns {'parents': {...}, 'children': {...}}, each versioned object id -> uris.
        """
        parent_ids = {linked.versioned_object_id for concept in concepts for linked in concept.parent_concepts.all()}
        parents, children = {}, {}
        for batch in chunks(sorted(parent_ids), 5000):
            for parent_id, uri in version.concepts.filter(
                    versioned_object_id__in=batch, is_active=True).values_list('versioned_object_id', 'uri'):
                parents.setdefault(parent_id, set()).add(uri)
        members = Concept.sources.through.objects.filter(source_id=version.id).values('concept_id')
        for batch in chunks(sorted({concept.versioned_object_id for concept in concepts}), 5000):
            for parent_id, child_uri in HierarchicalConcepts.objects.filter(
                    parent__versioned_object_id__in=batch, child_id__in=members, child__is_active=True
            ).values_list('parent__versioned_object_id', 'child__uri'):
                children.setdefault(parent_id, set()).add(child_uri)
        return {'parents': parents, 'children': children}

    def get_shared_hierarchy_urls(self, obj, relation):
        """
        An export is served to anyone who can view its repo version, so it links only concepts of the same source
        and public ones. Reads the export's prefetched relations. A source version's export (version_hierarchy in the
        context) lists only the version's own hierarchy, as the version API does, since HEAD's links follow later
        versions.
        """
        version_hierarchy = self.context.get('version_hierarchy')
        if version_hierarchy is not None:
            if relation == 'child_concepts':
                return list(version_hierarchy['children'].get(obj.versioned_object_id, []))
            return list({
                uri for parent in obj.parent_concepts.all()
                for uri in version_hierarchy['parents'].get(parent.versioned_object_id, [])})
        concepts = list(getattr(obj, relation).all())
        versioned = getattr(obj, 'versioned_object', None)
        if versioned:
            concepts += getattr(versioned, relation).all()
        return list({
            concept.uri for concept in concepts
            if concept.parent_id == obj.parent_id or concept.public_access != ACCESS_TYPE_NONE})

    def get_parent_concept_urls(self, obj):
        return self.get_shared_hierarchy_urls(obj, 'parent_concepts')

    def get_child_concept_urls(self, obj):
        return self.get_shared_hierarchy_urls(obj, 'child_concepts')


class ConceptVersionDetailSerializer(CollectionVersionsMixin, SourceVersionFieldMixin, ModelSerializer):
    type = CharField(source='resource_type')
    uuid = CharField(source='id')
    id = EncodedDecodedCharField(source='mnemonic')
    names = LocalizedNameSerializer(many=True)
    descriptions = LocalizedDescriptionSerializer(many=True, required=False, allow_null=True)
    source = CharField(source='parent_resource')
    source_url = URLField(source='parent_url')
    owner = CharField(source='owner_name')
    created_on = DateTimeField(source='created_at', read_only=True)
    updated_on = DateTimeField(source='updated_at', read_only=True)
    version_created_on = DateTimeField(source='created_at')
    version_created_by = CharField(source='created_by')
    version_updated_on = DateTimeField(source='updated_at')
    version_updated_by = CharField(source='updated_by')
    locale = CharField(source='iso_639_1_locale')
    mappings = SerializerMethodField()
    url = CharField(source='versioned_object_url', read_only=True)
    previous_version_url = CharField(source='prev_version_uri', read_only=True)
    update_comment = CharField(source='comment', required=False, allow_null=True, allow_blank=True)
    parent_concepts = SerializerMethodField()
    child_concepts = SerializerMethodField()
    parent_concept_urls = ViewableHierarchyUrlsField('parent_concepts', read_only=True)
    child_concept_urls = ViewableHierarchyUrlsField('child_concepts', read_only=True)
    source_versions = SerializerMethodField()
    collection_versions = SerializerMethodField()
    references = SerializerMethodField()
    latest_source_version = SerializerMethodField()

    def __init__(self, *args, **kwargs):
        request = get(kwargs, 'context.request')
        params = get(request, 'query_params')
        self.view_kwargs = get(kwargs, 'context.view.kwargs', {})

        self.include_indirect_mappings = False
        self.include_direct_mappings = False
        self.query_params = params.dict() if params else {}
        self.include_indirect_mappings = self.query_params.get(INCLUDE_INVERSE_MAPPINGS_PARAM) in TRUTHY
        self.include_direct_mappings = self.query_params.get(INCLUDE_MAPPINGS_PARAM) in TRUTHY
        self.include_parent_concepts = self.query_params.get(INCLUDE_PARENT_CONCEPTS) in TRUTHY
        self.include_child_concepts = self.query_params.get(INCLUDE_CHILD_CONCEPTS) in TRUTHY
        self.include_parent_concept_urls = self.query_params.get(INCLUDE_PARENT_CONCEPT_URLS) in TRUTHY
        self.include_child_concept_urls = self.query_params.get(INCLUDE_CHILD_CONCEPT_URLS) in TRUTHY
        self.include_verbose_references = self.query_params.get(INCLUDE_VERBOSE_REFERENCES) in TRUTHY

        try:
            if not self.include_parent_concepts:
                self.fields.pop('parent_concepts', None)
            if not self.include_child_concepts:
                self.fields.pop('child_concepts', None)
            if not self.include_child_concept_urls:
                self.fields.pop('child_concept_urls')
            if not self.include_parent_concept_urls:
                self.fields.pop('parent_concept_urls')
            if not get(request, 'instance'):
                self.fields.pop('references', None)
            if 'collection' in self.view_kwargs and not get_collection_in_scope(get(kwargs, 'context')):
                self.fields.pop('latest_source_version', None)
        except:  # pylint: disable=bare-except
            pass

        super().__init__(*args, **kwargs)

    class Meta:
        model = Concept
        list_serializer_class = SourceChildPageSerializer
        fields = (
            'type', 'uuid', 'id', 'external_id', 'concept_class', 'datatype', 'display_name', 'display_locale',
            'names', 'descriptions', 'extras', 'retired', 'source', 'source_url', 'owner', 'owner_name', 'owner_url',
            'version', 'created_on', 'updated_on', 'version_created_on', 'version_created_by', 'update_comment',
            'is_latest_version', 'locale', 'url', 'owner_type', 'version_url', 'mappings', 'previous_version_url',
            'parent_concepts', 'child_concepts', 'parent_concept_urls', 'child_concept_urls',
            'source_versions', 'collection_versions', 'versioned_object_id', 'references', 'checksums',
            'version_updated_on', 'version_updated_by', 'latest_source_version', 'retire_reason'
        )

    def get_references(self, obj):
        collection = get(self, 'context.request.instance')
        if collection:
            if self.include_verbose_references:
                from core.collections.serializers import CollectionReferenceSerializer
                return CollectionReferenceSerializer(
                    obj.collection_references(collection), many=True, context=self.context).data
            return obj.collection_references_uris(collection)
        return None

    def get_mappings(self, obj):
        from core.mappings.serializers import MappingDetailSerializer
        context = get(self, 'context')
        is_collection = 'collection' in self.view_kwargs
        collection_version = self.view_kwargs.get('version', HEAD) if is_collection else None
        parent_uri = get_collection_uri_from_view(
            get(context, 'view'), get(context, 'request')) if is_collection else None
        if self.include_indirect_mappings:
            mappings = obj.get_bidirectional_mappings_for_collection(
                parent_uri, collection_version
            ) if is_collection else obj.get_bidirectional_mappings()
            return MappingDetailSerializer(mappings.order_by('id'), many=True, context=context).data
        if self.include_direct_mappings:
            mappings = obj.get_unidirectional_mappings_for_collection(
                parent_uri, collection_version) if is_collection else obj.get_unidirectional_mappings()
            return MappingDetailSerializer(mappings.order_by('id'), many=True, context=context).data

        return []

    def get_child_concepts(self, obj):
        if self.include_child_concepts:
            return ConceptDetailSerializer(
                get_viewable_concepts(obj.child_concepts.all(), get(self, 'context.request')), many=True,
                context=get_requester_context(self.context)).data
        return None

    def get_parent_concepts(self, obj):
        if self.include_parent_concepts:
            return ConceptDetailSerializer(
                get_viewable_concepts(obj.parent_concepts.all(), get(self, 'context.request')), many=True,
                context=get_requester_context(self.context)).data
        return None


class ConceptHierarchySerializer(ModelSerializer):
    uuid = CharField(source='id')
    id = EncodedDecodedCharField(source='mnemonic')
    url = CharField(source='uri')
    children = ViewableHierarchyUrlsField('child_concepts')
    name = CharField(source='display_name')

    class Meta:
        model = Concept
        fields = ('uuid', 'id', 'url', 'children', 'name')


class ConceptChildrenSerializer(ConceptListSerializer):
    children = SerializerMethodField()

    class Meta:
        model = Concept
        fields = ConceptListSerializer.Meta.fields + ('children', 'has_children')

    def __init__(self, *args, **kwargs):
        params = get(kwargs, 'context.request.query_params')

        self.query_params = params.dict() if params else {}
        self.include_child_concepts = self.query_params.get(INCLUDE_CHILD_CONCEPTS) in TRUTHY

        try:
            if not self.include_child_concepts:
                self.fields.pop('children', None)
        except:  # pylint: disable=bare-except
            pass

        super().__init__(*args, **kwargs)

        if 'has_children' not in self.fields:
            self.fields['has_children'] = ReadOnlyField()

    def get_children(self, obj):
        if self.include_child_concepts:
            return obj.get_viewable_hierarchy_concept_urls(
                'child_concepts', get(self, 'context.request.user'), get(self, 'context.repo_version'))
        return None


class ConceptParentsSerializer(ModelSerializer):
    uuid = CharField(source='id')
    id = EncodedDecodedCharField(source='mnemonic')
    url = CharField(source='uri')
    name = CharField(source='display_name')
    parents = SerializerMethodField()

    class Meta:
        model = Concept
        fields = ('uuid', 'id', 'url', 'parents', 'name')

    def __init__(self, *args, **kwargs):
        params = get(kwargs, 'context.request.query_params')

        self.query_params = params.dict() if params else {}
        self.include_parent_concepts = self.query_params.get(INCLUDE_PARENT_CONCEPTS) in TRUTHY

        try:
            if not self.include_parent_concepts:
                self.fields.pop('parents', None)
        except:  # pylint: disable=bare-except
            pass

        super().__init__(*args, **kwargs)

    def get_parents(self, obj):
        if self.include_parent_concepts:
            return obj.get_viewable_hierarchy_concept_urls(
                'parent_concepts', get(self, 'context.request.user'), get(self, 'context.repo_version'))
        return None
